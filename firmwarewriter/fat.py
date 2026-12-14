"""A small FAT16/FAT32 editor for the boot partition of a Raspberry Pi OS image.

It reads the files in the partition's top folder and replaces the contents of ones that are
already there. That's all FirmwareWriter needs to set up a Pi's first boot (user-data,
network-config, cmdline.txt). It works on anything with ``read_at`` / ``write_at`` (an image
file or a whole disk), and only ever reads and writes whole sectors, as Windows requires for disks.
"""
from __future__ import annotations

import struct
import time
from dataclasses import dataclass
from typing import Protocol

ATTR_READ_ONLY = 0x01
ATTR_VOLUME_ID = 0x08
ATTR_DIRECTORY = 0x10
ATTR_LONG_NAME = 0x0F


class FatError(Exception):
    """The partition isn't a FAT filesystem this can edit, or a file isn't there."""


class BlockDevice(Protocol):
    sector_size: int

    def read_at(self, offset: int, length: int) -> bytes: ...

    def write_at(self, offset: int, data: bytes) -> None: ...


@dataclass
class DirEntry:
    name: str           # the long name if there is one, else the 8.3 name
    short_name: str     # e.g. "CMDLINE.TXT"
    attributes: int
    first_cluster: int
    size: int
    entry_offset: int   # where its 32-byte entry is, in bytes from the start of the device

    @property
    def is_dir(self) -> bool:
        return bool(self.attributes & ATTR_DIRECTORY)


def short_name_checksum(name11: bytes) -> int:
    total = 0
    for b in name11:
        total = (((total & 1) << 7) + (total >> 1) + b) & 0xFF
    return total


def _display_short_name(raw: bytes, case_flags: int) -> str:
    base = raw[:8].rstrip(b" ")
    if base[:1] == b"\x05":
        base = b"\xe5" + base[1:]
    ext = raw[8:11].rstrip(b" ")
    base_s, ext_s = base.decode("cp437"), ext.decode("cp437")
    if case_flags & 0x08:
        base_s = base_s.lower()
    if case_flags & 0x10:
        ext_s = ext_s.lower()
    return f"{base_s}.{ext_s}" if ext_s else base_s


class FatVolume:
    """A FAT16 or FAT32 filesystem that starts ``offset`` bytes into ``dev``."""

    def __init__(self, dev: BlockDevice, offset: int):
        self.dev = dev
        self.offset = offset
        boot = dev.read_at(offset, max(512, dev.sector_size))
        if boot[510:512] != b"\x55\xaa":
            raise FatError("there's no FAT filesystem at the start of the partition")
        (bps, spc, rsv, nfats, root_entries, total16, _media,
         fatsz16) = struct.unpack_from("<HBHBHHBH", boot, 11)
        total32, fatsz32 = struct.unpack_from("<II", boot, 32)
        if (bps not in (512, 1024, 2048, 4096) or spc == 0 or spc & (spc - 1) or nfats == 0
                or rsv == 0 or bps % dev.sector_size):
            raise FatError("the partition doesn't hold a FAT filesystem this can read")
        self.bps, self.spc, self.rsv, self.nfats = bps, spc, rsv, nfats
        self.fat_sectors = fatsz16 or fatsz32
        total = total16 or total32
        root_dir_sectors = (root_entries * 32 + bps - 1) // bps
        self.root_dir_sector = rsv + nfats * self.fat_sectors
        self.root_dir_sectors = root_dir_sectors
        self.first_data_sector = self.root_dir_sector + root_dir_sectors
        clusters = (total - self.first_data_sector) // spc
        if clusters < 4085:
            raise FatError("FAT12 filesystems aren't supported")
        self.fat32 = clusters >= 65525
        self.max_cluster = clusters + 1          # clusters are numbered from 2
        self.cluster_bytes = bps * spc
        self.root_cluster = struct.unpack_from("<I", boot, 44)[0] if self.fat32 else 0
        self.fsinfo_sector = struct.unpack_from("<H", boot, 48)[0] if self.fat32 else 0
        ext_flags = struct.unpack_from("<H", boot, 40)[0] if self.fat32 else 0
        # FAT32 can turn off mirroring and use one FAT only; then that's the one to read and write.
        self.fat_copies = [ext_flags & 0x0F] if ext_flags & 0x80 else list(range(nfats))
        self.fat = bytearray(self._read_sectors(rsv + self.fat_copies[0] * self.fat_sectors,
                                                self.fat_sectors))
        self._dirty: set[int] = set()

    # -- sectors and clusters ---------------------------------------------------

    def _read_sectors(self, sector: int, count: int) -> bytes:
        return self.dev.read_at(self.offset + sector * self.bps, count * self.bps)

    def _write_sectors(self, sector: int, data: bytes) -> None:
        assert len(data) % self.bps == 0
        self.dev.write_at(self.offset + sector * self.bps, data)

    def _cluster_sector(self, cluster: int) -> int:
        return self.first_data_sector + (cluster - 2) * self.spc

    def _runs(self, clusters: list[int]) -> list[tuple[int, int]]:
        """Group clusters into runs of neighbours: [(first, count), ...]."""
        runs: list[tuple[int, int]] = []
        for c in clusters:
            if runs and runs[-1][0] + runs[-1][1] == c and runs[-1][1] < 4096:
                runs[-1] = (runs[-1][0], runs[-1][1] + 1)
            else:
                runs.append((c, 1))
        return runs

    def _read_clusters(self, clusters: list[int]) -> bytes:
        return b"".join(self._read_sectors(self._cluster_sector(c), n * self.spc)
                        for c, n in self._runs(clusters))

    def _write_clusters(self, clusters: list[int], data: bytes) -> None:
        data = data.ljust(len(clusters) * self.cluster_bytes, b"\0")
        pos = 0
        for c, n in self._runs(clusters):
            size = n * self.cluster_bytes
            self._write_sectors(self._cluster_sector(c), data[pos:pos + size])
            pos += size

    # -- the FAT ------------------------------------------------------------------

    @property
    def _eoc(self) -> int:
        return 0x0FFFFFFF if self.fat32 else 0xFFFF

    def _is_eoc(self, value: int) -> bool:
        return value >= (0x0FFFFFF8 if self.fat32 else 0xFFF8)

    def _get(self, cluster: int) -> int:
        if self.fat32:
            return struct.unpack_from("<I", self.fat, cluster * 4)[0] & 0x0FFFFFFF
        return struct.unpack_from("<H", self.fat, cluster * 2)[0]

    def _set(self, cluster: int, value: int) -> None:
        if self.fat32:
            pos = cluster * 4
            old = struct.unpack_from("<I", self.fat, pos)[0]
            struct.pack_into("<I", self.fat, pos, (old & 0xF0000000) | (value & 0x0FFFFFFF))
        else:
            pos = cluster * 2
            struct.pack_into("<H", self.fat, pos, value & 0xFFFF)
        self._dirty.add(pos // self.bps)

    def chain(self, first: int) -> list[int]:
        clusters: list[int] = []
        seen: set[int] = set()
        c = first
        while 2 <= c <= self.max_cluster:
            if c in seen:
                raise FatError("the boot partition is damaged (a file's clusters loop)")
            seen.add(c)
            clusters.append(c)
            c = self._get(c)
        if clusters and not self._is_eoc(c):
            raise FatError("the boot partition is damaged (a file's clusters lead nowhere)")
        return clusters

    def _allocate(self, count: int) -> list[int]:
        free: list[int] = []
        c = 2
        while len(free) < count and c <= self.max_cluster:
            if self._get(c) == 0:
                free.append(c)
            c += 1
        if len(free) < count:
            raise FatError("the boot partition is full")
        return free

    def _flush_fat(self) -> None:
        if not self._dirty:
            return
        sectors = sorted(self._dirty)
        runs: list[list[int]] = []
        for s in sectors:
            if runs and runs[-1][-1] + 1 == s:
                runs[-1].append(s)
            else:
                runs.append([s])
        for copy in self.fat_copies:
            base = self.rsv + copy * self.fat_sectors
            for run in runs:
                data = bytes(self.fat[run[0] * self.bps:(run[-1] + 1) * self.bps])
                self._write_sectors(base + run[0], data)
        self._dirty.clear()

    def free_clusters(self) -> int:
        return sum(1 for c in range(2, self.max_cluster + 1) if self._get(c) == 0)

    def _update_fsinfo(self) -> None:
        if not self.fat32 or not self.fsinfo_sector:
            return
        sector = bytearray(self._read_sectors(self.fsinfo_sector, 1))
        if sector[0:4] != b"RRaA" or sector[484:488] != b"rrAa":
            return
        struct.pack_into("<II", sector, 488, self.free_clusters(), 0xFFFFFFFF)
        self._write_sectors(self.fsinfo_sector, bytes(sector))

    # -- the top folder -------------------------------------------------------------

    def _root_segments(self) -> list[tuple[int, bytes]]:
        """The top folder's raw entries, as (device offset, bytes) pieces."""
        if self.fat32:
            return [(self.offset + self._cluster_sector(c) * self.bps, self._read_clusters([c]))
                    for c in self.chain(self.root_cluster)]
        return [(self.offset + self.root_dir_sector * self.bps,
                 self._read_sectors(self.root_dir_sector, self.root_dir_sectors))]

    def list_root(self) -> list[DirEntry]:
        entries: list[DirEntry] = []
        long_parts: dict[int, str] = {}
        long_sum = -1
        for base, data in self._root_segments():
            for i in range(0, len(data), 32):
                e = data[i:i + 32]
                if e[0] == 0x00:
                    return entries
                if e[0] == 0xE5:
                    long_parts, long_sum = {}, -1
                    continue
                if e[11] & 0x3F == ATTR_LONG_NAME:
                    if e[0] & 0x40:
                        long_parts, long_sum = {}, e[13]
                    text = (e[1:11] + e[14:26] + e[28:32]).decode("utf-16-le", "replace")
                    long_parts[e[0] & 0x1F] = text.split("\x00", 1)[0]
                    continue
                if e[11] & ATTR_VOLUME_ID:
                    long_parts, long_sum = {}, -1
                    continue
                short = _display_short_name(e[:11], e[12])
                name = short
                if long_parts and long_sum == short_name_checksum(e[:11]):
                    name = "".join(long_parts[k] for k in sorted(long_parts))
                long_parts, long_sum = {}, -1
                hi, lo = struct.unpack_from("<H", e, 20)[0], struct.unpack_from("<H", e, 26)[0]
                first = (hi << 16) | lo if self.fat32 else lo
                entries.append(DirEntry(name, short, e[11], first, struct.unpack_from("<I", e, 28)[0],
                                        base + i))
        return entries

    def find(self, name: str) -> DirEntry:
        want = name.lower()
        for entry in self.list_root():
            if entry.name.lower() == want or entry.short_name.lower() == want:
                return entry
        raise FatError(f"there's no {name} on the boot partition")

    def read_file(self, name: str) -> bytes:
        entry = self.find(name)
        if entry.is_dir:
            raise FatError(f"{name} on the boot partition is a folder")
        if entry.size == 0:
            return b""
        return self._read_clusters(self.chain(entry.first_cluster))[:entry.size]

    def write_file(self, name: str, data: bytes) -> None:
        """Replace the contents of a file that's already in the top folder."""
        entry = self.find(name)
        if entry.is_dir:
            raise FatError(f"{name} on the boot partition is a folder")
        if entry.attributes & ATTR_READ_ONLY:
            raise FatError(f"{name} on the boot partition is read-only")
        clusters = self.chain(entry.first_cluster) if entry.first_cluster else []
        need = (len(data) + self.cluster_bytes - 1) // self.cluster_bytes
        changed_fat = need != len(clusters)
        if need > len(clusters):
            clusters += self._allocate(need - len(clusters))
        for extra in clusters[need:]:
            self._set(extra, 0)
        clusters = clusters[:need]
        for this, nxt in zip(clusters, clusters[1:]):
            if self._get(this) != nxt:
                self._set(this, nxt)
        if clusters and not self._is_eoc(self._get(clusters[-1])):
            self._set(clusters[-1], self._eoc)
        if clusters:
            self._write_clusters(clusters, data)
        self._flush_fat()
        self._update_entry(entry, clusters[0] if clusters else 0, len(data))
        if changed_fat:
            self._update_fsinfo()

    def _update_entry(self, entry: DirEntry, first: int, size: int) -> None:
        sector_start = entry.entry_offset - (entry.entry_offset - self.offset) % self.bps
        sector = bytearray(self.dev.read_at(sector_start, self.bps))
        pos = entry.entry_offset - sector_start
        t = time.localtime()
        fat_time = (t.tm_hour << 11) | (t.tm_min << 5) | (t.tm_sec // 2)
        fat_date = (max(t.tm_year - 1980, 0) << 9) | (t.tm_mon << 5) | t.tm_mday
        struct.pack_into("<H", sector, pos + 18, fat_date)                    # last access
        if self.fat32:
            struct.pack_into("<H", sector, pos + 20, first >> 16)
        struct.pack_into("<HHHI", sector, pos + 22, fat_time, fat_date, first & 0xFFFF, size)
        self.dev.write_at(sector_start, bytes(sector))

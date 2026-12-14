"""Small FAT16/FAT32 filesystems and Raspberry Pi OS-like disk images, built in Python, so the
tests need nothing downloaded."""
from __future__ import annotations

import struct

from firmwarewriter.fat import short_name_checksum

BPS = 512

# Short names for the long names used in the tests, the way Windows and Linux make them.
SHORT = {"user-data": b"USER-D~1   ", "network-config": b"NETWOR~1   ", "meta-data": b"META-D~1   ",
         "Long File Name.txt": b"LONGFI~1TXT"}

USER_DATA = b"#cloud-config\n# the image's own example\n" + b"#hostname: raspberrypi\n" * 60
NETWORK_CONFIG = b"# netplan example\n#network:\n#  version: 2\n" * 20
META_DATA = b"dsmode: local\ninstance_id: rpios-image\n"
CMDLINE = b"console=serial0,115200 console=tty1 root=PARTUUID=1f14e0c0-02 rootfstype=ext4 fsck.repair=yes rootwait resize\n"


def pi_boot_files() -> list[tuple[str, bytes | None]]:
    return [("bootfs", "label"), ("overlays", None), ("cmdline.txt", CMDLINE),
            ("CONFIG.TXT", b"dtparam=audio=on\n[all]\n"), ("deleted", "deleted"),
            ("user-data", USER_DATA), ("network-config", NETWORK_CONFIG), ("meta-data", META_DATA),
            ("Long File Name.txt", b"x" * 1500), ("kernel.img", bytes(range(256)) * 40)]


def _83(name: str) -> tuple[bytes, int, bool]:
    """(11-byte short name, case flags, needs a long name)."""
    if name in SHORT:
        return SHORT[name], 0, True
    base, _, ext = name.partition(".")
    flags = 0
    if base.islower():
        flags |= 0x08
    if ext.islower():
        flags |= 0x10
    return base.upper().encode().ljust(8) + ext.upper().encode().ljust(3), flags, False


def _lfn_entries(name: str, short11: bytes) -> list[bytes]:
    chk = short_name_checksum(short11)
    units = name.encode("utf-16-le")
    chars = [units[i:i + 2] for i in range(0, len(units), 2)]
    pieces = [chars[i:i + 13] for i in range(0, len(chars), 13)]
    if len(chars) % 13:
        last = pieces[-1] + [b"\0\0"]
        pieces[-1] = last + [b"\xff\xff"] * (13 - len(last))
    entries = []
    for seq, piece in enumerate(pieces, 1):
        raw = b"".join(piece)
        order = seq | (0x40 if seq == len(pieces) else 0)
        entries.append(bytes([order]) + raw[0:10] + bytes([0x0F, 0, chk]) + raw[10:22] + b"\0\0" + raw[22:26])
    return list(reversed(entries))


def make_fat(fat32: bool, size_mib: int, files: list[tuple[str, object]], spc: int = 1) -> bytearray:
    total = size_mib * 1024 * 1024 // BPS
    rsv = 32 if fat32 else 1
    nfats = 2
    root_entries = 0 if fat32 else 512
    root_dir_sectors = root_entries * 32 // BPS
    fatsz = 1
    while True:
        clusters = (total - rsv - nfats * fatsz - root_dir_sectors) // spc
        need = ((clusters + 2) * (4 if fat32 else 2) + BPS - 1) // BPS
        if need <= fatsz:
            break
        fatsz = need
    first_data = rsv + nfats * fatsz + root_dir_sectors
    clusters = (total - first_data) // spc
    assert (clusters >= 65525) == fat32 and clusters >= 4085, clusters
    img = bytearray(total * BPS)
    cluster_bytes = spc * BPS
    fat = bytearray(fatsz * BPS)

    def set_fat(c: int, v: int) -> None:
        if fat32:
            struct.pack_into("<I", fat, c * 4, v)
        else:
            struct.pack_into("<H", fat, c * 2, v & 0xFFFF)

    eoc = 0x0FFFFFFF if fat32 else 0xFFFF
    set_fat(0, 0x0FFFFFF8 if fat32 else 0xFFF8)
    set_fat(1, eoc)
    next_free = [2]

    def alloc(n: int) -> list[int]:
        out = list(range(next_free[0], next_free[0] + n))
        next_free[0] += n
        for a, b in zip(out, out[1:]):
            set_fat(a, b)
        if out:
            set_fat(out[-1], eoc)
        return out

    def put(cl: list[int], data: bytes) -> None:
        for i, c in enumerate(cl):
            off = (first_data + (c - 2) * spc) * BPS
            img[off:off + cluster_bytes] = data[i * cluster_bytes:(i + 1) * cluster_bytes].ljust(cluster_bytes, b"\0")

    # Directory entries first, so the root's size is known.
    entries: list[tuple[bytes, object]] = []
    for name, content in files:
        if content == "label":
            entries.append((name.encode().ljust(11)[:11] + bytes([0x08]) + bytes(20), None))
            continue
        short, flags, needs_lfn = _83(name)
        if content == "deleted":
            entries.append((b"\xe5" + short[1:] + bytes([0x20, 0]) + bytes(19), None))
            assert len(entries[-1][0]) == 32
            continue
        if needs_lfn:
            entries += [(e, None) for e in _lfn_entries(name, short)]
        attr = 0x10 if content is None else 0x20
        entries.append((short + bytes([attr, flags]) + bytes(19), (name, content)))

    root_bytes = (len(entries) + 1) * 32
    root_clusters = alloc((root_bytes + cluster_bytes - 1) // cluster_bytes) if fat32 else []
    raw_root = bytearray()
    for entry, target in entries:
        e = bytearray(entry)
        if target:
            _, content = target
            if content is None:            # a folder with . and ..
                cl = alloc(1)
                dot = b".          " + bytes([0x10]) + bytes(14) + struct.pack("<H", cl[0]) + bytes(4)
                dotdot = b"..         " + bytes([0x10]) + bytes(20)
                put(cl, dot + dotdot)
                size = 0
            else:
                cl = alloc((len(content) + cluster_bytes - 1) // cluster_bytes)
                put(cl, content)
                size = len(content)
            first = cl[0] if cl else 0
            struct.pack_into("<H", e, 20, first >> 16 if fat32 else 0)
            struct.pack_into("<HI", e, 26, first & 0xFFFF, size)
        raw_root += e
    if fat32:
        put(root_clusters, bytes(raw_root))
    else:
        start = (rsv + nfats * fatsz) * BPS
        img[start:start + len(raw_root)] = raw_root

    boot = bytearray(BPS)
    boot[0:3] = b"\xeb\x58\x90" if fat32 else b"\xeb\x3c\x90"
    boot[3:11] = b"mkfs.fat"
    struct.pack_into("<HBHBHHBH", boot, 11, BPS, spc, rsv, nfats, root_entries,
                     total if total < 65536 and not fat32 else 0, 0xF8, 0 if fat32 else fatsz)
    struct.pack_into("<I", boot, 32, total if total >= 65536 or fat32 else 0)
    if fat32:
        struct.pack_into("<IHHIHH", boot, 36, fatsz, 0, 0, 2, 1, 6)
        boot[64], boot[66] = 0x80, 0x29
        boot[71:82] = b"bootfs     "
        boot[82:90] = b"FAT32   "
    else:
        boot[36], boot[38] = 0x80, 0x29
        boot[43:54] = b"bootfs     "
        boot[54:62] = b"FAT16   "
    boot[510:512] = b"\x55\xaa"
    img[0:BPS] = boot
    if fat32:
        info = bytearray(BPS)
        info[0:4], info[484:488] = b"RRaA", b"rrAa"
        free = clusters - (next_free[0] - 2)
        struct.pack_into("<II", info, 488, free, next_free[0])
        info[508:512] = b"\x00\x00\x55\xaa"
        img[BPS:2 * BPS] = info
        img[6 * BPS:7 * BPS] = boot
    for i in range(nfats):
        start = (rsv + i * fatsz) * BPS
        img[start:start + len(fat)] = fat
    return img


def make_disk_image(boot: bytes, boot_start_mib: int = 4, root: bytes | None = None) -> bytes:
    """An MBR disk with a FAT boot partition and a Linux partition, like Raspberry Pi OS."""
    root = root if root is not None else bytes((i * 7 + 3) % 251 for i in range(2 * 1024 * 1024))
    start = boot_start_mib * 2048
    boot_sectors = len(boot) // BPS
    root_start = start + boot_sectors
    mbr = bytearray(BPS)
    struct.pack_into("<I", mbr, 440, 0x1F14E0C0)
    mbr[446:462] = bytes([0, 0, 0, 0, 0x0C, 0, 0, 0]) + struct.pack("<II", start, boot_sectors)
    mbr[462:478] = bytes([0, 0, 0, 0, 0x83, 0, 0, 0]) + struct.pack("<II", root_start, len(root) // BPS)
    mbr[510:512] = b"\x55\xaa"
    return bytes(mbr) + bytes(start * BPS - BPS) + bytes(boot) + root

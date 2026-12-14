"""Writing a Raspberry Pi image to a disk or image file, checking it, and setting up the first boot.

The first MiB (the partition table and the start of the boot partition) is written last, after
the rest of the image has been written and its checksum matches. A card where something went
wrong part-way therefore has no partition table, rather than looking like a working system.
"""
from __future__ import annotations

import hashlib
import json
import struct
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

from .disks import CHUNK, DiskError, FileDevice, open_disk
from .fat import FatError, FatVolume
from .pi_os import ImageReader, PiError, patch_cmdline, patch_config

HOLD = 1 << 20
FAT_TYPES = {0x01, 0x04, 0x06, 0x0B, 0x0C, 0x0E}

Progress = Callable[[str, float], None]


class Stopped(Exception):
    """The user asked to stop."""


@dataclass
class WriteJob:
    image: str                          # path to the image (.img, .img.xz, ...)
    image_name: str = ""
    extract_size: int | None = None
    extract_sha256: str | None = None
    disk: int | None = None             # Windows disk number, or
    output: str | None = None           # an image file to write
    disk_identity: dict | None = None   # what the disk looked like when the user said yes
    boot_files: dict[str, str] = field(default_factory=dict)
    country: str | None = None
    usb_console: bool = False
    verify: bool = True

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, text: str) -> "WriteJob":
        return cls(**json.loads(text))


def first_partition(mbr: bytes) -> tuple[int, int, int]:
    """(type, first byte, size in bytes) of the first partition in an MBR partition table."""
    if mbr[510:512] != b"\x55\xaa":
        raise PiError("the image has no partition table, so it isn't a Raspberry Pi OS image")
    for i in range(4):
        entry = mbr[446 + 16 * i:462 + 16 * i]
        ptype = entry[4]
        lba, count = struct.unpack("<II", entry[8:16])
        if ptype == 0xEE:
            raise PiError("the image uses a GPT partition table; Raspberry Pi OS images use MBR")
        if ptype and count:
            return ptype, lba * 512, count * 512
    raise PiError("the image's partition table is empty")


def boot_volume(dev) -> FatVolume:
    ptype, start, _size = first_partition(dev.read_at(0, max(512, dev.sector_size)))
    if ptype not in FAT_TYPES:
        raise PiError("the image's first partition isn't a FAT boot partition")
    try:
        return FatVolume(dev, start)
    except FatError as exc:
        raise PiError(f"can't read the image's boot partition: {exc}") from exc


def check_first_boot_support(image: str, needs: list[str]) -> None:
    """Make sure the image's boot partition has the files that get filled in (user-data, ...)."""
    with ImageReader(image) as reader:
        head = reader.read(HOLD)
        ptype, start, size = first_partition(head)
        if ptype not in FAT_TYPES:
            raise PiError("the image's first partition isn't a FAT boot partition")
        # Read just the boot partition into memory (Raspberry Pi OS keeps it at 512 MB).
        if size > 1 << 30:
            raise PiError("the image's boot partition is too big to check")
        data = bytearray(head)
        while len(data) < start + size:
            more = reader.read(min(CHUNK, start + size - len(data)))
            if not more:
                break
            data += more

    class _Mem:
        sector_size = 512

        def read_at(self, offset: int, length: int) -> bytes:
            return bytes(data[offset:offset + length]).ljust(length, b"\0")

        def write_at(self, offset: int, chunk: bytes) -> None:
            raise AssertionError("read only")

    vol = FatVolume(_Mem(), start)
    names = {e.name.lower() for e in vol.list_root()} | {e.short_name.lower() for e in vol.list_root()}
    missing = [n for n in needs if n.lower() not in names]
    if missing:
        raise PiError("this image can't be set up for its first boot by FirmwareWriter: its boot partition "
                      f"has no {', '.join(missing)} (it doesn't use cloud-init; Raspberry Pi OS 13 \"trixie\" "
                      "and newer do). Write it with --no-setup, or use a newer image.")


def write_image(dev, reader: ImageReader, *, extract_size: int | None, expected_sha256: str | None,
                progress: Progress, should_stop: Callable[[], bool] = lambda: False) -> tuple[int, str]:
    """Write the image; returns (bytes written, SHA-256 of what was written)."""
    sector = dev.sector_size
    if extract_size and dev.size and extract_size > dev.size:
        raise DiskError(f"the image ({extract_size} bytes) doesn't fit on the disk ({dev.size} bytes)")
    dev.write_at(0, bytes(HOLD))          # no partition table until the end
    if getattr(dev, "is_disk", False) and dev.size and dev.size > 2 * HOLD:
        end = (dev.size - HOLD) // sector * sector
        dev.write_at(end, bytes(dev.size - end))   # clear an old GPT's backup copy at the end
    image_hash = hashlib.sha256()
    written_hash = hashlib.sha256()
    held = b""
    pos = 0
    while True:
        if should_stop():
            raise Stopped()
        chunk = reader.read(CHUNK)
        if not chunk:
            break
        image_hash.update(chunk)
        if len(chunk) % sector:
            chunk += bytes(sector - len(chunk) % sector)
        if dev.size and pos + len(chunk) > dev.size:
            raise DiskError("the image is bigger than the disk")
        written_hash.update(chunk)
        if pos < HOLD:
            keep = HOLD - pos
            held += chunk[:keep]
            if len(chunk) > keep:
                dev.write_at(pos + keep, chunk[keep:])
        else:
            dev.write_at(pos, chunk)
        pos += len(chunk)
        progress("Writing", reader.fraction(extract_size))
    if pos == 0:
        raise PiError("the image is empty")
    if expected_sha256 and image_hash.hexdigest() != expected_sha256.lower():
        dev.flush()
        raise PiError("the image doesn't match its official checksum, so it was left unfinished "
                      "(the disk has no partition table now). Download the image again.")
    dev.write_at(0, held)
    dev.flush()
    progress("Writing", 1.0)
    return pos, written_hash.hexdigest()


def verify(dev, length: int, expected: str, progress: Progress,
           should_stop: Callable[[], bool] = lambda: False) -> None:
    h = hashlib.sha256()
    pos = 0
    while pos < length:
        if should_stop():
            raise Stopped()
        n = min(CHUNK, length - pos)
        h.update(dev.read_at(pos, n))
        pos += n
        progress("Checking", pos / length)
    if h.hexdigest() != expected:
        raise DiskError("what was read back doesn't match what was written. The card may be worn "
                        "out or fake; try another one.")


def apply_first_boot(dev, files: dict[str, str], country: str | None, log: Callable[[str], None],
                     usb_console: bool = False) -> None:
    vol = boot_volume(dev)
    wanted = dict(files)
    if country or usb_console:
        try:
            cmdline = vol.read_file("cmdline.txt").decode("utf-8")
        except FatError:
            if usb_console:
                raise PiError("the image's boot partition has no cmdline.txt, so the USB console can't be "
                              "set up: add --no-usb-console") from None
            cmdline = None
        if cmdline is not None:
            wanted["cmdline.txt"] = patch_cmdline(cmdline, country, usb_console)
    if usb_console:
        try:
            config = vol.read_file("config.txt").decode("utf-8")
        except FatError:
            raise PiError("the image's boot partition has no config.txt, so the USB console can't be "
                          "set up: add --no-usb-console") from None
        wanted["config.txt"] = patch_config(config)
    try:
        for name, text in wanted.items():
            vol.write_file(name, text.encode("utf-8"))
    except FatError as exc:
        raise PiError(f"couldn't set up the first boot: {exc}") from exc
    dev.flush()
    check = boot_volume(dev)
    for name, text in wanted.items():
        if check.read_file(name) != text.encode("utf-8"):
            raise DiskError(f"{name} didn't read back the same from the boot partition")
    log("Set up the first boot: " + ", ".join(wanted) + ".")


def run_job(job: WriteJob, log: Callable[[str], None], progress: Progress,
            should_stop: Callable[[], bool] = lambda: False) -> None:
    if job.output:
        dev = FileDevice(job.output, create=True)
    elif job.disk is not None:
        from .disks import list_disks
        current = {d.number: d for d in list_disks()}.get(job.disk)
        if current is None or (job.disk_identity and current.identity() != job.disk_identity):
            raise DiskError(f"disk {job.disk} isn't the one you chose any more (was the card swapped?). "
                            "Nothing was written.")
        problems = current.problems(job.extract_size, allow_big=True)
        if problems:
            raise DiskError(f"disk {job.disk} can't be written: " + "; ".join(problems))
        log(f"Writing to {current.describe()}")
        dev = open_disk(job.disk, log)
    else:
        raise PiError("nowhere to write to")
    try:
        with ImageReader(job.image) as reader:
            length, written = write_image(dev, reader, extract_size=job.extract_size,
                                          expected_sha256=job.extract_sha256, progress=progress,
                                          should_stop=should_stop)
        if job.extract_sha256:
            log("Written; it matches the image's official checksum.")
        if job.verify:
            verify(dev, length, written, progress, should_stop)
            log("Read it back: it matches what was written.")
        if job.boot_files or job.country or job.usb_console:
            apply_first_boot(dev, job.boot_files, job.country, log, job.usb_console)
    finally:
        dev.close()


def default_output_name(image: str) -> str:
    name = Path(image).name
    for suffix in (".xz", ".gz", ".bz2", ".zip"):
        if name.lower().endswith(suffix):
            name = name[:-len(suffix)]
    return name if name.lower().endswith(".img") else name + ".img"

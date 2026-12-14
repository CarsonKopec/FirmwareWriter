import os
import shutil
import struct
import subprocess

import pytest

from firmwarewriter.fat import FatError, FatVolume
from tests.fatfactory import CMDLINE, META_DATA, USER_DATA, make_fat, pi_boot_files


class Mem:
    """A disk in memory that, like a Windows disk, only takes whole sectors."""

    def __init__(self, data: bytes, sector_size: int = 512):
        self.data = bytearray(data)
        self.sector_size = sector_size
        self.writes = 0

    def read_at(self, offset, length):
        assert offset % self.sector_size == 0 and length % self.sector_size == 0, (offset, length)
        return bytes(self.data[offset:offset + length])

    def write_at(self, offset, data):
        assert offset % self.sector_size == 0 and len(data) % self.sector_size == 0, (offset, len(data))
        self.data[offset:offset + len(data)] = data
        self.writes += 1


@pytest.fixture(params=[False, True], ids=["fat16", "fat32"])
def fat_image(request):
    fat32 = request.param
    return make_fat(fat32, 40 if fat32 else 8, pi_boot_files()), fat32


def test_lists_and_reads_files(fat_image):
    img, fat32 = fat_image
    vol = FatVolume(Mem(img), 0)
    assert vol.fat32 == fat32
    names = {e.name: e for e in vol.list_root()}
    # long names, Linux-style lowercase short names, upper case; no deleted entry, no volume label
    assert set(names) == {"overlays", "cmdline.txt", "CONFIG.TXT", "user-data", "network-config",
                          "meta-data", "Long File Name.txt", "kernel.img"}
    assert names["overlays"].is_dir
    assert names["user-data"].short_name == "USER-D~1"
    assert vol.read_file("user-data") == USER_DATA
    assert vol.read_file("USER-D~1") == USER_DATA            # the short name works too
    assert vol.read_file("CMDLINE.TXT") == CMDLINE            # names match whatever the case
    assert vol.read_file("long file name.txt") == b"x" * 1500


def _check_consistent(img: bytearray, expected: dict[str, bytes]) -> FatVolume:
    vol = FatVolume(Mem(img), 0)
    for name, data in expected.items():
        assert vol.read_file(name) == data, name
    # every FAT copy the same
    fat_bytes = vol.fat_sectors * vol.bps
    copies = [bytes(img[(vol.rsv + i * vol.fat_sectors) * vol.bps:][:fat_bytes]) for i in range(vol.nfats)]
    assert all(c == copies[0] for c in copies)
    # no cluster used twice, none used without a file
    used: dict[int, str] = {}
    chains = [(e.name, vol.chain(e.first_cluster)) for e in vol.list_root() if e.first_cluster]
    if vol.fat32:
        chains.append(("<root>", vol.chain(vol.root_cluster)))
    for name, chain in chains:
        for c in chain:
            assert c not in used, f"cluster {c} is in {used.get(c)} and {name}"
            used[c] = name
    marked = {c for c in range(2, vol.max_cluster + 1) if vol._get(c) != 0}
    assert marked == set(used)
    if vol.fat32:
        free = struct.unpack_from("<I", img, vol.fsinfo_sector * vol.bps + 488)[0]
        assert free == vol.free_clusters()
    return vol


def test_replaces_contents_shorter_longer_and_empty(fat_image):
    img, _ = fat_image
    dev = Mem(img)
    vol = FatVolume(dev, 0)
    before = {e.name: vol.read_file(e.name) for e in vol.list_root() if not e.is_dir}

    shorter = b"#cloud-config\nhostname: pi\n"
    vol.write_file("user-data", shorter)
    # longer than its clusters, with the next clusters taken by another file: it has to be split
    longer = bytes((i * 31) % 256 for i in range(5000))
    vol.write_file("meta-data", longer)
    vol.write_file("network-config", b"")
    vol.write_file("cmdline.txt", CMDLINE.rstrip(b"\n") + b" cfg80211.ieee80211_regdom=US\n")

    expected = dict(before, **{"user-data": shorter, "meta-data": longer, "network-config": b"",
                               "cmdline.txt": CMDLINE.rstrip(b"\n") + b" cfg80211.ieee80211_regdom=US\n"})
    vol2 = _check_consistent(dev.data, expected)
    assert vol2.find("network-config").first_cluster == 0
    assert len(vol2.chain(vol2.find("meta-data").first_cluster)) == 10
    # writing it back to the original size and contents works too (from a fresh look at the disk)
    FatVolume(dev, 0).write_file("meta-data", META_DATA)
    _check_consistent(dev.data, dict(expected, **{"meta-data": META_DATA}))


def test_offset_into_a_disk():
    img = make_fat(False, 8, pi_boot_files())
    disk = bytes(3 * 1024 * 1024) + bytes(img)
    dev = Mem(disk)
    vol = FatVolume(dev, 3 * 1024 * 1024)
    vol.write_file("user-data", b"hello\n")
    assert dev.data[:3 * 1024 * 1024] == bytes(3 * 1024 * 1024)
    assert FatVolume(dev, 3 * 1024 * 1024).read_file("user-data") == b"hello\n"


def test_refusals(fat_image):
    img, _ = fat_image
    vol = FatVolume(Mem(img), 0)
    with pytest.raises(FatError, match="no nothing-here"):
        vol.read_file("nothing-here")
    with pytest.raises(FatError, match="folder"):
        vol.write_file("overlays", b"x")
    with pytest.raises(FatError, match="full"):
        vol.write_file("user-data", bytes(64 * 1024 * 1024))
    # nothing changed by the refused write
    assert vol.read_file("user-data") == USER_DATA
    with pytest.raises(FatError, match="no FAT"):
        FatVolume(Mem(bytes(4096)), 0)


def test_mirroring_off_uses_the_active_fat():
    img = make_fat(True, 40, pi_boot_files())
    struct.pack_into("<H", img, 40, 0x80 | 1)          # only FAT #2 is in use
    vol = FatVolume(Mem(img), 0)
    assert vol.fat_copies == [1]


def _fsck():
    if os.name != "nt":
        tool = shutil.which("fsck.fat") or shutil.which("fsck.vfat")
        return (lambda path: subprocess.run([tool, "-n", path], capture_output=True, text=True)) if tool else None
    if not shutil.which("wsl.exe"):
        return None
    try:
        probe = subprocess.run(["wsl.exe", "-e", "sh", "-c", "command -v fsck.fat"], capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    if probe.returncode != 0:
        return None

    def run(path):
        script = f"fsck.fat -n \"$(wslpath -a '{path}')\""
        return subprocess.run(["wsl.exe", "-e", "sh", "-c", script], capture_output=True, text=True, timeout=120)
    return run


def test_fsck_fat_agrees(fat_image, tmp_path):
    fsck = _fsck()
    if fsck is None:
        pytest.skip("fsck.fat isn't installed (here or in WSL)")
    img, _ = fat_image
    dev = Mem(img)
    vol = FatVolume(dev, 0)
    vol.write_file("user-data", b"#cloud-config\n" + b"# padding\n" * 700)
    vol.write_file("meta-data", b"")
    vol.write_file("network-config", b"network:\n  version: 2\n")
    path = tmp_path / "fat.img"
    path.write_bytes(dev.data)
    result = fsck(str(path))
    assert result.returncode == 0, result.stdout + result.stderr

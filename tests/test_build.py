import hashlib
import io
import json
import struct
from pathlib import Path

import pycdlib
import pytest

from firmwarewriter.backend_pycdlib import iso9660_file_name
from firmwarewriter.backend_xorriso import find_xorriso
from firmwarewriter.builder import build, prepare
from firmwarewriter.isoinspect import IsoError, inspect_iso
from tests.isofactory import INITRD, VMLINUZ, make_hybrid_iso_with_xorriso, make_live_iso

DEMO = Path(__file__).resolve().parent.parent / "examples" / "demo-board"
HOOK_PARAM = b"init=/cdrom/firmwarewriter/init"


def read(iso, **kw) -> bytes:
    buf = io.BytesIO()
    iso.get_file_from_iso_fp(buf, **kw)
    return buf.getvalue()


@pytest.fixture
def base_iso(tmp_path):
    return make_live_iso(tmp_path / "live.iso")


def check_demo_output(out: Path) -> None:
    iso = pycdlib.PyCdlib()
    iso.open(str(out))
    try:
        for src, dest in [("build/demo-board-v1.2.bin", "/firmware/demo-board.bin"),
                          ("tools/flash-board.sh", "/firmware/tools/flash-board.sh"),
                          ("release-notes.txt", "/firmware/release-notes.txt"),
                          # "target": "os" files wait in /firmwarewriter/root for the boot hook
                          ("build/blobs/demo-wifi.fw", "/firmwarewriter/root/lib/firmware/demo/demo-wifi.fw"),
                          ("build/blobs/demo-bt.fw", "/firmwarewriter/root/lib/firmware/demo/demo-bt.fw"),
                          ("udev/99-demo-board.rules", "/firmwarewriter/root/etc/udev/rules.d/99-demo-board.rules")]:
            data = (DEMO / src).read_bytes()
            assert read(iso, rr_path=dest) == data, dest
            assert read(iso, joliet_path=dest) == data, dest

        def mode(path):
            return iso.get_record(rr_path=path).rock_ridge.get_file_mode() & 0o777

        assert mode("/firmware/tools/flash-board.sh") == 0o755
        assert mode("/firmware/demo-board.bin") == 0o644

        # Live OS settings: the boot hook, the autorun service and its script.
        hook = read(iso, rr_path="/firmwarewriter/init")
        assert mode("/firmwarewriter/init") == 0o755
        assert hook.startswith(b"#!/bin/sh") and b"FW_HOSTNAME='demo-flasher'" in hook
        assert b"install_file 'etc/udev/rules.d/99-demo-board.rules'" in hook
        assert b"FW_LINKS='firmware'" in hook
        autorun = read(iso, rr_path="/firmwarewriter/root/usr/local/sbin/firmwarewriter-autorun")
        assert b"/firmware/tools/flash-board.sh" in autorun
        assert mode("/firmwarewriter/root/usr/local/sbin/firmwarewriter-autorun") == 0o755
        assert b"ExecStart=/usr/local/sbin/firmwarewriter-autorun" in read(
            iso, rr_path="/firmwarewriter/root/etc/systemd/system/firmwarewriter-autorun.service")

        # The original system is untouched...
        assert read(iso, rr_path="/casper/vmlinuz") == VMLINUZ
        assert read(iso, rr_path="/casper/initrd") == INITRD
        # ...apart from the boot menus.
        grub = read(iso, rr_path="/boot/grub/grub.cfg").decode()
        assert grub.count("init=/cdrom/firmwarewriter/init fsck.mode=skip ---") == 2
        assert grub.startswith("set timeout=5")
        assert "menuentry 'Demo Board Flasher' {" in grub
        assert 'menuentry "Safe graphics" {' in grub
        isolinux = read(iso, rr_path="/isolinux/isolinux.cfg").decode()
        assert "append initrd=/casper/initrd boot=casper quiet init=/cdrom/firmwarewriter/init fsck.mode=skip ---" in isolinux
        assert "menu label Demo Board Flasher" in isolinux and "timeout 50" in isolinux

        # Ubuntu's boot-time disk check and Debian's verify-checksums read these lists:
        # they must match the new files.
        for listing, algorithm in (("/md5sum.txt", "md5"), ("/sha256sum.txt", "sha256")):
            sums = read(iso, rr_path=listing).decode()
            for path in ("/boot/grub/grub.cfg", "/firmware/demo-board.bin", "/firmwarewriter/init"):
                line = next(l for l in sums.splitlines() if l.endswith("  ." + path))
                assert line.split()[0] == hashlib.new(algorithm, read(iso, rr_path=path)).hexdigest(), path
            assert "  ./casper/vmlinuz" in sums
            assert "  ./md5sum.txt" not in sums and "  ./sha256sum.txt" not in sums

        # Still bootable: El Torito entries point at the (moved) boot images,
        # and the BIOS image's boot info table was updated to its new location.
        cat = iso.eltorito_boot_catalog
        assert cat is not None
        bios = iso.get_record(rr_path="/isolinux/isolinux.bin")
        efi = iso.get_record(rr_path="/boot/grub/efi.img")
        assert cat.initial_entry.get_rba() == bios.extent_location()
        assert cat.sections[0].section_entries[0].get_rba() == efi.extent_location()
        assert struct.unpack_from("<I", read(iso, rr_path="/isolinux/isolinux.bin"), 12)[0] == bios.extent_location()
    finally:
        iso.close()


def test_inspect_base_iso(base_iso):
    info = inspect_iso(base_iso)
    assert info.rock_ridge and info.joliet and info.eltorito
    assert info.boot_entries == 2
    assert set(info.boot_configs) == {"/boot/grub/grub.cfg", "/isolinux/isolinux.cfg"}
    assert "/casper/vmlinuz" in info.files and "/boot/grub" in info.dirs
    assert not info.usb_boot_sector and not info.hidden_boot_image
    assert info.family is not None and info.family.key == "casper"
    assert info.md5sum is not None and set(info.checksum_lists) == {"/md5sum.txt", "/sha256sum.txt"}


def test_build_with_pycdlib(base_iso, tmp_path):
    prepared = prepare(DEMO, base_iso)
    assert len(prepared.patched_configs) == 2
    assert prepared.kernel_params[:2] == ["init=/cdrom/firmwarewriter/init", "fsck.mode=skip"]
    out = tmp_path / "out.iso"
    result = build(prepared, out, backend="pycdlib", log=lambda _m: None)
    assert result.backend == "pycdlib" and result.output == out.resolve()
    assert not (tmp_path / "out.iso.partial").exists()
    check_demo_output(out)


def test_replace_existing_file_and_long_names(base_iso, tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    (project / "readme").write_bytes(b"replaced!\n")
    (project / "Extra Module v2.squashfs").write_bytes(b"S" * 5000)
    (project / "extra-module-v3.squashfs").write_bytes(b"T" * 5000)
    (project / "firmware.json").write_text(json.dumps({"files": [
        {"source": "readme", "dest": "/README.diskdefines"},
        {"source": "Extra Module v2.squashfs", "dest": "/casper/"},
        {"source": "extra-module-v3.squashfs", "dest": "/casper/"},
    ]}))
    prepared = prepare(project, base_iso)
    assert prepared.replaced == ["/README.diskdefines"]
    assert prepared.patched_configs == []
    out = tmp_path / "out.iso"
    build(prepared, out, backend="pycdlib", log=lambda _m: None)

    iso = pycdlib.PyCdlib()
    iso.open(str(out))
    try:
        assert read(iso, rr_path="/README.diskdefines") == b"replaced!\n"
        assert read(iso, joliet_path="/README.diskdefines") == b"replaced!\n"
        assert read(iso, rr_path="/casper/Extra Module v2.squashfs") == b"S" * 5000
        assert read(iso, rr_path="/casper/extra-module-v3.squashfs") == b"T" * 5000
        names = sorted(c.file_identifier() for c in iso.list_children(iso_path="/CASPER")
                       if not (c.is_dot() or c.is_dotdot()))
        assert names == [b"EXTRA_MO.SQU;1", b"EXTRA__1.SQU;1", b"INITRD.;1", b"VMLINUZ.;1"]
    finally:
        iso.close()


def test_iso9660_name_mangling():
    assert iso9660_file_name("firmware.bin", {"FIRMWARE.BIN"}) == "FIRMWA_1.BIN"
    assert iso9660_file_name("a-b c.tar.gz", set()) == "A_B_C_TA.GZ"
    assert iso9660_file_name(".hidden", set()) == "_HIDDEN"
    assert iso9660_file_name("vmlinuz", set()) == "VMLINUZ"


def test_usb_boot_sector_warning_with_pycdlib(tmp_path):
    base = make_live_iso(tmp_path / "hybrid.iso", usb_boot_sector=True)
    info = inspect_iso(base)
    assert info.usb_boot_sector and not info.pycdlib_keeps_usb_boot
    result = build(prepare(DEMO, base), tmp_path / "out.iso", backend="pycdlib", log=lambda _m: None)
    assert any("USB boot sector" in w for w in result.warnings)
    check_demo_output(tmp_path / "out.iso")


def test_refuses_to_clobber(base_iso, tmp_path):
    prepared = prepare(DEMO, base_iso)
    with pytest.raises(IsoError, match="overwrite the base ISO"):
        build(prepared, base_iso, backend="pycdlib", force=True, log=lambda _m: None)
    existing = tmp_path / "exists.iso"
    existing.write_bytes(b"keep me")
    with pytest.raises(IsoError, match="already exists"):
        build(prepared, existing, backend="pycdlib", log=lambda _m: None)
    assert existing.read_bytes() == b"keep me"


@pytest.fixture(scope="module")
def xorriso():
    tool = find_xorriso()
    if tool is None:
        pytest.skip("xorriso not installed")
    return tool


def test_build_with_xorriso(xorriso, tmp_path):
    (tmp_path / "dir with space").mkdir()
    base = make_live_iso(tmp_path / "dir with space" / "live.iso")
    out = tmp_path / "dir with space" / "out.iso"
    result = build(prepare(DEMO, base), out, backend="xorriso", log=lambda _m: None)
    assert "xorriso" in result.backend
    check_demo_output(out)


def test_auto_uses_xorriso_and_keeps_usb_boot(xorriso, tmp_path):
    base = make_hybrid_iso_with_xorriso(xorriso, tmp_path / "hybrid.iso")
    info = inspect_iso(base)
    assert info.usb_boot_sector and info.hidden_boot_image

    out = tmp_path / "out.iso"
    result = build(prepare(DEMO, base), out, backend="auto", log=lambda _m: None)
    assert "xorriso" in result.backend and not result.warnings

    head = out.read_bytes()[:1024]
    assert head[510:512] == b"\x55\xaa"          # MBR kept
    assert head[512:520] == b"EFI PART"            # GPT kept
    iso = pycdlib.PyCdlib()
    iso.open(str(out))
    try:
        cat = iso.eltorito_boot_catalog
        assert cat is not None and len(cat.sections[0].section_entries) == 1   # UEFI entry kept
        assert read(iso, rr_path="/firmware/demo-board.bin") == (DEMO / "build/demo-board-v1.2.bin").read_bytes()
        assert HOOK_PARAM in read(iso, rr_path="/boot/grub/grub.cfg")
        rr = iso.get_record(rr_path="/firmware/tools/flash-board.sh").rock_ridge
        assert rr.get_file_mode() & 0o777 == 0o755
    finally:
        iso.close()

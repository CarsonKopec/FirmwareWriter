"""Builds small, bootable-looking Linux live ISOs for the tests (no downloads needed)."""
from __future__ import annotations

import hashlib
import io
import subprocess
from pathlib import Path

import pycdlib

GRUB_CFG = b"""set timeout=5
menuentry "Try Linux" {
\tlinux\t/casper/vmlinuz boot=casper quiet splash ---
\tinitrd\t/casper/initrd
}
menuentry "Safe graphics" {
\tlinux\t/casper/vmlinuz boot=casper nomodeset quiet ---
\tinitrd\t/casper/initrd
}
"""

ISOLINUX_CFG = b"""default live
label live
  menu label ^Start live system
  kernel /casper/vmlinuz
  append initrd=/casper/initrd boot=casper quiet ---
label memtest
  menu label ^Memory test
  kernel /isolinux/memtest.c32
  append -
label hd
  menu label Boot from first ^hard disk
  com32 chain.c32
  append hd0
"""

VMLINUZ = b"KERNEL" * 5000
INITRD = b"INITRD" * 8000


def make_live_iso(path: Path, usb_boot_sector: bool = False) -> Path:
    """A Rock Ridge + Joliet ISO with BIOS and UEFI El Torito entries and boot menus."""
    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3, rock_ridge="1.09", joliet=3, vol_ident="TESTLIVE")
    keep = []

    for iso_dir, rr, joliet in (("/ISOLINUX", "isolinux", "/isolinux"), ("/BOOT", "boot", "/boot"),
                                ("/BOOT/GRUB", "grub", "/boot/grub"), ("/CASPER", "casper", "/casper")):
        iso.add_directory(iso_dir, rr_name=rr, joliet_path=joliet)

    files = [
        (b"\xfa" + b"\x00" * 2047, "/ISOLINUX/ISOLINUX.BIN;1", "isolinux.bin", "/isolinux/isolinux.bin"),
        (ISOLINUX_CFG, "/ISOLINUX/ISOLINUX.CFG;1", "isolinux.cfg", "/isolinux/isolinux.cfg"),
        (b"EFI" * 1000, "/BOOT/GRUB/EFI.IMG;1", "efi.img", "/boot/grub/efi.img"),
        (GRUB_CFG, "/BOOT/GRUB/GRUB.CFG;1", "grub.cfg", "/boot/grub/grub.cfg"),
        (VMLINUZ, "/CASPER/VMLINUZ.;1", "vmlinuz", "/casper/vmlinuz"),
        (INITRD, "/CASPER/INITRD.;1", "initrd", "/casper/initrd"),
        (b"Test Live 1.0\n", "/README.DIS;1", "README.diskdefines", "/README.diskdefines"),
    ]
    md5 = "".join(f"{hashlib.md5(d).hexdigest()}  .{j}\n" for d, _i, _r, j in files)
    sha256 = "".join(f"{hashlib.sha256(d).hexdigest()}  .{j}\n" for d, _i, _r, j in files)
    files.append((md5.encode(), "/MD5SUM.TXT;1", "md5sum.txt", "/md5sum.txt"))
    files.append((sha256.encode(), "/SHA256SU.TXT;1", "sha256sum.txt", "/sha256sum.txt"))
    for data, iso_path, rr, joliet in files:
        buf = io.BytesIO(data)
        keep.append(buf)
        iso.add_fp(buf, len(data), iso_path, rr_name=rr, joliet_path=joliet)

    iso.add_eltorito("/ISOLINUX/ISOLINUX.BIN;1", bootcatfile="/ISOLINUX/BOOT.CAT;1",
                     rr_bootcatname="boot.cat", joliet_bootcatfile="/isolinux/boot.cat",
                     boot_load_size=4, boot_info_table=True)
    iso.add_eltorito("/BOOT/GRUB/EFI.IMG;1", efi=True)
    iso.write(str(path))
    iso.close()

    if usb_boot_sector:
        # Fake a GRUB/xorriso-style MBR that pycdlib doesn't know how to rewrite.
        with open(path, "r+b") as fh:
            fh.seek(0)
            fh.write(b"\xeb\x63\x90GRUBMBR".ljust(510, b"\x00") + b"\x55\xaa")
    return path


def make_hybrid_iso_with_xorriso(tool, path: Path) -> Path:
    """Ubuntu-style hybrid ISO: protective MBR + GPT, EFI image as an appended partition."""
    tree = path.parent / (path.stem + "-tree")
    for rel, data in {"isolinux/isolinux.bin": b"\xfa" + b"\x00" * 2047,
                      "isolinux/isolinux.cfg": ISOLINUX_CFG,
                      "boot/grub/grub.cfg": GRUB_CFG,
                      "casper/vmlinuz": VMLINUZ}.items():
        f = tree / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)
    efi = path.parent / (path.stem + "-efi.img")
    efi.write_bytes(b"EFIPART!" * (256 * 1024))
    subprocess.run(tool.argv + [
        "-as", "mkisofs", "-o", tool.tool_path(path), "-R", "-J", "-V", "HYBRID_TEST",
        "-partition_offset", "16", "--mbr-force-bootable",
        "-append_partition", "2", "28732ac11ff8d211ba4b00a0c93ec93b", tool.tool_path(efi),
        "-appended_part_as_gpt",
        "-c", "boot.catalog", "-b", "isolinux/isolinux.bin", "-no-emul-boot",
        "-boot-load-size", "4", "-boot-info-table",
        "-eltorito-alt-boot", "-e", "--interval:appended_partition_2:::", "-no-emul-boot",
        tool.tool_path(tree)], check=True, capture_output=True)
    return path

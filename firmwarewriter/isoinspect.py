"""Read-only look at a base ISO: filesystems, boot setup, existing paths, boot menus."""
from __future__ import annotations

import io
import posixpath
import re
from dataclasses import dataclass, field
from pathlib import Path

import pycdlib

from .bootparams import MAX_CONFIG_SIZE, is_boot_config_name

_VERSION_SUFFIX = re.compile(r";\d+$")
_NS_KEY = {"rr": "rr_path", "joliet": "joliet_path", "iso9660": "iso_path"}


class IsoError(Exception):
    """The ISO can't be read or written."""


# Checksum list files FirmwareWriter keeps in step, and their hash algorithm.
CHECKSUM_LISTS = {"/md5sum.txt": "md5", "/sha1sum.txt": "sha1", "/sha256sum.txt": "sha256",
                  "/sha512sum.txt": "sha512"}


@dataclass(frozen=True)
class LiveFamily:
    """How a kind of live Linux ISO boots, as far as FirmwareWriter cares."""

    key: str
    label: str
    medium: str                 # where the running live system mounts the ISO
    supported: bool = True      # can FirmwareWriter apply live OS settings?
    experimental: bool = False  # supported, but not boot-tested yet
    kernel_dir: str | None = None  # the live system's kernel folder; None: every kernel is live


LIVE_FAMILIES = {
    "casper": LiveFamily("casper", "Ubuntu-style live system (casper)", "/cdrom", kernel_dir="/casper"),
    "live-boot": LiveFamily("live-boot", "Debian-style live system (live-boot)", "/run/live/medium",
                            kernel_dir="/live/"),
    "dracut": LiveFamily("dracut", "Fedora-style live system (dracut)", "/run/initramfs/live", experimental=True),
    "archiso": LiveFamily("archiso", "Arch live system (archiso)", "/run/archiso/bootmnt", experimental=True,
                          kernel_dir="/arch/"),
    "alpine": LiveFamily("alpine", "Alpine Linux", "/media/cdrom", supported=False),
}


def detect_family(dirs: set[str], files: set[str]) -> LiveFamily | None:
    """Guess the live system type from the ISO's layout."""
    low_dirs = {d.lower() for d in dirs}
    low_files = {f.lower() for f in files}
    top = {d.split("/")[1] for d in low_dirs if d.count("/") == 1}
    if any(t == "casper" or t.startswith("casper_") for t in top):
        return LIVE_FAMILIES["casper"]
    if "/live" in low_dirs and any(f.startswith("/live/") and f.endswith(".squashfs") for f in low_files):
        return LIVE_FAMILIES["live-boot"]
    if "/liveos/squashfs.img" in low_files:
        return LIVE_FAMILIES["dracut"]
    if "/arch" in low_dirs and any(f.startswith("/arch/") and f.endswith("airootfs.sfs") for f in low_files):
        return LIVE_FAMILIES["archiso"]
    if "/apks" in low_dirs:
        return LIVE_FAMILIES["alpine"]
    return None


@dataclass
class IsoInfo:
    path: Path
    size: int
    volume_id: str
    namespace: str                 # which tree gives the "real" long names: rr, joliet, iso9660
    rock_ridge: bool
    joliet: bool
    udf: bool
    eltorito: bool
    boot_entries: int
    usb_boot_sector: bool          # has an MBR, i.e. can be dd'ed to a USB stick
    pycdlib_keeps_usb_boot: bool   # pycdlib understands (and will rewrite) that MBR
    hidden_boot_image: bool        # boot image not stored as a file, e.g. appended EFI partition
    dirs: set[str] = field(default_factory=set)
    files: set[str] = field(default_factory=set)
    boot_configs: dict[str, bytes] = field(default_factory=dict)
    # Checksum lists on the ISO (/md5sum.txt, /sha256sum.txt, ...): Ubuntu's boot-time disk
    # check and Debian's "verify-checksums" read them, so they're kept up to date.
    checksum_lists: dict[str, bytes] = field(default_factory=dict)
    family: LiveFamily | None = None

    @property
    def md5sum(self) -> bytes | None:
        return self.checksum_lists.get("/md5sum.txt")

    def describe(self) -> list[str]:
        fs = ["ISO9660"] + [n for n, on in (("Rock Ridge", self.rock_ridge),
                                            ("Joliet", self.joliet), ("UDF", self.udf)) if on]
        lines = [
            "Live system: " + (self.family.label if self.family else "not recognized"),
            f"Volume ID: {self.volume_id or '(none)'}",
            f"Size: {self.size / 1024 / 1024:.1f} MiB, {len(self.files)} files",
            f"Filesystems: {', '.join(fs)}",
            "Bootable (El Torito): " + (f"yes, {self.boot_entries} boot image(s)" if self.eltorito else "no"),
            "USB boot sector (hybrid ISO): " + ("yes" if self.usb_boot_sector else "no")
            + (", EFI image in an appended partition" if self.hidden_boot_image else ""),
        ]
        if self.boot_configs:
            lines.append("Boot menus: " + ", ".join(sorted(self.boot_configs)))
        return lines


def display_name(name: str) -> str:
    """ISO9660 'FOO.BIN;1' -> 'FOO.BIN', 'VMLINUZ.;1' -> 'VMLINUZ'."""
    name = _VERSION_SUFFIX.sub("", name)
    return name[:-1] if name.endswith(".") and len(name) > 1 else name


def open_iso(path: Path) -> pycdlib.PyCdlib:
    iso = pycdlib.PyCdlib()
    try:
        iso.open(str(path))
    except pycdlib.pycdlibexception.PyCdlibException as exc:
        raise IsoError(f"Can't read {path.name} as an ISO image: {exc}") from None
    except OSError as exc:
        raise IsoError(f"Can't open {path}: {exc}") from None
    return iso


def namespace_of(iso: pycdlib.PyCdlib) -> str:
    if iso.has_rock_ridge():
        return "rr"
    if iso.has_joliet():
        return "joliet"
    return "iso9660"


def inspect_iso(path: Path | str, read_boot_configs: bool = True) -> IsoInfo:
    path = Path(path)
    if not path.is_file():
        raise IsoError(f"ISO not found: {path}")
    with open(path, "rb") as fh:
        mbr = fh.read(512)

    iso = open_iso(path)
    try:
        ns = namespace_of(iso)
        key = _NS_KEY[ns]
        dirs: set[str] = set()
        files: set[str] = set()
        real_names: dict[str, str] = {}

        for dirpath, _dirnames, filenames in iso.walk(**{key: "/"}):
            shown_dir = "/" + "/".join(display_name(p) for p in dirpath.strip("/").split("/") if p)
            dirs.add(shown_dir)
            for fname in filenames:
                shown = posixpath.join(shown_dir, display_name(fname))
                files.add(shown)
                real_names[shown] = posixpath.join(dirpath, fname)
        dirs.discard("/")

        configs: dict[str, bytes] = {}
        if read_boot_configs:
            for shown, real in real_names.items():
                if not is_boot_config_name(shown):
                    continue
                rec = iso.get_record(**{key: real})
                if rec.get_data_length() > MAX_CONFIG_SIZE:
                    continue
                buf = io.BytesIO()
                iso.get_file_from_iso_fp(buf, **{key: real})
                configs[shown] = buf.getvalue()

        checksum_lists: dict[str, bytes] = {}
        for name in CHECKSUM_LISTS:
            real = real_names.get(name)
            if real and iso.get_record(**{key: real}).get_data_length() <= 8 * 1024 * 1024:
                buf = io.BytesIO()
                iso.get_file_from_iso_fp(buf, **{key: real})
                checksum_lists[name] = buf.getvalue()

        cat = iso.eltorito_boot_catalog
        entries = []
        if cat is not None:
            entries = [cat.initial_entry] + [e for s in cat.sections for e in s.section_entries]
        # A boot image with no file in the tree is "hidden", e.g. an appended EFI partition.
        hidden = any(e.inode is not None and
                     all(type(rec).__name__ == "EltoritoEntry" for rec, _udf in e.inode.linked_records)
                     for e in entries)

        return IsoInfo(
            path=path,
            size=path.stat().st_size,
            volume_id=iso.pvd.volume_identifier.decode("ascii", "replace").strip(),
            namespace=ns,
            rock_ridge=bool(iso.has_rock_ridge()),
            joliet=iso.has_joliet(),
            udf=iso.has_udf(),
            eltorito=cat is not None,
            boot_entries=len(entries),
            usb_boot_sector=mbr[510:512] == b"\x55\xaa",
            pycdlib_keeps_usb_boot=iso.isohybrid_mbr is not None,
            hidden_boot_image=hidden,
            dirs=dirs,
            files=files,
            boot_configs=configs,
            checksum_lists=checksum_lists,
            family=detect_family(dirs, files),
        )
    finally:
        iso.close()

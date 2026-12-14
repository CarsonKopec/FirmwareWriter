"""Write the new ISO with pycdlib (pure Python, no external tools).

pycdlib keeps the El Torito boot records (BIOS and UEFI boot from CD/VM/Ventoy)
and syslinux-style isohybrid MBRs. It does not keep GRUB/xorriso-style hybrid
partition tables, so for "dd to a USB stick" images prefer the xorriso backend.
"""
from __future__ import annotations

import io
import posixpath
import re
from pathlib import Path
from typing import Callable

import pycdlib
from pycdlib.pycdlibexception import PyCdlibException

from .isoinspect import IsoError, IsoInfo, display_name, open_iso
from .manifest import Plan, PlanItem

_NOT_D_CHAR = re.compile(r"[^A-Z0-9_]")
_JOLIET_MAX = 64

Log = Callable[[str], None]
Progress = Callable[[float], None]


def _joliet_component(name: str) -> str:
    if len(name) <= _JOLIET_MAX:
        return name
    stem, ext = posixpath.splitext(name)
    if len(ext) > 16:
        stem, ext = name, ""
    return stem[: _JOLIET_MAX - len(ext)] + ext


def _joliet_path(path: str) -> str:
    return "/" + "/".join(_joliet_component(p) for p in path.strip("/").split("/") if p)


def _unique(stem: str, ext: str, taken: set[str]) -> str:
    def fmt(s: str) -> str:
        return f"{s}.{ext}" if ext else s

    if fmt(stem) not in taken:
        return fmt(stem)
    n = 1
    while True:
        suffix = f"_{n}"
        candidate = fmt(stem[: 8 - len(suffix)] + suffix)
        if candidate not in taken:
            return candidate
        n += 1


def iso9660_dir_name(name: str, taken: set[str]) -> str:
    stem = _NOT_D_CHAR.sub("_", name.upper())[:8] or "_"
    return _unique(stem, "", taken)


def iso9660_file_name(name: str, taken: set[str]) -> str:
    """Level-1 safe 8.3 name (without the ';1' version)."""
    stem, ext = posixpath.splitext(name)
    if not stem:  # ".bashrc"
        stem, ext = ext, ""
    stem = _NOT_D_CHAR.sub("_", stem.upper())[:8] or "_"
    ext = _NOT_D_CHAR.sub("_", ext[1:].upper())[:3]
    return _unique(stem, ext, taken)


class _IsoEditor:
    def __init__(self, iso: pycdlib.PyCdlib, info: IsoInfo, log: Log):
        self.iso = iso
        self.rr = info.rock_ridge
        self.joliet = info.joliet
        self.udf = info.udf
        self.log = log
        self._iso_dirs: dict[str, str] = {"/": "/"}   # long path -> ISO9660 path
        self._taken: dict[str, set[str]] = {}         # ISO9660 dir -> names in use
        self._buffers: list[io.BytesIO] = []          # keep generated data alive until write()

    # -- lookups ------------------------------------------------------------

    def _record(self, **kw):
        try:
            return self.iso.get_record(**kw)
        except PyCdlibException:
            return None

    def _taken_names(self, iso_dir: str) -> set[str]:
        if iso_dir not in self._taken:
            names = set()
            for rec in self.iso.list_children(iso_path=iso_dir):
                if rec.is_dot() or rec.is_dotdot():
                    continue
                names.add(display_name(rec.file_identifier().decode("ascii", "replace")).upper())
            self._taken[iso_dir] = names
        return self._taken[iso_dir]

    def _find_iso9660(self, iso_parent: str, long_path: str, want_dir: bool) -> str | None:
        name = posixpath.basename(long_path)
        if self.rr:
            rec = self._record(rr_path=long_path)
            if rec is None:
                return None
        else:
            rec = None
            for child in self.iso.list_children(iso_path=iso_parent):
                if child.is_dot() or child.is_dotdot():
                    continue
                ident = display_name(child.file_identifier().decode("ascii", "replace"))
                if ident.upper() == name.upper():
                    rec = child
                    break
            if rec is None:
                return None
        if rec.is_dir() != want_dir:
            kind = "directory" if rec.is_dir() else "file"
            raise IsoError(f"{long_path} already exists in the ISO as a {kind}")
        return self.iso.full_path_from_dirrecord(rec)

    # -- directories ----------------------------------------------------------

    def ensure_dir(self, long_dir: str) -> str:
        """Make sure ``long_dir`` exists in every tree; return its ISO9660 path."""
        if long_dir in self._iso_dirs:
            return self._iso_dirs[long_dir]
        parent_long, name = posixpath.split(long_dir)
        iso_parent = self.ensure_dir(parent_long)

        iso_path = self._find_iso9660(iso_parent, long_dir, want_dir=True)
        if iso_path is None:
            taken = self._taken_names(iso_parent)
            iso_name = iso9660_dir_name(name, taken)
            taken.add(iso_name)
            iso_path = posixpath.join(iso_parent, iso_name)
            kw = {"iso_path": iso_path}
            if self.rr:
                kw.update(rr_name=name, file_mode=0o040755)
            self.iso.add_directory(**kw)
        self._iso_dirs[long_dir] = iso_path

        if self.joliet:
            jp = _joliet_path(long_dir)
            if self._record(joliet_path=jp) is None:
                self.iso.add_directory(joliet_path=jp)
        if self.udf and self._record(udf_path=long_dir) is None:
            self.iso.add_directory(udf_path=long_dir)
        return iso_path

    # -- files ----------------------------------------------------------------

    def put_file(self, item: PlanItem) -> bool:
        """Add (or replace) one file. Returns True if it replaced an existing file."""
        long_path = item.iso_path
        parent_long, name = posixpath.split(long_path)
        iso_parent = self.ensure_dir(parent_long)
        jp = _joliet_path(long_path) if self.joliet else None

        existing = self._find_iso9660(iso_parent, long_path, want_dir=False)
        replaced = existing is not None
        if existing is not None:
            iso_file = existing
            try:
                self.iso.rm_file(iso_path=existing)
            except PyCdlibException as exc:
                raise IsoError(f"Can't replace {long_path} in the ISO: {exc}") from None
        else:
            taken = self._taken_names(iso_parent)
            short = iso9660_file_name(name, taken)
            taken.add(short)
            iso_file = posixpath.join(iso_parent, short + ";1")
        # A zero-byte file isn't linked across trees, so clear leftovers by hand.
        if jp and self._record(joliet_path=jp) is not None:
            self.iso.rm_file(joliet_path=jp)
        if self.udf and self._record(udf_path=long_path) is not None:
            self.iso.rm_file(udf_path=long_path)

        kw: dict = {"iso_path": iso_file}
        if self.rr:
            kw.update(rr_name=name, file_mode=0o100755 if item.executable else 0o100644)
        if jp:
            kw["joliet_path"] = jp
        if self.udf:
            kw["udf_path"] = long_path

        if item.data is not None:
            buf = io.BytesIO(item.data)
            self._buffers.append(buf)
            self.iso.add_fp(buf, len(item.data), **kw)
        else:
            assert item.source is not None
            self.iso.add_file(str(item.source), **kw)
        return replaced


def build(base_iso: Path, partial_out: Path, plan: Plan, info: IsoInfo,
          log: Log, progress: Progress | None = None) -> None:
    iso = open_iso(base_iso)
    try:
        editor = _IsoEditor(iso, info, log)
        try:
            for d in plan.dirs:
                editor.ensure_dir(d)
            for item in plan.files:
                replaced = editor.put_file(item)
                log(f"  {'replace' if replaced else 'add    '} {item.iso_path}")
        except PyCdlibException as exc:
            raise IsoError(f"pycdlib refused a change: {exc}") from None

        log("Writing ISO (pycdlib)...")
        last = [-1]

        def cb(done: int, total: int, _opaque) -> None:
            if progress and total:
                pct = int(done * 100 / total)
                if pct != last[0]:
                    last[0] = pct
                    progress(done / total)

        try:
            iso.write(str(partial_out), progress_cb=cb)
        except PyCdlibException as exc:
            raise IsoError(f"pycdlib failed to write the ISO: {exc}") from None
    finally:
        iso.close()

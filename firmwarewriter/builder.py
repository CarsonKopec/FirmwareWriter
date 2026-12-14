"""Glue: manifest + base ISO -> new ISO."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import backend_pycdlib, backend_xorriso, bootparams, ossettings
from .isoinspect import CHECKSUM_LISTS, IsoError, IsoInfo, inspect_iso
from .manifest import Manifest, Plan, PlanItem, load_manifest, resolve

Log = Callable[[str], None]
Progress = Callable[[float], None]
BACKENDS = ("auto", "pycdlib", "xorriso")


@dataclass
class Prepared:
    manifest: Manifest
    plan: Plan
    info: IsoInfo
    kernel_params: list[str]
    patched_configs: list[str] = field(default_factory=list)
    replaced: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    os_notes: list[str] = field(default_factory=list)


@dataclass
class BuildResult:
    output: Path
    backend: str
    files: int
    bytes_added: int
    seconds: float
    warnings: list[str]


def default_output_path(manifest: Manifest, base_iso: Path | str) -> Path:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", manifest.name).strip("-").lower() or "firmware"
    return manifest.project_dir / f"{Path(base_iso).stem}-{slug}.iso"


def _dedupe(params: list[str]) -> list[str]:
    out: list[str] = []
    for p in params:
        if p and p not in out:
            out.append(p)
    return out


def _patch_boot_menus(plan: Plan, info: IsoInfo, params: list[str], live_params: list[str],
                      manifest: Manifest) -> list[str]:
    """Edit the ISO's boot menus as one set; changed files are added to the plan."""
    originals: dict[str, bytes] = {}
    for path, original in sorted(info.boot_configs.items()):
        item = plan.find(path)
        if item is not None and item.data is None and item.source is not None:
            original = item.source.read_bytes()   # the project ships its own copy: patch that
        elif item is not None and item.data is not None:
            original = item.data
        originals[path] = original
    result = bootparams.patch_boot_menus(
        {p: bootparams.decode(b) for p, b in originals.items()}, params,
        live_params=live_params, live_kernel_dir=info.family.kernel_dir if info.family else None,
        timeout=manifest.boot.timeout, title=manifest.boot.menu_title)
    patched = []
    for path, (new_text, changes, kind) in sorted(result.items()):
        data = bootparams.encode(new_text, originals[path])
        item = plan.find(path)
        if item is None:
            plan.add(PlanItem(iso_path=path, data=data, origin="boot menu"))
        else:
            item.data, item.source = data, None
        patched.append(f"{path} ({kind}: {', '.join(changes)})")
    return patched


def _digests(item: PlanItem, algorithms: list[str]) -> dict[str, str]:
    hashes = {a: hashlib.new(a) for a in algorithms}
    if item.data is not None:
        for h in hashes.values():
            h.update(item.data)
    else:
        assert item.source is not None
        with open(item.source, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                for h in hashes.values():
                    h.update(chunk)
    return {a: h.hexdigest() for a, h in hashes.items()}


def _update_checksum_lists(plan: Plan, info: IsoInfo) -> list[str]:
    """Keep /md5sum.txt, /sha256sum.txt etc. in step with the changed files, so Ubuntu's
    boot-time disk check and Debian's "verify-checksums" don't report errors."""
    lists = {path: CHECKSUM_LISTS[path] for path in info.checksum_lists if plan.find(path) is None}
    if not lists:
        return []
    changed = list(plan.files)
    digests = {item.iso_path: _digests(item, sorted(set(lists.values()))) for item in changed}
    updated = []
    for path, algorithm in sorted(lists.items()):
        lines = info.checksum_lists[path].decode("utf-8", "replace").splitlines()
        index: dict[str, int] = {}
        for i, line in enumerate(lines):
            parts = line.split(None, 1)
            if len(parts) == 2:
                index[parts[1].strip().lstrip("*")] = i
        for item in changed:
            key = "." + item.iso_path
            entry = f"{digests[item.iso_path][algorithm]}  {key}"
            if key in index:
                lines[index[key]] = entry
            else:
                lines.append(entry)
        plan.add(PlanItem(iso_path=path, data=("\n".join(lines) + "\n").encode(), origin=path.lstrip("/")))
        updated.append(path)
    return updated


def prepare(manifest: Manifest | Path | str, base_iso: Path | str,
            extra_kernel_params: list[str] | None = None,
            kernel_params: list[str] | None = None) -> Prepared:
    """Resolve the manifest, inspect the ISO and work out every change.

    ``manifest`` is a Manifest or a path. ``kernel_params`` replaces the manifest's
    list; ``extra_kernel_params`` adds to it.
    """
    if not isinstance(manifest, Manifest):
        manifest = load_manifest(manifest)
    plan = resolve(manifest)
    info = inspect_iso(base_iso)
    base_params = manifest.kernel_params if kernel_params is None else kernel_params
    prepared = Prepared(manifest=manifest, plan=plan, info=info, kernel_params=[],
                        warnings=list(plan.warnings))

    for item in plan.files:
        if item.iso_path in info.dirs:
            raise IsoError(f"{item.iso_path} is a directory in the base ISO; it can't be replaced by a file")
    for d in plan.dirs:
        if d in info.files:
            raise IsoError(f"{d} is a file in the base ISO; it can't become a directory")
    prepared.replaced = [i.iso_path for i in plan.files if i.iso_path in info.files]

    osplan = ossettings.plan_os(manifest, plan, info)
    for item in osplan.items:
        plan.add(item)
    prepared.warnings += osplan.warnings
    prepared.os_notes = osplan.notes
    params = _dedupe(list(base_params) + list(extra_kernel_params or []))
    prepared.kernel_params = _dedupe(osplan.kernel_params + params)

    if prepared.kernel_params or manifest.boot.timeout is not None or manifest.boot.menu_title:
        prepared.patched_configs = _patch_boot_menus(plan, info, params, osplan.kernel_params, manifest)
        if not prepared.patched_configs:
            prepared.warnings.append("No GRUB/ISOLINUX boot menu was found in the ISO, so kernel "
                                     "parameters and boot menu settings were not applied")
    updated = _update_checksum_lists(plan, info)
    if updated:
        prepared.os_notes.append(f"Updated {', '.join(updated)} for the changed files")
    if not info.eltorito:
        prepared.warnings.append("The base ISO isn't bootable (no El Torito boot record); "
                                 "the result won't be bootable either")
    return prepared


def needs_xorriso(info: IsoInfo) -> bool:
    return info.usb_boot_sector and not info.pycdlib_keeps_usb_boot


def build(prepared: Prepared, output: Path | str, backend: str = "auto", force: bool = False,
          log: Log = print, progress: Progress | None = None, wsl_distro: str | None = None) -> BuildResult:
    if backend not in BACKENDS:
        raise ValueError(f"backend must be one of {BACKENDS}")
    info, plan = prepared.info, prepared.plan
    output = Path(output).resolve()
    warnings = list(prepared.warnings)

    if output == info.path.resolve():
        raise IsoError("The output can't overwrite the base ISO; pick another file name")
    if output.exists() and not force:
        raise IsoError(f"{output} already exists (use --force to overwrite it)")
    output.parent.mkdir(parents=True, exist_ok=True)

    needed = info.size + plan.total_bytes + 16 * 1024 * 1024
    free = shutil.disk_usage(output.parent).free
    if free < needed:
        raise IsoError(f"Not enough disk space in {output.parent}: need about "
                       f"{needed / 2**20:.0f} MiB, have {free / 2**20:.0f} MiB")

    tool = None
    if backend in ("auto", "xorriso"):
        if backend == "xorriso" or needs_xorriso(info):
            log("Looking for xorriso...")
            tool = backend_xorriso.find_xorriso(wsl_distro=wsl_distro)
            if tool is None and backend == "xorriso":
                raise IsoError("xorriso was not found. Install it (MSYS2: 'pacman -S xorriso', "
                               "WSL/Ubuntu: 'sudo apt install xorriso') or use --backend pycdlib")
    if tool is None and needs_xorriso(info):
        warnings.append("This ISO's USB boot sector (hybrid MBR/GPT) can't be carried over without "
                        "xorriso. The new ISO boots from a VM, a CD, Ventoy or Rufus, but may not "
                        "boot when written raw (dd) to a USB stick. "
                        + ("Use the xorriso writer to keep it." if backend == "pycdlib"
                           else "Install xorriso to keep it."))
        log(f"WARNING: {warnings[-1]}")

    partial = output.with_name(output.name + ".partial")
    if partial.exists():
        partial.unlink()

    log(f"Base ISO:  {info.path}")
    log(f"Output:    {output}")
    log(f"Adding {len(plan.files)} file(s), {plan.total_bytes / 1024:.1f} KiB")
    for cfg in prepared.patched_configs:
        log(f"Boot menu -> {cfg}")
    for note in prepared.os_notes:
        log(note)
    start = time.monotonic()
    try:
        if tool is not None:
            backend_xorriso.build(tool, info.path, partial, plan, info, log, progress)
            used = tool.description
        else:
            backend_pycdlib.build(info.path, partial, plan, info, log, progress)
            used = "pycdlib"
        os.replace(partial, output)
    except BaseException:
        if partial.exists():
            try:
                partial.unlink()
            except OSError:
                pass
        raise
    if progress:
        progress(1.0)
    seconds = time.monotonic() - start
    log(f"Done in {seconds:.1f}s: {output} ({output.stat().st_size / 2**20:.1f} MiB)")
    return BuildResult(output=output, backend=used, files=len(plan.files),
                       bytes_added=plan.total_bytes, seconds=seconds, warnings=warnings)

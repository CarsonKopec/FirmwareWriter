"""Command line: python -m firmwarewriter {build,check,info,init,pi,gui}."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__
from .disks import DiskError
from .fat import FatError
from .manifest import (DEFAULT_MANIFEST_NAME, ManifestError, load_manifest, new_manifest, resolve,
                       save_manifest, scan_for_firmware)
from .pi_cli import add_pi_parser
from .pi_os import PiError

# builder.BACKENDS. The ISO modules are imported only by the commands that use them, so the
# Raspberry Pi commands also work where pycdlib isn't installed.
ISO_BACKENDS = ("auto", "pycdlib", "xorriso")


class CliError(Exception):
    pass


def _iso_modules():
    try:
        from . import builder, isoinspect
    except ImportError as exc:
        raise CliError(f"working with ISOs needs pycdlib: pip install -r requirements.txt ({exc})") from exc
    return builder, isoinspect


def _fmt_size(n: int) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024 or unit == "GiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


def _print_plan(plan) -> None:
    width = max((len(i.shown_path) for i in plan.files), default=10)
    for where, title in (("iso", "On the ISO:"), ("os", "Inside the live OS (installed at boot):")):
        items = [i for i in plan.files if bool(i.os_path) == (where == "os")]
        if not items:
            continue
        print(f" {title}")
        for item in items:
            src = str(item.source) if item.source else f"<{item.origin}>"
            flag = " [x]" if item.executable else ""
            print(f"  {item.shown_path:<{width}}  {_fmt_size(item.size):>10}  <- {src}{flag}")


def _print_settings(manifest) -> None:
    boot, os_settings = manifest.boot.to_dict(), manifest.os.to_dict()
    if boot:
        print("Boot menu: " + ", ".join(f"{k}={v!r}" for k, v in boot.items()))
    if os_settings:
        print("Live OS:   " + ", ".join(f"{k}={v!r}" for k, v in os_settings.items()))
    if manifest.kernel_params:
        print("Kernel params: " + " ".join(manifest.kernel_params))


def cmd_check(args) -> int:
    manifest = load_manifest(args.manifest)
    plan = resolve(manifest)
    print(f"Manifest: {manifest.path}")
    print(f"Name:     {manifest.name}")
    print(f"{len(plan.files)} file(s), {_fmt_size(plan.total_bytes)}:")
    _print_plan(plan)
    _print_settings(manifest)
    for w in plan.warnings:
        print(f"WARNING: {w}")
    return 0


def cmd_info(args) -> int:
    _, isoinspect = _iso_modules()
    info = isoinspect.inspect_iso(args.iso)
    print(info.path)
    for line in info.describe():
        print(f"  {line}")
    return 0


def cmd_build(args) -> int:
    builder, _ = _iso_modules()
    prepared = builder.prepare(args.manifest, args.iso, args.kernel_param)
    output = Path(args.output) if args.output else builder.default_output_path(prepared.manifest, args.iso)
    for w in prepared.warnings:
        print(f"WARNING: {w}")
    if args.dry_run:
        print(f"Would write {output} with {len(prepared.plan.files)} file(s):")
        _print_plan(prepared.plan)
        for cfg in prepared.patched_configs:
            print(f"Boot menu -> {cfg}")
        for note in prepared.os_notes:
            print(note)
        return 0

    def progress(fraction: float) -> None:
        bar = int(fraction * 30)
        sys.stdout.write(f"\r  [{'#' * bar}{'.' * (30 - bar)}] {fraction * 100:5.1f}%")
        sys.stdout.flush()
        if fraction >= 1.0:
            sys.stdout.write("\n")

    result = builder.build(prepared, output, backend=args.backend, force=args.force,
                   log=print, progress=None if args.quiet else progress, wsl_distro=args.wsl_distro)
    print(f"Built {result.output} with {result.backend}")
    for w in result.warnings:
        if w not in prepared.warnings:
            print(f"WARNING: {w}")
    return 0


def cmd_init(args) -> int:
    folder = Path(args.folder).resolve()
    if not folder.is_dir():
        raise ManifestError(f"{folder} is not a folder")
    target = folder / DEFAULT_MANIFEST_NAME
    if target.exists() and not args.force:
        raise ManifestError(f"{target} already exists (use --force to replace it)")
    manifest = new_manifest(folder, args.name)
    manifest.files = scan_for_firmware(folder)
    save_manifest(manifest, target)
    print(f"Wrote {target}")
    if manifest.files:
        print(f"Found {len(manifest.files)} firmware file(s)/tool folder(s); they go into /firmware on the ISO:")
        for e in manifest.files:
            print(f"  {e.source}  ->  {e.dest}")
    else:
        print("No firmware files found yet. Add entries to \"files\", or use the GUI: python -m firmwarewriter")
    print("Check it with:  python -m firmwarewriter check -m " + str(folder))
    return 0


def make_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="firmwarewriter",
        description="Copy the firmware files listed in a project's firmware.json into a bootable ISO, "
                    "or write Raspberry Pi OS to an SD card (the pi command).")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="command")

    b = sub.add_parser("build", help="build a new ISO with the firmware inside")
    b.add_argument("-m", "--manifest", default=".", help="firmware.json, or the project folder containing it (default: current folder)")
    b.add_argument("-i", "--iso", required=True, help="the base ISO, e.g. a Linux live ISO")
    b.add_argument("-o", "--output", help="where to write the new ISO (default: <iso name>-<project>.iso in the project folder)")
    b.add_argument("-b", "--backend", choices=ISO_BACKENDS, default="auto",
                   help="auto: pycdlib, or xorriso when the ISO has a USB boot sector pycdlib can't keep")
    b.add_argument("-k", "--kernel-param", action="append", default=[], metavar="PARAM",
                   help="extra kernel parameter for the boot menus (repeatable)")
    b.add_argument("-f", "--force", action="store_true", help="overwrite the output file if it exists")
    b.add_argument("-n", "--dry-run", action="store_true", help="show what would be done, write nothing")
    b.add_argument("-q", "--quiet", action="store_true", help="no progress bar")
    b.add_argument("--wsl-distro", help="WSL distro to run xorriso in (Windows)")
    b.set_defaults(func=cmd_build)

    n = sub.add_parser("init", help="create a starter firmware.json by scanning a project folder")
    n.add_argument("folder", nargs="?", default=".", help="project folder (default: current folder)")
    n.add_argument("--name", help="project name (default: the folder name)")
    n.add_argument("-f", "--force", action="store_true", help="replace an existing firmware.json")
    n.set_defaults(func=cmd_init)

    c = sub.add_parser("check", help="validate firmware.json and list the files it resolves to")
    c.add_argument("-m", "--manifest", default=".", help="firmware.json or project folder")
    c.set_defaults(func=cmd_check)

    i = sub.add_parser("info", help="show what's inside a base ISO (filesystems, boot setup, boot menus)")
    i.add_argument("iso")
    i.set_defaults(func=cmd_info)

    add_pi_parser(sub)

    g = sub.add_parser("gui", help="open the graphical interface (the default with no arguments)")
    g.add_argument("-m", "--manifest", help="firmware.json to open")
    g.add_argument("-i", "--iso", help="base ISO to preselect")
    g.set_defaults(func=cmd_gui)
    return p


def cmd_gui(args) -> int:
    from .gui import run_gui
    run_gui(manifest=getattr(args, "manifest", None), iso=getattr(args, "iso", None))
    return 0


def _known_errors() -> tuple[type[Exception], ...]:
    errors: list[type[Exception]] = [ManifestError, PiError, DiskError, FatError, CliError]
    try:
        from .isoinspect import IsoError
        errors.append(IsoError)
    except ImportError:
        pass
    return tuple(errors)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    parser = make_parser()
    args = parser.parse_args(argv)
    if not args.command:
        args = parser.parse_args(["gui"])
    try:
        return args.func(args)
    except _known_errors() as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130

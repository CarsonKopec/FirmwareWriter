"""Write the new ISO with xorriso, replaying the original boot setup.

``-boot_image any replay`` carries over everything the original ISO used to
boot: El Torito BIOS/UEFI entries, the MBR/GPT hybrid partition table and any
appended EFI partition. That makes the result bootable when written raw to a
USB stick, exactly like the original.

xorriso is found, in this order: on PATH, in a default MSYS2/Cygwin install
(Windows), or inside a WSL distro (Windows).
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Callable

from .isoinspect import IsoError, IsoInfo
from .manifest import Plan

Log = Callable[[str], None]
Progress = Callable[[float], None]

_WINDOWS_LOCATIONS = [
    r"C:\msys64\usr\bin\xorriso.exe",
    r"C:\cygwin64\bin\xorriso.exe",
    r"C:\cygwin\bin\xorriso.exe",
]
_PROGRESS = re.compile(r"(\d+(?:\.\d+)?)%\s+done")
# xorriso is chatty; pass on problems, the boot replay summary and the final size.
_WORTH_SHOWING = re.compile(r"WARNING|SORRY|FAILURE|FATAL|ABORT|Replayed|ISO image produced|Boot record")
# Warnings about the base ISO's own files and label, which xorriso repeats on every rewrite.
_BASE_ISO_NOISE = re.compile(r"to Joliet tree|omitted from Joliet tree|symbolic links omitted|-volid text")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@dataclass
class XorrisoTool:
    kind: str                 # "native", "cygwin" or "wsl"
    argv: list[str]           # how to start xorriso
    description: str
    drive_root: str = ""      # "/mnt/" (WSL), "/" (MSYS2) or "/cygdrive/" (Cygwin)

    def tool_path(self, path: Path) -> str:
        """Translate a local path into one xorriso understands."""
        if self.kind == "native":
            return str(path)
        win = PureWindowsPath(os.path.abspath(path))
        if not win.drive or len(win.drive) != 2:
            raise IsoError(f"xorriso via {self.kind} can only use paths on a drive letter, not {path}")
        rest = win.as_posix()[2:]
        return f"{self.drive_root}{win.drive[0].lower()}{rest}"


def _run_quiet(argv: list[str], timeout: float = 90) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, timeout=timeout, creationflags=_NO_WINDOW)


def _cygwin_tool(exe: str) -> XorrisoTool:
    cygpath = Path(exe).with_name("cygpath.exe")
    root = "/cygdrive/"
    if cygpath.is_file():
        try:
            out = _run_quiet([str(cygpath), "-u", "C:\\"]).stdout.decode().strip()  # "/c/" or "/cygdrive/c/"
            if out.endswith("/c") or out.endswith("/c/"):
                root = out.rstrip("/")[:-1]
        except (OSError, subprocess.SubprocessError):
            pass
    return XorrisoTool("cygwin", [exe], f"xorriso ({exe})", drive_root=root)


def _wsl_distros() -> list[str]:
    try:
        res = _run_quiet(["wsl.exe", "-l", "-v"], timeout=30)
    except (OSError, subprocess.SubprocessError):
        return []
    text = res.stdout.decode("utf-16-le", "ignore").replace("\x00", "").lstrip("\ufeff")
    default, others = [], []
    for line in text.splitlines()[1:]:
        parts = line.split()
        if not parts:
            continue
        is_default = parts[0] == "*"
        name = parts[1] if is_default and len(parts) > 1 else parts[0]
        if name.startswith("docker-desktop"):
            continue
        (default if is_default else others).append(name)
    return default + others


def _wsl_tool(distro: str) -> XorrisoTool | None:
    try:
        res = _run_quiet(["wsl.exe", "-d", distro, "-e", "sh", "-c",
                          "command -v xorriso >/dev/null && wslpath -a 'C:\\'"])
    except (OSError, subprocess.SubprocessError):
        return None
    out = res.stdout.decode("utf-8", "ignore").strip()
    if res.returncode != 0 or not out.endswith("/c/"):
        return None
    return XorrisoTool("wsl", ["wsl.exe", "-d", distro, "-e", "xorriso"],
                       f"xorriso in WSL ({distro})", drive_root=out[:-2])


def find_xorriso(wsl_distro: str | None = None, use_wsl: bool = True) -> XorrisoTool | None:
    """Locate a usable xorriso, or return None."""
    if os.name != "nt":
        exe = shutil.which("xorriso")
        return XorrisoTool("native", [exe], f"xorriso ({exe})") if exe else None

    exe = shutil.which("xorriso")
    if exe:
        return _cygwin_tool(exe)
    for candidate in _WINDOWS_LOCATIONS:
        if Path(candidate).is_file():
            return _cygwin_tool(candidate)
    if use_wsl and shutil.which("wsl.exe"):
        for distro in ([wsl_distro] if wsl_distro else _wsl_distros()):
            tool = _wsl_tool(distro)
            if tool:
                return tool
    return None


def _quote(word: str) -> str:
    if "'" not in word:
        return f"'{word}'"
    if '"' not in word:
        return f'"{word}"'
    raise IsoError(f"xorriso can't take a path containing both ' and \": {word}")


def _chunks(items: list[str], size: int = 64):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def build(tool: XorrisoTool, base_iso: Path, partial_out: Path, plan: Plan, info: IsoInfo | None,
          log: Log, progress: Progress | None = None) -> None:
    existing_dirs = info.dirs if info else set()
    joliet = info.joliet if info else True

    with tempfile.TemporaryDirectory(prefix="firmwarewriter-") as tmp:
        tmpdir = Path(tmp)
        lines = [
            "-report_about UPDATE",
            "-abort_on FAILURE",
            "-return_with SORRY 32",
            f"-indev {_quote(tool.tool_path(base_iso))}",
            f"-outdev {_quote(tool.tool_path(partial_out))}",
            "-boot_image any replay",
            "-compliance iso_9660_level=3" + (":joliet_long_names" if joliet else ""),
        ]
        if joliet:
            lines.append("-joliet on")

        new_dirs = [d for d in plan.dirs if d not in existing_dirs]
        if new_dirs:
            for chunk in _chunks(new_dirs):
                lines.append("-mkdir " + " ".join(map(_quote, chunk)) + " --")

        for n, item in enumerate(plan.files):
            if item.data is not None:
                src = tmpdir / f"gen{n}_{Path(item.iso_path).name}"
                src.write_bytes(item.data)
            else:
                assert item.source is not None
                src = item.source
            lines.append(f"-map {_quote(tool.tool_path(src))} {_quote(item.iso_path)}")
            log(f"  {'replace' if info and item.iso_path in info.files else 'add    '} {item.iso_path}")

        # Files from Windows/WSL mounts carry odd owners and modes; normalize them.
        added = [i.iso_path for i in plan.files]
        modes = {"0755": new_dirs + [i.iso_path for i in plan.files if i.executable],
                 "0644": [i.iso_path for i in plan.files if not i.executable]}
        for mode, paths in modes.items():
            for chunk in _chunks(paths):
                lines.append(f"-chmod {mode} " + " ".join(map(_quote, chunk)) + " --")
        for chunk in _chunks(new_dirs + added):
            quoted = " ".join(map(_quote, chunk))
            lines.append(f"-chown 0 {quoted} --")
            lines.append(f"-chgrp 0 {quoted} --")
        lines.append("-commit")

        script = tmpdir / "commands.xorriso"
        script.write_text("\n".join(lines) + "\n", encoding="utf-8")

        argv = tool.argv + ["-options_from_file", tool.tool_path(script)]
        log(f"Writing ISO ({tool.description})...")
        tail: list[str] = []
        try:
            proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
        except OSError as exc:
            raise IsoError(f"Couldn't start xorriso: {exc}") from None
        assert proc.stdout is not None
        for raw in iter(proc.stdout.readline, b""):
            for line in raw.decode("utf-8", "replace").replace("\r", "\n").splitlines():
                line = line.strip()
                if not line:
                    continue
                tail = (tail + [line])[-25:]
                m = _PROGRESS.search(line)
                if m and progress:
                    progress(min(float(m.group(1)) / 100, 1.0))
                elif _WORTH_SHOWING.search(line) and not _BASE_ISO_NOISE.search(line):
                    log(f"    {line}")
        code = proc.wait()
        if code != 0:
            raise IsoError(f"xorriso failed (exit code {code}):\n" + "\n".join(tail[-12:]))

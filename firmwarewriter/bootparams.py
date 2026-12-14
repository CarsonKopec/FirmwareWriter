"""Edit the boot menus (GRUB and ISOLINUX/SYSLINUX) of an ISO.

An ISO's menus are often split over several files that load each other (Debian has
13), so they're edited as one set:

* kernel parameters go into every entry that boots a Linux kernel (not memtest,
  chainloaders, ...). "Live" parameters (FirmwareWriter's live OS settings) only go
  into entries that boot the live system, not into a separate installer. A parameter
  that is already present is left alone; ``key=value`` replaces an existing
  ``key=...``. They go in front of a ``---`` separator, so an installer doesn't copy
  them into installed systems.
* the menu timeout is set in the top-level menu,
* only the default entry is renamed.
"""
from __future__ import annotations

import posixpath
import re
from collections.abc import Iterable

_GRUB_HINT = re.compile(r"^\s*(menuentry|submenu)\b", re.M)
_SYSLINUX_HINT = re.compile(r"^\s*(label|include|menu\s+include|default|timeout|prompt|ui)\b", re.M | re.I)
_GRUB_LINUX = re.compile(r"^(\s*)(linux|linuxefi|linux16)(\s+)(\S+)(.*?)(\s*)$")
_GRUB_TIMEOUT = re.compile(r"^(\s*set\s+timeout\s*=\s*)(\S+)(.*)$")
_GRUB_MENUENTRY = re.compile(r"""^(\s*menuentry\s+)("(?:[^"\\]|\\.)*"|'[^']*'|\S+)(.*)$""")
_GRUB_SOURCE = re.compile(r"""^\s*(?:source|configfile)\s+["']?([^"'\s]+)""")
_SYS_LABEL = re.compile(r"^\s*label\s+(\S+)", re.I)
_SYS_KERNEL = re.compile(r"^\s*(kernel|linux)\s+(\S+)", re.I)
_SYS_APPEND = re.compile(r"^(\s*append)(\s+)(.*?)(\s*)$", re.I)
_SYS_TIMEOUT = re.compile(r"^(\s*timeout\s+)(\d+)(.*)$", re.I)
_SYS_DEFAULT = re.compile(r"^\s*default\s+(\S+)", re.I)
_SYS_MENU_DEFAULT = re.compile(r"^\s*menu\s+default\b", re.I)
_SYS_MENU_LABEL = re.compile(r"^(\s*menu\s+label\s+)(.*?)(\s*)$", re.I)
_SYS_INCLUDE = re.compile(r"^\s*(?:menu\s+)?include\s+(\S+)", re.I)
_NOT_A_LINUX_KERNEL = (".c32", ".com", ".0", ".bin", ".bss", ".img", ".efi")
_QUOTED = re.compile(r""""(?:[^"\\]|\\.)*"|'[^']*'""")
_VARIABLE = re.compile(r"^(?:\$\{[^}]*\}|\$\w+|\([^)]*\))+")

# Boot configs are small text files; anything bigger isn't one.
MAX_CONFIG_SIZE = 512 * 1024


def is_boot_config_name(path: str) -> bool:
    return path.lower().endswith(".cfg")


def _is_linux_kernel(path: str) -> bool:
    low = path.lower()
    return "memtest" not in low and not low.endswith(_NOT_A_LINUX_KERNEL)


def _in_dir(path: str, directory: str | None) -> bool:
    """Is this kernel path inside the live system's folder (e.g. /casper/)?"""
    if directory is None:
        return True
    path = "/" + _VARIABLE.sub("", path).lstrip("/")
    return path.lower().startswith(directory.lower())


def _dedupe(items: Iterable[str]) -> list[str]:
    seen, out = set(), []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _merge_params(existing: str, params: list[str]) -> tuple[str, bool]:
    tokens = existing.split()
    changed = False
    for param in params:
        key = param.split("=", 1)[0]
        for i, tok in enumerate(tokens):
            if tok == param:
                break
            if "=" in param and (tok == key or tok.startswith(key + "=")):
                tokens[i] = param
                changed = True
                break
        else:
            pos = tokens.index("---") if "---" in tokens else len(tokens)
            tokens.insert(pos, param)
            changed = True
    return " ".join(tokens), changed


def _split(line: str) -> tuple[str, str]:
    body = line.rstrip("\r\n")
    return body, line[len(body):]


def _newline(lines: list[str]) -> str:
    return "\r\n" if lines and lines[0].endswith("\r\n") else "\n"


# -- GRUB ---------------------------------------------------------------------

def _grub_depths(lines: list[str]) -> list[int]:
    """Brace depth at the start of each line (0 = outside every menuentry/submenu)."""
    depths, depth = [], 0
    for line in lines:
        depths.append(depth)
        body = _QUOTED.sub("", _split(line)[0].split("#", 1)[0])
        depth = max(depth + body.count("{") - body.count("}"), 0)
    return depths


def _grub_params(lines: list[str], params: list[str], live_params: list[str], live_dir: str | None) -> int:
    count = 0
    for i, line in enumerate(lines):
        body, ending = _split(line)
        m = _GRUB_LINUX.match(body)
        if not m or not _is_linux_kernel(m.group(4)):
            continue
        indent, cmd, sep, kernel, rest, _trail = m.groups()
        wanted = _dedupe((live_params if _in_dir(kernel, live_dir) else []) + params)
        if not wanted:
            continue
        merged, changed = _merge_params(rest, wanted)
        if changed:
            lines[i] = f"{indent}{cmd}{sep}{kernel} {merged}".rstrip() + ending
            count += 1
    return count


def _grub_timeout(lines: list[str], seconds: int) -> bool:
    """Set the timeout outside the menu entries; append it if the file has none, so it
    also wins over files loaded earlier."""
    found = changed = False
    for i, (line, depth) in enumerate(zip(lines, _grub_depths(lines))):
        body, ending = _split(line)
        m = _GRUB_TIMEOUT.match(body)
        if m and depth == 0:
            found = True
            if m.group(2) != str(seconds):
                lines[i] = f"{m.group(1)}{seconds}{m.group(3)}{ending}"
                changed = True
    if not found:
        nl = _newline(lines)
        if lines and not lines[-1].endswith(("\n", "\r")):
            lines[-1] += nl
        lines.append(f"set timeout={seconds}{nl}")
        changed = True
    return changed


def _grub_quote(title: str) -> str:
    return "'" + title.replace("'", "'\\''") + "'"


def _grub_title(lines: list[str], title: str) -> bool:
    for i, (line, depth) in enumerate(zip(lines, _grub_depths(lines))):
        body, ending = _split(line)
        m = _GRUB_MENUENTRY.match(body)
        if m and depth == 0:
            new = f"{m.group(1)}{_grub_quote(title)}{m.group(3)}{ending}"
            if new != line:
                lines[i] = new
                return True
            return False
    return False


# -- ISOLINUX / SYSLINUX -------------------------------------------------------

def _syslinux_params(lines: list[str], params: list[str], live_params: list[str], live_dir: str | None) -> int:
    count = 0
    kernel: str | None = None
    for i, line in enumerate(lines):
        body, ending = _split(line)
        if _SYS_LABEL.match(body):
            kernel = None
            continue
        km = _SYS_KERNEL.match(body)
        if km:
            kernel = km.group(2)
            continue
        am = _SYS_APPEND.match(body)
        if not am:
            continue
        prefix, sep, args, _trail = am.groups()
        if args.strip() == "-":
            continue
        if kernel is not None:
            if not _is_linux_kernel(kernel):
                continue
            live = _in_dir(kernel, live_dir)
        elif "initrd=" in args:
            live = live_dir is None or live_dir.lower() in args.lower()
        else:
            continue
        wanted = _dedupe((live_params if live else []) + params)
        if not wanted:
            continue
        merged, changed = _merge_params(args, wanted)
        if changed:
            lines[i] = f"{prefix}{sep}{merged}" + ending
            count += 1
    return count


def _syslinux_timeout(lines: list[str], seconds: int) -> bool:
    # SYSLINUX counts in 1/10 s, and "timeout 0" means "wait forever".
    value = str(max(seconds * 10, 1))
    found = changed = False
    for i, line in enumerate(lines):
        body, ending = _split(line)
        m = _SYS_TIMEOUT.match(body)
        if m:
            found = True
            if m.group(2) != value:
                lines[i] = f"{m.group(1)}{value}{m.group(3)}{ending}"
                changed = True
    if not found and any(_SYS_DEFAULT.match(_split(l)[0]) for l in lines):
        lines.insert(0, f"timeout {value}{_newline(lines)}")
        changed = True
    return changed


def _syslinux_labels(lines: list[str]) -> list[tuple[str, int, int, bool]]:
    """(name, first line, end line, has "menu default") for each label."""
    labels: list[list] = []
    for i, line in enumerate(lines):
        body, _ = _split(line)
        if _SYS_LABEL.match(body) or re.match(r"^\s*menu\s+(begin|end)\b", body, re.I):
            if labels and labels[-1][2] is None:
                labels[-1][2] = i
            if (lm := _SYS_LABEL.match(body)):
                labels.append([lm.group(1), i, None, False])
        elif _SYS_MENU_DEFAULT.match(body) and labels and labels[-1][2] is None:
            labels[-1][3] = True
    return [(n, s, len(lines) if e is None else e, d) for n, s, e, d in labels]


def _rename_label(lines: list[str], start: int, end: int, title: str) -> bool:
    for i in range(start, end):
        body, ending = _split(lines[i])
        m = _SYS_MENU_LABEL.match(body)
        if m:
            new = f"{m.group(1)}{title}{ending}"
            if new == lines[i]:
                return False
            lines[i] = new
            return True
    indent = re.match(r"\s*", _split(lines[start + 1])[0]).group(0) if start + 1 < end else "  "
    lines.insert(start + 1, f"{indent or '  '}menu label {title}{_newline(lines)}")
    return True


# -- the whole set ---------------------------------------------------------------

def config_kind(text: str, path: str = "") -> str:
    """'grub', 'syslinux' or '' (not a boot menu)."""
    parts = path.lower().split("/")
    if parts[-1] in ("isolinux.cfg", "syslinux.cfg") or {"isolinux", "syslinux"} & set(parts[:-1]):
        return "syslinux"
    if parts[-1] in ("grub.cfg", "loopback.cfg") or "grub" in parts[:-1]:
        return "grub"
    if _GRUB_HINT.search(text):
        return "grub"
    if _SYSLINUX_HINT.search(text):
        return "syslinux"
    if re.search(r"^\s*(linux|linuxefi|linux16)\s", text, re.M):
        return "grub"
    return ""


def _has_entries(text: str, kind: str) -> bool:
    if kind == "grub":
        return bool(_GRUB_HINT.search(text))
    return bool(re.search(r"^\s*label\b", text, re.M | re.I))


def _resolve(target: str, includer: str, paths: list[str]) -> list[str]:
    target = _VARIABLE.sub("", target.strip("\"'"))
    if not target:
        return []
    if target.startswith("/"):
        low = target.lower()
        return [p for p in paths if p.lower() == low or p.lower().endswith(low)]
    want = posixpath.normpath(posixpath.join(posixpath.dirname(includer), target)).lower()
    return [p for p in paths if p.lower() == want]


def _includes(path: str, text: str, kind: str, paths: list[str]) -> list[str]:
    pattern = _GRUB_SOURCE if kind == "grub" else _SYS_INCLUDE
    found: list[str] = []
    for line in text.splitlines():
        m = pattern.match(line)
        if m:
            found += [p for p in _resolve(m.group(1), path, paths) if p != path]
    return found


def patch_boot_menus(configs: dict[str, str], params: Iterable[str] = (), *,
                     live_params: Iterable[str] = (), live_kernel_dir: str | None = None,
                     timeout: int | None = None, title: str = "") -> dict[str, tuple[str, list[str], str]]:
    """Edit a set of menu files (path -> text). Returns {path: (new_text, changes, kind)}
    for the files that changed.

    ``params`` go into every Linux entry; ``live_params`` only into entries whose kernel
    is in ``live_kernel_dir`` (e.g. "/casper/"; None means every Linux entry).
    """
    params, live_params = list(params), list(live_params)
    paths = sorted(configs)
    kinds = {p: config_kind(configs[p], p) for p in paths}
    lines = {p: configs[p].splitlines(keepends=True) for p in paths}
    changes: dict[str, list[str]] = {p: [] for p in paths}

    if params or live_params:
        for p in paths:
            fn = {"grub": _grub_params, "syslinux": _syslinux_params}.get(kinds[p])
            n = fn(lines[p], params, live_params, live_kernel_dir) if fn else 0
            if n:
                changes[p].append(f"kernel params in {n} entr{'y' if n == 1 else 'ies'}")

    for kind in ("grub", "syslinux"):
        files = [p for p in paths if kinds[p] == kind]
        if not files:
            continue
        included: dict[str, list[str]] = {p: _includes(p, configs[p], kind, files) for p in files}
        # GRUB: a file is part of another menu if a file with menu entries loads it
        # (Debian's EFI stub only loads grub.cfg). SYSLINUX: if any file includes it.
        fragments = {f for p in files for f in included[p]
                     if kind == "syslinux" or _has_entries(configs[p], kind)}
        tops = [p for p in files if p not in fragments
                and (kind == "syslinux" or _has_entries(configs[p], kind))]

        if timeout is not None:
            for p in tops:
                done = (_grub_timeout(lines[p], timeout) if kind == "grub"
                        else _syslinux_timeout(lines[p], timeout))
                if done:
                    changes[p].append(f"timeout {timeout}s")

        if title and kind == "grub":
            for p in tops:
                if _grub_title(lines[p], title):
                    changes[p].append("menu title")
        elif title:
            # The default entry, across all files in menu order: the label with
            # "menu default", else the one "default" names, else the first label.
            order: list[str] = []

            def walk(p: str) -> None:
                if p in order:
                    return
                order.append(p)
                for f in included[p]:
                    walk(f)
            for p in tops:
                walk(p)
            order += [p for p in files if p not in order]
            labels = [(p, *lab) for p in order for lab in _syslinux_labels(lines[p])]
            named = {m.group(1) for p in tops for l in lines[p] if (m := _SYS_DEFAULT.match(l))}
            chosen = (next((l for l in labels if l[4]), None)
                      or next((l for l in labels if l[1] in named), None)
                      or (labels[0] if labels else None))
            if chosen and _rename_label(lines[chosen[0]], chosen[2], chosen[3], title):
                changes[chosen[0]].append("menu title")

    return {p: ("".join(lines[p]), changes[p], kinds[p]) for p in paths if changes[p]}


def patch_boot_config(text: str, params: list[str] | None = None, timeout: int | None = None,
                      title: str = "", path: str = "") -> tuple[str, list[str], str]:
    """One menu file on its own. Return (new_text, changes made, kind)."""
    key = path or "/boot.cfg"
    result = patch_boot_menus({key: text}, params or [], timeout=timeout, title=title)
    if key in result:
        return result[key]
    return text, [], config_kind(text, path)


def patch_config(text: str, params: list[str]) -> tuple[str, int, str]:
    """Kernel parameters only. Return (new_text, lines_changed, kind)."""
    kind = config_kind(text)
    if not params or not kind:
        return text, 0, kind if params else ""
    lines = text.splitlines(keepends=True)
    fn = _grub_params if kind == "grub" else _syslinux_params
    count = fn(lines, params, [], None)
    return "".join(lines), count, kind


def decode(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def encode(text: str, original: bytes) -> bytes:
    try:
        original.decode("utf-8")
        return text.encode("utf-8")
    except UnicodeDecodeError:
        return text.encode("latin-1")

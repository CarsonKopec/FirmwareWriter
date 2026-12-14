"""Load, edit and save a firmware manifest (firmware.json) and turn it into a build plan.

    {
      "name": "My board firmware",
      "files": [
        {"source": "build/fw.bin",      "dest": "/firmware/fw.bin"},
        {"source": "build/blobs/*.fw",  "dest": "/lib/firmware/myboard/", "target": "os"},
        {"source": "tools",             "dest": "/firmware/tools", "exclude": ["*.pyc"]},
        {"source": "NOTES.txt",         "dest": "/firmware/", "optional": true}
      ],
      "kernel_params": ["quiet"],
      "boot": {"menu_title": "My board flasher", "timeout": 3},
      "os": {"hostname": "flasher", "autorun": "/firmware/tools/flash.sh"}
    }

"target": "iso" (default) puts a file on the ISO itself; "os" puts it inside the
running live system (copied there at boot). Relative "source" paths are resolved
against the folder the manifest lives in.
"""
from __future__ import annotations

import fnmatch
import glob
import json
import os
import posixpath
import re
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_MANIFEST_NAME = "firmware.json"
HOOK_DIR = "/firmwarewriter"                 # reserved folder on the ISO
OS_PAYLOAD_DIR = HOOK_DIR + "/root"          # files for the live OS wait here
TARGETS = ("iso", "os")

_TOP_KEYS = ("$schema", "name", "description", "version", "files", "kernel_params", "boot", "os")
_FILE_KEYS = ("source", "dest", "target", "optional", "executable", "exclude", "comment")
_BOOT_KEYS = ("menu_title", "timeout")
_OS_KEYS = ("hostname", "timezone", "locale", "keyboard", "autorun", "copy_to_ram", "skip_media_check",
            "skip_eject_prompt")
_GLOB_CHARS = set("*?[")
_MAX_NAME_LEN = 255  # Rock Ridge limit for one path component

FIRMWARE_EXTENSIONS = {".bin", ".hex", ".ihex", ".fw", ".elf", ".uf2", ".dfu", ".srec", ".s19", ".ucode"}
_SCAN_SKIP_DIRS = {".git", ".svn", ".hg", "node_modules", "__pycache__", ".venv", "venv", ".idea", ".vscode"}

_HOSTNAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
_TIMEZONE = re.compile(r"^[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*$")
_LOCALE = re.compile(r"^[A-Za-z0-9_]+(?:\.[A-Za-z0-9-]+)?(?:@[A-Za-z0-9]+)?$")
_KEYBOARD = re.compile(r"^[A-Za-z0-9_-]+(?:\([A-Za-z0-9_-]+\))?$")


class ManifestError(Exception):
    """The manifest is malformed or points at files that don't exist."""


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------

@dataclass
class FileEntry:
    source: str
    dest: str
    target: str = "iso"             # "iso": on the ISO; "os": inside the running live system
    optional: bool = False
    executable: bool | None = None  # None = detect from file contents
    exclude: list[str] = field(default_factory=list)
    comment: str = ""

    def to_dict(self) -> dict:
        d: dict = {"source": self.source, "dest": self.dest}
        if self.target != "iso":
            d["target"] = self.target
        if self.optional:
            d["optional"] = True
        if self.executable is not None:
            d["executable"] = self.executable
        if self.exclude:
            d["exclude"] = list(self.exclude)
        if self.comment:
            d["comment"] = self.comment
        return d


@dataclass
class BootSettings:
    menu_title: str = ""            # rename the default boot menu entry
    timeout: int | None = None      # seconds the boot menu waits; None = keep the ISO's

    def to_dict(self) -> dict:
        d: dict = {}
        if self.menu_title:
            d["menu_title"] = self.menu_title
        if self.timeout is not None:
            d["timeout"] = self.timeout
        return d


@dataclass
class OsSettings:
    hostname: str = ""
    timezone: str = ""              # e.g. Europe/Berlin
    locale: str = ""                # e.g. de_DE.UTF-8
    keyboard: str = ""              # e.g. de
    autorun: str = ""               # shell command run as root once the system is up
    copy_to_ram: bool = False       # load the whole system into RAM; the USB stick can be removed
    skip_media_check: bool = False  # skip Ubuntu's "checking disk" step at boot
    skip_eject_prompt: bool = False  # don't wait for "remove the medium, press ENTER" at shutdown

    def to_dict(self) -> dict:
        d: dict = {}
        for key in _OS_KEYS:
            value = getattr(self, key)
            if value:
                d[key] = value
        return d

    def is_empty(self) -> bool:
        return not self.to_dict()


@dataclass
class Manifest:
    path: Path
    name: str
    files: list[FileEntry] = field(default_factory=list)
    kernel_params: list[str] = field(default_factory=list)
    boot: BootSettings = field(default_factory=BootSettings)
    os: OsSettings = field(default_factory=OsSettings)
    description: str = ""
    extra: dict = field(default_factory=dict)      # unknown keys, kept when saving
    warnings: list[str] = field(default_factory=list)

    @property
    def project_dir(self) -> Path:
        return self.path.parent


@dataclass
class PlanItem:
    """One file that will end up in the ISO."""

    iso_path: str                 # absolute POSIX path inside the ISO
    source: Path | None = None    # file on disk ...
    data: bytes | None = None     # ... or generated content
    executable: bool = False
    origin: str = ""              # where it came from, for messages
    os_path: str | None = None    # for target "os": where it lands in the live system

    @property
    def size(self) -> int:
        if self.data is not None:
            return len(self.data)
        assert self.source is not None
        return self.source.stat().st_size

    @property
    def shown_path(self) -> str:
        return self.os_path if self.os_path else self.iso_path


@dataclass
class Plan:
    files: list[PlanItem]
    dirs: list[str]               # directories that must exist on the ISO (incl. empty ones)
    warnings: list[str] = field(default_factory=list)

    @property
    def total_bytes(self) -> int:
        return sum(item.size for item in self.files)

    def find(self, iso_path: str) -> PlanItem | None:
        for item in self.files:
            if item.iso_path == iso_path:
                return item
        return None

    def add(self, item: PlanItem) -> None:
        if self.find(item.iso_path) is not None:
            raise ManifestError(f"{item.iso_path} is reserved by FirmwareWriter; don't put your own file there")
        self.files.append(item)
        parent = posixpath.dirname(item.iso_path)
        while parent not in ("/", "") and parent not in self.dirs:
            self.dirs.append(parent)
            parent = posixpath.dirname(parent)
        self.files.sort(key=lambda i: i.iso_path)
        self.dirs.sort(key=lambda d: (d.count("/"), d))


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------

def validate_boot(boot: BootSettings) -> None:
    if "\n" in boot.menu_title or "\r" in boot.menu_title:
        raise ManifestError("boot.menu_title must be a single line")
    if len(boot.menu_title) > 100:
        raise ManifestError("boot.menu_title is too long (max 100 characters)")
    if boot.timeout is not None and (isinstance(boot.timeout, bool) or not isinstance(boot.timeout, int)
                                     or not 0 <= boot.timeout <= 600):
        raise ManifestError("boot.timeout must be a whole number of seconds between 0 and 600")


def validate_os(s: OsSettings) -> None:
    checks = [("hostname", _HOSTNAME, "letters, digits and '-', up to 63 characters (e.g. flasher-01)"),
              ("timezone", _TIMEZONE, "a zone name like Europe/Berlin or UTC"),
              ("locale", _LOCALE, "a locale like en_US.UTF-8"),
              ("keyboard", _KEYBOARD, "a layout code like us, de or fr")]
    for key, pattern, hint in checks:
        value = getattr(s, key)
        if value and not pattern.match(value):
            raise ManifestError(f"os.{key} {value!r} isn't valid: use {hint}")
    if "\x00" in s.autorun:
        raise ManifestError("os.autorun can't contain NUL characters")


def normalize_iso_path(dest: str) -> tuple[str, bool]:
    """Return (normalized absolute path, ends_with_slash)."""
    dest = dest.replace("\\", "/")
    if not dest.startswith("/"):
        raise ManifestError(f"Destination {dest!r} must be an absolute path starting with '/'")
    is_dir = dest.endswith("/")
    norm = "/" + posixpath.normpath(dest).lstrip("/")
    norm = "/" if norm == "/." else norm
    for part in norm.split("/"):
        if len(part.encode("utf-8")) > _MAX_NAME_LEN:
            raise ManifestError(f"Name too long in path {dest!r} (max {_MAX_NAME_LEN} bytes per name)")
    return norm, is_dir


def validate_entry(entry: FileEntry, where: str = "file entry") -> None:
    if not entry.source.strip():
        raise ManifestError(f"{where}: 'source' can't be empty")
    if not entry.dest.strip():
        raise ManifestError(f"{where}: 'dest' can't be empty")
    if entry.target not in TARGETS:
        raise ManifestError(f"{where}: 'target' must be \"iso\" or \"os\"")
    dest, _ = normalize_iso_path(entry.dest)
    if entry.target == "iso" and (dest == HOOK_DIR or dest.startswith(HOOK_DIR + "/")):
        raise ManifestError(f"{where}: {HOOK_DIR} on the ISO is reserved for FirmwareWriter")


# --------------------------------------------------------------------------
# Loading and saving
# --------------------------------------------------------------------------

def find_manifest(start: Path) -> Path:
    """Return the manifest at ``start`` (a file) or ``start/firmware.json``."""
    start = Path(start)
    if start.is_dir():
        candidate = start / DEFAULT_MANIFEST_NAME
        if candidate.is_file():
            return candidate
        raise ManifestError(f"No {DEFAULT_MANIFEST_NAME} found in {start}")
    if start.is_file():
        return start
    raise ManifestError(f"Manifest not found: {start}")


def load_manifest(path: Path | str) -> Manifest:
    path = find_manifest(Path(path)).resolve()
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ManifestError(f"{path.name} is not valid JSON (line {exc.lineno}, column {exc.colno}): {exc.msg}") from None
    except OSError as exc:
        raise ManifestError(f"Can't read {path}: {exc}") from None
    return manifest_from_data(raw, path)


def manifest_from_data(raw: object, path: Path) -> Manifest:
    if not isinstance(raw, dict):
        raise ManifestError(f"{path.name}: the top level must be a JSON object")

    extra = {k: v for k, v in raw.items() if k not in _TOP_KEYS}
    warnings = [f"Keeping unknown key '{k}' in {path.name} as-is" for k in extra]

    name = raw.get("name") or path.parent.name
    description = raw.get("description", "")
    if not isinstance(name, str) or not isinstance(description, str):
        raise ManifestError("'name' and 'description' must be strings")
    for k in ("version", "$schema"):
        if k in raw:
            extra[k] = raw[k]

    files_raw = raw.get("files", [])
    if not isinstance(files_raw, list):
        raise ManifestError("'files' must be a list of {\"source\": ..., \"dest\": ...} objects")
    files = [_parse_file_entry(i, e) for i, e in enumerate(files_raw)]

    params = raw.get("kernel_params", [])
    if not isinstance(params, list) or not all(isinstance(p, str) for p in params):
        raise ManifestError("'kernel_params' must be a list of strings")
    for p in params:
        if not p.strip() or any(c.isspace() for c in p.strip()):
            raise ManifestError(f"Kernel parameter {p!r} must be a single word without spaces")

    boot = _parse_section(raw.get("boot", {}), "boot", _BOOT_KEYS, BootSettings)
    validate_boot(boot)
    os_settings = _parse_section(raw.get("os", {}), "os", _OS_KEYS, OsSettings)
    validate_os(os_settings)

    return Manifest(path=path, name=name, files=files, kernel_params=[p.strip() for p in params],
                    boot=boot, os=os_settings, description=description, extra=extra, warnings=warnings)


def _parse_section(raw: object, name: str, keys: tuple[str, ...], cls):
    if not isinstance(raw, dict):
        raise ManifestError(f"'{name}' must be an object")
    unknown = [k for k in raw if k not in keys]
    if unknown:
        raise ManifestError(f"'{name}' has unknown key(s) {', '.join(map(repr, unknown))}; "
                            f"allowed: {', '.join(keys)}")
    obj = cls()
    for key, value in raw.items():
        default = getattr(obj, key)
        if isinstance(default, bool):
            if not isinstance(value, bool):
                raise ManifestError(f"{name}.{key} must be true or false")
        elif isinstance(default, str):
            if not isinstance(value, str):
                raise ManifestError(f"{name}.{key} must be a string")
            value = value.strip()
        elif value is not None and (isinstance(value, bool) or not isinstance(value, int)):
            raise ManifestError(f"{name}.{key} must be a whole number")
        setattr(obj, key, value)
    return obj


def _parse_file_entry(index: int, entry: object) -> FileEntry:
    where = f"files[{index}]"
    if not isinstance(entry, dict):
        raise ManifestError(f"{where} must be an object with 'source' and 'dest'")
    unknown = [k for k in entry if k not in _FILE_KEYS]
    if unknown:
        raise ManifestError(f"{where} has unknown key(s) {', '.join(map(repr, unknown))}; "
                            f"allowed: {', '.join(_FILE_KEYS)}")
    source, dest = entry.get("source"), entry.get("dest")
    if not isinstance(source, str) or not source.strip():
        raise ManifestError(f"{where}: 'source' must be a non-empty string")
    if not isinstance(dest, str) or not dest.strip():
        raise ManifestError(f"{where}: 'dest' must be a non-empty string")
    target = entry.get("target", "iso")
    optional = entry.get("optional", False)
    executable = entry.get("executable")
    exclude = entry.get("exclude", [])
    comment = entry.get("comment", "")
    if target not in TARGETS:
        raise ManifestError(f"{where}: 'target' must be \"iso\" or \"os\"")
    if not isinstance(optional, bool):
        raise ManifestError(f"{where}: 'optional' must be true or false")
    if executable is not None and not isinstance(executable, bool):
        raise ManifestError(f"{where}: 'executable' must be true or false")
    if not isinstance(exclude, list) or not all(isinstance(x, str) for x in exclude):
        raise ManifestError(f"{where}: 'exclude' must be a list of patterns")
    if not isinstance(comment, str):
        raise ManifestError(f"{where}: 'comment' must be a string")
    fe = FileEntry(source=source.strip(), dest=dest.strip(), target=target, optional=optional,
                   executable=executable, exclude=exclude, comment=comment)
    validate_entry(fe, where)
    return fe


def manifest_to_data(m: Manifest) -> dict:
    data: dict = {}
    if "$schema" in m.extra:
        data["$schema"] = m.extra["$schema"]
    data["name"] = m.name
    if m.description:
        data["description"] = m.description
    if "version" in m.extra:
        data["version"] = m.extra["version"]
    data["files"] = [e.to_dict() for e in m.files]
    if m.kernel_params:
        data["kernel_params"] = list(m.kernel_params)
    if m.boot.to_dict():
        data["boot"] = m.boot.to_dict()
    if m.os.to_dict():
        data["os"] = m.os.to_dict()
    for k, v in m.extra.items():
        if k not in data:
            data[k] = v
    return data


def dumps_manifest(m: Manifest) -> str:
    """Pretty JSON with one line per file entry, so diffs stay readable."""
    data = manifest_to_data(m)
    parts = []
    for key, value in data.items():
        if key == "files":
            if value:
                rows = ",\n".join("    " + json.dumps(e, ensure_ascii=False) for e in value)
                parts.append(f'  "files": [\n{rows}\n  ]')
            else:
                parts.append('  "files": []')
        else:
            body = json.dumps(value, indent=2, ensure_ascii=False).replace("\n", "\n  ")
            parts.append(f"  {json.dumps(key)}: {body}")
    return "{\n" + ",\n".join(parts) + "\n}\n"


def save_manifest(m: Manifest, path: Path | str | None = None) -> Path:
    for i, e in enumerate(m.files):
        validate_entry(e, f"files[{i}]")
    validate_boot(m.boot)
    validate_os(m.os)
    target = Path(path) if path else m.path
    text = dumps_manifest(m)
    tmp = target.with_name(target.name + ".tmp")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, target)
    m.path = target.resolve()
    return m.path


def new_manifest(project_dir: Path | str, name: str | None = None) -> Manifest:
    project_dir = Path(project_dir).resolve()
    return Manifest(path=project_dir / DEFAULT_MANIFEST_NAME, name=name or project_dir.name)


def source_for(path: Path | str, project_dir: Path) -> str:
    """How to write ``path`` in a manifest: relative to the project when possible."""
    path = Path(path).resolve()
    try:
        return path.relative_to(project_dir.resolve()).as_posix()
    except ValueError:
        return str(path)


def scan_for_firmware(project_dir: Path | str, limit: int = 200) -> list[FileEntry]:
    """Suggest entries for firmware-looking files and tool folders in a project."""
    project_dir = Path(project_dir).resolve()
    entries: list[FileEntry] = []
    tool_dirs: list[Path] = []
    for cur, subdirs, filenames in os.walk(project_dir):
        cur_path = Path(cur)
        subdirs[:] = sorted(d for d in subdirs if d not in _SCAN_SKIP_DIRS and not d.startswith("."))
        for d in list(subdirs):
            if d.lower() in ("tools", "scripts") and cur_path == project_dir:
                tool_dirs.append(cur_path / d)
                subdirs.remove(d)
        for fname in sorted(filenames):
            if Path(fname).suffix.lower() in FIRMWARE_EXTENSIONS:
                rel = (cur_path / fname).relative_to(project_dir).as_posix()
                entries.append(FileEntry(source=rel, dest=f"/firmware/{fname}"))
                if len(entries) >= limit:
                    break
    # Two files with the same name would collide in /firmware/: keep their folders.
    names = [posixpath.basename(e.source) for e in entries]
    for e in entries:
        if names.count(posixpath.basename(e.source)) > 1:
            e.dest = "/firmware/" + e.source
    for d in tool_dirs:
        entries.append(FileEntry(source=d.name, dest=f"/firmware/{d.name}"))
    return entries


# --------------------------------------------------------------------------
# Resolving into a plan
# --------------------------------------------------------------------------

def looks_executable(path: Path) -> bool:
    """Scripts with a shebang and ELF binaries get the executable bit."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(4)
    except OSError:
        return False
    return head.startswith(b"#!") or head == b"\x7fELF"


def resolve(manifest: Manifest) -> Plan:
    items: dict[str, PlanItem] = {}
    dirs: set[str] = set()
    warnings = list(manifest.warnings)
    base = manifest.project_dir

    def on_iso(path: str, entry: FileEntry) -> str:
        return path if entry.target == "iso" else posixpath.join(OS_PAYLOAD_DIR, path.lstrip("/")).rstrip("/")

    def add_file(src: Path, path: str, entry: FileEntry, label: str) -> None:
        if path == "/":
            raise ManifestError(f"{label}: a file can't be placed at '/'")
        iso_path = on_iso(path, entry)
        prev = items.get(iso_path)
        if prev is not None:
            raise ManifestError(f"{path} would be written twice: by {prev.origin} and by {label}")
        exe = entry.executable if entry.executable is not None else looks_executable(src)
        items[iso_path] = PlanItem(iso_path=iso_path, source=src, executable=exe, origin=label,
                                   os_path=path if entry.target == "os" else None)

    def excluded(rel: str, entry: FileEntry) -> bool:
        name = rel.rsplit("/", 1)[-1]
        return any(fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(name, pat) for pat in entry.exclude)

    def add_tree(root: Path, dest_dir: str, entry: FileEntry, label: str) -> None:
        dirs.add(on_iso(dest_dir, entry))
        for cur, subdirs, filenames in os.walk(root):
            cur_path = Path(cur)
            rel_dir = cur_path.relative_to(root).as_posix()
            rel_dir = "" if rel_dir == "." else rel_dir
            subdirs[:] = sorted(d for d in subdirs if not excluded(posixpath.join(rel_dir, d), entry))
            for d in subdirs:
                dirs.add(on_iso(posixpath.join(dest_dir, rel_dir, d), entry))
            for fname in sorted(filenames):
                rel = posixpath.join(rel_dir, fname)
                if not excluded(rel, entry):
                    add_file(cur_path / fname, posixpath.join(dest_dir, rel), entry, label)

    for index, entry in enumerate(manifest.files):
        label = f"files[{index}] ({entry.source})"
        validate_entry(entry, label)
        dest, dest_is_dir = normalize_iso_path(entry.dest)
        pattern = entry.source
        abs_source = pattern if os.path.isabs(pattern) else str(base / pattern)

        if _GLOB_CHARS & set(pattern):
            matches = sorted(glob.glob(abs_source, recursive=True))
            if not matches:
                _missing(entry, label, f"no files match {pattern!r}", warnings)
                continue
            for m in matches:
                mp = Path(m)
                target = posixpath.join(dest, mp.name)
                if mp.is_dir():
                    add_tree(mp, target, entry, label)
                else:
                    add_file(mp, target, entry, label)
            continue

        src = Path(abs_source)
        if not src.exists():
            _missing(entry, label, f"{src} does not exist", warnings)
        elif src.is_dir():
            add_tree(src, dest, entry, label)
        else:
            target = posixpath.join(dest, src.name) if dest_is_dir else dest
            add_file(src, target, entry, label)

    if not items and not dirs:
        raise ManifestError("The manifest doesn't resolve to any files yet; add some files first")

    for path in list(items) + list(dirs):
        parent = posixpath.dirname(path)
        while parent not in ("/", ""):
            dirs.add(parent)
            parent = posixpath.dirname(parent)
    dirs.discard("/")
    clash = sorted(set(items) & dirs)
    if clash:
        raise ManifestError(f"{clash[0]} is used both as a file and as a directory")

    return Plan(files=sorted(items.values(), key=lambda i: i.iso_path),
                dirs=sorted(dirs, key=lambda d: (d.count("/"), d)),
                warnings=warnings)


def _missing(entry: FileEntry, label: str, why: str, warnings: list[str]) -> None:
    if entry.optional:
        warnings.append(f"Skipping optional {label}: {why}")
    else:
        raise ManifestError(f"{label}: {why} (mark it \"optional\": true to skip it)")

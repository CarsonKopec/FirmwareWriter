"""Disks to write a Raspberry Pi image to: finding them, checking they're safe to erase, and
reading and writing them sector by sector.

Writing to a whole disk works on Windows (it needs administrator rights, which
``run_elevated`` asks Windows for). An image file works everywhere, which is also how the
tests run.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

SAFE_BUSES = ("USB", "SD", "MMC")
BIG_DISK = 512 * 10 ** 9      # bigger than this is probably not an SD card
CHUNK = 4 << 20


class DiskError(Exception):
    """The disk can't be used, or reading or writing it failed."""


def fmt_gb(n: int) -> str:
    return f"{n / 10 ** 9:.1f} GB" if n >= 10 ** 9 else f"{n / 10 ** 6:.0f} MB"


@dataclass
class Partition:
    number: int
    size: int
    letter: str = ""
    label: str = ""
    filesystem: str = ""

    def describe(self) -> str:
        where = f"{self.letter}: " if self.letter else ""
        if self.filesystem:
            label = f'"{self.label}" ' if self.label else ""
            return f"{where}{label}({self.filesystem}, {fmt_gb(self.size)})"
        return f"a {fmt_gb(self.size)} partition Windows can't read"


@dataclass
class Disk:
    number: int
    name: str
    bus: str
    size: int
    is_boot: bool = False
    is_system: bool = False
    read_only: bool = False
    offline: bool = False
    serial: str = ""
    partitions: list[Partition] = field(default_factory=list)

    def describe(self) -> str:
        return f"Disk {self.number}: {self.name or 'unnamed disk'}, {fmt_gb(self.size)}, {self.bus}"

    def contents(self) -> str:
        if not self.partitions:
            return "no partitions"
        return ", ".join(p.describe() for p in self.partitions)

    def identity(self) -> dict:
        return {"number": self.number, "name": self.name, "size": self.size, "serial": self.serial,
                "bus": self.bus}

    def problems(self, image_size: int | None = None, allow_big: bool = False) -> list[str]:
        """Why this disk must not be written to (empty if it's fine)."""
        out = []
        if self.bus.upper() not in SAFE_BUSES:
            out.append(f"it isn't a USB drive or SD card ({self.bus or 'a built-in disk'})")
        if self.is_boot or self.is_system:
            out.append("Windows runs from it")
        if self.size == 0:
            out.append("there's no card in it")
        if self.read_only:
            out.append("it's read-only (if it's an SD card, check the lock switch on its side)")
        if image_size and 0 < self.size < image_size:
            out.append(f"it's too small: the image needs {fmt_gb(image_size)}")
        if self.size > BIG_DISK and not allow_big:
            out.append(f"it's bigger than {fmt_gb(BIG_DISK)}, so it's probably not an SD card "
                       "(add --allow-big-disk if it really is the one)")
        return out


_LIST_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$disks = foreach ($d in Get-Disk) {
  $parts = @(Get-Partition -DiskNumber $d.Number -ErrorAction SilentlyContinue | ForEach-Object {
    $v = $_ | Get-Volume -ErrorAction SilentlyContinue
    [pscustomobject]@{ Number = $_.PartitionNumber; Size = $_.Size; Letter = [string]$_.DriveLetter;
                       Label = [string]$v.FileSystemLabel; FileSystem = [string]$v.FileSystem }
  })
  [pscustomobject]@{ Number = $d.Number; Name = [string]$d.FriendlyName; Bus = [string]$d.BusType;
                     Size = $d.Size; IsBoot = $d.IsBoot; IsSystem = $d.IsSystem; ReadOnly = $d.IsReadOnly;
                     Offline = $d.IsOffline; Serial = [string]$d.SerialNumber; Partitions = $parts }
}
ConvertTo-Json -InputObject @($disks) -Depth 4 -Compress
"""


def parse_disks(text: str) -> list[Disk]:
    data = json.loads(text) if text.strip() else []
    if isinstance(data, dict):
        data = [data]
    disks = []
    for d in data:
        parts = d.get("Partitions") or []
        if isinstance(parts, dict):
            parts = [parts]
        disks.append(Disk(
            number=int(d["Number"]), name=(d.get("Name") or "").strip(), bus=d.get("Bus") or "",
            size=int(d.get("Size") or 0), is_boot=bool(d.get("IsBoot")), is_system=bool(d.get("IsSystem")),
            read_only=bool(d.get("ReadOnly")), offline=bool(d.get("Offline")),
            serial=(d.get("Serial") or "").strip(),
            partitions=[Partition(number=int(p.get("Number") or 0), size=int(p.get("Size") or 0),
                                  letter=(p.get("Letter") or "").strip("\x00 "),
                                  label=p.get("Label") or "", filesystem=p.get("FileSystem") or "")
                        for p in parts]))
    return sorted(disks, key=lambda d: d.number)


def list_disks() -> list[Disk]:
    if sys.platform != "win32":
        raise DiskError("writing to a disk works on Windows for now. Use --output to write an image "
                        "file instead, and copy that with dd or balenaEtcher.")
    try:
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _LIST_SCRIPT],
                                capture_output=True, text=True, timeout=90,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DiskError(f"couldn't list the disks: {exc}") from exc
    if result.returncode != 0:
        raise DiskError(f"couldn't list the disks: {result.stderr.strip() or result.stdout.strip()}")
    try:
        return parse_disks(result.stdout)
    except (ValueError, KeyError, TypeError) as exc:
        raise DiskError(f"couldn't read the list of disks: {exc}") from exc


# -- image files ------------------------------------------------------------------------------

class FileDevice:
    """An image file, read and written like a disk."""
    sector_size = 512

    def __init__(self, path: str | os.PathLike, create: bool = False):
        self.path = Path(path)
        self.f = open(self.path, "w+b" if create else "r+b")
        self.size: int | None = None if create else self.path.stat().st_size
        self.is_disk = False

    def read_at(self, offset: int, length: int) -> bytes:
        self.f.seek(offset)
        data = self.f.read(length)
        return data + bytes(length - len(data))

    def write_at(self, offset: int, data: bytes) -> None:
        self.f.seek(offset)
        self.f.write(data)

    def flush(self) -> None:
        self.f.flush()
        os.fsync(self.f.fileno())

    def close(self) -> None:
        self.f.close()


# -- Windows disks ----------------------------------------------------------------------------

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _HANDLE = wintypes.HANDLE
    _INVALID = _HANDLE(-1).value
    GENERIC_READ, GENERIC_WRITE = 0x80000000, 0x40000000
    FILE_SHARE_READ, FILE_SHARE_WRITE = 1, 2
    OPEN_EXISTING = 3
    FILE_FLAG_NO_BUFFERING, FILE_FLAG_WRITE_THROUGH = 0x20000000, 0x80000000
    IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS = 0x00560000
    IOCTL_DISK_GET_LENGTH_INFO = 0x0007405C
    IOCTL_DISK_GET_DRIVE_GEOMETRY = 0x00070000
    IOCTL_DISK_UPDATE_PROPERTIES = 0x00070140
    FSCTL_LOCK_VOLUME, FSCTL_UNLOCK_VOLUME, FSCTL_DISMOUNT_VOLUME = 0x00090018, 0x0009001C, 0x00090020

    _k32.CreateFileW.restype = _HANDLE
    _k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                 wintypes.DWORD, wintypes.DWORD, _HANDLE]
    _k32.DeviceIoControl.argtypes = [_HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
                                     wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    _k32.ReadFile.argtypes = [_HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                              ctypes.c_void_p]
    _k32.WriteFile.argtypes = [_HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                               ctypes.c_void_p]
    _k32.SetFilePointerEx.argtypes = [_HANDLE, ctypes.c_longlong, ctypes.POINTER(ctypes.c_longlong),
                                      wintypes.DWORD]
    _k32.FlushFileBuffers.argtypes = [_HANDLE]
    _k32.CloseHandle.argtypes = [_HANDLE]
    _k32.VirtualAlloc.restype = ctypes.c_void_p
    _k32.VirtualAlloc.argtypes = [ctypes.c_void_p, ctypes.c_size_t, wintypes.DWORD, wintypes.DWORD]
    _k32.VirtualFree.argtypes = [ctypes.c_void_p, ctypes.c_size_t, wintypes.DWORD]
    _k32.FindFirstVolumeW.restype = _HANDLE
    _k32.FindFirstVolumeW.argtypes = [wintypes.LPWSTR, wintypes.DWORD]
    _k32.FindNextVolumeW.argtypes = [_HANDLE, wintypes.LPWSTR, wintypes.DWORD]
    _k32.FindVolumeClose.argtypes = [_HANDLE]

    def _win_error(what: str) -> DiskError:
        code = ctypes.get_last_error()
        return DiskError(f"{what}: {ctypes.FormatError(code).strip()} (Windows error {code})")

    def _ioctl(handle, code: int, out_size: int = 0, in_buf=None, in_size: int = 0) -> bytes | None:
        out = ctypes.create_string_buffer(out_size) if out_size else None
        returned = wintypes.DWORD(0)
        ok = _k32.DeviceIoControl(handle, code, in_buf, in_size, out, out_size, ctypes.byref(returned), None)
        if not ok:
            return None
        return out.raw[:returned.value] if out is not None else b""

    def _volumes_on_disk(number: int) -> list[str]:
        """Every volume (with or without a drive letter) that's on this disk."""
        import struct
        names = []
        buf = ctypes.create_unicode_buffer(300)
        find = _k32.FindFirstVolumeW(buf, 300)
        if find == _INVALID:
            return names
        try:
            while True:
                path = buf.value.rstrip("\\")
                h = _k32.CreateFileW(path, 0, FILE_SHARE_READ | FILE_SHARE_WRITE, None, OPEN_EXISTING, 0, None)
                if h != _INVALID:
                    try:
                        raw = _ioctl(h, IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS, 1024)
                    finally:
                        _k32.CloseHandle(h)
                    if raw and len(raw) >= 4:
                        count = struct.unpack_from("<I", raw, 0)[0]
                        disks = {struct.unpack_from("<I", raw, 8 + 24 * i)[0] for i in range(count)
                                 if 8 + 24 * i + 4 <= len(raw)}
                        if number in disks:
                            names.append(path)
                if not _k32.FindNextVolumeW(find, buf, 300):
                    break
        finally:
            _k32.FindVolumeClose(find)
        return names

    class WindowsDisk:
        """A whole disk, opened for raw reading and writing, with its volumes locked away from Windows."""
        is_disk = True

        def __init__(self, number: int, log: Callable[[str], None] = print):
            self.number = number
            self._volumes: list = []
            self._buf = None
            self.h = _INVALID
            try:
                for path in _volumes_on_disk(number):
                    self._lock_volume(path, log)
                self.h = _k32.CreateFileW(rf"\\.\PhysicalDrive{number}", GENERIC_READ | GENERIC_WRITE,
                                          FILE_SHARE_READ | FILE_SHARE_WRITE, None, OPEN_EXISTING,
                                          FILE_FLAG_NO_BUFFERING | FILE_FLAG_WRITE_THROUGH, None)
                if self.h == _INVALID:
                    raise _win_error(f"couldn't open disk {number}")
                import struct
                length = _ioctl(self.h, IOCTL_DISK_GET_LENGTH_INFO, 8)
                geometry = _ioctl(self.h, IOCTL_DISK_GET_DRIVE_GEOMETRY, 24)
                if not length or not geometry:
                    raise _win_error(f"couldn't read the size of disk {number}")
                self.size = struct.unpack("<q", length)[0]
                self.sector_size = struct.unpack_from("<I", geometry, 20)[0] or 512
                if self.sector_size not in (512, 4096):
                    raise DiskError(f"disk {number} has {self.sector_size}-byte sectors, which isn't supported")
                self._buf = _k32.VirtualAlloc(None, CHUNK, 0x3000, 0x04)  # MEM_COMMIT|MEM_RESERVE, PAGE_READWRITE
                if not self._buf:
                    raise _win_error("out of memory")
            except BaseException:
                self.close(update=False)
                raise

        def _lock_volume(self, path: str, log: Callable[[str], None]) -> None:
            h = _k32.CreateFileW(path, GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE, None,
                                 OPEN_EXISTING, 0, None)
            if h == _INVALID:
                raise _win_error(f"couldn't open the volume {path} on disk {self.number}")
            self._volumes.append(h)
            for attempt in range(10):
                if _ioctl(h, FSCTL_LOCK_VOLUME) is not None:
                    break
                if attempt == 0:
                    log("Waiting for programs to let go of the card (close any Explorer window showing it)...")
                time.sleep(1)
            else:
                # Something keeps files open on it. Dismounting takes the volume away from it anyway.
                _ioctl(h, FSCTL_DISMOUNT_VOLUME)
                if _ioctl(h, FSCTL_LOCK_VOLUME) is None:
                    raise _win_error("couldn't take the card away from Windows; close anything using it and try again")
            if _ioctl(h, FSCTL_DISMOUNT_VOLUME) is None:
                raise _win_error("couldn't unmount the card's volume")

        def _check(self, offset: int, length: int) -> None:
            if offset % self.sector_size or length % self.sector_size:
                raise ValueError("disk reads and writes must be whole sectors")

        def _seek(self, offset: int) -> None:
            if not _k32.SetFilePointerEx(self.h, offset, None, 0):
                raise _win_error(f"couldn't move to byte {offset} of the disk")

        def read_at(self, offset: int, length: int) -> bytes:
            self._check(offset, length)
            out = bytearray()
            while length:
                n = min(length, CHUNK)
                self._seek(offset)
                got = wintypes.DWORD(0)
                if not _k32.ReadFile(self.h, self._buf, n, ctypes.byref(got), None) or got.value != n:
                    raise _win_error(f"couldn't read the disk at byte {offset}")
                out += ctypes.string_at(self._buf, n)
                offset += n
                length -= n
            return bytes(out)

        def write_at(self, offset: int, data: bytes) -> None:
            self._check(offset, len(data))
            view = memoryview(data)
            while view:
                n = min(len(view), CHUNK)
                ctypes.memmove(self._buf, bytes(view[:n]), n)
                self._seek(offset)
                done = wintypes.DWORD(0)
                if not _k32.WriteFile(self.h, self._buf, n, ctypes.byref(done), None) or done.value != n:
                    raise _win_error(f"couldn't write the disk at byte {offset}")
                offset += n
                view = view[n:]

        def flush(self) -> None:
            if not _k32.FlushFileBuffers(self.h):
                raise _win_error("couldn't finish writing to the disk")

        def close(self, update: bool = True) -> None:
            if self.h != _INVALID:
                if update:
                    _ioctl(self.h, IOCTL_DISK_UPDATE_PROPERTIES)   # Windows reads the new partitions
                _k32.CloseHandle(self.h)
                self.h = _INVALID
            for h in self._volumes:
                _ioctl(h, FSCTL_UNLOCK_VOLUME)
                _k32.CloseHandle(h)
            self._volumes = []
            if self._buf:
                _k32.VirtualFree(self._buf, 0, 0x8000)  # MEM_RELEASE
                self._buf = None


def open_disk(number: int, log: Callable[[str], None] = print):
    if sys.platform != "win32":
        raise DiskError("writing to a disk works on Windows for now")
    return WindowsDisk(number, log)


# -- administrator rights ---------------------------------------------------------------------

def is_admin() -> bool:
    if sys.platform != "win32":
        return hasattr(os, "geteuid") and os.geteuid() == 0
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


class Elevated:
    """A process started with administrator rights (Windows shows its permission prompt)."""

    def __init__(self, args: list[str], cwd: str):
        class SHELLEXECUTEINFOW(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("fMask", wintypes.ULONG), ("hwnd", wintypes.HWND),
                        ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR),
                        ("lpParameters", wintypes.LPCWSTR), ("lpDirectory", wintypes.LPCWSTR),
                        ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE), ("lpIDList", ctypes.c_void_p),
                        ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY), ("dwHotKey", wintypes.DWORD),
                        ("hIconOrMonitor", wintypes.HANDLE), ("hProcess", wintypes.HANDLE)]

        info = SHELLEXECUTEINFOW()
        info.cbSize = ctypes.sizeof(info)
        info.fMask = 0x00000040 | 0x00000400       # SEE_MASK_NOCLOSEPROCESS | SEE_MASK_FLAG_NO_UI
        info.lpVerb = "runas"
        info.lpFile = args[0]
        info.lpParameters = subprocess.list2cmdline(args[1:])
        info.lpDirectory = cwd
        info.nShow = 0                              # SW_HIDE: its progress shows in this window instead
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(SHELLEXECUTEINFOW)]
        if not shell32.ShellExecuteExW(ctypes.byref(info)):
            code = ctypes.get_last_error()
            if code == 1223:   # ERROR_CANCELLED
                raise DiskError("Windows didn't get permission to write to the disk (the prompt was declined)")
            raise DiskError(f"couldn't start the writer with administrator rights: "
                            f"{ctypes.FormatError(code).strip()}")
        self.handle = info.hProcess

    def wait(self, timeout: float) -> int | None:
        """The exit code, or None if it's still running after timeout seconds."""
        _k32.WaitForSingleObject.argtypes = [_HANDLE, wintypes.DWORD]
        if _k32.WaitForSingleObject(self.handle, int(timeout * 1000)) != 0:
            return None
        code = wintypes.DWORD(0)
        _k32.GetExitCodeProcess.argtypes = [_HANDLE, ctypes.POINTER(wintypes.DWORD)]
        _k32.GetExitCodeProcess(self.handle, ctypes.byref(code))
        return code.value

    def close(self) -> None:
        if self.handle:
            _k32.CloseHandle(self.handle)
            self.handle = None

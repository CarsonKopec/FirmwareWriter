"""Raspberry Pi OS images: the official list, downloading them, and setting up a Pi's first boot.

The images come from Raspberry Pi's own list (the one Raspberry Pi Imager uses). Since
Raspberry Pi OS 13 ("trixie") the first boot is set up by cloud-init, from the files
``user-data`` and ``network-config`` on the boot partition: this writes those the way
Raspberry Pi Imager does. Passwords never go on the card as they were typed: the login
password is stored as a SHA-512 crypt hash, and the Wi-Fi password as its WPA key.
"""
from __future__ import annotations

import bz2
import gzip
import hashlib
import json
import lzma
import os
import re
import secrets
import sys
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Callable

from . import __version__

OS_LIST_URL = "https://downloads.raspberrypi.com/os_list_imagingutility_v4.json"
USER_AGENT = f"FirmwareWriter/{__version__}"
CLOUD_INIT = "cloudinit-rpi"

# Short names for the Raspberry Pi OS images in the official list.
SHORT_NAMES = {
    "lite-32": "Raspberry Pi OS Lite (32-bit)",
    "lite-64": "Raspberry Pi OS Lite (64-bit)",
    "desktop-32": "Raspberry Pi OS (32-bit)",
    "desktop-64": "Raspberry Pi OS (64-bit)",
    "full-32": "Raspberry Pi OS Full (32-bit)",
    "full-64": "Raspberry Pi OS Full (64-bit)",
}

# The groups Raspberry Pi Imager gives the user it sets up.
USER_GROUPS = "users,adm,dialout,audio,netdev,video,plugdev,cdrom,games,input,gpio,spi,i2c,render,sudo"


class PiError(Exception):
    """Something about the image, the download or the first-boot settings isn't right."""


# -- the official list ----------------------------------------------------------------------

@dataclass
class PiImage:
    name: str
    url: str
    release_date: str = ""
    description: str = ""
    download_size: int | None = None
    download_sha256: str | None = None
    extract_size: int | None = None
    extract_sha256: str | None = None
    init_format: str = ""
    devices: list[str] = field(default_factory=list)

    @property
    def file_name(self) -> str:
        return self.url.rsplit("/", 1)[-1]

    @property
    def short_name(self) -> str:
        for short, name in SHORT_NAMES.items():
            if name == self.name:
                return short
        return ""

    @property
    def first_boot_setup(self) -> bool:
        return self.init_format == CLOUD_INIT


def parse_catalog(data: dict) -> list[PiImage]:
    """Every downloadable image in the official list (nested menus flattened)."""
    images: list[PiImage] = []

    def walk(items: list) -> None:
        for item in items:
            if not isinstance(item, dict):
                continue
            if isinstance(item.get("subitems"), list):
                walk(item["subitems"])
                continue
            url = item.get("url")
            if not isinstance(url, str) or not url.startswith("https://"):
                continue
            images.append(PiImage(
                name=str(item.get("name", "")), url=url,
                release_date=str(item.get("release_date", "")),
                description=str(item.get("description", "")),
                download_size=_int_or_none(item.get("image_download_size")),
                download_sha256=_sha_or_none(item.get("image_download_sha256")),
                extract_size=_int_or_none(item.get("extract_size")),
                extract_sha256=_sha_or_none(item.get("extract_sha256")),
                init_format=str(item.get("init_format", "")),
                devices=[d for d in item.get("devices", []) if isinstance(d, str)]))

    walk(data.get("os_list", []) if isinstance(data, dict) else [])
    return images


def _int_or_none(value) -> int | None:
    return value if isinstance(value, int) and value > 0 else None


def _sha_or_none(value) -> str | None:
    return value.lower() if isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{64}", value) else None


def _urlopen(url: str, timeout: float = 60):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    return urllib.request.urlopen(req, timeout=timeout)


def fetch_catalog(url: str = OS_LIST_URL) -> list[PiImage]:
    try:
        with _urlopen(url, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise PiError(f"couldn't get the list of Raspberry Pi OS images from {url}: {exc}") from exc
    images = parse_catalog(data)
    if not images:
        raise PiError(f"the list at {url} has no images in it")
    return images


def raspberry_pi_os(images: list[PiImage]) -> list[PiImage]:
    """The Raspberry Pi OS images themselves (not the other systems in the list), newest first."""
    seen: set[str] = set()
    out = []
    for img in images:
        if "/raspios" in img.url and img.url not in seen:
            seen.add(img.url)
            out.append(img)
    return out


def find_image(images: list[PiImage], wanted: str) -> PiImage:
    name = SHORT_NAMES.get(wanted.lower(), wanted)
    for img in images:
        if img.name.lower() == name.lower():
            return img
    shorts = ", ".join(SHORT_NAMES)
    raise PiError(f"there's no {wanted!r} in the official list. Use one of {shorts}, "
                  "or a name from: python -m firmwarewriter pi list")


# -- downloading ----------------------------------------------------------------------------

def default_cache_dir() -> Path:
    if sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "FirmwareWriter" / "images"
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "firmwarewriter" / "images"


def _sha256_of(path: Path, progress: Callable[[float], None] | None = None) -> str:
    h = hashlib.sha256()
    size = path.stat().st_size or 1
    done = 0
    with open(path, "rb") as f:
        while chunk := f.read(4 << 20):
            h.update(chunk)
            done += len(chunk)
            if progress:
                progress(done / size)
    return h.hexdigest()


def download_sha256(image: PiImage) -> str | None:
    """The download's SHA-256: from the list, or the .sha256 file next to the image."""
    if image.download_sha256:
        return image.download_sha256
    try:
        with _urlopen(image.url + ".sha256", timeout=30) as resp:
            text = resp.read(4096).decode("ascii", "replace")
    except (urllib.error.URLError, OSError):
        return None
    m = re.match(r"\s*([0-9a-fA-F]{64})\b", text)
    return m.group(1).lower() if m else None


def download(image: PiImage, cache_dir: Path, log: Callable[[str], None] = print,
             progress: Callable[[float], None] | None = None) -> Path:
    """Download the image into cache_dir (or reuse a copy that's already there) and check it."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    dest = cache_dir / image.file_name
    expected = download_sha256(image)
    if dest.exists() and (image.download_size is None or dest.stat().st_size == image.download_size):
        if expected is None:
            log(f"Using {dest} (downloaded before)")
            return dest
        log(f"Checking {dest.name}, downloaded before...")
        if _sha256_of(dest, progress) == expected:
            return dest
        log("It doesn't match the official checksum, so downloading it again.")
    partial = dest.with_name(dest.name + ".partial")
    log(f"Downloading {image.url}")
    h = hashlib.sha256()
    try:
        with _urlopen(image.url) as resp, open(partial, "wb") as out:
            total = image.download_size or int(resp.headers.get("Content-Length") or 0) or None
            done = 0
            while chunk := resp.read(1 << 20):
                out.write(chunk)
                h.update(chunk)
                done += len(chunk)
                if progress and total:
                    progress(min(done / total, 1.0))
    except (urllib.error.URLError, OSError) as exc:
        partial.unlink(missing_ok=True)
        raise PiError(f"the download didn't finish: {exc}") from exc
    if image.download_size and done != image.download_size:
        partial.unlink(missing_ok=True)
        raise PiError(f"the download is {done} bytes, but should be {image.download_size}")
    if expected and h.hexdigest() != expected:
        partial.unlink(missing_ok=True)
        raise PiError("the download doesn't match the official checksum, so it was thrown away. Try again.")
    os.replace(partial, dest)
    log("Downloaded it" + (" and it matches the official checksum." if expected else "."))
    return dest


# -- reading images -------------------------------------------------------------------------

IMAGE_SUFFIXES = (".img", ".img.xz", ".img.gz", ".img.bz2", ".zip", ".xz", ".gz", ".bz2")


class _Counting:
    """Wraps the compressed file to tell how far through it the reading is."""

    def __init__(self, f: BinaryIO):
        self.f = f
        self.pos = 0

    def read(self, n: int = -1) -> bytes:
        data = self.f.read(n)
        self.pos += len(data)
        return data

    def readinto(self, b) -> int:
        n = self.f.readinto(b)
        self.pos += n or 0
        return n

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    @property
    def closed(self) -> bool:
        return self.f.closed

    def close(self) -> None:
        self.f.close()


class ImageReader:
    """Reads a disk image, unpacking .xz, .gz, .bz2 or .zip on the way."""

    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)
        low = self.path.name.lower()
        if not low.endswith(IMAGE_SUFFIXES):
            raise PiError(f"{self.path.name}: use a disk image (.img), or one packed as .img.xz, "
                          ".img.gz, .img.bz2 or .zip")
        self._raw = open(self.path, "rb")
        self.compressed_size = os.fstat(self._raw.fileno()).st_size or 1
        self._zip = None
        self._count = _Counting(self._raw)
        self.size: int | None = None
        if low.endswith(".xz"):
            self.stream: BinaryIO = lzma.open(self._count)  # type: ignore[arg-type]
        elif low.endswith(".gz"):
            self.stream = gzip.open(self._count)  # type: ignore[arg-type]
        elif low.endswith(".bz2"):
            self.stream = bz2.open(self._count)  # type: ignore[arg-type]
        elif low.endswith(".zip"):
            self._zip = zipfile.ZipFile(self._raw)
            members = [m for m in self._zip.infolist() if not m.is_dir()]
            imgs = [m for m in members if m.filename.lower().endswith(".img")] or members
            if not imgs:
                raise PiError(f"{self.path.name} is an empty zip file")
            member = max(imgs, key=lambda m: m.file_size)
            self.size = member.file_size
            self.stream = self._zip.open(member)
            self.compressed_size = member.compress_size or 1
        else:
            self.stream = self._count  # type: ignore[assignment]
            self.size = self.compressed_size
        self.unpacked = 0

    def read(self, n: int) -> bytes:
        """Up to n bytes; fewer only at the end of the image."""
        parts = []
        want = n
        try:
            while want > 0:
                data = self.stream.read(want)
                if not data:
                    break
                parts.append(data)
                want -= len(data)
        except (lzma.LZMAError, OSError, EOFError, zipfile.BadZipFile) as exc:
            raise PiError(f"{self.path.name} is damaged: {exc}") from exc
        out = b"".join(parts)
        self.unpacked += len(out)
        return out

    def fraction(self, expected_size: int | None = None) -> float:
        total = expected_size or self.size
        if total:
            return min(self.unpacked / total, 1.0)
        return min(self._count.pos / self.compressed_size, 1.0)

    def close(self) -> None:
        try:
            self.stream.close()
        finally:
            if self._zip:
                self._zip.close()
            self._raw.close()

    def __enter__(self) -> "ImageReader":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


# -- first-boot settings --------------------------------------------------------------------

_B64 = "./0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_SHA512_ORDER = [(0, 21, 42), (22, 43, 1), (44, 2, 23), (3, 24, 45), (25, 46, 4), (47, 5, 26),
                 (6, 27, 48), (28, 49, 7), (50, 8, 29), (9, 30, 51), (31, 52, 10), (53, 11, 32),
                 (12, 33, 54), (34, 55, 13), (56, 14, 35), (15, 36, 57), (37, 58, 16), (59, 17, 38),
                 (18, 39, 60), (40, 61, 19), (62, 20, 41)]


def _b64_24(b2: int, b1: int, b0: int, n: int) -> str:
    w = (b2 << 16) | (b1 << 8) | b0
    out = []
    for _ in range(n):
        out.append(_B64[w & 0x3F])
        w >>= 6
    return "".join(out)


def sha512_crypt(password: str, salt: str | None = None, rounds: int = 5000) -> str:
    """The "$6$" password hash Linux uses in /etc/shadow (Ulrich Drepper's SHA-crypt)."""
    if salt is None:
        salt = "".join(secrets.choice(_B64) for _ in range(16))
    salt = salt[:16]
    if "$" in salt or ":" in salt or "\n" in salt:
        raise ValueError("bad salt")
    p, s = password.encode("utf-8"), salt.encode("ascii")
    custom_rounds = rounds != 5000
    rounds = max(1000, min(rounds, 999_999_999))

    b = hashlib.sha512(p + s + p).digest()
    a = hashlib.sha512(p + s)
    n = len(p)
    while n > 64:
        a.update(b)
        n -= 64
    a.update(b[:n])
    n = len(p)
    while n:
        a.update(b if n & 1 else p)
        n >>= 1
    c = a.digest()
    dp = hashlib.sha512(p * len(p)).digest()
    pseq = (dp * (len(p) // 64 + 1))[:len(p)]
    ds = hashlib.sha512(s * (16 + c[0])).digest()
    sseq = ds[:len(s)]
    for i in range(rounds):
        h = hashlib.sha512(pseq if i & 1 else c)
        if i % 3:
            h.update(sseq)
        if i % 7:
            h.update(pseq)
        h.update(c if i & 1 else pseq)
        c = h.digest()
    out = "".join(_b64_24(c[x], c[y], c[z], 4) for x, y, z in _SHA512_ORDER) + _b64_24(0, 0, c[63], 2)
    return ("$6$rounds=%d$" % rounds if custom_rounds else "$6$") + salt + "$" + out


def wpa_psk(ssid: str, passphrase: str) -> str:
    """The 64-hex-digit WPA key for a Wi-Fi network, so the password itself isn't stored."""
    return hashlib.pbkdf2_hmac("sha1", passphrase.encode("utf-8"), ssid.encode("utf-8"), 4096, 32).hex()


_HOSTNAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
_USERNAME = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
_RESERVED_USERS = {"root", "daemon", "bin", "sys", "sync", "games", "man", "lp", "mail", "news",
                   "uucp", "proxy", "www-data", "backup", "list", "irc", "nobody", "systemd-network",
                   "systemd-timesync", "messagebus", "sshd", "avahi", "polkitd", "lightdm"}
_TIMEZONE = re.compile(r"(?:UTC|[A-Za-z_]+(?:/[A-Za-z0-9_+\-]+){1,2})")
_KEYBOARD = re.compile(r"[a-z]{2,8}")
_SSH_KEY = re.compile(r"(?:ssh-(?:ed25519|rsa|dss)|ecdsa-sha2-nistp\d+|sk-[a-z0-9@.-]+) [A-Za-z0-9+/=]+(?: .*)?")


def check_hostname(name: str) -> str:
    if not _HOSTNAME.fullmatch(name):
        raise PiError(f"{name!r} can't be a Pi's name: use letters, digits and '-', up to 63 "
                      "characters, not starting or ending with '-'")
    return name


def check_username(name: str) -> str:
    if not _USERNAME.fullmatch(name):
        raise PiError(f"{name!r} can't be a username: use lowercase letters, digits, '-' and '_', "
                      "up to 32 characters, starting with a letter")
    if name in _RESERVED_USERS:
        raise PiError(f"{name!r} is already used by the system; pick another username")
    return name


def check_password(password: str) -> str:
    if not password:
        raise PiError("the password can't be empty")
    if any(ord(ch) < 32 for ch in password):
        raise PiError("the password can't contain control characters")
    return password


def check_country(code: str) -> str:
    code = code.strip().upper()
    if not re.fullmatch(r"[A-Z]{2}", code):
        raise PiError(f"{code!r} isn't a two-letter country code (like US or GB)")
    return code


def check_timezone(tz: str) -> str:
    if not _TIMEZONE.fullmatch(tz):
        raise PiError(f"{tz!r} isn't a time zone name like America/New_York or Europe/London")
    return tz


def check_keyboard(layout: str) -> str:
    if not _KEYBOARD.fullmatch(layout):
        raise PiError(f"{layout!r} isn't a keyboard layout like us, gb or de")
    return layout


def check_wifi(ssid: str, password: str | None) -> None:
    if not ssid or len(ssid.encode("utf-8")) > 32:
        raise PiError("a Wi-Fi network name has 1 to 32 characters")
    if password is not None and password != "":
        if not 8 <= len(password) <= 63 or any(not 32 <= ord(ch) <= 126 for ch in password):
            raise PiError("a Wi-Fi password has 8 to 63 characters (letters, digits and symbols, "
                          "no accents)")


def check_ssh_key(key: str) -> str:
    key = key.strip()
    if not _SSH_KEY.fullmatch(key):
        raise PiError("that isn't an SSH public key (one line starting with ssh-ed25519, ssh-rsa or ecdsa-...)")
    return key


@dataclass
class FirstBoot:
    """What a Pi sets itself up with on its first boot."""
    hostname: str | None = None
    username: str | None = None
    password_hash: str | None = None
    ssh: bool = True
    ssh_keys: list[str] = field(default_factory=list)
    wifi_ssid: str | None = None
    wifi_psk: str | None = None       # 64 hex digits; None for an open network
    wifi_hidden: bool = False
    country: str | None = None
    timezone: str | None = None
    keyboard: str | None = None
    usb_console: bool = False         # a login over a USB cable (Pi Zero family)

    def describe(self) -> list[str]:
        lines = []
        if self.hostname:
            lines.append(f"Name on the network: {self.hostname}")
        if self.username:
            how = "a password" if self.password_hash else "no password"
            keys = f" and {len(self.ssh_keys)} SSH key(s)" if self.ssh_keys else ""
            lines.append(f"User: {self.username}, with {how}{keys}")
        lines.append("SSH: on" if self.ssh else "SSH: off")
        if self.wifi_ssid:
            kind = "hidden network" if self.wifi_hidden else "network"
            lines.append(f"Wi-Fi: {kind} {self.wifi_ssid!r}" + ("" if self.wifi_psk else " (no password)"))
        if self.country:
            lines.append(f"Wi-Fi country: {self.country}")
        if self.timezone:
            lines.append(f"Time zone: {self.timezone}")
        if self.keyboard:
            lines.append(f"Keyboard: {self.keyboard}")
        if self.usb_console:
            lines.append("USB console: on (log in over a USB cable, on a Pi Zero)")
        return lines


def _q(text: str) -> str:
    """A YAML double-quoted string (JSON's rules are a subset of YAML's)."""
    return json.dumps(text, ensure_ascii=False)


def user_data(fb: FirstBoot) -> str:
    lines = ["#cloud-config",
             f"# Written by FirmwareWriter {__version__}. cloud-init applies it once, on the Pi's first boot.",
             ""]
    if fb.hostname:
        lines += [f"hostname: {_q(fb.hostname)}", "manage_etc_hosts: true", ""]
    if fb.timezone:
        lines += [f"timezone: {_q(fb.timezone)}", ""]
    if fb.keyboard:
        lines += ["keyboard:", "  model: pc105", f"  layout: {_q(fb.keyboard)}", ""]
    if fb.username:
        lines += ["users:",
                  f"- name: {_q(fb.username)}",
                  f"  groups: {USER_GROUPS}",
                  "  shell: /bin/bash",
                  f"  lock_passwd: {'false' if fb.password_hash else 'true'}"]
        if fb.password_hash:
            lines.append(f"  passwd: {_q(fb.password_hash)}")
        if fb.ssh_keys:
            lines.append("  ssh_authorized_keys:")
            lines += [f"  - {_q(k)}" for k in fb.ssh_keys]
        lines.append("")
    if fb.ssh:
        lines += ["enable_ssh: true", f"ssh_pwauth: {'true' if fb.password_hash else 'false'}", ""]
    if fb.usb_console:
        lines += USB_CONSOLE_USER_DATA.splitlines()
    return "\n".join(lines).rstrip("\n") + "\n"


def network_config(fb: FirstBoot) -> str | None:
    """netplan settings for the Wi-Fi, or None to keep the image's own (wired network only)."""
    if not fb.wifi_ssid:
        return None
    lines = [f"# Written by FirmwareWriter {__version__}. cloud-init applies it once, on the Pi's first boot.",
             "network:",
             "  version: 2",
             "  wifis:",
             "    renderer: NetworkManager",
             "    wlan0:",
             "      dhcp4: true",
             "      optional: true"]
    if fb.country:
        lines.append(f"      regulatory-domain: {_q(fb.country)}")
    lines.append("      access-points:")
    if not fb.wifi_psk and not fb.wifi_hidden:
        lines.append(f"        {_q(fb.wifi_ssid)}: {{}}")      # an open network
    else:
        lines.append(f"        {_q(fb.wifi_ssid)}:")
        if fb.wifi_psk:
            lines.append(f"          password: {_q(fb.wifi_psk)}")
        if fb.wifi_hidden:
            lines.append("          hidden: true")
    return "\n".join(lines) + "\n"


def patch_cmdline(text: str, country: str | None, usb_console: bool = False) -> str:
    """Add (or change) the Wi-Fi country on the kernel command line, as Raspberry Pi Imager does;
    and for the USB console, the modules it needs (added to a modules-load= already there)."""
    if not country and not usb_console:
        return text
    body = text.rstrip("\r\n")
    ending = text[len(body):] or "\n"
    words = body.split()
    if country:
        words = [w for w in words if not w.startswith("cfg80211.ieee80211_regdom=")]
        words.append(f"cfg80211.ieee80211_regdom={country}")
    if usb_console:
        old = [w for w in words if w.startswith("modules-load=")]
        modules = [m for w in old for m in w[len("modules-load="):].split(",") if m]
        modules += [m for m in USB_CONSOLE_MODULES if m not in modules]
        words = [w for w in words if not w.startswith("modules-load=")]
        words.append("modules-load=" + ",".join(modules))
    return " ".join(words) + ending


# -- the USB console -------------------------------------------------------------------------
# A Pi Zero's port marked USB (next to its HDMI port) can be a serial port for a computer: with a
# cable that carries data, the computer gets the Pi's login prompt, like SSH but with no network.
# That takes the dwc2 USB driver (config.txt), the g_serial module (cmdline.txt), and a login on
# /dev/ttyGS0. Only the Zero family can do it: other Pis take their power through the one port
# that could. Windows 10 and later need no driver: it's a "USB Serial Device" (COM port).

USB_CONSOLE_MODULES = ("dwc2", "g_serial")
USB_CONSOLE_MARK = "# FirmwareWriter: the USB console"
USB_CONSOLE_CONFIG = f"""{USB_CONSOLE_MARK} (a login over a USB cable in the port marked USB)
[pi0]
dtoverlay=dwc2
[all]
"""
USB_CONSOLE_UDEV = ('SUBSYSTEM=="tty", KERNEL=="ttyGS0", TAG+="systemd", '
                    'ENV{SYSTEMD_WANTS}+="serial-getty@ttyGS0.service"')
USB_CONSOLE_PROFILE = """\
# On the USB console, ask the computer's window how big it is, so programs like nano fill it.
# Type  resize_console  after making the window bigger or smaller.
if [ -n "${BASH_VERSION-}" ] && [ "$(tty 2>/dev/null)" = /dev/ttyGS0 ]; then
  resize_console() {
    local old rows cols
    old=$(stty -g) || return
    stty raw -echo min 0 time 10
    printf '\\e7\\e[999;999H\\e[6n\\e8'
    IFS='[;' read -r -d R _ rows cols
    stty "$old"
    case "$rows$cols" in ''|*[!0-9]*) return ;; esac
    stty rows "$rows" cols "$cols"
  }
  resize_console
fi
"""


def _indent(text: str, by: str) -> str:
    return "".join(by + line if line.strip() else line for line in text.splitlines(keepends=True))


# The login starts whenever /dev/ttyGS0 appears (the udev rule), from the second start on. On the
# first, the port is already there before cloud-init writes the rule, so bootcmd starts it then.
USB_CONSOLE_USER_DATA = f"""\
# The USB console: a login on /dev/ttyGS0, the serial port a computer sees over a USB cable.
write_files:
- path: /etc/udev/rules.d/90-usb-console.rules
  content: |
    # Written by FirmwareWriter: a login on the USB console whenever it appears.
    {USB_CONSOLE_UDEV}
- path: /etc/profile.d/usb-console.sh
  content: |
{_indent(USB_CONSOLE_PROFILE, "    ")}
bootcmd:
- |
  if [ -e /dev/ttyGS0 ] || [ -n "$(ls /sys/class/udc 2>/dev/null)" ]; then
    systemctl start --no-block serial-getty@ttyGS0.service
  fi
"""


def patch_config(text: str) -> str:
    """config.txt with the dwc2 USB driver for the Pi Zero family (unchanged if it's there already)."""
    if USB_CONSOLE_MARK in text:
        return text
    newline = "\r\n" if "\r\n" in text else "\n"
    body = text.rstrip("\r\n \t")
    block = USB_CONSOLE_CONFIG.replace("\n", newline)
    return (body + newline + newline if body else "") + block


def boot_files(fb: FirstBoot) -> dict[str, str]:
    """The files to replace on the boot partition."""
    files = {"user-data": user_data(fb)}
    net = network_config(fb)
    if net is not None:
        files["network-config"] = net
    return files


# -- defaults from this computer -------------------------------------------------------------

# Windows keyboard layouts (KLID) and the matching Linux (XKB) layouts.
_WINDOWS_KEYBOARDS = {
    "00000409": "us", "00000809": "gb", "00001809": "ie", "00000407": "de", "00000807": "ch",
    "0000040c": "fr", "0000080c": "be", "0000040a": "es", "0000080a": "latam", "00000410": "it",
    "00000413": "nl", "00000816": "pt", "00000416": "br", "00001009": "ca", "0000041d": "se",
    "00000414": "no", "00000406": "dk", "0000040b": "fi", "00000415": "pl", "0000041b": "sk",
    "00000405": "cz", "0000040e": "hu", "00000411": "jp", "00000c09": "au",
}


def this_pc_country() -> str | None:
    if sys.platform == "win32":
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(16)
            if ctypes.windll.kernel32.GetUserDefaultGeoName(buf, 16) > 0:  # type: ignore[attr-defined]
                code = buf.value.upper()
                return code if re.fullmatch(r"[A-Z]{2}", code) else None
        except (AttributeError, OSError):
            return None
        return None
    m = re.match(r"[a-z]{2,3}_([A-Z]{2})", os.environ.get("LC_ALL") or os.environ.get("LANG") or "")
    return m.group(1) if m else None


def this_pc_timezone() -> str | None:
    if sys.platform == "win32":
        try:
            import ctypes
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"SYSTEM\CurrentControlSet\Control\TimeZoneInformation") as key:
                windows_name = winreg.QueryValueEx(key, "TimeZoneKeyName")[0]
            icu = ctypes.WinDLL("icu.dll")  # Windows 10 1903 and newer
            convert = icu.ucal_getTimeZoneIDForWindowsID
            convert.restype = ctypes.c_int32
            convert.argtypes = [ctypes.c_wchar_p, ctypes.c_int32, ctypes.c_char_p, ctypes.c_wchar_p,
                                ctypes.c_int32, ctypes.POINTER(ctypes.c_int)]
            out = ctypes.create_unicode_buffer(64)
            status = ctypes.c_int(0)
            n = convert(windows_name, -1, None, out, 64, ctypes.byref(status))
            if status.value <= 0 and 0 < n < 64 and _TIMEZONE.fullmatch(out.value[:n]):
                return out.value[:n]
        except (OSError, AttributeError):
            return None
        return None
    try:
        target = os.readlink("/etc/localtime")
    except OSError:
        return None
    m = re.search(r"zoneinfo/(.+)$", target)
    return m.group(1) if m and _TIMEZONE.fullmatch(m.group(1)) else None


def this_pc_keyboard() -> str | None:
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(16)
        if ctypes.windll.user32.GetKeyboardLayoutNameW(buf):  # type: ignore[attr-defined]
            return _WINDOWS_KEYBOARDS.get(buf.value.lower())
    except (AttributeError, OSError):
        return None
    return None

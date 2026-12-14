"""The ``pi`` commands: write Raspberry Pi OS to an SD card, set up for its first boot.

    python -m firmwarewriter pi list                 the Raspberry Pi OS images in the official list
    python -m firmwarewriter pi disks                USB drives and SD cards on this PC
    python -m firmwarewriter pi write --os lite-32 --disk 2
    python -m firmwarewriter pi console              log in to a Pi Zero over a USB cable

On Windows, writing to a disk needs administrator rights. When this isn't already running as
administrator, Windows asks for permission and the writing runs in a hidden window; its
progress shows here.
"""
from __future__ import annotations

import argparse
import getpass
import os
import shutil
import sys
import tempfile
import traceback
from pathlib import Path

from .disks import Disk, DiskError, fmt_gb, is_admin, list_disks
from .fat import FatError
from .pi_console import add_console_parser
from .pi_os import (SHORT_NAMES, FirstBoot, PiError, PiImage, check_country, check_hostname, check_keyboard,
                    check_password, check_ssh_key, check_timezone, check_username, check_wifi,
                    default_cache_dir, download, fetch_catalog, find_image, boot_files, raspberry_pi_os,
                    sha512_crypt, this_pc_country, this_pc_keyboard, this_pc_timezone, wpa_psk)
from .pi_writer import Stopped, WriteJob, check_first_boot_support, run_job

PASSWORD_ENV = "FIRMWAREWRITER_PASSWORD"
WIFI_PASSWORD_ENV = "FIRMWAREWRITER_WIFI_PASSWORD"


class Bar:
    """A progress bar on one line, per stage ("Download", "Writing", "Checking")."""

    def __init__(self, quiet: bool = False):
        self.quiet = quiet
        self.stage: str | None = None
        self.shown = -1

    def __call__(self, stage: str, fraction: float) -> None:
        if self.quiet:
            return
        if stage != self.stage:
            self.end()
            self.stage = stage
        tenth = int(fraction * 1000)
        if tenth == self.shown:
            return
        self.shown = tenth
        # Fit the line to the window: a line that wraps can't be redrawn in place.
        columns = shutil.get_terminal_size((80, 24)).columns
        width = min(30, columns - 23)
        if width >= 5:
            bar = int(fraction * width)
            line = f"  {stage:<9} [{'#' * bar}{'.' * (width - bar)}] {fraction * 100:5.1f}%"
        else:
            line = f"{stage} {fraction * 100:5.1f}%"
            if len(line) >= columns:
                line = f"{fraction * 100:5.1f}%"
        sys.stdout.write("\r" + line)
        sys.stdout.flush()

    def end(self) -> None:
        if self.stage is not None:
            sys.stdout.write("\n")
            sys.stdout.flush()
        self.stage, self.shown = None, -1


# -- pi list / pi disks -----------------------------------------------------------------------

def cmd_pi_list(args) -> int:
    images = fetch_catalog()
    pi_os = raspberry_pi_os(images)
    print("Raspberry Pi OS, from Raspberry Pi's official list:")
    for img in pi_os:
        short = img.short_name or ""
        size = fmt_gb(img.download_size) if img.download_size else "?"
        setup = "" if img.first_boot_setup else "   (no first-boot setup: use --no-setup)"
        print(f"  {short:<11} {img.name:<42} {img.release_date:<11} {size:>8}{setup}")
    if args.all:
        others = [i for i in images if i not in pi_os]
        if others:
            print("\nOther systems in the list (use the full name with --os):")
            for img in others:
                print(f"  {img.name:<53} {img.release_date:<11}")
    print("\nWrite one with:  python -m firmwarewriter pi write --os lite-32 --disk N")
    return 0


def _usable(disks: list[Disk], allow_big: bool) -> list[Disk]:
    return [d for d in disks if not d.problems(allow_big=allow_big)]


def cmd_pi_disks(args) -> int:
    disks = list_disks()
    good = _usable(disks, args.allow_big_disk)
    if good:
        print("Can be written to:")
        for d in good:
            print(f"  {d.describe()}")
            print(f"      has {d.contents()}")
    else:
        print("No USB drive or SD card found. Plug one in (card readers without a card show below).")
    bad = [d for d in disks if d not in good]
    if bad:
        print("\nCan't be used:")
        for d in bad:
            print(f"  {d.describe()}: {'; '.join(d.problems(allow_big=args.allow_big_disk))}")
    return 0


# -- pi write ---------------------------------------------------------------------------------

def _ask(prompt: str, check=None, default: str | None = None, allow_empty: bool = False) -> str:
    shown = f"{prompt} [{default}]: " if default else f"{prompt}: "
    while True:
        answer = input(shown).strip()
        if not answer and default:
            answer = default
        if not answer:
            if allow_empty:
                return ""
            print("  (this one is needed)")
            continue
        try:
            return check(answer) if check else answer
        except PiError as exc:
            print(f"  {exc}")


def _ask_secret(prompt: str, check=None, twice: bool = False, allow_empty: bool = False) -> str:
    while True:
        value = getpass.getpass(f"{prompt}: ")
        if not value and allow_empty:
            return ""
        try:
            if check:
                check(value)
        except PiError as exc:
            print(f"  {exc}")
            continue
        if twice and getpass.getpass("The same again: ") != value:
            print("  They're different. Once more:")
            continue
        return value


def gather_first_boot(args, interactive: bool) -> FirstBoot:
    fb = FirstBoot(ssh=not args.no_ssh, usb_console=not args.no_usb_console)
    for key_file in args.ssh_key:
        try:
            lines = Path(key_file).read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise PiError(f"can't read the SSH key {key_file}: {exc}") from exc
        fb.ssh_keys += [check_ssh_key(line) for line in lines if line.strip() and not line.startswith("#")]

    if args.hostname:
        fb.hostname = check_hostname(args.hostname)
    elif interactive:
        fb.hostname = _ask("Name for this Pi on the network", check_hostname, default="raspberrypi")

    if args.user:
        fb.username = check_username(args.user)
    elif interactive:
        fb.username = _ask("Username to log in with (lowercase)", check_username)

    if fb.username:
        if args.password_hash:
            if not args.password_hash.startswith(("$6$", "$5$", "$y$")):
                raise PiError("--password-hash takes a crypt hash like $6$..., e.g. from: openssl passwd -6")
            fb.password_hash = args.password_hash
        elif os.environ.get(PASSWORD_ENV):
            fb.password_hash = sha512_crypt(check_password(os.environ[PASSWORD_ENV]))
        elif interactive:
            print("The password isn't shown as you type it, and only a hash of it goes on the card.")
            fb.password_hash = sha512_crypt(_ask_secret(f"Password for {fb.username}", check_password, twice=True))
        if not fb.password_hash and not fb.ssh_keys:
            raise PiError(f"{fb.username} needs a password (typed when asked, or in {PASSWORD_ENV}) "
                          "or an SSH key (--ssh-key)")

    ssid = args.wifi
    if ssid is None and interactive:
        ssid = _ask("Wi-Fi network name (leave empty for a wired network only)", allow_empty=True)
    if ssid:
        fb.wifi_ssid = ssid
        fb.wifi_hidden = args.wifi_hidden
        password = os.environ.get(WIFI_PASSWORD_ENV)
        if password is None and interactive:
            password = _ask_secret("Wi-Fi password (leave empty for an open network)",
                                   lambda p: check_wifi(ssid, p), allow_empty=True)
        check_wifi(ssid, password)
        fb.wifi_psk = wpa_psk(ssid, password) if password else None
        country = args.country or this_pc_country()
        if interactive and not args.country:
            fb.country = _ask("Wi-Fi country (two letters)", check_country, default=country)
        elif country:
            fb.country = check_country(country)
        else:
            raise PiError("the Wi-Fi needs a country code: add --country US (or yours)")
    elif args.country:
        fb.country = check_country(args.country)

    if args.timezone:
        fb.timezone = check_timezone(args.timezone)
    elif interactive:
        fb.timezone = _ask("Time zone", check_timezone, default=this_pc_timezone(), allow_empty=True) or None

    if args.keyboard:
        fb.keyboard = check_keyboard(args.keyboard)
    elif interactive:
        fb.keyboard = _ask("Keyboard layout", check_keyboard, default=this_pc_keyboard(), allow_empty=True) or None
    return fb


def _pick_disk(args, image_size: int | None) -> Disk:
    disks = list_disks()
    by_number = {d.number: d for d in disks}
    disk = by_number.get(args.disk)
    if disk is None:
        usable = ", ".join(str(d.number) for d in _usable(disks, args.allow_big_disk)) or "none"
        raise DiskError(f"there's no disk {args.disk} (USB drives and SD cards: {usable}; "
                        "see: python -m firmwarewriter pi disks)")
    problems = disk.problems(image_size, allow_big=args.allow_big_disk)
    if problems:
        raise DiskError(f"{disk.describe()} can't be written: " + "; ".join(problems))
    return disk


def _match_local_image(path: Path) -> PiImage | None:
    """The official list's entry for a downloaded image file, to check it against."""
    try:
        images = fetch_catalog()
    except PiError:
        return None
    for img in images:
        if img.file_name == path.name:
            return img
    return None


def cmd_pi_write(args) -> int:
    bar = Bar(args.quiet)

    def log(msg: str) -> None:
        bar.end()
        print(msg)

    interactive = sys.stdin.isatty() and not args.no_prompt
    if (args.disk is None) == (args.output is None):
        raise PiError("say where to write it: --disk N (see: python -m firmwarewriter pi disks) "
                      "or --output FILE.img")

    # Which image
    info: PiImage | None = None
    local: Path | None = None
    if args.image:
        local = Path(args.image).expanduser().resolve()
        if not local.is_file():
            raise PiError(f"there's no file {local}")
        if not args.sha256:
            info = _match_local_image(local)
    else:
        info = find_image(fetch_catalog(), args.os)
    extract_size = info.extract_size if info else None
    extract_sha = (args.sha256.lower() if args.sha256 else None) or (info.extract_sha256 if info else None)
    name = info.name + (f", {info.release_date}" if info and info.release_date else "") if info else local.name

    # Where to
    disk = _pick_disk(args, extract_size) if args.disk is not None else None
    output = Path(args.output).expanduser().resolve() if args.output else None
    if output and output.exists() and not args.force:
        raise PiError(f"{output} already exists (add --force to replace it)")

    # First boot
    fb: FirstBoot | None = None
    if not args.no_setup:
        if info and not info.first_boot_setup:
            raise PiError(f"{info.name} can't be set up for its first boot by FirmwareWriter (it doesn't "
                          "use cloud-init). Add --no-setup to write it as it is.")
        fb = gather_first_boot(args, interactive)

    # Say what's going to happen, and get a yes for erasing a disk
    print()
    print(f"Image: {name}")
    if disk:
        print(f"To:    {disk.describe()}")
        print(f"       It has {disk.contents()}.")
    else:
        print(f"To:    {output}")
    if fb:
        print("First boot:")
        for line in fb.describe():
            print(f"       {line}")
    else:
        print("First boot: as the image comes (no setup)")
    if disk:
        print(f"\nEverything on disk {disk.number} will be erased.")
        if not args.yes:
            if not interactive:
                raise PiError("add --yes to erase the disk without asking (or run this in a terminal)")
            if input("Type ERASE to go on: ").strip() != "ERASE":
                print("Stopped. Nothing was written.")
                return 1
    print()

    # Get the image
    if info and not local:
        cache = Path(args.cache).expanduser() if args.cache else default_cache_dir()
        local = download(info, cache, log, progress=lambda f: bar("Download", f))
        bar.end()
    elif info and local:
        log(f"Found {local.name} in the official list: it gets checked against the official checksum.")
    assert local is not None
    files = boot_files(fb) if fb else {}
    if files:
        log("Checking that the image can be set up for its first boot...")
        check_first_boot_support(str(local), list(files) + (["cmdline.txt", "config.txt"]
                                                            if fb and fb.usb_console else []))

    job = WriteJob(image=str(local), image_name=name, extract_size=extract_size, extract_sha256=extract_sha,
                   disk=disk.number if disk else None, output=str(output) if output else None,
                   disk_identity=disk.identity() if disk else None, boot_files=files,
                   country=fb.country if fb else None, usb_console=bool(fb and fb.usb_console),
                   verify=not args.no_verify)
    if disk and not is_admin():
        code = run_elevated_job(job, bar, log)
    else:
        try:
            run_job(job, log, bar)
            code = 0
        except Stopped:
            code = 3
        bar.end()
    if code == 0:
        _finished(disk, output, fb)
    return code


def _finished(disk: Disk | None, output: Path | None, fb: FirstBoot | None) -> None:
    print()
    if disk:
        print("Done. Take the card out, put it in the Pi and turn it on.")
        print("If Windows offers to format a drive now, choose Cancel: that's the Pi's own system,")
        print("which Windows can't read.")
    else:
        print(f"Done: {output}")
    if fb:
        print("The first start takes a few minutes: the Pi sets itself up and restarts once.")
        if fb.ssh and fb.username:
            host = f"{fb.hostname or 'raspberrypi'}.local"
            print(f"Then log in with:  ssh {fb.username}@{host}")
        if fb.usb_console:
            print("On a Pi Zero, you can also log in over a USB cable in its port marked USB (next to")
            print("its HDMI port), with no network:  python -m firmwarewriter pi console")


def run_elevated_job(job: WriteJob, bar: Bar, log) -> int:
    from .disks import Elevated
    tmp = Path(tempfile.mkdtemp(prefix="firmwarewriter-"))
    job_file, log_file, stop_file = tmp / "job.json", tmp / "log.txt", tmp / "stop"
    job_file.write_text(job.to_json(), encoding="utf-8")
    log_file.write_text("", encoding="utf-8")
    root = Path(__file__).resolve().parent.parent
    log("Windows asks for permission to write to the disk now.")
    try:
        proc = Elevated([sys.executable, "-m", "firmwarewriter", "pi", "_job", str(job_file), str(log_file)],
                        cwd=str(root))
    except DiskError:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    pos = 0
    code = None
    try:
        while code is None:
            try:
                code = proc.wait(0.25)
                pos = _relay(log_file, pos, bar, log)
            except KeyboardInterrupt:
                stop_file.touch()
                log("Stopping...")
        _relay(log_file, pos, bar, log)
    finally:
        proc.close()
        bar.end()
        shutil.rmtree(tmp, ignore_errors=True)
    return code


def _relay(log_file: Path, pos: int, bar: Bar, log) -> int:
    with open(log_file, "rb") as f:
        f.seek(pos)
        data = f.read()
    end = data.rfind(b"\n") + 1
    for line in data[:end].decode("utf-8", "replace").splitlines():
        if line.startswith("@progress "):
            _, stage, fraction = line.split(" ", 2)
            bar(stage, float(fraction))
        elif line.startswith("@error "):
            log("error: " + line[len("@error "):])
        else:
            log(line)
    return pos + end


def cmd_pi_job(args) -> int:
    """Runs a write job (with administrator rights), reporting through a log file."""
    log_path = Path(args.log)
    stop = log_path.with_name("stop")
    with open(log_path, "a", encoding="utf-8", buffering=1) as out:
        shown: dict[str, int] = {}

        def log(msg: str) -> None:
            out.write(msg.replace("\n", " ") + "\n")

        def progress(stage: str, fraction: float) -> None:
            tenth = int(fraction * 1000)
            if shown.get(stage) != tenth:
                shown[stage] = tenth
                out.write(f"@progress {stage} {fraction:.4f}\n")

        try:
            job_path = Path(args.job)
            job = WriteJob.from_json(job_path.read_text(encoding="utf-8"))
            job_path.unlink(missing_ok=True)
            run_job(job, log, progress, should_stop=stop.exists)
            return 0
        except Stopped:
            log("@error stopped. The disk was left unfinished (it has no partition table now).")
            return 3
        except (PiError, DiskError, FatError, OSError) as exc:
            log(f"@error {exc}")
            return 1
        except BaseException:
            log("@error " + traceback.format_exc().replace("\n", " | "))
            return 1


def add_pi_parser(sub) -> None:
    pi = sub.add_parser("pi", help="write Raspberry Pi OS to an SD card, set up for its first boot",
                        description="Write Raspberry Pi OS (or another Raspberry Pi image) to an SD card or "
                                    "USB drive, with the user, Wi-Fi and SSH set up for its first boot.")
    pisub = pi.add_subparsers(dest="pi_command", required=True)

    ls = pisub.add_parser("list", help="the Raspberry Pi OS images in the official list")
    ls.add_argument("--all", action="store_true", help="also the other systems in the list")
    ls.set_defaults(func=cmd_pi_list)

    dk = pisub.add_parser("disks", help="USB drives and SD cards on this PC (Windows)")
    dk.add_argument("--allow-big-disk", action="store_true", help=argparse.SUPPRESS)
    dk.set_defaults(func=cmd_pi_disks)

    w = pisub.add_parser("write", help="write an image to an SD card (or an image file)",
                         description="Write Raspberry Pi OS to an SD card. It asks for the Pi's name, a "
                                     "username and password, and the Wi-Fi, unless they're given here.")
    what = w.add_argument_group("what to write")
    src = what.add_mutually_exclusive_group()
    src.add_argument("--os", default="lite-32",
                     help=f"an image from the official list: {', '.join(SHORT_NAMES)}, or its full name "
                          "(default: lite-32)")
    src.add_argument("--image", help="an image file instead (.img, .img.xz, .img.gz, .zip)")
    what.add_argument("--sha256", help="the SHA-256 of the unpacked --image, to check it against")
    what.add_argument("--cache", help=f"where downloads are kept (default: {default_cache_dir()})")
    where = w.add_argument_group("where to")
    where.add_argument("-d", "--disk", type=int, help="the disk number (see: pi disks); everything on it is erased")
    where.add_argument("-o", "--output", help="write an image file instead of a disk")
    where.add_argument("-f", "--force", action="store_true", help="replace the --output file if it exists")
    where.add_argument("--allow-big-disk", action="store_true", help="allow a disk bigger than 512 GB")
    setup = w.add_argument_group("first boot (asked for when not given)")
    setup.add_argument("--hostname", help="the Pi's name on the network (default: raspberrypi)")
    setup.add_argument("--user", help="the username to log in with")
    setup.add_argument("--password-hash", help=f"a crypt hash ($6$...) instead of typing the password; "
                                               f"or set {PASSWORD_ENV}")
    setup.add_argument("--ssh-key", action="append", default=[], metavar="FILE",
                       help="a public key file (e.g. id_ed25519.pub) allowed to log in (repeatable)")
    setup.add_argument("--no-ssh", action="store_true", help="leave SSH off")
    setup.add_argument("--wifi", metavar="NAME", help=f"the Wi-Fi network; its password is asked for "
                                                      f"(or set {WIFI_PASSWORD_ENV})")
    setup.add_argument("--wifi-hidden", action="store_true", help="the Wi-Fi network doesn't show its name")
    setup.add_argument("--country", help="the Wi-Fi country code, e.g. US (default: this PC's)")
    setup.add_argument("--timezone", help="e.g. America/New_York (default: this PC's)")
    setup.add_argument("--keyboard", help="keyboard layout, e.g. us (default: this PC's)")
    setup.add_argument("--no-usb-console", action="store_true",
                       help="don't make the port marked USB on a Pi Zero a login over a USB cable")
    setup.add_argument("--no-setup", action="store_true", help="write the image as it is, without first-boot setup")
    other = w.add_argument_group("other")
    other.add_argument("--no-prompt", action="store_true", help="don't ask anything; use only what's given here")
    other.add_argument("-y", "--yes", action="store_true", help="erase the disk without asking")
    other.add_argument("--no-verify", action="store_true", help="don't read the card back to check it")
    other.add_argument("-q", "--quiet", action="store_true", help="no progress bars")
    w.set_defaults(func=cmd_pi_write)

    add_console_parser(pisub)

    job = pisub.add_parser("_job", help=argparse.SUPPRESS)
    job.add_argument("job")
    job.add_argument("log")
    job.set_defaults(func=cmd_pi_job)

import bz2
import gzip
import hashlib
import json
import lzma
import os
import sys
import zipfile

import pytest

from firmwarewriter import cli
from firmwarewriter.disks import Disk, DiskError, FileDevice, Partition, parse_disks
from firmwarewriter.pi_cli import Bar, _relay
from firmwarewriter.pi_console import cmd_pi_console, console_script
from firmwarewriter.pi_os import (USB_CONSOLE_PROFILE, FirstBoot, ImageReader, PiError, boot_files, check_hostname,
                                  check_username, check_wifi, find_image, network_config, parse_catalog,
                                  patch_cmdline, patch_config, sha512_crypt, user_data, wpa_psk)
from firmwarewriter.pi_writer import (HOLD, Stopped, WriteJob, apply_first_boot, boot_volume,
                                      check_first_boot_support, run_job, verify, write_image)
from tests.fatfactory import CMDLINE, META_DATA, make_disk_image, make_fat, pi_boot_files

yaml = pytest.importorskip("yaml")


# -- passwords and Wi-Fi keys -----------------------------------------------------------------

def test_sha512_crypt_matches_the_published_test_vectors():
    assert sha512_crypt("Hello world!", "saltstring") == (
        "$6$saltstring$svn8UoSVapNtMuq1ukKS4tPQd8iKwSMHWjl/O817G3uBnIFNjnQJuesI68u4OTLiBFdcbYEdFCoEOfaS35inz1")
    assert sha512_crypt("Hello world!", "saltstringsaltstring", rounds=10000) == (
        "$6$rounds=10000$saltstringsaltst$OW1/O6BYHV6BcXZu8QVeXbDWra3Oeqh0sbHbbMCVNSnCM/UrjmM0Dp8vOuZeHBy/"
        "YTBmSK6H9qs/y3RnOaw5v.")
    assert sha512_crypt("This is just a test", "toolongsaltstring").endswith(
        "$toolongsaltstrin$lQ8jolhgVRVhY4b5pZKaysCLi0QBxGoNeKQzQ3glMhwllF7oGDZxUhx1yxdYcz/e1JSbq3y6JMxxl8audkUEm0")


def test_sha512_crypt_makes_a_new_salt_each_time():
    a, b = sha512_crypt("secret"), sha512_crypt("secret")
    assert a != b
    assert a.startswith("$6$") and len(a.split("$")[2]) == 16 and len(a.split("$")[3]) == 86


def test_wpa_key_matches_the_802_11i_test_vectors():
    assert wpa_psk("IEEE", "password") == "f42c6fc52df0ebef9ebb4b90b38a5f902e83fe1b135a70e23aed762e9710a12e"
    assert wpa_psk("ThisIsASSID", "ThisIsAPassword") == (
        "0dc0d6eb90555ed6419756b9a15ec3e3209b63df707dd508d14581f8982721af")


# -- the first-boot files ----------------------------------------------------------------------

def _fb(**kw) -> FirstBoot:
    base = dict(hostname="lobby-tv", username="carol", password_hash=sha512_crypt("pw", "abcdefgh"),
                wifi_ssid='Café "Guest": #1', wifi_psk=wpa_psk('Café "Guest": #1', "letmein123"),
                country="US", timezone="America/New_York", keyboard="us")
    base.update(kw)
    return FirstBoot(**base)


def test_user_data():
    fb = _fb(ssh_keys=["ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIK0 me@laptop"])
    text = user_data(fb)
    assert text.startswith("#cloud-config\n")
    data = yaml.safe_load(text)
    assert data["hostname"] == "lobby-tv" and data["manage_etc_hosts"] is True
    assert data["timezone"] == "America/New_York"
    assert data["keyboard"] == {"model": "pc105", "layout": "us"}
    (user,) = data["users"]
    assert user["name"] == "carol" and user["lock_passwd"] is False
    assert user["passwd"] == fb.password_hash
    assert "sudo" in user["groups"].split(",")
    assert user["ssh_authorized_keys"] == fb.ssh_keys
    assert data["enable_ssh"] is True and data["ssh_pwauth"] is True
    assert "pw" not in text.split("passwd")[0]


def test_user_data_without_ssh_or_password():
    data = yaml.safe_load(user_data(_fb(ssh=False, password_hash=None, ssh_keys=["ssh-ed25519 AAAA k"])))
    assert "enable_ssh" not in data
    assert data["users"][0]["lock_passwd"] is True and "passwd" not in data["users"][0]
    data = yaml.safe_load(user_data(_fb(password_hash=None, ssh_keys=["ssh-ed25519 AAAA k"])))
    assert data["ssh_pwauth"] is False                       # keys only


def test_network_config():
    fb = _fb()
    data = yaml.safe_load(network_config(fb))
    wlan = data["network"]["wifis"]["wlan0"]
    assert data["network"]["version"] == 2 and data["network"]["wifis"]["renderer"] == "NetworkManager"
    assert wlan["regulatory-domain"] == "US" and wlan["dhcp4"] is True
    assert wlan["access-points"] == {'Café "Guest": #1': {"password": fb.wifi_psk}}
    assert "letmein123" not in network_config(fb)
    hidden = yaml.safe_load(network_config(_fb(wifi_hidden=True)))
    assert hidden["network"]["wifis"]["wlan0"]["access-points"]['Café "Guest": #1']["hidden"] is True
    open_net = yaml.safe_load(network_config(_fb(wifi_psk=None)))
    assert open_net["network"]["wifis"]["wlan0"]["access-points"] == {'Café "Guest": #1': {}}
    assert network_config(_fb(wifi_ssid=None)) is None
    assert set(boot_files(_fb(wifi_ssid=None))) == {"user-data"}


def test_patch_cmdline():
    line = "console=tty1 root=PARTUUID=x rootwait\n"
    assert patch_cmdline(line, "US") == "console=tty1 root=PARTUUID=x rootwait cfg80211.ieee80211_regdom=US\n"
    assert patch_cmdline(patch_cmdline(line, "US"), "GB").count("regdom") == 1
    assert patch_cmdline(patch_cmdline(line, "US"), "GB").endswith("regdom=GB\n")
    assert patch_cmdline("a b\r\n", "DE") == "a b cfg80211.ieee80211_regdom=DE\r\n"
    assert patch_cmdline(line, None) == line


@pytest.mark.parametrize("name", ["-pi", "pi-", "a b", "x" * 64, "pi.local", ""])
def test_bad_hostnames(name):
    with pytest.raises(PiError):
        check_hostname(name)


@pytest.mark.parametrize("name", ["Carol", "1abc", "root", "a b", "x" * 33])
def test_bad_usernames(name):
    with pytest.raises(PiError):
        check_username(name)


def test_wifi_checks():
    check_wifi("home", "12345678")
    check_wifi("home", None)
    for ssid, pw in [("", "12345678"), ("x" * 33, "12345678"), ("home", "short"), ("home", "x" * 64),
                     ("home", "pässword1")]:
        with pytest.raises(PiError):
            check_wifi(ssid, pw)


# -- the official list -------------------------------------------------------------------------

CATALOG = {"imager": {}, "os_list": [
    {"name": "Raspberry Pi OS (32-bit)", "url": "https://downloads.example/a.img.xz", "init_format": "cloudinit-rpi",
     "extract_size": 100, "extract_sha256": "A" * 64, "image_download_size": 50},
    {"name": "Raspberry Pi OS (other)", "subitems": [
        {"name": "Raspberry Pi OS Lite (32-bit)", "url": "https://downloads.example/raspios_lite/b.img.xz",
         "init_format": "cloudinit-rpi", "release_date": "2026-12-10", "devices": ["pi1-32bit"]},
        {"name": "Raspberry Pi OS (Legacy, 32-bit) Lite", "url": "https://downloads.example/c.img.xz",
         "init_format": "systemd"}]},
    {"name": "Misc utility images", "subitems_url": "https://example/other.json"},
    {"name": "Erase", "url": "internal://format"},
]}


def test_parse_catalog_and_find():
    images = parse_catalog(CATALOG)
    assert [i.name for i in images] == ["Raspberry Pi OS (32-bit)", "Raspberry Pi OS Lite (32-bit)",
                                        "Raspberry Pi OS (Legacy, 32-bit) Lite"]
    assert images[0].extract_sha256 == "a" * 64 and images[0].download_size == 50
    lite = find_image(images, "lite-32")
    assert lite.file_name == "b.img.xz" and lite.first_boot_setup and lite.short_name == "lite-32"
    assert find_image(images, "raspberry pi os (legacy, 32-bit) lite").first_boot_setup is False
    with pytest.raises(PiError, match="lite-64"):
        find_image(images, "nope")


# -- reading images ------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def pi_image(tmp_path_factory):
    """A small Raspberry Pi OS-like image (FAT16 boot partition), plain and packed."""
    folder = tmp_path_factory.mktemp("img")
    raw = make_disk_image(make_fat(False, 8, pi_boot_files()))
    (folder / "pi.img").write_bytes(raw)
    (folder / "pi.img.xz").write_bytes(lzma.compress(raw, preset=1))
    (folder / "pi.img.gz").write_bytes(gzip.compress(raw, 1))
    (folder / "pi.img.bz2").write_bytes(bz2.compress(raw, 1))
    with zipfile.ZipFile(folder / "pi.zip", "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("readme.txt", "hi")
        z.writestr("pi.img", raw)
    return folder, raw, hashlib.sha256(raw).hexdigest()


@pytest.mark.parametrize("name", ["pi.img", "pi.img.xz", "pi.img.gz", "pi.img.bz2", "pi.zip"])
def test_image_reader(pi_image, name):
    folder, raw, _ = pi_image
    with ImageReader(folder / name) as r:
        out = b"".join(iter(lambda: r.read(1 << 20), b""))
        assert r.fraction(len(raw)) == 1.0
    assert out == raw


def test_image_reader_refuses_and_reports_damage(tmp_path):
    (tmp_path / "x.iso").write_bytes(b"x")
    with pytest.raises(PiError, match="disk image"):
        ImageReader(tmp_path / "x.iso")
    (tmp_path / "bad.img.xz").write_bytes(lzma.compress(bytes(range(256)) * 400 + os.urandom(200000))[:20000])
    with ImageReader(tmp_path / "bad.img.xz") as r, pytest.raises(PiError, match="damaged"):
        r.read(1 << 20)


# -- writing ---------------------------------------------------------------------------------------

def _no_progress(stage, fraction):
    assert 0.0 <= fraction <= 1.0


def test_write_verify_and_set_up(pi_image, tmp_path):
    folder, raw, sha = pi_image
    out = tmp_path / "out.img"
    dev = FileDevice(out, create=True)
    with ImageReader(folder / "pi.img.xz") as r:
        length, written = write_image(dev, r, extract_size=len(raw), expected_sha256=sha, progress=_no_progress)
    assert length == len(raw) and written == sha
    verify(dev, length, written, _no_progress)
    fb = _fb()
    apply_first_boot(dev, boot_files(fb), fb.country, log=lambda m: None)
    dev.close()

    data = out.read_bytes()
    # the Linux partition is untouched, and so is everything before the boot partition
    assert data[4 * 1024 * 1024 + 8 * 1024 * 1024:] == raw[4 * 1024 * 1024 + 8 * 1024 * 1024:]
    assert data[:4 * 1024 * 1024] == raw[:4 * 1024 * 1024]
    vol = boot_volume(FileDevice(out))
    assert yaml.safe_load(vol.read_file("user-data"))["hostname"] == "lobby-tv"
    assert yaml.safe_load(vol.read_file("network-config"))["network"]["wifis"]["wlan0"]["regulatory-domain"] == "US"
    assert vol.read_file("cmdline.txt") == CMDLINE.rstrip(b"\n") + b" cfg80211.ieee80211_regdom=US\n"
    assert vol.read_file("meta-data") == META_DATA


def test_checksum_mismatch_leaves_no_partition_table(pi_image, tmp_path):
    folder, raw, _ = pi_image
    out = tmp_path / "out.img"
    dev = FileDevice(out, create=True)
    with ImageReader(folder / "pi.img") as r, pytest.raises(PiError, match="official checksum"):
        write_image(dev, r, extract_size=None, expected_sha256="0" * 64, progress=_no_progress)
    dev.close()
    data = out.read_bytes()
    assert data[:HOLD] == bytes(HOLD)            # the card won't look like it has a system on it
    assert data[HOLD:len(raw)] == raw[HOLD:]


def test_verify_notices_a_bad_card(pi_image, tmp_path):
    folder, raw, sha = pi_image
    out = tmp_path / "out.img"
    out.write_bytes(raw[:5000000] + b"\xff" + raw[5000001:])
    with pytest.raises(DiskError, match="read back"):
        verify(FileDevice(out), len(raw), sha, _no_progress)


def test_stopping(pi_image, tmp_path):
    folder, _, _ = pi_image
    dev = FileDevice(tmp_path / "out.img", create=True)
    with ImageReader(folder / "pi.img") as r, pytest.raises(Stopped):
        write_image(dev, r, extract_size=None, expected_sha256=None, progress=_no_progress, should_stop=lambda: True)
    dev.close()


def test_fat32_boot_partition(tmp_path):
    raw = make_disk_image(make_fat(True, 40, pi_boot_files()), boot_start_mib=8)
    src = tmp_path / "pi32.img"
    src.write_bytes(raw)
    job = WriteJob(image=str(src), output=str(tmp_path / "out.img"), boot_files=boot_files(_fb()), country="GB",
                   extract_sha256=hashlib.sha256(raw).hexdigest())
    logs = []
    run_job(job, logs.append, _no_progress)
    vol = boot_volume(FileDevice(tmp_path / "out.img"))
    assert vol.fat32
    assert b"regdom=GB" in vol.read_file("cmdline.txt")
    assert any("first boot" in m for m in logs)


def test_image_without_cloud_init_files(tmp_path):
    files = [(n, c) for n, c in pi_boot_files() if n not in ("user-data", "network-config")]
    src = tmp_path / "old.img"
    src.write_bytes(make_disk_image(make_fat(False, 8, files)))
    with pytest.raises(PiError, match="--no-setup"):
        check_first_boot_support(str(src), ["user-data"])


def test_job_round_trip():
    job = WriteJob(image="a.img.xz", disk=2, disk_identity={"number": 2, "size": 5}, boot_files={"user-data": "x"},
                   country="US")
    assert WriteJob.from_json(job.to_json()) == job


def test_relay_reads_progress_and_messages(tmp_path, capsys):
    log = tmp_path / "log.txt"
    log.write_bytes(b"Writing to Disk 2\r\n@progress Writing 0.5000\n@error it broke\npartial")
    seen = []
    pos = _relay(log, 0, lambda stage, f: seen.append((stage, f)), seen.append)
    assert seen == ["Writing to Disk 2", ("Writing", 0.5), "error: it broke"]
    assert pos == len(b"Writing to Disk 2\r\n@progress Writing 0.5000\n@error it broke\n")
    Bar(quiet=True)("Writing", 0.5)


# -- the command line ------------------------------------------------------------------------------

def test_cli_writes_an_image_file(pi_image, tmp_path, monkeypatch, capsys):
    folder, raw, sha = pi_image
    monkeypatch.setenv("FIRMWAREWRITER_PASSWORD", "pi-pass")
    monkeypatch.setenv("FIRMWAREWRITER_WIFI_PASSWORD", "wifi-pass-1")
    out = tmp_path / "custom.img"
    code = cli.main(["pi", "write", "--image", str(folder / "pi.img.xz"), "--sha256", sha, "--output", str(out),
                     "--no-prompt", "--hostname", "hall-tv", "--user", "dana", "--wifi", "Church Staff",
                     "--country", "us", "--timezone", "America/Chicago", "-q"])
    printed = capsys.readouterr().out
    assert code == 0, printed
    assert "ssh dana@hall-tv.local" in printed
    assert "pi-pass" not in printed and "wifi-pass-1" not in printed
    vol = boot_volume(FileDevice(out))
    data = yaml.safe_load(vol.read_file("user-data"))
    assert data["users"][0]["name"] == "dana" and data["users"][0]["passwd"].startswith("$6$")
    assert data["timezone"] == "America/Chicago"
    net = vol.read_file("network-config").decode()
    assert wpa_psk("Church Staff", "wifi-pass-1") in net and "wifi-pass-1" not in net
    assert b"pi-pass" not in out.read_bytes()
    # The USB console is on unless --no-usb-console
    assert "USB console: on" in printed and "pi console" in printed
    assert vol.read_file("cmdline.txt").decode().split()[-1] == "modules-load=dwc2,g_serial"
    assert vol.read_file("config.txt").decode().endswith("[pi0]\ndtoverlay=dwc2\n[all]\n")
    assert [f["path"] for f in data["write_files"]] == ["/etc/udev/rules.d/90-usb-console.rules",
                                                        "/etc/profile.d/usb-console.sh"]


def test_cli_without_the_usb_console(pi_image, tmp_path, capsys):
    folder, raw, sha = pi_image
    out = tmp_path / "custom.img"
    assert cli.main(["pi", "write", "--image", str(folder / "pi.img"), "--sha256", sha, "--output", str(out),
                     "--no-prompt", "--hostname", "hall-tv", "--no-usb-console", "-q"]) == 0
    assert "USB console" not in capsys.readouterr().out
    vol = boot_volume(FileDevice(out))
    assert vol.read_file("cmdline.txt") == CMDLINE
    assert vol.read_file("config.txt") == b"dtparam=audio=on\n[all]\n"
    assert "write_files" not in yaml.safe_load(vol.read_file("user-data"))


def test_cli_no_setup_writes_the_image_as_it_is(pi_image, tmp_path):
    folder, raw, sha = pi_image
    out = tmp_path / "plain.img"
    assert cli.main(["pi", "write", "--image", str(folder / "pi.zip"), "--sha256", sha, "--output", str(out),
                     "--no-setup", "-q"]) == 0
    assert out.read_bytes() == raw


def test_cli_refusals(pi_image, tmp_path, monkeypatch, capsys):
    folder, _, sha = pi_image
    monkeypatch.delenv("FIRMWAREWRITER_PASSWORD", raising=False)
    img = str(folder / "pi.img")
    out = str(tmp_path / "o.img")
    cases = [
        (["--output", out, "--disk", "3"], "where to write"),
        (["--output", out, "--no-prompt", "--user", "dana"], "needs a password"),
        (["--output", out, "--no-prompt", "--user", "Dana"], "can't be a username"),
        (["--output", out, "--no-prompt", "--wifi", "x", "--country", "USA"], "two-letter"),
    ]
    for extra, message in cases:
        code = cli.main(["pi", "write", "--image", img, "--sha256", sha, *extra])
        err = capsys.readouterr().err
        assert code == 1 and message in err, (extra, err)
    (tmp_path / "o.img").write_bytes(b"x")
    assert cli.main(["pi", "write", "--image", img, "--sha256", sha, "--output", out, "--no-setup"]) == 1
    assert "already exists" in capsys.readouterr().err


# -- disks -----------------------------------------------------------------------------------------

POWERSHELL_JSON = json.dumps([
    {"Number": 0, "Name": "ADATA LEGEND 800 GOLD", "Bus": "NVMe", "Size": 2000398934016, "IsBoot": True,
     "IsSystem": True, "ReadOnly": False, "Offline": False, "Serial": "X",
     "Partitions": [{"Number": 3, "Size": 1999, "Letter": "C", "Label": "Windows", "FileSystem": "NTFS"}]},
    {"Number": 1, "Name": "Generic MassStorageClass", "Bus": "USB", "Size": 31266439168, "IsBoot": False,
     "IsSystem": False, "ReadOnly": False, "Offline": False, "Serial": "",
     "Partitions": [{"Number": 1, "Size": 536870912, "Letter": "D", "Label": "bootfs", "FileSystem": "FAT32"},
                    {"Number": 2, "Size": 30720000000, "Letter": "\u0000", "Label": "", "FileSystem": ""}]},
    {"Number": 2, "Name": "Generic MassStorageClass", "Bus": "USB", "Size": 0, "Partitions": None},
])


def test_parse_disks_and_safety():
    disks = parse_disks(POWERSHELL_JSON)
    system, card, empty = disks
    assert card.partitions[1].letter == "" and card.describe() == "Disk 1: Generic MassStorageClass, 31.3 GB, USB"
    assert card.contents() == 'D: "bootfs" (FAT32, 537 MB), a 30.7 GB partition Windows can\'t read'
    assert card.problems(2818572288) == []
    assert "too small" in card.problems(40 * 10 ** 9)[0]
    sys_problems = " ".join(system.problems())
    assert "(NVMe)" in sys_problems and "Windows runs from it" in sys_problems and "bigger than" in sys_problems
    assert empty.problems() == ["there's no card in it"]
    single = parse_disks(json.dumps(json.loads(POWERSHELL_JSON)[1]))
    assert len(single) == 1 and single[0].number == 1
    locked = Disk(5, "SD", "SD", 32 * 10 ** 9, read_only=True)
    assert "lock switch" in locked.problems()[0]
    big = Disk(6, "USB SSD", "USB", 1000 * 10 ** 9, partitions=[Partition(1, 10)])
    assert big.problems() and not big.problems(allow_big=True)


def test_moved_card_is_refused(pi_image, tmp_path, monkeypatch):
    folder, _, _ = pi_image
    card = Disk(1, "Generic MassStorageClass", "USB", 31266439168)
    swapped = Disk(1, "Another reader", "USB", 64000000000)
    monkeypatch.setattr("firmwarewriter.disks.list_disks", lambda: [swapped])
    job = WriteJob(image=str(folder / "pi.img"), disk=1, disk_identity=card.identity())
    with pytest.raises(DiskError, match="isn't the one you chose"):
        run_job(job, print, _no_progress)


@pytest.mark.skipif(sys.platform != "win32", reason="lists Windows disks")
def test_list_disks_on_this_pc():
    from firmwarewriter.disks import list_disks
    disks = list_disks()
    assert disks
    windows_disk = [d for d in disks if d.is_boot or d.is_system]
    assert windows_disk and all(d.problems() for d in windows_disk)


class FakeCard(FileDevice):
    """A file that pretends to be a 64 MiB SD card."""
    is_disk_size = 64 * 1024 * 1024

    def __init__(self, path):
        path.write_bytes(b"\xaa" * self.is_disk_size)       # old contents everywhere
        super().__init__(path)
        self.is_disk = True


def _fake_card_setup(monkeypatch, tmp_path):
    card = Disk(7, "Generic MassStorageClass", "USB", FakeCard.is_disk_size,
                partitions=[Partition(1, 512 * 1024 * 1024, "E", "bootfs", "FAT32")])
    monkeypatch.setattr("firmwarewriter.pi_cli.list_disks", lambda: [card])
    monkeypatch.setattr("firmwarewriter.disks.list_disks", lambda: [card])
    monkeypatch.setattr("firmwarewriter.pi_cli.is_admin", lambda: True)
    opened = []

    def open_disk(number, log):
        assert number == 7
        opened.append(FakeCard(tmp_path / "card.bin"))
        return opened[-1]
    monkeypatch.setattr("firmwarewriter.pi_writer.open_disk", open_disk)
    return opened


def test_cli_writes_a_disk(pi_image, tmp_path, monkeypatch, capsys):
    folder, raw, sha = pi_image
    opened = _fake_card_setup(monkeypatch, tmp_path)
    monkeypatch.setenv("FIRMWAREWRITER_PASSWORD", "pw")
    code = cli.main(["pi", "write", "--image", str(folder / "pi.img.xz"), "--sha256", sha, "--disk", "7",
                     "--yes", "--no-prompt", "--user", "dana", "-q"])
    printed = capsys.readouterr()
    assert code == 0, printed
    assert "Everything on disk 7 will be erased" in printed.out and "put it in the Pi" in printed.out
    data = (tmp_path / "card.bin").read_bytes()
    assert len(data) == FakeCard.is_disk_size and opened
    assert data[-(1 << 20):] == bytes(1 << 20)            # an old backup GPT at the end is gone
    assert data[4 << 20:12 << 20] != raw[4 << 20:12 << 20]  # the boot partition was set up...
    assert data[12 << 20:len(raw)] == raw[12 << 20:]        # ...and the rest is the image
    assert yaml.safe_load(boot_volume(FileDevice(tmp_path / "card.bin")).read_file("user-data"))["users"][0]["name"] == "dana"


def test_cli_asks_for_everything(pi_image, tmp_path, monkeypatch, capsys):
    folder, raw, sha = pi_image
    _fake_card_setup(monkeypatch, tmp_path)
    monkeypatch.delenv("FIRMWAREWRITER_PASSWORD", raising=False)
    monkeypatch.delenv("FIRMWAREWRITER_WIFI_PASSWORD", raising=False)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    answers = iter(["bad name!", "chapel-tv",   # name: refused, then fine
                    "dana",                     # username
                    "Guest Net",                # Wi-Fi
                    "",                         # Wi-Fi country: the default
                    "Europe/Dublin",            # time zone
                    "",                         # keyboard: the default
                    "ERASE"])
    secrets_typed = iter(["pw-one", "pw-two", "pw-one", "pw-one",   # different, then the same twice
                          "short", "guest-pass"])                   # too short, then fine
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(secrets_typed))
    monkeypatch.setattr("firmwarewriter.pi_cli.this_pc_country", lambda: "IE")
    monkeypatch.setattr("firmwarewriter.pi_cli.this_pc_keyboard", lambda: "gb")
    code = cli.main(["pi", "write", "--image", str(folder / "pi.img"), "--sha256", sha, "--disk", "7", "-q"])
    out = capsys.readouterr().out
    assert code == 0, out
    assert "can't be a Pi's name" in out and "They're different" in out and "8 to 63" in out
    vol = boot_volume(FileDevice(tmp_path / "card.bin"))
    data = yaml.safe_load(vol.read_file("user-data"))
    assert data["hostname"] == "chapel-tv" and data["timezone"] == "Europe/Dublin"
    assert data["keyboard"]["layout"] == "gb"
    assert sha512_crypt("pw-one", data["users"][0]["passwd"].split("$")[2]) == data["users"][0]["passwd"]
    net = yaml.safe_load(vol.read_file("network-config"))["network"]["wifis"]["wlan0"]
    assert net["regulatory-domain"] == "IE"
    assert net["access-points"]["Guest Net"]["password"] == wpa_psk("Guest Net", "guest-pass")


def test_cli_stops_without_erase(pi_image, tmp_path, monkeypatch, capsys):
    folder, _, sha = pi_image
    opened = _fake_card_setup(monkeypatch, tmp_path)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda prompt="": "erase")
    code = cli.main(["pi", "write", "--image", str(folder / "pi.img"), "--sha256", sha, "--disk", "7", "--no-setup"])
    assert code == 1 and "Nothing was written" in capsys.readouterr().out and not opened


@pytest.mark.parametrize("columns", [120, 50, 30, 10])
def test_progress_bar_fits_the_window(columns, monkeypatch, capsys):
    monkeypatch.setattr("shutil.get_terminal_size", lambda fallback=(80, 24): os.terminal_size((columns, 24)))
    bar = Bar()
    for f in (0.0, 0.333, 1.0):
        bar("Download", f)
    bar.end()
    lines = capsys.readouterr().out.replace("\n", "").split("\r")[1:]
    assert len(lines) == 3 and all(len(line) < columns for line in lines), lines
    assert lines[-1].endswith("100.0%")


# -- the USB console --------------------------------------------------------------------------

def test_usb_console_user_data():
    data = yaml.safe_load(user_data(_fb(usb_console=True)))
    assert data["users"][0]["name"] == "carol"                       # the rest is still there
    rule, profile = data["write_files"]
    assert rule["path"] == "/etc/udev/rules.d/90-usb-console.rules"
    assert rule["content"].splitlines()[-1] == ('SUBSYSTEM=="tty", KERNEL=="ttyGS0", TAG+="systemd", '
                                                'ENV{SYSTEMD_WANTS}+="serial-getty@ttyGS0.service"')
    assert profile["path"] == "/etc/profile.d/usb-console.sh" and profile["content"] == USB_CONSOLE_PROFILE
    assert r"printf '\e7\e[999;999H\e[6n\e8'" in profile["content"]
    [boot] = data["bootcmd"]
    assert "systemctl start --no-block serial-getty@ttyGS0.service" in boot and "/sys/class/udc" in boot
    assert "write_files" not in yaml.safe_load(user_data(_fb()))
    assert "USB console: on (log in over a USB cable, on a Pi Zero)" in _fb(usb_console=True).describe()


def test_usb_console_cmdline():
    plain = "console=serial0,115200 console=tty1 root=PARTUUID=1f14e0c0-02 rootwait resize\n"
    once = patch_cmdline(plain, "US", usb_console=True)
    assert once == plain[:-1] + " cfg80211.ieee80211_regdom=US modules-load=dwc2,g_serial\n"
    assert patch_cmdline(once, "US", usb_console=True) == once                         # not added twice
    assert patch_cmdline(plain, None, usb_console=True).endswith(" resize modules-load=dwc2,g_serial\n")
    theirs = patch_cmdline("rootwait modules-load=i2c-dev,dwc2 quiet\r\n", None, usb_console=True)
    assert theirs == "rootwait quiet modules-load=i2c-dev,dwc2,g_serial\r\n"          # merged, not repeated
    assert patch_cmdline(plain, None) == plain


def test_usb_console_config_txt():
    image_config = "dtparam=audio=on\n\n[cm5]\ndtoverlay=dwc2,dr_mode=host\n\n[all]\n\n"
    patched = patch_config(image_config)
    assert patched.startswith("dtparam=audio=on\n\n[cm5]\ndtoverlay=dwc2,dr_mode=host\n\n[all]\n\n# ")
    assert patched.endswith("\n[pi0]\ndtoverlay=dwc2\n[all]\n")    # only the Zero family; then back to all
    assert patch_config(patched) == patched
    assert "\n" not in patch_config("a=1\r\n").replace("\r\n", "")    # keeps Windows line endings
    assert patch_config("").startswith("# FirmwareWriter: the USB console")


def test_usb_console_needs_config_txt(tmp_path):
    boot = make_fat(False, 8, [f for f in pi_boot_files() if f[0] != "CONFIG.TXT"])
    out = tmp_path / "card.img"
    out.write_bytes(make_disk_image(boot))
    with pytest.raises(PiError, match="no config.txt.*--no-usb-console"):
        apply_first_boot(FileDevice(out), {}, None, print, usb_console=True)


def test_pi_console_saves_its_script(tmp_path, capsys):
    target = tmp_path / "pi-console.ps1"
    assert cli.main(["pi", "console", "--save", str(target)]) == 0
    raw = target.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf") and b"\r\n" in raw and b"\n" not in raw.replace(b"\r\n", b"")
    text = raw.decode("utf-8-sig")
    assert "{VERSION}" not in text and "USB\\VID_0525&PID_A4A7" in text and "Lobby" not in text
    assert cli.main(["pi", "console", "--save", str(tmp_path / "x.txt")]) == 1
    assert cli.main(["pi", "console", "--port", "5"]) == 1
    assert "isn't a COM port" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell")
def test_pi_console_script_parses(tmp_path):
    import subprocess
    script = tmp_path / "pi-console.ps1"
    script.write_text(console_script(), encoding="utf-8-sig")
    check = ("$e = $null; [void][System.Management.Automation.Language.Parser]::ParseFile("
             f"'{script}', [ref]$null, [ref]$e); $e.Count")
    out = subprocess.run(["powershell", "-NoProfile", "-Command", check], capture_output=True, text=True)
    assert out.stdout.strip() == "0", out.stdout + out.stderr


def test_pi_console_runs_powershell(monkeypatch):
    import argparse
    calls = []
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr("subprocess.call", lambda cmd: calls.append((cmd, open(cmd[5], encoding="utf-8-sig").read())) or 0)
    assert cmd_pi_console(argparse.Namespace(port="com7", save=None)) == 0
    [(cmd, text)] = calls
    assert cmd[1:5] == ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File"] and cmd[6:] == ["-Port", "COM7"]
    assert text == console_script()
    assert not os.path.exists(cmd[5])                                   # the script is cleaned up


def test_pi_console_elsewhere(monkeypatch, capsys):
    import argparse
    monkeypatch.setattr("sys.platform", "linux")
    assert cmd_pi_console(argparse.Namespace(port=None, save=None)) == 0
    assert "/dev/ttyACM0" in capsys.readouterr().out

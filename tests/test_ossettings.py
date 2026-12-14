import os
import shutil
import subprocess
from pathlib import Path

import pytest

from firmwarewriter.isoinspect import LIVE_FAMILIES, IsoInfo
from firmwarewriter.manifest import Manifest, OsSettings, Plan, PlanItem
from firmwarewriter.ossettings import plan_os, render_autorun_script, render_hook, shquote


def fake_info(family_key: str | None) -> IsoInfo:
    return IsoInfo(path=Path("x.iso"), size=0, volume_id="", namespace="rr", rock_ridge=True, joliet=True,
                   udf=False, eltorito=True, boot_entries=1, usb_boot_sector=False,
                   pycdlib_keeps_usb_boot=False, hidden_boot_image=False,
                   family=LIVE_FAMILIES[family_key] if family_key else None)


def make_plan(*os_paths: str) -> Plan:
    files = [PlanItem(iso_path="/firmware/fw.bin", data=b"x")]
    files += [PlanItem(iso_path="/firmwarewriter/root" + p, data=b"y", os_path=p) for p in os_paths]
    return Plan(files=files, dirs=["/firmware"])


def test_casper_settings():
    m = Manifest(path=Path("firmware.json"), name="t",
                 os=OsSettings(hostname="box", locale="de_DE.UTF-8", keyboard="de", skip_media_check=True,
                               copy_to_ram=True, autorun="/firmware/run.sh"))
    result = plan_os(m, make_plan(), fake_info("casper"))
    assert result.kernel_params == ["init=/cdrom/firmwarewriter/init", "toram", "keyboard-configuration/layoutcode=de",
                                    "locale=de_DE.UTF-8", "fsck.mode=skip"]
    paths = {i.iso_path for i in result.items}
    assert paths == {"/firmwarewriter/init", "/firmwarewriter/root/usr/local/sbin/firmwarewriter-autorun",
                     "/firmwarewriter/root/etc/systemd/system/firmwarewriter-autorun.service"}
    hook = next(i for i in result.items if i.iso_path == "/firmwarewriter/init").data.decode()
    assert "FW_HOSTNAME='box'" in hook and "FW_LOCALE=''" in hook   # casper sets the locale itself


def test_live_boot_uses_live_config_params_and_needs_no_hook_for_them():
    m = Manifest(path=Path("firmware.json"), name="t",
                 os=OsSettings(hostname="box", timezone="Europe/Berlin", copy_to_ram=True, skip_media_check=True))
    result = plan_os(m, make_plan(), fake_info("live-boot"))
    assert result.kernel_params == ["toram", "live-config.hostname=box", "live-config.timezone=Europe/Berlin"]
    assert not result.hook and not result.items
    assert any("skip_media_check" in n for n in result.notes)


def test_skip_eject_prompt():
    m = Manifest(path=Path("firmware.json"), name="t", os=OsSettings(skip_eject_prompt=True))
    assert plan_os(m, make_plan(), fake_info("casper")).kernel_params == ["noprompt"]
    assert plan_os(m, make_plan(), fake_info("live-boot")).kernel_params == ["noeject"]
    dracut = plan_os(m, make_plan(), fake_info("dracut"))
    assert not dracut.kernel_params and "doesn't apply" in dracut.notes[0]


def test_settings_only_needing_params_add_no_hook():
    m = Manifest(path=Path("firmware.json"), name="t", os=OsSettings(skip_media_check=True))
    result = plan_os(m, make_plan(), fake_info("casper"))
    assert result.kernel_params == ["fsck.mode=skip"] and not result.hook


def test_unrecognized_iso_skips_os_settings_with_a_warning():
    m = Manifest(path=Path("firmware.json"), name="t", os=OsSettings(hostname="box"))
    result = plan_os(m, make_plan("/etc/x.conf"), fake_info(None))
    assert not result.kernel_params and not result.items
    assert "aren't supported" in result.warnings[0]


def test_nothing_requested_changes_nothing():
    result = plan_os(Manifest(path=Path("firmware.json"), name="t"), make_plan(), fake_info("casper"))
    assert not result.kernel_params and not result.items and not result.warnings


def test_shquote():
    assert shquote("it's") == "'it'\"'\"'s'"


# -- run the generated hook in a real POSIX shell against a fake system root ----

def _posix_sh():
    if os.name != "nt":
        sh = shutil.which("sh")
        return (lambda script: subprocess.run([sh, "-c", script], capture_output=True, text=True)) if sh else None
    if shutil.which("wsl.exe"):
        try:
            probe = subprocess.run(["wsl.exe", "-e", "sh", "-c", "echo ok"], capture_output=True, timeout=120)
        except (OSError, subprocess.SubprocessError):
            return None
        if probe.returncode == 0 and b"ok" in probe.stdout:
            return lambda script: subprocess.run(["wsl.exe", "-e", "sh", "-c", script],
                                                 capture_output=True, text=True, timeout=120)
    return None


@pytest.fixture(scope="module")
def sh():
    runner = _posix_sh()
    if runner is None:
        pytest.skip("no POSIX shell (Linux, macOS or WSL) available")
    return runner


def test_hook_applies_settings(sh, tmp_path):
    medium = tmp_path / "medium"
    fw = medium / "firmwarewriter"
    payload = {
        "etc/udev/rules.d/99-demo.rules": "SUBSYSTEM==\"tty\"\n",
        "usr/local/sbin/firmwarewriter-autorun": render_autorun_script("/firmware/run.sh"),
        "tmp/note.txt": "hi\n",
        "lib/firmware/demo/blob.fw": "blob",
    }
    for rel, text in payload.items():
        (fw / "root" / rel).parent.mkdir(parents=True, exist_ok=True)
        (fw / "root" / rel).write_text(text, newline="\n")
    (medium / "firmware").mkdir()
    hook = render_hook(os_files=sorted(payload), links=["firmware", "etc"], hostname="demo-flasher",
                       timezone="Europe/Berlin", autorun=True)
    (fw / "init").write_text(hook, newline="\n")

    root = tmp_path / "root"
    (root / "etc").mkdir(parents=True)
    (root / "etc" / "hostname").write_text("ubuntu\n", newline="\n")
    (root / "etc" / "hosts").write_text("127.0.0.1 localhost\n127.0.1.1 ubuntu\n", newline="\n")
    (root / "usr/share/zoneinfo/Europe").mkdir(parents=True)
    (root / "usr/share/zoneinfo/Europe/Berlin").write_text("TZif")
    (root / "tmp").mkdir()
    (root / "lib").mkdir()

    src = str(tmp_path)
    to_linux = f"$(wslpath -a {shquote(src)})" if os.name == "nt" else shquote(src)
    script = f"""
set -e
T=$(mktemp -d)
cp -r {to_linux}/medium {to_linux}/root "$T/"
chmod 755 "$T/medium/firmwarewriter/init" "$T/medium/firmwarewriter/root/usr/local/sbin/firmwarewriter-autorun"
chmod 644 "$T/medium/firmwarewriter/root/etc/udev/rules.d/99-demo.rules"
chmod 1777 "$T/root/tmp"
FIRMWAREWRITER_TEST_ROOT="$T/root" sh "$T/medium/firmwarewriter/init"
R="$T/root"
echo "hostname=$(cat $R/etc/hostname)"
echo "hosts=$(grep '^127.0.1.1' $R/etc/hosts | tr '\\t' ' ')"
echo "localhost=$(grep -c '^127.0.0.1 localhost' $R/etc/hosts)"
echo "localtime=$(readlink $R/etc/localtime)"
echo "timezone=$(cat $R/etc/timezone)"
echo "wants=$(readlink $R/etc/systemd/system/multi-user.target.wants/firmwarewriter-autorun.service)"
echo "link=$(readlink $R/firmware)"
echo "etc_is_link=$([ -L $R/etc ] && echo yes || echo no)"
echo "rules_mode=$(stat -c %a $R/etc/udev/rules.d/99-demo.rules)"
echo "autorun_mode=$(stat -c %a $R/usr/local/sbin/firmwarewriter-autorun)"
echo "tmp_mode=$(stat -c %a $R/tmp)"
echo "blob=$(cat $R/lib/firmware/demo/blob.fw)"
echo "medium=$(cat $R/run/firmwarewriter/medium)"
echo "T=$T"
echo "--- log"
cat $R/run/firmwarewriter/init.log
rm -rf "$T"
"""
    res = sh(script)
    assert res.returncode == 0, res.stderr + res.stdout
    out = dict(line.split("=", 1) for line in res.stdout.split("--- log")[0].strip().splitlines())
    log = res.stdout.split("--- log", 1)[1]
    t = out["T"]
    assert out["hostname"] == "demo-flasher"
    assert out["hosts"] == "127.0.1.1 demo-flasher" and out["localhost"] == "1"
    assert out["localtime"] == "/usr/share/zoneinfo/Europe/Berlin" and out["timezone"] == "Europe/Berlin"
    assert out["wants"] == "/etc/systemd/system/firmwarewriter-autorun.service"
    assert out["link"] == f"{t}/medium/firmware"
    assert out["etc_is_link"] == "no"           # existing folders are never replaced by links
    assert out["rules_mode"] == "644" and out["autorun_mode"] == "755"
    assert out["tmp_mode"] == "1777"            # installing into /tmp kept its permissions
    assert out["blob"] == "blob"
    assert out["medium"] == f"{t}/medium"
    assert "installed /etc/udev/rules.d/99-demo.rules" in log and "FAILED" not in log

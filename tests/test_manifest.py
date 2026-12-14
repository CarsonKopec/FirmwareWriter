import json
from pathlib import Path

import pytest

from firmwarewriter.manifest import ManifestError, load_manifest, resolve, save_manifest, scan_for_firmware


def write_project(tmp_path: Path, manifest: dict, files: dict[str, bytes]) -> Path:
    for rel, data in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    m = tmp_path / "firmware.json"
    m.write_text(json.dumps(manifest))
    return m


def test_files_dirs_globs_and_excludes(tmp_path):
    m = write_project(tmp_path, {
        "files": [
            {"source": "fw.bin", "dest": "/firmware/main.bin"},
            {"source": "fw.bin", "dest": "/firmware/copy/"},
            {"source": "blobs/*.fw", "dest": "/lib/firmware/vendor/"},
            {"source": "tools", "dest": "/firmware/tools", "exclude": ["*.tmp", "cache"]},
        ]}, {
        "fw.bin": b"\x00" * 10,
        "blobs/a.fw": b"a", "blobs/b.fw": b"b", "blobs/notes.txt": b"x",
        "tools/run.sh": b"#!/bin/sh\necho hi\n",
        "tools/scratch.tmp": b"junk",
        "tools/cache/x": b"junk",
        "tools/sub/helper": b"\x7fELF....",
        "tools/sub/data.txt": b"data",
    })
    plan = resolve(load_manifest(m))
    paths = {i.iso_path: i for i in plan.files}
    assert set(paths) == {
        "/firmware/main.bin", "/firmware/copy/fw.bin",
        "/lib/firmware/vendor/a.fw", "/lib/firmware/vendor/b.fw",
        "/firmware/tools/run.sh", "/firmware/tools/sub/helper", "/firmware/tools/sub/data.txt",
    }
    assert paths["/firmware/tools/run.sh"].executable          # shebang
    assert paths["/firmware/tools/sub/helper"].executable      # ELF
    assert not paths["/firmware/tools/sub/data.txt"].executable
    assert {"/firmware", "/firmware/copy", "/lib", "/lib/firmware", "/lib/firmware/vendor",
            "/firmware/tools", "/firmware/tools/sub"} <= set(plan.dirs)


def test_manifest_folder_is_accepted(tmp_path):
    write_project(tmp_path, {"files": [{"source": "a", "dest": "/a"}]}, {"a": b"1"})
    assert load_manifest(tmp_path).project_dir == tmp_path.resolve()


def test_missing_source_is_an_error_unless_optional(tmp_path):
    m = write_project(tmp_path, {"files": [{"source": "nope.bin", "dest": "/x"}]}, {})
    with pytest.raises(ManifestError, match="does not exist"):
        resolve(load_manifest(m))

    m = write_project(tmp_path, {"files": [
        {"source": "nope.bin", "dest": "/x", "optional": True},
        {"source": "a", "dest": "/a"}]}, {"a": b"1"})
    plan = resolve(load_manifest(m))
    assert [i.iso_path for i in plan.files] == ["/a"]
    assert any("optional" in w for w in plan.warnings)


def test_duplicate_destination_is_rejected(tmp_path):
    m = write_project(tmp_path, {"files": [
        {"source": "a", "dest": "/fw/x.bin"}, {"source": "b", "dest": "/fw/x.bin"}]},
        {"a": b"1", "b": b"2"})
    with pytest.raises(ManifestError, match="written twice"):
        resolve(load_manifest(m))


@pytest.mark.parametrize("bad, msg", [
    ({"files": []}, "any files"),
    ({"files": {}}, "must be a list"),
    ({"files": [{"source": "a"}]}, "'dest'"),
    ({"files": [{"source": "a", "dest": "relative/path"}]}, "absolute"),
    ({"files": [{"source": "a", "dest": "/a", "optinal": True}]}, "unknown key"),
    ({"files": [{"source": "a", "dest": "/a"}], "kernel_params": ["two words"]}, "single word"),
])
def test_bad_manifests(tmp_path, bad, msg):
    m = write_project(tmp_path, bad, {"a": b"1"})
    with pytest.raises(ManifestError, match=msg):
        resolve(load_manifest(m))


def test_invalid_json_reports_position(tmp_path):
    (tmp_path / "firmware.json").write_text('{"files": [ }')
    with pytest.raises(ManifestError, match="line 1"):
        load_manifest(tmp_path)


def test_os_target_files_wait_in_the_payload_folder(tmp_path):
    m = write_project(tmp_path, {"files": [
        {"source": "99.rules", "dest": "/etc/udev/rules.d/", "target": "os"},
        {"source": "overlay", "dest": "/", "target": "os"},
        {"source": "fw.bin", "dest": "/firmware/"}]},
        {"99.rules": b"r", "overlay/usr/local/bin/tool": b"#!/bin/sh\n", "fw.bin": b"f"})
    plan = resolve(load_manifest(m))
    by_path = {i.iso_path: i for i in plan.files}
    assert by_path["/firmwarewriter/root/etc/udev/rules.d/99.rules"].os_path == "/etc/udev/rules.d/99.rules"
    tool = by_path["/firmwarewriter/root/usr/local/bin/tool"]
    assert tool.os_path == "/usr/local/bin/tool" and tool.executable
    assert by_path["/firmware/fw.bin"].os_path is None


def test_firmwarewriter_folder_is_reserved(tmp_path):
    m = write_project(tmp_path, {"files": [{"source": "a", "dest": "/firmwarewriter/a"}]}, {"a": b"1"})
    with pytest.raises(ManifestError, match="reserved"):
        load_manifest(m)


@pytest.mark.parametrize("section, msg", [
    ({"os": {"hostname": "bad_name!"}}, "hostname"),
    ({"os": {"timezone": "Europe Berlin"}}, "timezone"),
    ({"os": {"copy_to_ram": "yes"}}, "true or false"),
    ({"os": {"colour": "blue"}}, "unknown key"),
    ({"boot": {"timeout": -1}}, "between 0 and 600"),
    ({"boot": {"timeout": "5"}}, "whole number"),
])
def test_bad_settings(tmp_path, section, msg):
    m = write_project(tmp_path, {"files": [{"source": "a", "dest": "/a"}], **section}, {"a": b"1"})
    with pytest.raises(ManifestError, match=msg):
        load_manifest(m)


def test_save_round_trip_keeps_everything(tmp_path):
    original = {
        "name": "Board", "version": "1.2", "my_tool_config": {"keep": [1, 2]},
        "files": [{"source": "a", "dest": "/firmware/", "optional": True, "exclude": ["*.o"]},
                  {"source": "b", "dest": "/etc/b", "target": "os", "executable": False}],
        "kernel_params": ["quiet"],
        "boot": {"menu_title": "Flash me", "timeout": 0},
        "os": {"hostname": "box", "autorun": "/firmware/run.sh", "copy_to_ram": True},
    }
    m_path = write_project(tmp_path, original, {"a": b"1", "b": b"2"})
    m = load_manifest(m_path)
    save_manifest(m)
    text = m_path.read_text()
    assert json.loads(text) == original
    assert '    {"source": "a", "dest": "/firmware/", "optional": true, "exclude": ["*.o"]},' in text


def test_scan_for_firmware(tmp_path):
    for rel in ("build/app.bin", "build/app.elf", "other/app.bin", "src/main.c", "tools/flash.sh",
                ".git/x.bin", "node_modules/y.hex"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(b"x")
    entries = {e.source: e.dest for e in scan_for_firmware(tmp_path)}
    assert entries == {
        "build/app.bin": "/firmware/build/app.bin",      # same name twice: keep the folders
        "other/app.bin": "/firmware/other/app.bin",
        "build/app.elf": "/firmware/app.elf",
        "tools": "/firmware/tools",
    }

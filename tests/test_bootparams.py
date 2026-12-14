from firmwarewriter.bootparams import config_kind, patch_boot_config, patch_boot_menus, patch_config
from tests.isofactory import GRUB_CFG, ISOLINUX_CFG


def test_grub_linux_lines_get_params():
    text, count, kind = patch_config(GRUB_CFG.decode(), ["firmware_class.path=/cdrom/fw", "quiet"])
    assert kind == "grub" and count == 2
    for line in text.splitlines():
        if line.strip().startswith("linux"):
            assert line.endswith("firmware_class.path=/cdrom/fw ---")   # before the installer's ---
            assert line.split().count("quiet") == 1          # not duplicated
    assert "\tinitrd\t/casper/initrd" in text                 # untouched


def test_grub_existing_key_is_replaced_and_patch_is_idempotent():
    cfg = "menuentry x {\n  linux /vmlinuz root=/dev/sda1 loglevel=3\n}\n"
    once, count, _ = patch_config(cfg, ["loglevel=7"])
    assert count == 1 and "loglevel=7" in once and "loglevel=3" not in once
    twice, count2, _ = patch_config(once, ["loglevel=7"])
    assert count2 == 0 and twice == once


def test_syslinux_only_linux_entries_are_patched():
    text, count, kind = patch_config(ISOLINUX_CFG.decode(), ["fw=1"])
    assert kind == "syslinux" and count == 1
    lines = text.splitlines()
    assert "  append initrd=/casper/initrd boot=casper quiet fw=1 ---" in lines
    assert "  append -" in lines          # memtest untouched
    assert "  append hd0" in lines        # chain.c32 untouched


def test_crlf_line_endings_survive():
    cfg = "menuentry x {\r\n  linux /vmlinuz quiet\r\n}\r\n"
    text, count, _ = patch_config(cfg, ["a=b"])
    assert count == 1 and "  linux /vmlinuz quiet a=b\r\n" in text


def test_unrelated_cfg_is_ignored():
    assert patch_config("set color=red\n", ["a=b"])[1:] == (0, "")


def test_grub_timeout_and_title():
    text, changes, kind = patch_boot_config(GRUB_CFG.decode(), timeout=0, title="Flash it's board")
    assert kind == "grub" and changes == ["timeout 0s", "menu title"]
    assert text.startswith("set timeout=0\n")
    assert "menuentry 'Flash it'\\''s board' {" in text
    assert 'menuentry "Safe graphics" {' in text            # only the default entry is renamed
    added, _, _ = patch_boot_config("set timeout=10\nmenuentry 'x' {\n linux /k\n}\n", timeout=3)
    assert added.startswith("set timeout=3\n") and added.count("timeout") == 1


def test_syslinux_timeout_and_title():
    text, changes, _ = patch_boot_config(ISOLINUX_CFG.decode(), timeout=0, title="Flasher")
    assert changes == ["timeout 0s", "menu title"]
    assert text.startswith("timeout 1\n")                    # 0 would mean "wait forever"
    assert "  menu label Flasher" in text and "^Memory test" in text


def test_syslinux_menu_default_wins():
    cfg = ("label a\n  menu label A\n  kernel /k\nlabel b\n  menu label B\n  menu default\n"
           "  kernel /k\n")
    text, _, _ = patch_boot_config(cfg, title="New")
    assert "menu label A" in text and "menu label New" in text


def test_memtest_is_left_alone():
    cfg = "menuentry 'Test memory' {\n  linux16 /boot/memtest86+x64.bin\n}\nmenuentry 'L' {\n  linux /vmlinuz quiet\n}\n"
    text, count, _ = patch_config(cfg, ["init=/x"])
    assert count == 1 and "memtest86+x64.bin\n" in text and "quiet init=/x" in text


# A trimmed-down copy of how Debian's live ISO splits its menus over many files.
DEBIAN_LIKE = {
    "/isolinux/isolinux.cfg": "include menu.cfg\ndefault vesamenu.c32\nprompt 0\ntimeout 0\n",
    "/isolinux/menu.cfg": ("menu title Boot menu\ninclude stdmenu.cfg\ninclude live.cfg\ninclude install.cfg\n"
                           "menu begin utilities\n\tmenu label ^Utilities\n\tlabel mainmenu\n\t\tmenu label ^Back..\n"
                           "\t\tmenu exit\n\tinclude utilities.cfg\nmenu end\n"),
    "/isolinux/stdmenu.cfg": "menu background splash.png\nmenu timeoutrow 16\n",
    "/isolinux/live.cfg": ("label live-amd64\n\tmenu label ^Live system (amd64)\n\tmenu default\n\tlinux /live/vmlinuz\n"
                           "\tinitrd /live/initrd.img\n\tappend boot=live components quiet splash\n"),
    "/isolinux/install.cfg": ("label installstart\n\tmenu label Start ^installer\n\tlinux /install/gtk/vmlinuz\n"
                              "\tinitrd /install/gtk/initrd.gz\n\tappend vga=788  --- quiet\n"),
    "/isolinux/utilities.cfg": "label hdt\n\tmenu label ^Hardware Detection Tool (HDT)\n\tcom32 hdt.c32\n",
    "/boot/grub/grub.cfg": ("source /boot/grub/config.cfg\n"
                            "menuentry \"Live system (amd64)\" --hotkey=l {\n"
                            "\tlinux\t/live/vmlinuz-6 boot=live components quiet splash findiso=${iso_path}\n}\n"
                            "# linux /install/vmlinuz commented out\n"
                            "source\t/boot/grub/install_start.cfg\n"
                            "submenu 'Utilities...' {\n\tmenuentry \"Verify\" {\n"
                            "\t\tlinux\t/live/vmlinuz-6 boot=live verify-checksums\n\t}\n}\n"),
    "/boot/grub/config.cfg": "set default=0\nset timeout=5\n",
    "/boot/grub/install_start.cfg": ("menuentry 'Start installer' --hotkey=i {\n"
                                     "\tlinux\t/install/gtk/vmlinuz vga=788  --- quiet\n}\n"),
    "/boot/grub/x86_64-efi/grub.cfg": "insmod part_gpt\nsource /boot/grub/grub.cfg\n",
}


def test_menus_split_over_many_files():
    out = patch_boot_menus(DEBIAN_LIKE, ["console=ttyS0"], live_params=["init=/x"], live_kernel_dir="/live/",
                           timeout=2, title="Flasher")
    assert set(out) == {"/isolinux/isolinux.cfg", "/isolinux/live.cfg", "/isolinux/install.cfg",
                        "/boot/grub/grub.cfg", "/boot/grub/install_start.cfg"}
    # timeout: only the top-level menus (Debian's isolinux.cfg has no entries of its own)
    assert out["/isolinux/isolinux.cfg"][1] == ["timeout 2s"] and "timeout 20\n" in out["/isolinux/isolinux.cfg"][0]
    grub = out["/boot/grub/grub.cfg"][0]
    assert grub.endswith("set timeout=2\n")          # after config.cfg's "set timeout=5", so it wins
    # title: only the default entry
    assert "menu label Flasher" in out["/isolinux/live.cfg"][0]
    assert "Start ^installer" in out["/isolinux/install.cfg"][0]
    assert "menuentry 'Flasher' --hotkey=l {" in grub and 'menuentry "Verify" {' in grub
    # live settings only reach the live system's entries; the user's params reach every Linux entry
    assert "quiet splash init=/x console=ttyS0\n" in out["/isolinux/live.cfg"][0]
    assert "append vga=788 console=ttyS0 --- quiet" in out["/isolinux/install.cfg"][0]
    assert "init=" not in out["/boot/grub/install_start.cfg"][0]
    assert grub.count("init=/x console=ttyS0") == 2  # the live entry and the one in the submenu
    assert "# linux /install/vmlinuz commented out" in grub


def test_casper_entries_without_a_kernel_line():
    cfg = "label live\n  append initrd=/casper/initrd boot=casper ---\nlabel other\n  append initrd=/install/initrd.gz\n"
    out = patch_boot_menus({"/isolinux/txt.cfg": cfg}, live_params=["init=/x"], live_kernel_dir="/casper")
    text = out["/isolinux/txt.cfg"][0]
    assert "boot=casper init=/x ---" in text and "initrd=/install/initrd.gz\n" in text


def test_config_kind_uses_the_path():
    assert config_kind("include menu.cfg\ndefault vesamenu.c32\n", "/isolinux/isolinux.cfg") == "syslinux"
    assert config_kind("set default=0\n", "/boot/grub/config.cfg") == "grub"
    assert config_kind("set color=red\n") == ""

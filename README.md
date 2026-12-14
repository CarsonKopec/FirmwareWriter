# FirmwareWriter

FirmwareWriter puts your project's firmware into a bootable ISO. You pick a base ISO (for example an Ubuntu or Debian live ISO) and choose which files go where. You can also set up the live system: hostname, time zone, language, a command that runs at boot, and files placed right inside the OS (driver firmware, udev rules, tools). Write the result to a USB stick, boot the hardware, and your firmware is ready to use.

```
your-project/                         base ISO (e.g. Ubuntu live)
├── firmware.json  ──────┐                    │
├── build/board.bin      ├──► FirmwareWriter ◄┘
├── udev/99-board.rules  │          │
└── tools/flash.sh  ─────┘          ▼
              new bootable ISO: /firmware/... on the ISO,
              /etc/udev/rules.d/... inside the live OS, flash.sh runs at boot
```

## Quick start

```powershell
pip install -r requirements.txt
python -m firmwarewriter
```

The window has three tabs:

1. **Files.** Click **New project…** and pick your project folder. FirmwareWriter finds firmware-looking files (`.bin`, `.hex`, `.elf`, `.uf2`, `.fw`, …) and a `tools/` folder, and offers to add them. Use **Add files…** / **Add folder…** for more, and double-click a row to change where it goes. The bottom half shows exactly what will end up on the ISO and in the live OS.
2. **Live OS settings.** Set the boot menu title and wait time, hostname, time zone, language, keyboard, a command to run at boot, and startup options.
3. **Build.** Pick the base ISO (recent ones are remembered) and click **Build ISO**.

**Save** (Ctrl+S) writes everything to `firmware.json` in your project, so the next build, or the command line, uses the same setup.

Prefer the command line?

```powershell
python -m firmwarewriter init path\to\project          # write a starter firmware.json
python -m firmwarewriter check -m path\to\project      # see what it resolves to
python -m firmwarewriter build -m path\to\project -i ubuntu-24.04-desktop-amd64.iso
```

## Two places a file can go

| `"target"` | Where it ends up | Use it for |
|---|---|---|
| `"iso"` (default) | On the ISO itself, e.g. `/firmware/board.bin`. When live OS features are used, the folder also shows up at the same path in the running system (`/firmware/board.bin`). | Firmware images, flashing tools, docs |
| `"os"` | Inside the running live system, e.g. `/lib/firmware/…`, `/etc/udev/rules.d/…`, `/usr/local/bin/…`, installed at boot | Driver firmware the kernel loads, udev rules, systemd units, config files |

A folder with `"dest": "/"` and `"target": "os"` works as an overlay: its whole tree is laid over the live system's root.

## The manifest: `firmware.json`

The app writes this file for you, but it's plain JSON you can also edit by hand:

```json
{
  "name": "Demo Board",
  "files": [
    {"source": "build/demo-board-v1.2.bin", "dest": "/firmware/demo-board.bin"},
    {"source": "build/blobs/*.fw", "dest": "/lib/firmware/demo/", "target": "os"},
    {"source": "udev/99-demo-board.rules", "dest": "/etc/udev/rules.d/", "target": "os"},
    {"source": "tools", "dest": "/firmware/tools", "exclude": ["*.tmp", "__pycache__"]},
    {"source": "release-notes.txt", "dest": "/firmware/", "optional": true}
  ],
  "boot": {
    "menu_title": "Demo Board Flasher",
    "timeout": 5
  },
  "os": {
    "hostname": "demo-flasher",
    "autorun": "/firmware/tools/flash-board.sh",
    "skip_media_check": true
  }
}
```

**`files`** entries:

| Key | Meaning |
|---|---|
| `source` | File, folder or glob (`*.fw`, `**/*.bin`), relative to the folder `firmware.json` is in. |
| `dest` | Absolute path. A trailing `/` means "into this folder". Folders are copied recursively. |
| `target` | `"iso"` (default) or `"os"`; see above. |
| `optional` | `true`: if the source is missing, skip it with a warning instead of failing. |
| `executable` | Force the executable bit on or off. By default, scripts with a `#!` line and Linux (ELF) binaries are made executable. |
| `exclude` | Patterns to leave out when copying a folder, e.g. `["*.o", ".git"]`. |

**`boot`**: `menu_title` renames the default boot menu entry. `timeout` is how many seconds the menu waits (0 = boot straight away).

**`os`**:

| Key | Example | What it does |
|---|---|---|
| `hostname` | `"flasher-01"` | The machine's name |
| `timezone` | `"Europe/Berlin"` | System time zone |
| `locale` | `"de_DE.UTF-8"` | Language |
| `keyboard` | `"de"` | Keyboard layout |
| `autorun` | `"/firmware/tools/flash.sh /dev/ttyUSB0"` | Shell command run as root once the system is up. Output: `journalctl -u firmwarewriter-autorun`. `$FIRMWARE_MEDIUM` is where the ISO is mounted. |
| `copy_to_ram` | `true` | Load the whole system into RAM, so the USB stick can be unplugged after boot |
| `skip_media_check` | `true` | Skip Ubuntu's "checking disk" step at startup |
| `skip_eject_prompt` | `true` | Don't stop at "Please remove the installation medium, then press ENTER" when shutting down, so an autorun script can power the machine off by itself. Ubuntu and Debian ask this when started from a CD/DVD (or a VM's virtual one) |

**`kernel_params`**: extra kernel parameters for every Linux boot entry.

Unknown top-level keys are kept when the app saves the file, so the manifest can live inside a bigger project config.

## How the live OS settings work

A live ISO's operating system is a compressed, read-only image, and rebuilding it would need Linux tools and root access. FirmwareWriter leaves that image alone:

- Settings the live system understands as **boot parameters** (language, keyboard, copy to RAM, …) are added to the boot menu.
- Everything else is done by a small script, `/firmwarewriter/init`, which the boot menu starts just before the system's normal startup (via `init=`). It copies the `"os"` files into place and makes `/firmware` point to the ISO. It also sets the hostname and time zone, and enables the autorun service. Then it hands over to the normal startup. If anything in it fails, the system still boots normally. Its log is at `/run/firmwarewriter/init.log`.

Support depends on the base ISO. The Live OS tab tells you what it detected:

| Live system | Examples | Live OS settings |
|---|---|---|
| casper | Ubuntu, Kubuntu, Mint, Pop!_OS, Zorin | supported |
| live-boot | Debian live, Kali | supported |
| dracut | Fedora, RHEL/Alma/Rocky live | experimental |
| archiso | Arch | experimental |
| anything else | Alpine, Windows, … | not available: only ISO files, boot menu and kernel parameters |

**Tested:** Ubuntu 26.04.1 live server and Debian 13.8 live (standard), each booted in QEMU with BIOS and UEFI, as a CD and as a USB stick. Every boot applied all of the settings: hostname, time zone, language, keyboard, the files inside the OS, the `/firmware` link and autorun. Ubuntu's boot-time disk check and Debian's `verify-checksums` both pass on the modified ISOs. Fedora and Arch haven't been boot-tested yet.

Drivers that load very early in boot (before the live system's normal startup) can't see `"os"` files yet. Everything loaded later can, which covers almost all USB and Wi-Fi hardware.

## ISO writers

| Writer | Needs | Keeps |
|---|---|---|
| `pycdlib` | nothing (Python package) | BIOS and UEFI boot, so it boots in VMs, from CD, and from Ventoy or Rufus (ISO mode). It drops GRUB/xorriso hybrid MBR/GPT tables, so a raw `dd` copy to USB may not boot. |
| `xorriso` | `xorriso` installed | Everything: it replays the original boot setup, including the hybrid MBR/GPT and an appended EFI partition. Raw USB writing (`dd`, Rufus DD mode, balenaEtcher) works. |

**Automatic** (the default) picks xorriso when the base ISO has a hybrid USB boot sector that pycdlib can't keep, and pycdlib otherwise. If xorriso is needed but missing, it builds with pycdlib and warns you.

Installing xorriso:

- **Windows, MSYS2:** `pacman -S xorriso`. It's found automatically in `C:\msys64`.
- **Windows, WSL:** `sudo apt install xorriso` inside your distro. It's found automatically; pick a distro with `--wsl-distro`.
- **Linux:** `sudo apt install xorriso` / `sudo dnf install xorriso`. **macOS:** `brew install xorriso`.

## Command line

```
python -m firmwarewriter                      open the window
python -m firmwarewriter init [folder]        write a starter firmware.json (--name, --force)
python -m firmwarewriter check -m <project>   validate the manifest and list the files
python -m firmwarewriter info <base.iso>      live system type, filesystems, boot setup, boot menus
python -m firmwarewriter build -m <project> -i <base.iso> [options]
  -o, --output FILE        output ISO (default: <iso name>-<project name>.iso in the project folder)
  -b, --backend MODE       auto | pycdlib | xorriso
  -k, --kernel-param P     extra kernel parameter (repeatable)
  -f, --force              overwrite the output file
  -n, --dry-run            show the plan, write nothing
      --wsl-distro NAME    run xorriso in this WSL distro
```

## Good to know

- The base ISO is never modified. The new ISO is written to `<output>.partial` and renamed only when it's complete.
- The volume label is kept on purpose: Fedora, Arch and others find their boot medium by its label.
- Only text files are changed on the ISO (boot menus and checksum lists). Bootloaders and kernels are never touched.
- Boot menus are edited as a set, even when they're split over many files (Debian uses 13). The title and timeout change only the top-level menu and its default entry. The live OS settings go only into entries that start the live system, not into a separate installer. Your own `kernel_params` go into every Linux entry.
- Kernel parameters go in front of the `---` in Ubuntu/Debian boot entries, so installing the OS from the stick doesn't carry them over.
- The ISO's checksum lists (`md5sum.txt`, `sha256sum.txt`, …) are updated for every file added or changed, so Ubuntu's boot-time disk check and Debian's `verify-checksums` still pass.
- If the base ISO already has a folder you add to, your files go in next to its own. For example, Debian keeps driver packages in `/firmware`.
- Files are added to every filesystem tree in the ISO (ISO9660, Rock Ridge, Joliet, UDF), so they show up with their full names on Linux and Windows.

## Tests

```powershell
pip install pytest
python -m pytest
```

The tests build small Linux-style ISOs themselves, so nothing is downloaded. The xorriso tests run when xorriso is installed. The boot-script test needs a POSIX shell, so on Windows it runs in WSL.

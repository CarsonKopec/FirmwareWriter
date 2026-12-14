"""``pi console``: log in to a Raspberry Pi Zero over a USB cable, from Windows.

A card written with the USB console on (the default) makes the Pi's port marked USB a serial port
for the computer at the other end of the cable. Windows 10 and later see it as a "USB Serial
Device" (a COM port) with no driver to install. This finds that port and connects this window to
it: the Pi's login prompt, then a shell, as over SSH. Ctrl+] ends it. When the Pi restarts, it
waits for it to come back.

The terminal itself is a PowerShell script (.NET's SerialPort does the serial side), so it can
also be saved and used on a PC without FirmwareWriter:  pi console --save pi-console.ps1
"""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import __version__
from .pi_os import PiError

SCRIPT = r'''# FirmwareWriter {VERSION}: log in to a Raspberry Pi Zero over a USB cable
#
# 1. Plug a USB cable that carries data (some cables only charge) into the Pi's port marked USB,
#    the one next to its HDMI port (not PWR IN), and into this computer.
# 2. Run:  python -m firmwarewriter pi console
#    (or right-click this file, if it was saved with --save, and choose "Run with PowerShell").
# 3. Log in with the username and password chosen when the card was written.
#
# It finds the Pi's serial port by itself (or give it one:  -Port COM5). Ctrl+] or closing the
# window ends it. PuTTY works too: Serial, the COM port named "USB Serial Device", speed 115200.
param([string]$Port)

$ErrorActionPreference = 'Stop'
try { $Host.UI.RawUI.WindowTitle = 'Pi USB console' } catch { }

# Let this window understand the Pi's colours and cursor moves (Windows 10 and later).
try {
    Add-Type -Namespace FirmwareWriter -Name Win -MemberDefinition @'
[DllImport("kernel32.dll")] public static extern IntPtr GetStdHandle(int handle);
[DllImport("kernel32.dll")] public static extern bool GetConsoleMode(IntPtr handle, out uint mode);
[DllImport("kernel32.dll")] public static extern bool SetConsoleMode(IntPtr handle, uint mode);
'@
    $stdout = [FirmwareWriter.Win]::GetStdHandle(-11)
    $mode = [uint32]0
    if ([FirmwareWriter.Win]::GetConsoleMode($stdout, [ref]$mode)) { [void][FirmwareWriter.Win]::SetConsoleMode($stdout, $mode -bor 4) }
    [Console]::OutputEncoding = [Text.Encoding]::UTF8
} catch { }

$esc = [char]27
$keys = @{
    UpArrow = "$esc[A"; DownArrow = "$esc[B"; RightArrow = "$esc[C"; LeftArrow = "$esc[D"
    Home = "$esc[H"; End = "$esc[F"; Insert = "$esc[2~"; Delete = "$esc[3~"; PageUp = "$esc[5~"; PageDown = "$esc[6~"
    F1 = "${esc}OP"; F2 = "${esc}OQ"; F3 = "${esc}OR"; F4 = "${esc}OS"; F5 = "$esc[15~"; F6 = "$esc[17~"
    F7 = "$esc[18~"; F8 = "$esc[19~"; F9 = "$esc[20~"; F10 = "$esc[21~"; F11 = "$esc[23~"; F12 = "$esc[24~"
    Escape = "$esc"; Enter = "`r"; Tab = "`t"; Backspace = [string][char]127
}

function Find-Pi {
    # A Pi's USB console shows up as a "USB Serial Device" with the Linux serial gadget's id, 0525:A4A7.
    if ($Port) { return @($Port) }
    @(Get-CimInstance Win32_PnPEntity -Filter "PNPClass = 'Ports'" -ErrorAction SilentlyContinue | ForEach-Object {
        if ($_.PNPDeviceID -like 'USB\VID_0525&PID_A4A7*' -and $_.Name -match '\((COM\d+)\)') { $Matches[1] }
    })
}

function Open-Pi {
    $said = ''
    while ($true) {
        $found = @(Find-Pi)
        if ($found.Count) {
            $name = $found[0]
            try {
                $p = New-Object System.IO.Ports.SerialPort $name, 115200
                $p.DtrEnable = $true
                $p.RtsEnable = $true
                $p.Encoding = [Text.Encoding]::UTF8
                $p.Open()
                $also = if ($found.Count -gt 1) { " (more Pis on $(($found | Select-Object -Skip 1) -join ', '): run it again with -Port to pick one)" } else { '' }
                Write-Host "Connected to the Pi on $name$also. Ctrl+] closes this." -ForegroundColor Green
                $p.Write("`r")  # so it shows its login prompt (or a new shell prompt)
                return $p
            } catch {
                $e = $_.Exception
                if ($e.InnerException) { $e = $e.InnerException }
                $why = "Couldn't open $name. $($e.Message) If PuTTY or another console has it open, close that one."
            }
        } else {
            $why = "Looking for the Pi... Plug a USB cable that carries data into the Pi's port marked USB (next to its HDMI port) and into this computer. After the Pi starts, its console takes about a minute to appear (a few minutes the very first time)."
        }
        if ($why -ne $said) { Write-Host $why -ForegroundColor Yellow; $said = $why }
        while ([Console]::KeyAvailable) {
            $k = [Console]::ReadKey($true)
            if ($k.KeyChar -eq [char]29 -or $k.KeyChar -eq [char]3) { return $null }
        }
        Start-Sleep -Milliseconds 700
    }
}

try {
    try { [Console]::TreatControlCAsInput = $true } catch { }  # Ctrl+C goes to the Pi
    while ($true) {
        $p = Open-Pi
        if (-not $p) { break }
        try {
            while ($true) {
                $busy = $false
                if ($p.BytesToRead -gt 0) { [Console]::Write($p.ReadExisting()); $busy = $true }
                while ([Console]::KeyAvailable) {
                    $k = [Console]::ReadKey($true)
                    if ($k.KeyChar -eq [char]29) { return }  # Ctrl+]
                    $send = $keys[[string]$k.Key]
                    if (-not $send -and $k.KeyChar -ne [char]0) { $send = [string]$k.KeyChar }
                    if ($send) { $p.Write($send); $busy = $true }
                }
                if (-not $busy) { Start-Sleep -Milliseconds 10 }
            }
        } catch {
            Write-Host ''
            Write-Host 'The Pi went away (it restarted, or the cable came out). Waiting for it to come back...' -ForegroundColor Yellow
        } finally {
            try { $p.Dispose() } catch { }
        }
    }
} catch {
    Write-Host $_ -ForegroundColor Red
    Read-Host 'Press Enter to close'
} finally {
    try { [Console]::TreatControlCAsInput = $false } catch { }
}
'''

ELSEWHERE = """The Pi's USB console is a serial port at 115200 baud:
  Linux:  /dev/ttyACM0  e.g.  screen /dev/ttyACM0 115200   (or picocom, minicom)
  macOS:  /dev/tty.usbmodem*  e.g.  screen /dev/tty.usbmodem* 115200
Plug a USB cable that carries data into the Pi's port marked USB (next to its HDMI port)."""


def console_script() -> str:
    return SCRIPT.replace("{VERSION}", __version__)


def powershell_command(script: Path, port: str | None) -> list[str]:
    exe = shutil.which("powershell.exe") or "powershell.exe"
    cmd = [exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)]
    return cmd + (["-Port", port] if port else [])


def cmd_pi_console(args) -> int:
    port = args.port.upper() if args.port else None
    if port and not re.fullmatch(r"COM\d{1,3}", port):
        raise PiError(f"{args.port!r} isn't a COM port (like COM5)")
    if args.save:
        target = Path(args.save)
        if target.suffix.lower() != ".ps1":
            raise PiError("--save takes a file name ending in .ps1")
        # With a byte order mark, so Windows PowerShell 5.1 reads it as UTF-8.
        target.write_text(console_script(), encoding="utf-8-sig", newline="\r\n")
        print(f"Saved {target}. Right-click it and choose \"Run with PowerShell\".")
        return 0
    if sys.platform != "win32":
        print(ELSEWHERE)
        return 0
    folder = Path(tempfile.mkdtemp(prefix="firmwarewriter-"))
    script = folder / "pi-console.ps1"
    script.write_text(console_script(), encoding="utf-8-sig", newline="\r\n")
    try:
        return subprocess.call(powershell_command(script, port))
    except KeyboardInterrupt:
        return 130
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def add_console_parser(pisub) -> None:
    c = pisub.add_parser("console", help="log in to a Pi Zero over a USB cable (its USB console)",
                         description="Log in to a Raspberry Pi Zero over a USB cable plugged into its port "
                                     "marked USB, like SSH but with no network. The card needs the USB "
                                     "console, which pi write turns on unless given --no-usb-console.")
    c.add_argument("--port", help="the COM port, e.g. COM5 (default: found by itself)")
    c.add_argument("--save", metavar="FILE.ps1", help="save the console script, for a PC without FirmwareWriter")
    c.set_defaults(func=cmd_pi_console)

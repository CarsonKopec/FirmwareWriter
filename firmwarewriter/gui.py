"""Tkinter front end: open or create a project, edit its files and live OS settings, build."""
from __future__ import annotations

import copy
import json
import posixpath
import queue
import re
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from .builder import build, default_output_path, prepare
from .isoinspect import IsoError, IsoInfo, inspect_iso
from .manifest import (BootSettings, FileEntry, Manifest, ManifestError, OsSettings, load_manifest,
                       new_manifest, resolve, save_manifest, scan_for_firmware, source_for,
                       validate_boot, validate_entry, validate_os)

APP = "FirmwareWriter"
ISO_DEST_PRESETS = ["/firmware/", "/firmware/tools/", "/firmware/blobs/", "/firmware/docs/"]
OS_DEST_PRESETS = ["/lib/firmware/", "/usr/local/bin/", "/etc/udev/rules.d/", "/etc/systemd/system/",
                   "/opt/firmware/", "/etc/", "/root/"]
COMMON_TIMEZONES = [
    "UTC", "Europe/London", "Europe/Dublin", "Europe/Lisbon", "Europe/Paris", "Europe/Berlin",
    "Europe/Amsterdam", "Europe/Madrid", "Europe/Rome", "Europe/Zurich", "Europe/Vienna",
    "Europe/Warsaw", "Europe/Prague", "Europe/Stockholm", "Europe/Oslo", "Europe/Helsinki",
    "Europe/Athens", "Europe/Istanbul", "America/New_York", "America/Chicago", "America/Denver",
    "America/Los_Angeles", "America/Toronto", "America/Mexico_City", "America/Sao_Paulo",
    "Asia/Dubai", "Asia/Kolkata", "Asia/Singapore", "Asia/Shanghai", "Asia/Tokyo", "Asia/Seoul",
    "Australia/Perth", "Australia/Sydney", "Pacific/Auckland", "Africa/Johannesburg"]
COMMON_LOCALES = ["en_US.UTF-8", "en_GB.UTF-8", "de_DE.UTF-8", "fr_FR.UTF-8", "es_ES.UTF-8",
                  "it_IT.UTF-8", "nl_NL.UTF-8", "pl_PL.UTF-8", "pt_BR.UTF-8", "pt_PT.UTF-8",
                  "sv_SE.UTF-8", "fi_FI.UTF-8", "ru_RU.UTF-8", "ja_JP.UTF-8", "zh_CN.UTF-8", "ko_KR.UTF-8"]
COMMON_KEYBOARDS = ["us", "gb", "de", "fr", "es", "it", "nl", "be", "ch", "at", "pl", "pt", "br",
                    "se", "no", "dk", "fi", "cz", "hu", "ru", "jp", "kr"]
_STATE_FILE = Path.home() / ".firmwarewriter" / "gui.json"


def _fmt_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 ** 2:
        return f"{n / 1024:.1f} KiB"
    if n < 1024 ** 3:
        return f"{n / 1024 ** 2:.1f} MiB"
    return f"{n / 1024 ** 3:.2f} GiB"


def _load_state() -> dict:
    try:
        data = json.loads(_STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(state: dict) -> None:
    try:
        _STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        _STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")
    except OSError:
        pass


def _timezones() -> list[str]:
    try:
        import zoneinfo
        zones = sorted(z for z in zoneinfo.available_timezones() if "/" in z or z == "UTC")
        return zones or COMMON_TIMEZONES
    except Exception:  # no tz database on this machine
        return COMMON_TIMEZONES


def default_dest_for(path: Path) -> tuple[str, str]:
    """Sensible (target, dest) for a newly added file."""
    suffix = path.suffix.lower()
    if suffix == ".rules":
        return "os", "/etc/udev/rules.d/"
    if suffix in (".service", ".timer"):
        return "os", "/etc/systemd/system/"
    return "iso", "/firmware/"


# ------------------------------------------------------------------------------
# Add / edit one file entry
# ------------------------------------------------------------------------------

class EntryDialog(tk.Toplevel):
    def __init__(self, parent: tk.Misc, project_dir: Path, entry: FileEntry | None, title: str):
        super().__init__(parent)
        self.title(title)
        self.transient(parent.winfo_toplevel())
        self.resizable(True, False)
        self.project_dir = project_dir
        self.result: FileEntry | None = None
        e = entry or FileEntry(source="", dest="/firmware/")
        self._comment = e.comment

        self.source_var = tk.StringVar(value=e.source)
        self.target_var = tk.StringVar(value=e.target)
        self.dest_var = tk.StringVar(value=e.dest)
        self.optional_var = tk.BooleanVar(value=e.optional)
        self.exec_var = tk.StringVar(value={None: "Automatic", True: "Yes", False: "No"}[e.executable])
        self.exclude_var = tk.StringVar(value=", ".join(e.exclude))

        f = ttk.Frame(self, padding=12)
        f.grid(sticky="nsew")
        self.columnconfigure(0, weight=1)
        f.columnconfigure(1, weight=1)

        ttk.Label(f, text="Source").grid(row=0, column=0, sticky="w", pady=4)
        src = ttk.Entry(f, textvariable=self.source_var, width=50)
        src.grid(row=0, column=1, sticky="ew", pady=4)
        btns = ttk.Frame(f)
        btns.grid(row=0, column=2, padx=(6, 0))
        ttk.Button(btns, text="File…", command=self._browse_file).pack(side="left")
        ttk.Button(btns, text="Folder…", command=self._browse_folder).pack(side="left", padx=(4, 0))
        ttk.Label(f, text="A file, a folder (copied with everything in it) or a pattern like build/*.bin",
                  foreground="#666").grid(row=1, column=1, columnspan=2, sticky="w")

        ttk.Label(f, text="Put it").grid(row=2, column=0, sticky="nw", pady=(10, 4))
        where = ttk.Frame(f)
        where.grid(row=2, column=1, columnspan=2, sticky="w", pady=(10, 4))
        ttk.Radiobutton(where, text="On the ISO  (e.g. /firmware/…; also visible at that path in the live system)",
                        value="iso", variable=self.target_var).pack(anchor="w")
        ttk.Radiobutton(where, text="Inside the live OS  (e.g. /lib/firmware, /etc/udev/rules.d, /usr/local/bin)",
                        value="os", variable=self.target_var).pack(anchor="w")

        ttk.Label(f, text="Destination").grid(row=3, column=0, sticky="w", pady=4)
        self.dest_box = ttk.Combobox(f, textvariable=self.dest_var)
        self.dest_box.grid(row=3, column=1, columnspan=2, sticky="ew", pady=4)
        ttk.Label(f, text="Ending with / puts it inside that folder; otherwise it's the exact new path.",
                  foreground="#666").grid(row=4, column=1, columnspan=2, sticky="w")

        opts = ttk.Frame(f)
        opts.grid(row=5, column=1, columnspan=2, sticky="w", pady=(10, 4))
        ttk.Checkbutton(opts, text="Optional (skip it if it's missing)", variable=self.optional_var).pack(side="left")
        ttk.Label(opts, text="   Executable").pack(side="left")
        ttk.Combobox(opts, textvariable=self.exec_var, values=["Automatic", "Yes", "No"],
                     state="readonly", width=10).pack(side="left", padx=(6, 0))

        ttk.Label(f, text="Leave out").grid(row=6, column=0, sticky="w", pady=4)
        ttk.Entry(f, textvariable=self.exclude_var).grid(row=6, column=1, columnspan=2, sticky="ew", pady=4)
        ttk.Label(f, text="For folders: patterns to skip, e.g.  *.o, .git, build/tmp", foreground="#666").grid(
            row=7, column=1, columnspan=2, sticky="w")

        bar = ttk.Frame(f)
        bar.grid(row=8, column=0, columnspan=3, sticky="e", pady=(14, 0))
        ttk.Button(bar, text="OK", command=self._ok).pack(side="left")
        ttk.Button(bar, text="Cancel", command=self.destroy).pack(side="left", padx=(6, 0))

        self.target_var.trace_add("write", lambda *_: self._update_presets(switched=True))
        self._update_presets(switched=False)
        self.bind("<Return>", lambda _e: self._ok())
        self.bind("<Escape>", lambda _e: self.destroy())
        top = parent.winfo_toplevel()
        self.geometry(f"+{top.winfo_rootx() + 60}+{top.winfo_rooty() + 80}")
        src.focus_set()
        try:
            self.wait_visibility()
            self.grab_set()
        except tk.TclError:
            pass

    def _browse_file(self) -> None:
        path = filedialog.askopenfilename(parent=self, initialdir=str(self.project_dir), title="Choose a file")
        if path:
            self.source_var.set(source_for(path, self.project_dir))
            if self.dest_var.get() in ISO_DEST_PRESETS + OS_DEST_PRESETS + [""]:
                target, dest = default_dest_for(Path(path))
                self.target_var.set(target)
                self.dest_var.set(dest)

    def _browse_folder(self) -> None:
        path = filedialog.askdirectory(parent=self, initialdir=str(self.project_dir), title="Choose a folder")
        if path:
            self.source_var.set(source_for(path, self.project_dir))
            if self.dest_var.get() in ISO_DEST_PRESETS + [""]:
                self.dest_var.set(f"/firmware/{Path(path).name}")

    def _update_presets(self, switched: bool) -> None:
        presets = ISO_DEST_PRESETS if self.target_var.get() == "iso" else OS_DEST_PRESETS
        other = OS_DEST_PRESETS if self.target_var.get() == "iso" else ISO_DEST_PRESETS
        self.dest_box.configure(values=presets)
        if switched and self.dest_var.get() in other:
            self.dest_var.set(presets[0])

    def _ok(self) -> None:
        exclude = [x.strip() for x in re.split(r"[,\n]", self.exclude_var.get()) if x.strip()]
        entry = FileEntry(source=self.source_var.get().strip(), dest=self.dest_var.get().strip(),
                          target=self.target_var.get(), optional=self.optional_var.get(),
                          executable={"Automatic": None, "Yes": True, "No": False}[self.exec_var.get()],
                          exclude=exclude, comment=self._comment)
        try:
            validate_entry(entry)
        except ManifestError as exc:
            messagebox.showerror(APP, str(exc), parent=self)
            return
        self.result = entry
        self.destroy()


# ------------------------------------------------------------------------------
# Main window
# ------------------------------------------------------------------------------

class App(ttk.Frame):
    def __init__(self, root: tk.Tk, manifest: str | None, iso: str | None):
        super().__init__(root, padding=(10, 8, 10, 10))
        self.root = root
        self.events: queue.Queue = queue.Queue()
        self.prefs = _load_state()
        self.manifest: Manifest | None = None
        self.dirty = False
        self.busy = False
        self.iso_info: IsoInfo | None = None
        self.auto_output = ""
        self._loading_settings = False
        self.executables: list[str] = []

        self.name_var = tk.StringVar()
        self.path_var = tk.StringVar(value="No project open")
        self.summary_var = tk.StringVar()
        self.iso_var = tk.StringVar()
        self.output_var = tk.StringVar()
        self.backend_var = tk.StringVar(value=self.prefs.get("backend", "auto"))
        self.iso_info_var = tk.StringVar(value="Pick the ISO you want to put the firmware on.")
        self.family_var = tk.StringVar(value="Pick a base ISO on the Build tab to see which settings it supports.")
        self.settings_error_var = tk.StringVar()
        self.title_var = tk.StringVar()
        self.timeout_var = tk.StringVar()
        self.kparams_var = tk.StringVar()
        self.os_vars = {k: tk.StringVar() for k in ("hostname", "timezone", "locale", "keyboard", "autorun")}
        self.ram_var = tk.BooleanVar()
        self.skipcheck_var = tk.BooleanVar()
        self.noprompt_var = tk.BooleanVar()

        self._layout()
        self.grid(sticky="nsew")
        root.columnconfigure(0, weight=1)
        root.rowconfigure(0, weight=1)
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        for key, fn in (("<Control-s>", self.save_project), ("<Control-o>", self.open_project),
                        ("<Control-n>", self.new_project)):
            root.bind(key, lambda _e, fn=fn: fn())
        self.name_var.trace_add("write", self._on_name_changed)
        for var in (self.title_var, self.timeout_var, self.kparams_var, self.ram_var,
                    self.skipcheck_var, self.noprompt_var, *self.os_vars.values()):
            var.trace_add("write", self._on_settings_changed)
        self.after(100, self._drain_events)
        self._set_project(None)

        start = manifest or (str(Path("firmware.json").resolve()) if Path("firmware.json").is_file()
                             else self.prefs.get("last_manifest"))
        if start and Path(start).exists():
            self._open_path(start, quiet=manifest is None)
        start_iso = iso or (self.prefs.get("recent_isos") or [None])[0]
        if start_iso and Path(start_iso).is_file():
            self.iso_var.set(str(Path(start_iso).resolve()))
            self.inspect_iso()

    # -- layout ---------------------------------------------------------------

    def _layout(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        head = ttk.Frame(self)
        head.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        head.columnconfigure(5, weight=1)
        ttk.Button(head, text="New project…", command=self.new_project).grid(row=0, column=0)
        ttk.Button(head, text="Open…", command=self.open_project).grid(row=0, column=1, padx=(6, 0))
        self.save_btn = ttk.Button(head, text="Save", command=self.save_project)
        self.save_btn.grid(row=0, column=2, padx=(6, 16))
        ttk.Label(head, text="Project name").grid(row=0, column=3, padx=(0, 6))
        self.name_entry = ttk.Entry(head, textvariable=self.name_var, width=28)
        self.name_entry.grid(row=0, column=4, sticky="w")
        ttk.Label(head, textvariable=self.path_var, foreground="#666").grid(row=0, column=5, sticky="w", padx=(12, 0))

        self.tabs = ttk.Notebook(self)
        self.tabs.grid(row=1, column=0, sticky="nsew")
        self.files_tab = ttk.Frame(self.tabs, padding=10)
        self.os_tab = ttk.Frame(self.tabs, padding=10)
        self.build_tab = ttk.Frame(self.tabs, padding=10)
        self.tabs.add(self.files_tab, text="  1. Files  ")
        self.tabs.add(self.os_tab, text="  2. Live OS settings  ")
        self.tabs.add(self.build_tab, text="  3. Build  ")
        self._layout_files()
        self._layout_os()
        self._layout_build()

    def _layout_files(self) -> None:
        t = self.files_tab
        t.columnconfigure(0, weight=1)
        t.rowconfigure(1, weight=2)
        t.rowconfigure(3, weight=3)
        ttk.Label(t, text="What to put on the ISO. Double-click a row to change where it goes.").grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 6))

        box = ttk.Frame(t)
        box.grid(row=1, column=0, sticky="nsew")
        box.columnconfigure(0, weight=1)
        box.rowconfigure(0, weight=1)
        self.entries = ttk.Treeview(box, columns=("where", "source", "dest", "options"), show="headings",
                                    height=7, selectmode="extended")
        for col, text, width in (("where", "Where", 80), ("source", "Source in project", 260),
                                 ("dest", "Goes to", 260), ("options", "Options", 200)):
            self.entries.heading(col, text=text)
            self.entries.column(col, width=width, stretch=col != "where")
        self.entries.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(box, orient="vertical", command=self.entries.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.entries.configure(yscrollcommand=sb.set)
        self.entries.bind("<Double-1>", lambda _e: self.edit_entry())
        self.entries.bind("<Delete>", lambda _e: self.remove_entries())

        side = ttk.Frame(t)
        side.grid(row=1, column=1, sticky="n", padx=(8, 0))
        self.file_buttons = []
        for text, cmd in (("Add files…", self.add_files), ("Add folder…", self.add_folder),
                          ("Add custom…", self.add_custom), ("Edit…", self.edit_entry),
                          ("Remove", self.remove_entries), ("Move up", lambda: self.move_entry(-1)),
                          ("Move down", lambda: self.move_entry(1))):
            b = ttk.Button(side, text=text, command=cmd, width=13)
            b.pack(fill="x", pady=2)
            self.file_buttons.append(b)

        ttk.Label(t, text="Result: what will be on the ISO and in the live system").grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(12, 4))
        res = ttk.Frame(t)
        res.grid(row=3, column=0, columnspan=2, sticky="nsew")
        res.columnconfigure(0, weight=1)
        res.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(res, columns=("size", "source"), height=8)
        self.tree.heading("#0", text="Path")
        self.tree.heading("size", text="Size")
        self.tree.heading("source", text="From")
        self.tree.column("#0", width=330)
        self.tree.column("size", width=90, anchor="e", stretch=False)
        self.tree.column("source", width=380)
        self.tree.grid(row=0, column=0, sticky="nsew")
        sb2 = ttk.Scrollbar(res, orient="vertical", command=self.tree.yview)
        sb2.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=sb2.set)
        self.summary_label = ttk.Label(t, textvariable=self.summary_var)
        self.summary_label.grid(row=4, column=0, columnspan=2, sticky="w", pady=(4, 0))

    def _layout_os(self) -> None:
        t = self.os_tab
        t.columnconfigure(0, weight=1)
        ttk.Label(t, textvariable=self.family_var, foreground="#1a5fb4").grid(row=0, column=0, sticky="w", pady=(0, 8))

        def section(row: int, title: str) -> ttk.LabelFrame:
            lf = ttk.LabelFrame(t, text=title, padding=8)
            lf.grid(row=row, column=0, sticky="ew", pady=4)
            lf.columnconfigure(1, weight=1)
            return lf

        def field(parent, row, label, widget, hint=""):
            ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=(0, 10), pady=3)
            widget.grid(row=row, column=1, sticky="ew", pady=3)
            if hint:
                ttk.Label(parent, text=hint, foreground="#666").grid(row=row, column=2, sticky="w", padx=(10, 0))

        boot = section(1, "Boot menu")
        field(boot, 0, "Menu title", ttk.Entry(boot, textvariable=self.title_var),
              "renames the default entry, e.g. \"My board flasher\"")
        field(boot, 1, "Wait at menu", ttk.Spinbox(boot, from_=0, to=600, textvariable=self.timeout_var, width=8),
              "seconds (0 = boot straight away, empty = keep the ISO's)")

        system = section(2, "System")
        field(system, 0, "Hostname", ttk.Entry(system, textvariable=self.os_vars["hostname"]), "e.g. flasher-01")
        field(system, 1, "Time zone", ttk.Combobox(system, textvariable=self.os_vars["timezone"], values=_timezones()))
        field(system, 2, "Language", ttk.Combobox(system, textvariable=self.os_vars["locale"], values=COMMON_LOCALES))
        field(system, 3, "Keyboard", ttk.Combobox(system, textvariable=self.os_vars["keyboard"], values=COMMON_KEYBOARDS))

        run = section(3, "Run at boot")
        cmd_row = ttk.Frame(run)
        cmd_row.columnconfigure(0, weight=1)
        ttk.Entry(cmd_row, textvariable=self.os_vars["autorun"]).grid(row=0, column=0, sticky="ew")
        self.pick_btn = ttk.Menubutton(cmd_row, text="Pick a file")
        self.pick_menu = tk.Menu(self.pick_btn, tearoff=False, postcommand=self._fill_pick_menu)
        self.pick_btn["menu"] = self.pick_menu
        self.pick_btn.grid(row=0, column=1, padx=(6, 0))
        field(run, 0, "Command", cmd_row)
        ttk.Label(run, text="Runs as root once the system is up, e.g.  /firmware/tools/flash.sh /dev/ttyUSB0\n"
                            "See its output on the booted system with:  journalctl -u firmwarewriter-autorun",
                  foreground="#666").grid(row=1, column=1, columnspan=2, sticky="w")

        start = section(4, "Startup and shutdown")
        ttk.Checkbutton(start, text="Copy the whole system into RAM (the USB stick can be unplugged after boot)",
                        variable=self.ram_var).grid(row=0, column=0, columnspan=3, sticky="w")
        ttk.Checkbutton(start, text="Skip the disk check at startup (Ubuntu)",
                        variable=self.skipcheck_var).grid(row=1, column=0, columnspan=3, sticky="w")
        ttk.Checkbutton(start, text="Don't wait for \"remove the medium, then press ENTER\" when shutting down "
                                    "(lets a script power off by itself)",
                        variable=self.noprompt_var).grid(row=2, column=0, columnspan=3, sticky="w")

        adv = section(5, "Advanced")
        field(adv, 0, "Kernel parameters", ttk.Entry(adv, textvariable=self.kparams_var),
              "added to every Linux boot entry")
        ttk.Label(t, textvariable=self.settings_error_var, foreground="#c01c28").grid(row=6, column=0, sticky="w", pady=(6, 0))

    def _layout_build(self) -> None:
        t = self.build_tab
        t.columnconfigure(1, weight=1)
        t.rowconfigure(6, weight=1)
        ttk.Label(t, text="Base ISO").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=3)
        self.iso_box = ttk.Combobox(t, textvariable=self.iso_var, values=self.prefs.get("recent_isos", []))
        self.iso_box.grid(row=0, column=1, sticky="ew", pady=3)
        self.iso_box.bind("<<ComboboxSelected>>", lambda _e: self.inspect_iso())
        self.iso_box.bind("<Return>", lambda _e: self.inspect_iso())
        self.iso_btn = ttk.Button(t, text="Browse…", command=self.pick_iso)
        self.iso_btn.grid(row=0, column=2, padx=(8, 0))
        ttk.Label(t, textvariable=self.iso_info_var, foreground="#555", justify="left").grid(
            row=1, column=1, columnspan=2, sticky="w", pady=(0, 6))
        ttk.Label(t, text="Output ISO").grid(row=2, column=0, sticky="w", padx=(0, 8), pady=3)
        self.output_entry = ttk.Entry(t, textvariable=self.output_var)
        self.output_entry.grid(row=2, column=1, sticky="ew", pady=3)
        self.output_btn = ttk.Button(t, text="Browse…", command=self.pick_output)
        self.output_btn.grid(row=2, column=2, padx=(8, 0))
        ttk.Label(t, text="ISO writer").grid(row=3, column=0, sticky="w", padx=(0, 8), pady=3)
        radios = ttk.Frame(t)
        radios.grid(row=3, column=1, columnspan=2, sticky="w")
        self.backend_radios = []
        for value, text in (("auto", "Automatic"), ("pycdlib", "pycdlib (built in)"),
                            ("xorriso", "xorriso (keeps USB boot)")):
            rb = ttk.Radiobutton(radios, text=text, value=value, variable=self.backend_var)
            rb.pack(side="left", padx=(0, 14))
            self.backend_radios.append(rb)

        actions = ttk.Frame(t)
        actions.grid(row=4, column=0, columnspan=3, sticky="ew", pady=(10, 4))
        actions.columnconfigure(0, weight=1)
        self.progress = ttk.Progressbar(actions, maximum=1000)
        self.progress.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        self.build_btn = ttk.Button(actions, text="Build ISO", command=self.start_build)
        self.build_btn.grid(row=0, column=1)

        ttk.Label(t, text="Log").grid(row=5, column=0, sticky="w", pady=(6, 2))
        log_box = ttk.Frame(t)
        log_box.grid(row=6, column=0, columnspan=3, sticky="nsew")
        log_box.columnconfigure(0, weight=1)
        log_box.rowconfigure(0, weight=1)
        self.log_text = tk.Text(log_box, height=10, wrap="word", state="disabled",
                                font=("Consolas", 9) if sys.platform == "win32" else ("Monospace", 9))
        self.log_text.grid(row=0, column=0, sticky="nsew")
        lsb = ttk.Scrollbar(log_box, orient="vertical", command=self.log_text.yview)
        lsb.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=lsb.set)

    # -- helpers --------------------------------------------------------------

    def log(self, text: str) -> None:
        self.log_text.configure(state="normal")
        self.log_text.insert("end", text + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _drain_events(self) -> None:
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "log":
                    self.log(payload)
                elif kind == "progress":
                    self.progress["value"] = payload * 1000
                elif kind == "iso_info":
                    self._show_iso_info(*payload)
                elif kind == "done":
                    self._build_finished(*payload)
        except queue.Empty:
            pass
        self.after(100, self._drain_events)

    def _remember(self, **changes) -> None:
        self.prefs.update(changes)
        _save_state(self.prefs)

    def _update_title(self) -> None:
        name = self.manifest.name if self.manifest else ""
        mark = " • unsaved" if self.dirty else ""
        self.root.title(f"{name}{mark} — {APP}" if name else APP)

    def mark_dirty(self) -> None:
        if self.manifest is not None and not self.dirty:
            self.dirty = True
            self._update_title()

    def _need_project(self) -> bool:
        if self.manifest is not None:
            return True
        if messagebox.askyesno(APP, "Create a project first? You'll pick your project folder, and "
                                    "firmware.json will be saved there."):
            self.new_project()
        return self.manifest is not None

    def _ask_save_changes(self) -> bool:
        """Returns False if the user cancelled."""
        if not (self.dirty and self.manifest):
            return True
        answer = messagebox.askyesnocancel(APP, f"Save changes to {self.manifest.path.name}?")
        if answer is None:
            return False
        if answer:
            return self.save_project()
        return True

    # -- project ----------------------------------------------------------------

    def _set_project(self, manifest: Manifest | None) -> None:
        self.manifest = manifest
        self.dirty = False
        self._loading_settings = True
        try:
            self.name_var.set(manifest.name if manifest else "")
            self.path_var.set(str(manifest.path) if manifest else "No project open — click New project… or Open…")
            m = manifest
            self.title_var.set(m.boot.menu_title if m else "")
            self.timeout_var.set("" if not m or m.boot.timeout is None else str(m.boot.timeout))
            self.kparams_var.set(" ".join(m.kernel_params) if m else "")
            for key, var in self.os_vars.items():
                var.set(getattr(m.os, key) if m else "")
            self.ram_var.set(m.os.copy_to_ram if m else False)
            self.skipcheck_var.set(m.os.skip_media_check if m else False)
            self.noprompt_var.set(m.os.skip_eject_prompt if m else False)
            self.settings_error_var.set("")
        finally:
            self._loading_settings = False
        state = "normal" if manifest else "disabled"
        self.name_entry.configure(state=state)
        self.save_btn.configure(state=state)
        self.refresh_files()
        self._suggest_output()
        self._update_title()

    def _open_path(self, path: str, quiet: bool = False) -> None:
        try:
            manifest = load_manifest(path)
        except ManifestError as exc:
            if not quiet:
                messagebox.showerror(APP, f"Can't open the manifest:\n\n{exc}")
            return
        self._set_project(manifest)
        self._remember(last_manifest=str(manifest.path))
        for w in manifest.warnings:
            self.log(f"WARNING: {w}")

    def new_project(self) -> None:
        if not self._ask_save_changes():
            return
        folder = filedialog.askdirectory(title="Choose your project folder (firmware.json will be saved there)")
        if not folder:
            return
        existing = Path(folder) / "firmware.json"
        if existing.is_file():
            if messagebox.askyesno(APP, f"{existing} already exists. Open it?"):
                self._open_path(str(existing))
            return
        manifest = new_manifest(folder)
        found = scan_for_firmware(folder)
        if found and messagebox.askyesno(
                APP, f"Found {len(found)} firmware file(s)/tool folder(s) in this project:\n\n"
                     + "\n".join(f"  {e.source}" for e in found[:12])
                     + ("\n  …" if len(found) > 12 else "")
                     + "\n\nAdd them? They'll go into /firmware on the ISO; you can change that."):
            manifest.files.extend(found)
        self._set_project(manifest)
        self.dirty = True
        self._update_title()
        self.tabs.select(self.files_tab)

    def open_project(self) -> None:
        if not self._ask_save_changes():
            return
        path = filedialog.askopenfilename(title="Open firmware.json",
                                          filetypes=[("Firmware manifest", "*.json"), ("All files", "*.*")])
        if path:
            self._open_path(path)

    def save_project(self) -> bool:
        if self.manifest is None:
            return False
        try:
            path = save_manifest(self.manifest)
        except (ManifestError, OSError) as exc:
            messagebox.showerror(APP, f"Couldn't save:\n\n{exc}")
            return False
        self.dirty = False
        self.path_var.set(str(path))
        self._update_title()
        self._remember(last_manifest=str(path))
        return True

    def _on_name_changed(self, *_args) -> None:
        if self.manifest is None or self._loading_settings:
            return
        self.manifest.name = self.name_var.get().strip() or self.manifest.project_dir.name
        self.mark_dirty()
        self._suggest_output()

    # -- files tab ----------------------------------------------------------------

    def refresh_files(self) -> None:
        self.entries.delete(*self.entries.get_children())
        self.tree.delete(*self.tree.get_children())
        self.executables = []
        state = "normal" if self.manifest else "disabled"
        for b in self.file_buttons:
            b.configure(state=state)
        if self.manifest is None:
            self.summary_var.set("")
            return
        for i, e in enumerate(self.manifest.files):
            opts = []
            if e.optional:
                opts.append("optional")
            if e.executable is not None:
                opts.append("executable" if e.executable else "not executable")
            if e.exclude:
                opts.append("leave out " + ", ".join(e.exclude))
            self.entries.insert("", "end", iid=str(i), values=(
                "ISO" if e.target == "iso" else "Live OS", e.source, e.dest, "; ".join(opts)))
        if not self.manifest.files:
            self.summary_var.set("No files yet: click Add files… or Add folder…")
            self.summary_label.configure(foreground="")
            return
        try:
            plan = resolve(self.manifest)
        except ManifestError as exc:
            self.summary_var.set(f"⚠ {exc}")
            self.summary_label.configure(foreground="#c01c28")
            return
        self.summary_label.configure(foreground="")

        roots = {"iso": self.tree.insert("", "end", text="On the ISO", open=True),
                 "os": self.tree.insert("", "end", text="Inside the live OS (installed at boot)", open=True)}
        nodes: dict[tuple[str, str], str] = {}

        def node_for(where: str, directory: str) -> str:
            if directory in ("", "/"):
                return roots[where]
            key = (where, directory)
            if key not in nodes:
                parent, name = posixpath.split(directory)
                nodes[key] = self.tree.insert(node_for(where, parent), "end", text=name + "/", open=True)
            return nodes[key]

        project = self.manifest.project_dir
        counts = {"iso": 0, "os": 0}
        for item in plan.files:
            where = "os" if item.os_path else "iso"
            counts[where] += 1
            parent, name = posixpath.split(item.shown_path)
            try:
                src = item.source.relative_to(project).as_posix() if item.source else item.origin
            except ValueError:
                src = str(item.source)
            if item.executable:
                name += "  (executable)"
                self.executables.append(item.shown_path)
            self.tree.insert(node_for(where, parent), "end", text=name, values=(_fmt_size(item.size), src))
        for where in ("iso", "os"):
            if not counts[where]:
                self.tree.delete(roots[where])
        warn = f"   ⚠ {len(plan.warnings)} warning(s), see the Build log" if plan.warnings else ""
        self.summary_var.set(f"{counts['iso']} file(s) on the ISO, {counts['os']} in the live OS, "
                             f"{_fmt_size(plan.total_bytes)} in total{warn}")
        for w in plan.warnings:
            self.log(f"WARNING: {w}")

    def _selected_indexes(self) -> list[int]:
        return sorted(int(i) for i in self.entries.selection())

    def _add_entries(self, new: list[FileEntry]) -> None:
        assert self.manifest is not None
        start = len(self.manifest.files)
        self.manifest.files.extend(new)
        self.mark_dirty()
        self.refresh_files()
        self.entries.selection_set([str(i) for i in range(start, start + len(new))])

    def add_files(self) -> None:
        if not self._need_project():
            return
        assert self.manifest is not None
        paths = filedialog.askopenfilenames(title="Add files", initialdir=str(self.manifest.project_dir))
        new = []
        for p in paths:
            target, dest = default_dest_for(Path(p))
            new.append(FileEntry(source=source_for(p, self.manifest.project_dir), dest=dest, target=target))
        if new:
            self._add_entries(new)

    def add_folder(self) -> None:
        if not self._need_project():
            return
        assert self.manifest is not None
        path = filedialog.askdirectory(title="Add a folder (everything in it is copied)",
                                       initialdir=str(self.manifest.project_dir))
        if path:
            self._add_entries([FileEntry(source=source_for(path, self.manifest.project_dir),
                                         dest=f"/firmware/{Path(path).name}")])

    def add_custom(self) -> None:
        if not self._need_project():
            return
        assert self.manifest is not None
        dlg = EntryDialog(self, self.manifest.project_dir, None, "Add to the ISO")
        self.wait_window(dlg)
        if dlg.result:
            self._add_entries([dlg.result])

    def edit_entry(self) -> None:
        sel = self._selected_indexes()
        if not sel or self.manifest is None:
            return
        i = sel[0]
        dlg = EntryDialog(self, self.manifest.project_dir, self.manifest.files[i], "Edit")
        self.wait_window(dlg)
        if dlg.result:
            self.manifest.files[i] = dlg.result
            self.mark_dirty()
            self.refresh_files()
            self.entries.selection_set(str(i))

    def remove_entries(self) -> None:
        sel = self._selected_indexes()
        if not sel or self.manifest is None:
            return
        for i in reversed(sel):
            del self.manifest.files[i]
        self.mark_dirty()
        self.refresh_files()

    def move_entry(self, delta: int) -> None:
        sel = self._selected_indexes()
        if len(sel) != 1 or self.manifest is None:
            return
        i, j = sel[0], sel[0] + delta
        if not 0 <= j < len(self.manifest.files):
            return
        files = self.manifest.files
        files[i], files[j] = files[j], files[i]
        self.mark_dirty()
        self.refresh_files()
        self.entries.selection_set(str(j))

    # -- live OS tab ----------------------------------------------------------

    def _on_settings_changed(self, *_args) -> None:
        if self._loading_settings or self.manifest is None:
            return
        m = self.manifest
        error = ""
        m.os = OsSettings(**{k: v.get().strip() for k, v in self.os_vars.items()},
                          copy_to_ram=self.ram_var.get(), skip_media_check=self.skipcheck_var.get(),
                          skip_eject_prompt=self.noprompt_var.get())
        timeout_text = self.timeout_var.get().strip()
        timeout = m.boot.timeout
        if not timeout_text:
            timeout = None
        elif timeout_text.isdigit():
            timeout = int(timeout_text)
        else:
            error = "Wait at menu: enter a number of seconds, or leave it empty"
        m.boot = BootSettings(menu_title=self.title_var.get().strip(), timeout=timeout)
        m.kernel_params = self.kparams_var.get().split()
        if not error:
            try:
                validate_boot(m.boot)
                validate_os(m.os)
            except ManifestError as exc:
                error = str(exc)
        self.settings_error_var.set(f"⚠ {error}" if error else "")
        self.mark_dirty()

    def _fill_pick_menu(self) -> None:
        self.pick_menu.delete(0, "end")
        if not self.executables:
            self.pick_menu.add_command(label="(no executable files in the project yet)", state="disabled")
            return
        for path in self.executables:
            self.pick_menu.add_command(label=path, command=lambda p=path: self.os_vars["autorun"].set(p))

    # -- build tab ------------------------------------------------------------

    def pick_iso(self) -> None:
        path = filedialog.askopenfilename(title="Choose the base ISO",
                                          filetypes=[("ISO images", "*.iso"), ("All files", "*.*")])
        if path:
            self.iso_var.set(str(Path(path)))
            self.inspect_iso()

    def inspect_iso(self) -> None:
        path = self.iso_var.get().strip()
        if not path:
            return
        self.iso_info_var.set("Reading ISO…")

        def work():
            try:
                self.events.put(("iso_info", (path, inspect_iso(path), None)))
            except IsoError as exc:
                self.events.put(("iso_info", (path, None, str(exc))))

        threading.Thread(target=work, daemon=True).start()

    def _show_iso_info(self, path: str, info: IsoInfo | None, error: str | None) -> None:
        if path != self.iso_var.get().strip():
            return  # a newer pick replaced this one
        self.iso_info = info
        if error or info is None:
            self.iso_info_var.set(f"⚠ {error}")
            return
        self.iso_info_var.set("\n".join(info.describe()[:6]))
        fam = info.family
        if fam is None or not fam.supported:
            self.family_var.set(f"Base ISO: {fam.label if fam else 'live system not recognized'}. Only the "
                                f"boot menu settings and kernel parameters apply to it.")
        elif fam.experimental:
            self.family_var.set(f"Base ISO: {fam.label}. Supported, but experimental (not boot-tested yet).")
        else:
            self.family_var.set(f"Base ISO: {fam.label}. All settings below are supported.")
        recent = [path] + [p for p in self.prefs.get("recent_isos", []) if p != path]
        self._remember(recent_isos=recent[:8])
        self.iso_box.configure(values=recent[:8])
        self._suggest_output()

    def _suggest_output(self) -> None:
        if not (self.manifest and self.iso_var.get().strip()):
            return
        current = self.output_var.get().strip()
        if current and current != self.auto_output:
            return  # the user chose one; keep it
        self.auto_output = str(default_output_path(self.manifest, self.iso_var.get().strip()))
        self.output_var.set(self.auto_output)

    def pick_output(self) -> None:
        initial = self.output_var.get().strip()
        path = filedialog.asksaveasfilename(
            title="Save the new ISO as", defaultextension=".iso",
            initialdir=str(Path(initial).parent) if initial else None,
            initialfile=Path(initial).name if initial else None,
            filetypes=[("ISO images", "*.iso")], confirmoverwrite=False)
        if path:
            self.output_var.set(path)

    def _set_busy(self, busy: bool) -> None:
        self.busy = busy
        state = "disabled" if busy else "normal"
        for w in (self.iso_box, self.iso_btn, self.output_entry, self.output_btn, self.build_btn,
                  *self.backend_radios):
            w.configure(state=state)

    def start_build(self) -> None:
        if self.busy or not self._need_project():
            return
        assert self.manifest is not None
        iso, output = self.iso_var.get().strip(), self.output_var.get().strip()
        if not iso or not output:
            messagebox.showwarning(APP, "Pick a base ISO and an output file first.")
            return
        if self.settings_error_var.get():
            messagebox.showwarning(APP, "Fix the Live OS settings first:\n\n" + self.settings_error_var.get())
            self.tabs.select(self.os_tab)
            return
        force = False
        if Path(output).exists():
            if not messagebox.askyesno(APP, f"{output}\nalready exists. Replace it?"):
                return
            force = True
        if self.dirty and messagebox.askyesno(APP, "Save your changes to firmware.json before building?"):
            if not self.save_project():
                return
        manifest = copy.deepcopy(self.manifest)
        backend = self.backend_var.get()
        self._remember(backend=backend)
        self._set_busy(True)
        self.progress["value"] = 0
        self.log("—" * 40)

        def log(msg: str) -> None:
            self.events.put(("log", msg))

        def progress(frac: float) -> None:
            self.events.put(("progress", frac))

        def work():
            try:
                prepared = prepare(manifest, iso)
                for w in prepared.warnings:
                    log(f"WARNING: {w}")
                result = build(prepared, output, backend=backend, force=force, log=log, progress=progress)
                self.events.put(("done", (result, None)))
            except (ManifestError, IsoError) as exc:
                self.events.put(("done", (None, str(exc))))
            except Exception as exc:  # show anything unexpected instead of dying silently
                self.events.put(("done", (None, f"{type(exc).__name__}: {exc}")))

        threading.Thread(target=work, daemon=True).start()

    def _build_finished(self, result, error) -> None:
        self._set_busy(False)
        if error:
            self.log(f"FAILED: {error}")
            messagebox.showerror(APP, error)
            return
        msg = f"Built {result.output.name} with {result.backend} in {result.seconds:.0f}s."
        if result.warnings:
            msg += "\n\n" + "\n\n".join(result.warnings)
        msg += "\n\nOpen the folder?"
        if messagebox.askyesno(APP, msg):
            _reveal(result.output)

    def on_close(self) -> None:
        if self.busy and not messagebox.askyesno(APP, "A build is running. Quit anyway?"):
            return
        if self._ask_save_changes():
            self.root.destroy()


def _reveal(path: Path) -> None:
    try:
        if sys.platform == "win32":
            subprocess.Popen(["explorer", "/select,", str(path)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path.parent)])
    except OSError:
        pass


def _make_dpi_aware() -> None:
    """Without this, Windows bitmap-stretches Tk windows on scaled displays (blurry text)."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass


def make_root() -> tk.Tk:
    _make_dpi_aware()
    root = tk.Tk()
    root.title(APP)
    scale = max(root.winfo_fpixels("1i") / 96, 1.0)
    root.geometry(f"{int(980 * scale)}x{int(760 * scale)}")
    root.minsize(int(760 * scale), int(600 * scale))
    try:
        ttk.Style().theme_use("vista" if sys.platform == "win32" else "clam")
    except tk.TclError:
        pass
    return root


def run_gui(manifest: str | None = None, iso: str | None = None) -> None:
    root = make_root()
    App(root, manifest, iso)
    root.mainloop()

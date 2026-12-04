#!/usr/bin/env python3
"""
GitHub Runner Manager - desktop GUI for GitHub Actions self-hosted runners.
Works on Windows and Linux. Standard library only (needs tkinter).

    python runner_manager.py
"""
from __future__ import annotations

import base64
import collections
import copy
import os
import platform
import queue
import re
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

sys.path.insert(0, str(Path(__file__).resolve().parent))

import rm_core as core  # noqa: E402
from rm_core import (APP_NAME, APP_VERSION, DEBUG_KEYS, MAX_LOG_LINES, JobTracker, LogTailer,  # noqa: E402
                     RunnerInfo, classify, fmt_bytes, fmt_duration, local_time)
from rm_platform import IS_WIN, PLATFORM  # noqa: E402

if IS_WIN:
    UI, UI_BOLD, MONO = ("Segoe UI", 9), ("Segoe UI", 9, "bold"), ("Consolas", 9)
else:
    UI, UI_BOLD, MONO = ("DejaVu Sans", 9), ("DejaVu Sans", 9, "bold"), ("DejaVu Sans Mono", 9)

RESULT_COLORS = {"Running": "#0969da", "Succeeded": "#1a7f37", "success": "#1a7f37", "Failed": "#cf222e",
                 "failure": "#cf222e", "Canceled": "#8c959f", "cancelled": "#8c959f", "Skipped": "#8c959f",
                 "Abandoned": "#9a6700", "Done": "#57606a", "in_progress": "#0969da", "queued": "#9a6700",
                 "online": "#1a7f37", "offline": "#cf222e"}


def scrolled(parent, widget_cls, **kw):
    """Create widget with a vertical scrollbar inside its own frame."""
    frame = ttk.Frame(parent)
    w = widget_cls(frame, **kw)
    sb = ttk.Scrollbar(frame, orient="vertical", command=w.yview)
    w.configure(yscrollcommand=sb.set)
    sb.pack(side="right", fill="y")
    w.pack(side="left", fill="both", expand=True)
    return frame, w


def make_tree(parent, columns: list[tuple[str, str, int, bool]], height=8):
    frame, tree = scrolled(parent, ttk.Treeview, columns=[c[0] for c in columns], show="headings",
                           selectmode="browse", height=height)
    for cid, title, width, stretch in columns:
        tree.heading(cid, text=title, command=lambda c=cid: sort_tree(tree, c))
        tree.column(cid, width=width, stretch=stretch, minwidth=40)
    for k, col in RESULT_COLORS.items():
        tree.tag_configure(k, foreground=col)
    return frame, tree


_SIZE_RE = re.compile(r"^([\d.]+)\s*(B|KB|MB|GB|TB)$", re.I)
_SIZE_MULT = {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3, "TB": 1024 ** 4}
_DUR_RE = re.compile(r"^(?:(\d+)h\s*)?(?:(\d+)m\s*)?(?:(\d+)s)?$")
_VER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:\s|$)")


def sort_key(val: str):
    s = (val or "").strip()
    if m := _SIZE_RE.match(s):
        return (0, float(m.group(1)) * _SIZE_MULT[m.group(2).upper()])
    if s and (m := _DUR_RE.match(s)) and any(m.groups()):
        h, mins, secs = (int(x or 0) for x in m.groups())
        return (0, h * 3600 + mins * 60 + secs)
    if m := _VER_RE.match(s):
        return (0, int(m.group(1)) * 10 ** 6 + int(m.group(2)) * 10 ** 3 + int(m.group(3)))
    try:
        return (0, float(s.rstrip("%")))
    except ValueError:
        return (1, s.lower())


def sort_tree(tree: ttk.Treeview, col: str):
    rev = getattr(tree, "_sort_rev", {}).get(col, False)
    items = [(tree.set(i, col), i) for i in tree.get_children("")]
    items.sort(key=lambda v: sort_key(v[0]), reverse=rev)
    for idx, (_, i) in enumerate(items):
        tree.move(i, "", idx)
    tree._sort_rev = {col: not rev}


# ==============================================================================
# Dialogs
# ==============================================================================
class RegisterDialog(tk.Toplevel):
    def __init__(self, master: "App"):
        super().__init__(master)
        self.title("Register new runner")
        self.transient(master)
        self.resizable(False, False)
        self.result: dict | None = None
        base = Path("C:\\") if IS_WIN else Path.home()
        n = 1
        while (base / f"actions-runner-{n}").exists():
            n += 1
        self.v = {
            "url": tk.StringVar(), "token": tk.StringVar(),
            "name": tk.StringVar(value=f"{platform.node()}-{n}"),
            "labels": tk.StringVar(), "group": tk.StringVar(), "work": tk.StringVar(value="_work"),
            "dir": tk.StringVar(value=str(base / f"actions-runner-{n}")),
            "service": tk.BooleanVar(value=True), "replace": tk.BooleanVar(value=False),
            "download": tk.BooleanVar(value=True),
        }
        f = ttk.Frame(self, padding=12)
        f.pack(fill="both", expand=True)
        rows = [
            ("Repository / org URL", "url", "https://github.com/owner/repo  or  https://github.com/org"),
            ("Registration token", "token", ""),
            ("Runner name", "name", ""),
            ("Extra labels", "labels", "comma separated, e.g. gpu,build"),
            ("Runner group", "group", "optional (org runners)"),
            ("Work folder", "work", ""),
            ("Install folder", "dir", ""),
        ]
        for i, (label, key, hint) in enumerate(rows):
            ttk.Label(f, text=label).grid(row=i * 2, column=0, sticky="w", pady=(4, 0))
            e = ttk.Entry(f, textvariable=self.v[key], width=58, show="•" if key == "token" else "")
            e.grid(row=i * 2, column=1, sticky="we", pady=(4, 0))
            if key == "url":
                e.focus_set()
            if key == "token":
                tb = ttk.Frame(f)
                tb.grid(row=i * 2, column=2, padx=(6, 0))
                ttk.Button(tb, text="Get via gh", command=self._gh_token,
                           state="normal" if core.gh_available() else "disabled").pack(side="left")
                ttk.Button(tb, text="Open page", command=self._open_page).pack(side="left", padx=(4, 0))
            if key == "dir":
                ttk.Button(f, text="Browse…", command=self._browse).grid(row=i * 2, column=2, padx=(6, 0))
            if hint:
                ttk.Label(f, text=hint, foreground="gray").grid(row=i * 2 + 1, column=1, sticky="w")
        r = len(rows) * 2
        svc_text = ("Install as Windows service (UAC prompt)" if IS_WIN
                    else "Install as systemd service (asks for your password)")
        ttk.Checkbutton(f, text=svc_text, variable=self.v["service"]).grid(row=r, column=1, sticky="w", pady=(10, 0))
        ttk.Checkbutton(f, text="Replace an existing runner with the same name",
                        variable=self.v["replace"]).grid(row=r + 1, column=1, sticky="w")
        ttk.Checkbutton(f, text="Download latest runner package if folder is empty",
                        variable=self.v["download"]).grid(row=r + 2, column=1, sticky="w")
        b = ttk.Frame(f)
        b.grid(row=r + 3, column=0, columnspan=3, sticky="e", pady=(12, 0))
        ttk.Button(b, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(b, text="Register", command=self._ok).pack(side="right", padx=6)
        self.bind("<Return>", lambda e: self._ok())
        self.bind("<Escape>", lambda e: self.destroy())
        self.wait_visibility()
        self.grab_set()

    def _browse(self):
        d = filedialog.askdirectory(parent=self, title="Runner install folder")
        if d:
            self.v["dir"].set(str(Path(d)))

    def _open_page(self):
        p = core.parse_github_url(self.v["url"].get())
        if not p:
            messagebox.showwarning("URL", "Enter a github.com repo or org URL first.", parent=self)
            return
        PLATFORM.open_url(core.runners_page_url(self.v["url"].get()) + "/new")

    def _gh_token(self):
        url = self.v["url"].get()
        self.config(cursor="watch")

        def done(tok, err):
            if not self.winfo_exists():
                return
            self.config(cursor="")
            if err:
                messagebox.showerror("gh", str(err), parent=self)
                return
            self.v["token"].set(tok)
            messagebox.showinfo("Token", "Registration token fetched (valid for 1 hour).", parent=self)

        self.master.bg(lambda: core.gh_token(url, "registration-token"), done, label="Fetching registration token...")

    def _ok(self):
        vals = {k: v.get() for k, v in self.v.items()}
        for k in ("url", "token", "name", "dir"):
            if not str(vals[k]).strip():
                messagebox.showwarning("Missing field", f"'{k}' is required.", parent=self)
                return
        if (Path(vals["dir"]) / ".runner").exists():
            messagebox.showwarning("Folder in use", "That folder already holds a configured runner. "
                                   "Each runner needs its own folder.", parent=self)
            return
        self.result = {k: (v.strip() if isinstance(v, str) else v) for k, v in vals.items()}
        self.destroy()


class SettingsDialog(tk.Toplevel):
    def __init__(self, master: "App"):
        super().__init__(master)
        self.title("Settings")
        self.transient(master)
        self.app = master
        f = ttk.Frame(self, padding=12)
        f.pack(fill="both", expand=True)
        ttk.Label(f, text="Search paths (one per line, * wildcards allowed). Each is checked and "
                          "scanned one level deep for runner folders:").pack(anchor="w")
        self.txt = tk.Text(f, width=70, height=7, font=MONO)
        self.txt.pack(fill="both", expand=True, pady=4)
        self.txt.insert("1.0", "\n".join(master.cfg.get("search_paths", [])))
        ttk.Label(f, text="Explicit runner folders (one per line):").pack(anchor="w")
        self.txt2 = tk.Text(f, width=70, height=4, font=MONO)
        self.txt2.pack(fill="both", expand=True, pady=4)
        self.txt2.insert("1.0", "\n".join(master.cfg.get("extra_runners", [])))
        g = ttk.Frame(f)
        g.pack(anchor="w", pady=4)
        self.sec = tk.IntVar(value=master.cfg.get("refresh_seconds", 5))
        self.gsec = tk.IntVar(value=master.cfg.get("github_refresh_seconds", 30))
        ttk.Label(g, text="Refresh runners every (s):").grid(row=0, column=0, sticky="w")
        ttk.Spinbox(g, from_=2, to=300, textvariable=self.sec, width=6).grid(row=0, column=1, padx=6)
        ttk.Label(g, text="Refresh GitHub data every (s):").grid(row=1, column=0, sticky="w")
        ttk.Spinbox(g, from_=10, to=600, textvariable=self.gsec, width=6).grid(row=1, column=1, padx=6)
        ttk.Label(f, text=f"Settings file: {core.CONFIG_PATH}", foreground="gray").pack(anchor="w", pady=(6, 0))
        b = ttk.Frame(f)
        b.pack(anchor="e", pady=(8, 0))
        ttk.Button(b, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(b, text="Save", command=self._save).pack(side="right", padx=6)
        self.wait_visibility()
        self.grab_set()

    def _save(self):
        cfg = self.app.cfg
        cfg["search_paths"] = [l.strip() for l in self.txt.get("1.0", "end").splitlines() if l.strip()]
        cfg["extra_runners"] = [l.strip() for l in self.txt2.get("1.0", "end").splitlines() if l.strip()]
        try:
            cfg["refresh_seconds"] = max(2, int(self.sec.get()))
            cfg["github_refresh_seconds"] = max(10, int(self.gsec.get()))
        except (tk.TclError, ValueError):
            pass
        core.save_config(cfg)
        self.destroy()
        self.app.refresh()


class MaintenanceDialog(tk.Toplevel):
    def __init__(self, app: "App", r: RunnerInfo):
        super().__init__(app)
        self.app, self.r = app, r
        self.title(f"Maintenance — {r.name}")
        self.transient(app)
        self.resizable(False, False)
        self.stop_evt = threading.Event()
        f = ttk.Frame(self, padding=14)
        f.pack(fill="both", expand=True)
        ttk.Label(f, text=str(r.root), font=UI_BOLD).grid(row=0, column=0, columnspan=4, sticky="w")
        self.work_dir = r.root / "_work"
        self.diag_dir = r.root / "_diag"
        self.lbl = {}
        for i, (key, title, path) in enumerate([("work", "Work folder (_work)", self.work_dir),
                                                ("diag", "Diagnostic logs (_diag)", self.diag_dir)]):
            ttk.Label(f, text=title).grid(row=i + 1, column=0, sticky="w", pady=4)
            self.lbl[key] = ttk.Label(f, text="calculating…", width=14)
            self.lbl[key].grid(row=i + 1, column=1, sticky="w")
            ttk.Button(f, text="Open", command=lambda p=path: p.exists() and PLATFORM.open_path(p)).grid(
                row=i + 1, column=2, padx=4)
        ttk.Separator(f).grid(row=3, column=0, columnspan=4, sticky="we", pady=8)
        ttk.Button(f, text="Clean work folder…", command=self.clean_work).grid(row=4, column=0, sticky="w")
        ttk.Label(f, text="Deletes checkouts and build outputs. Jobs re-create them.",
                  foreground="gray").grid(row=4, column=1, columnspan=3, sticky="w")
        row = ttk.Frame(f)
        row.grid(row=5, column=0, columnspan=4, sticky="w", pady=(8, 0))
        ttk.Button(row, text="Delete diag logs older than", command=self.clean_diag).pack(side="left")
        self.days = tk.IntVar(value=14)
        ttk.Spinbox(row, from_=1, to=365, textvariable=self.days, width=5).pack(side="left", padx=4)
        ttk.Label(row, text="days").pack(side="left")
        ttk.Button(f, text="Close", command=self.close).grid(row=6, column=3, sticky="e", pady=(12, 0))
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.measure()

    def close(self):
        self.stop_evt.set()
        self.destroy()

    def measure(self):
        def do():
            return {k: core.dir_size(p, self.stop_evt) if p.exists() else 0
                    for k, p in (("work", self.work_dir), ("diag", self.diag_dir))}

        def done(res, err):
            if self.winfo_exists() and res:
                for k, v in res.items():
                    self.lbl[k].config(text=fmt_bytes(v))
        self.app.bg(do, done)

    def clean_work(self):
        cur = self.app.runners.get(self.r.key, self.r)
        if cur.status == "Busy":
            messagebox.showwarning("Runner busy", "Wait until the current job finishes.", parent=self)
            return
        if not messagebox.askyesno("Clean work folder",
                                   f"Delete everything inside\n{self.work_dir}?\n\nThis cannot be undone.", parent=self):
            return
        self.lbl["work"].config(text="cleaning…")
        self.app.bg(lambda: PLATFORM.clean_dir_contents(self.work_dir) if self.work_dir.exists() else None,
                    lambda res, err: self._after(err, "Work folder cleaned."))

    def clean_diag(self):
        try:
            days = max(1, int(self.days.get()))
        except (tk.TclError, ValueError):
            messagebox.showwarning("Invalid value", "Enter a valid number of days (1 or more).", parent=self)
            return
        keep = set()
        for pat in ("Runner_*.log", "Worker_*.log"):
            fs = sorted(self.diag_dir.glob(pat), key=core.safe_mtime)
            if fs:
                keep.add(fs[-1])
        if not messagebox.askyesno("Delete old logs", f"Delete diagnostic files older than {days} days?\n"
                                   "(Job history for those jobs will disappear.)", parent=self):
            return
        self.app.bg(lambda: PLATFORM.delete_files_older(self.diag_dir, days, keep),
                    lambda res, err: self._after(err, f"Deleted {res[0]} files ({fmt_bytes(res[1])})." if res else ""))

    def _after(self, err, msg):
        if err:
            messagebox.showerror("Maintenance", str(err), parent=self if self.winfo_exists() else None)
        elif msg:
            self.app.console_write(f"{self.r.name}: {msg}", "hdr")
        if self.winfo_exists():
            self.measure()


# ==============================================================================
# Main window
# ==============================================================================
class App(tk.Tk):
    def __init__(self):
        super().__init__(className="github-runner-manager")
        self.title(f"{APP_NAME} {APP_VERSION}")
        self.geometry("1360x860")
        self.minsize(980, 640)
        self.cfg = core.load_config()
        self.runners: dict[str, RunnerInfo] = {}
        self.managed: dict = {}
        self._managed_lock = threading.Lock()
        self._stats_stop = threading.Event()
        self.calls: queue.Queue = queue.Queue()
        self.logq: queue.Queue = queue.Queue()
        self.tailer: LogTailer | None = None
        self.tail_gen = 0
        self.tail_key: str | None = None
        self.tail_live = False
        self.history_mode = False
        self.buffer: collections.deque = collections.deque(maxlen=MAX_LOG_LINES)
        self.tracker = JobTracker()
        self.refreshing = False
        self.busy_ops = 0
        self.first_refresh = True
        self.prev_state: dict[str, tuple[str, str]] = {}
        self.stats: dict[int, tuple[float, int, int]] = {}
        self.gh_info: dict[str, dict] = {}          # runner key -> GitHub runner object
        self.gh_error = ""
        self.gh_tab_gen = 0
        self._pending_start_key: str | None = None
        self.latest_version = ""
        self.history: list[core.JobRecord] = []
        self.gh_runs_data: list[dict] = []
        self._rerender_after = None

        self._build_ui()
        self._bind_keys()
        self.after(100, self._pump)
        self.after(1000, self._tick_job_durations)
        self.refresh()
        self._schedule_auto_refresh()
        threading.Thread(target=self._stats_loop, daemon=True).start()
        self.after(3000, self._schedule_gh_refresh)
        self.bg(core.latest_runner_version, lambda v, e: setattr(self, "latest_version", v or ""))
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ================================================================== UI build
    def _build_ui(self):
        style = ttk.Style(self)
        themes = style.theme_names()
        for t in (("vista",) if IS_WIN else ("clam",)):
            if t in themes:
                style.theme_use(t)
        style.configure("Treeview", rowheight=22, font=UI)
        style.configure("Status.TLabel", padding=(8, 2))

        tb = ttk.Frame(self, padding=(8, 6))
        tb.pack(fill="x")
        for text, cmd in [("⟳ Refresh", self.refresh), ("＋ Register runner", self.register_runner),
                          ("▶ Start all", lambda: self.all_action("start")),
                          ("■ Stop all", lambda: self.all_action("stop")),
                          ("Add runner folder…", self.add_folder),
                          ("Settings", lambda: SettingsDialog(self))]:
            ttk.Button(tb, text=text, command=cmd).pack(side="left", padx=(0, 4))
        self.auto_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(tb, text="Auto-refresh", variable=self.auto_var).pack(side="left", padx=(8, 0))
        self.notify_var = tk.BooleanVar(value=self.cfg.get("notify", True))
        ttk.Checkbutton(tb, text="Desktop notifications", variable=self.notify_var,
                        command=self._save_notify).pack(side="left", padx=8)
        self.summary = ttk.Label(tb, text="", font=UI_BOLD)
        self.summary.pack(side="right")

        paned = ttk.PanedWindow(self, orient="vertical")
        paned.pack(fill="both", expand=True, padx=8)

        # --- runners table + actions
        top = ttk.Frame(paned)
        paned.add(top, weight=1)
        act = ttk.Frame(top, padding=(8, 0, 0, 0))
        act.pack(side="right", fill="y")
        cols = [("name", "Runner", 150, False), ("repo", "Repository / Org", 200, True),
                ("mode", "Mode", 130, False), ("status", "Status", 70, False), ("github", "GitHub", 70, False),
                ("job", "Current job / last result", 240, True), ("cpu", "CPU", 55, False),
                ("mem", "Memory", 75, False), ("version", "Version", 90, False), ("path", "Folder", 180, True)]
        tf, self.tree = make_tree(top, cols, height=5)
        tf.pack(side="left", fill="both", expand=True)
        self.tree.tag_configure("Busy", foreground="#b36b00")
        self.tree.tag_configure("Idle", foreground="#1a7f37")
        self.tree.tag_configure("Stopped", foreground="#cf222e")
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._on_select())
        self.tree.bind("<Button-3>", self._context_menu)
        self.tree.bind("<Double-1>", lambda e: self.tree.identify_region(e.x, e.y) == "cell"
                       and (self.nb.select(0), self.back_to_live()))

        self.btns = {}
        for key, text, cmd in [
            ("start", "▶ Start", lambda: self.runner_action("start")),
            ("stop", "■ Stop", lambda: self.runner_action("stop")),
            ("restart", "↻ Restart", lambda: self.runner_action("restart")),
        ]:
            b = ttk.Button(act, text=text, command=cmd, width=19)
            b.pack(fill="x", pady=1)
            self.btns[key] = b
        sm = ttk.Menubutton(act, text="Startup type ▾", width=19)
        menu = tk.Menu(sm, tearoff=False)
        for label, mode in PLATFORM.startup_modes():
            menu.add_command(label=label, command=lambda m=mode: self.set_startup(m))
        sm["menu"] = menu
        sm.pack(fill="x", pady=1)
        self.btns["startup"] = sm
        ttk.Separator(act).pack(fill="x", pady=4)
        for key, text, cmd in [
            ("maint", "Disk & cleanup…", self.open_maintenance),
            ("labels", "Edit labels…", self.edit_labels),
            ("folder", "Open folder", self.open_folder),
            ("web", "Open on GitHub", self.open_github),
            ("remove", "✖ Remove runner", self.remove_runner),
        ]:
            b = ttk.Button(act, text=text, command=cmd, width=19)
            b.pack(fill="x", pady=1)
            self.btns[key] = b
        dbg = ttk.Menubutton(act, text="Debug logging ▾", width=19)
        m = tk.Menu(dbg, tearoff=False)
        m.add_command(label="Runner verbose (.env) — ON", command=lambda: self.set_verbose(True))
        m.add_command(label="Runner verbose (.env) — OFF", command=lambda: self.set_verbose(False))
        m.add_separator()
        m.add_command(label="Repo step-debug variables (gh) — ON", command=lambda: self.set_repo_debug(True))
        m.add_command(label="Repo step-debug variables (gh) — OFF", command=lambda: self.set_repo_debug(False))
        dbg["menu"] = m
        dbg.pack(fill="x", pady=(4, 1))
        self.btns["debug"] = dbg

        # --- notebook
        self.nb = ttk.Notebook(paned)
        paned.add(self.nb, weight=3)
        self._build_log_tab()
        self._build_history_tab()
        self._build_github_tab()
        self._build_console_tab()
        self.nb.bind("<<NotebookTabChanged>>", self._on_tab)

        sb = ttk.Frame(self, relief="sunken")
        sb.pack(fill="x", side="bottom")
        self.status = ttk.Label(sb, text="Ready", style="Status.TLabel", anchor="w")
        self.status.pack(side="left", fill="x", expand=True)
        if not PLATFORM.is_admin():
            ttk.Label(sb, text=PLATFORM.elevation_hint, style="Status.TLabel", foreground="gray").pack(side="right")
        self._update_buttons()
        # Give the runner table just enough room for the action buttons; logs get the rest.
        self.after(200, lambda: paned.sashpos(0, max(act.winfo_reqheight() + 4, 180)))

    def _build_log_tab(self):
        tab = ttk.Frame(self.nb)
        self.nb.add(tab, text="Live job logs")
        hdr = ttk.Frame(tab, padding=(4, 4))
        hdr.pack(fill="x")
        self.log_title = ttk.Label(hdr, text="Select a runner to follow its logs", font=UI_BOLD)
        self.log_title.pack(side="left")
        self.live_btn = ttk.Button(hdr, text="◀ Back to live", command=self.back_to_live)
        ctl = ttk.Frame(tab, padding=(4, 0, 4, 4))
        ctl.pack(fill="x")
        self.src_vars = {}
        for s, label in (("R", "Runner"), ("W", "Worker (job)"), ("S", "Step output")):
            v = tk.BooleanVar(value=True)
            self.src_vars[s] = v
            ttk.Checkbutton(ctl, text=label, variable=v, command=self._rerender).pack(side="left", padx=(0, 10))
        ttk.Label(ctl, text="Show:").pack(side="left")
        self.level_var = tk.StringVar(value="Everything")
        lv = ttk.Combobox(ctl, textvariable=self.level_var, state="readonly", width=20,
                          values=["Everything", "Hide JSON/continuation", "Jobs & steps", "Warnings + errors"])
        lv.pack(side="left", padx=4)
        lv.bind("<<ComboboxSelected>>", lambda e: self._rerender())
        ttk.Label(ctl, text="Filter:").pack(side="left", padx=(8, 0))
        self.filter_var = tk.StringVar()
        self.filter_entry = ttk.Entry(ctl, textvariable=self.filter_var, width=22)
        self.filter_entry.pack(side="left", padx=4)
        self.filter_var.trace_add("write", lambda *a: self._schedule_rerender())
        self.follow_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(ctl, text="Auto-scroll", variable=self.follow_var).pack(side="left", padx=6)
        self.pause_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(ctl, text="Pause", variable=self.pause_var,
                        command=lambda: None if self.pause_var.get() else self._rerender()).pack(side="left")
        ttk.Button(ctl, text="Clear", command=self._clear_log).pack(side="left", padx=4)
        ttk.Button(ctl, text="Save…", command=self._save_log).pack(side="left")
        ttk.Button(ctl, text="Open _diag", command=self.open_diag).pack(side="left", padx=4)

        pw = ttk.PanedWindow(tab, orient="horizontal")
        pw.pack(fill="both", expand=True)
        lf = ttk.Frame(pw)
        pw.add(lf, weight=4)
        self.logtext = tk.Text(lf, wrap="none", font=MONO, bg="#1e1e1e", fg="#d4d4d4",
                               insertbackground="white", undo=False)
        ys = ttk.Scrollbar(lf, orient="vertical", command=self.logtext.yview)
        xs = ttk.Scrollbar(lf, orient="horizontal", command=self.logtext.xview)
        self.logtext.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        ys.pack(side="right", fill="y")
        xs.pack(side="bottom", fill="x")
        self.logtext.pack(fill="both", expand=True)
        bold = (MONO[0], MONO[1], "bold")
        for tag, color, b in [("err", "#f44747", True), ("warn", "#d7ba7d", False), ("step", "#569cd6", True),
                              ("job", "#4ec9b0", True), ("stepout", "#e8e8a8", False), ("info", "#d4d4d4", False),
                              ("dim", "#7a7a7a", False), ("src", "#606060", False)]:
            self.logtext.tag_configure(tag, foreground=color, font=bold if b else None)
        self.logtext.tag_configure("hit", background="#264f78")
        self.logtext.configure(state="disabled")

        jf = ttk.Frame(pw, padding=(6, 0))
        pw.add(jf, weight=2)
        top = ttk.Frame(jf)
        top.pack(fill="x")
        ttk.Label(top, text="Job", font=UI_BOLD).pack(side="left")
        self.run_btn = ttk.Button(top, text="Open run on GitHub", command=self._open_tracked_run, state="disabled")
        self.run_btn.pack(side="right")
        self.job_label = ttk.Label(jf, text="—", wraplength=400, justify="left")
        self.job_label.pack(anchor="w", pady=(2, 4), fill="x")
        sf, self.steps = make_tree(jf, [("step", "Step", 260, True), ("status", "Status", 80, False),
                                        ("dur", "Duration", 70, False)], height=10)
        sf.pack(fill="both", expand=True)
        self.steps.bind("<Double-1>", lambda e: self.steps.identify_region(e.x, e.y) == "cell"
                        and self._jump_to_step(e))
        for c in ("step", "status", "dur"):
            self.steps.heading(c, command=lambda: None)  # keep execution order

    def _build_history_tab(self):
        tab = ttk.Frame(self.nb)
        self.nb.add(tab, text="Job history")
        ctl = ttk.Frame(tab, padding=4)
        ctl.pack(fill="x")
        ttk.Label(ctl, text="Runner:").pack(side="left")
        self.h_scope = tk.StringVar(value="All runners")
        cb = ttk.Combobox(ctl, textvariable=self.h_scope, state="readonly", width=16,
                          values=["All runners", "Selected runner"])
        cb.pack(side="left", padx=4)
        cb.bind("<<ComboboxSelected>>", lambda e: self.render_history())
        ttk.Label(ctl, text="Result:").pack(side="left", padx=(8, 0))
        self.h_result = tk.StringVar(value="All")
        cb = ttk.Combobox(ctl, textvariable=self.h_result, state="readonly", width=12,
                          values=["All", "Succeeded", "Failed", "Canceled", "Abandoned", "Running"])
        cb.pack(side="left", padx=4)
        cb.bind("<<ComboboxSelected>>", lambda e: self.render_history())
        ttk.Label(ctl, text="Search:").pack(side="left", padx=(8, 0))
        self.h_search = tk.StringVar()
        ttk.Entry(ctl, textvariable=self.h_search, width=22).pack(side="left", padx=4)
        self.h_search.trace_add("write", lambda *a: self.render_history())
        ttk.Button(ctl, text="⟳ Reload", command=self.load_history).pack(side="left", padx=6)
        self.h_stats = ttk.Label(ctl, text="", font=UI_BOLD)
        self.h_stats.pack(side="right")

        self.h_canvas = tk.Canvas(tab, height=56, highlightthickness=0, bg=self._bg())
        self.h_canvas.pack(fill="x", padx=4)
        self.h_canvas.bind("<Configure>", lambda e: self._draw_history_chart())

        cols = [("start", "Started", 125, False), ("runner", "Runner", 120, False), ("workflow", "Workflow", 110, False),
                ("job", "Job", 260, True), ("branch", "Branch", 90, False), ("event", "Event", 80, False),
                ("run", "Run #", 60, False), ("result", "Result", 80, False), ("dur", "Duration", 75, False),
                ("steps", "Steps", 50, False), ("failed", "Failed step", 200, True)]
        hf, self.htree = make_tree(tab, cols, height=12)
        hf.pack(fill="both", expand=True, padx=4, pady=4)
        self.htree.bind("<Double-1>", lambda e: self.htree.identify_region(e.x, e.y) == "cell"
                        and self.view_history_job())
        self.htree.bind("<Button-3>", self._history_menu)
        ttk.Label(tab, text="Double-click a job to replay its full log and steps. Right-click for more.",
                  foreground="gray").pack(anchor="w", padx=6, pady=(0, 4))

    def _build_github_tab(self):
        tab = ttk.Frame(self.nb)
        self.nb.add(tab, text="GitHub")
        ctl = ttk.Frame(tab, padding=4)
        ctl.pack(fill="x")
        self.gh_title = ttk.Label(ctl, text="", font=UI_BOLD)
        self.gh_title.pack(side="left")
        ttk.Button(ctl, text="⟳ Refresh", command=self.refresh_github_tab).pack(side="right")
        ttk.Button(ctl, text="Open Actions page", command=self._open_actions_page).pack(side="right", padx=4)
        self.gh_msg = ttk.Label(tab, text="", foreground="#9a6700")
        self.gh_msg.pack(anchor="w", padx=6)

        pw = ttk.PanedWindow(tab, orient="vertical")
        pw.pack(fill="both", expand=True, padx=4, pady=4)
        f1 = ttk.LabelFrame(pw, text="Runners registered on GitHub", padding=4)
        pw.add(f1, weight=1)
        rf, self.gh_rtree = make_tree(f1, [("name", "Name", 180, False), ("id", "ID", 60, False),
                                           ("status", "Status", 70, False), ("busy", "Busy", 50, False),
                                           ("os", "OS", 70, False), ("labels", "Labels", 400, True),
                                           ("local", "On this machine", 110, False)], height=4)
        rf.pack(fill="both", expand=True)
        f2 = ttk.LabelFrame(pw, text="Workflow runs", padding=4)
        pw.add(f2, weight=2)
        bar = ttk.Frame(f2)
        bar.pack(fill="x", pady=(0, 4))
        self.runs_filter = tk.StringVar(value="All")
        ttk.Label(bar, text="Show:").pack(side="left")
        cb = ttk.Combobox(bar, textvariable=self.runs_filter, state="readonly", width=16,
                          values=["All", "Queued / running", "Failed"])
        cb.pack(side="left", padx=4)
        cb.bind("<<ComboboxSelected>>", lambda e: self.render_runs())
        for text, cmd in [("Open in browser", self.run_open), ("Cancel run", self.run_cancel),
                          ("Re-run failed jobs", lambda: self.run_rerun(True)),
                          ("Re-run all jobs", lambda: self.run_rerun(False))]:
            ttk.Button(bar, text=text, command=cmd).pack(side="left", padx=2)
        wf, self.gh_runs = make_tree(f2, [("num", "#", 50, False), ("workflow", "Workflow", 130, False),
                                          ("title", "Title", 300, True), ("branch", "Branch", 100, False),
                                          ("event", "Event", 90, False), ("state", "Status", 90, False),
                                          ("actor", "Actor", 100, False), ("created", "Created", 125, False),
                                          ("dur", "Duration", 75, False)], height=8)
        wf.pack(fill="both", expand=True)
        self.gh_runs.bind("<Double-1>", lambda e: self.gh_runs.identify_region(e.x, e.y) == "cell"
                          and self.run_open())

    def _build_console_tab(self):
        tab = ttk.Frame(self.nb)
        self.nb.add(tab, text="Command output")
        f, self.console = scrolled(tab, tk.Text, wrap="word", font=MONO, bg="#0c0c0c", fg="#cccccc", height=10)
        f.pack(fill="both", expand=True)
        self.console.configure(state="disabled")
        self.console.tag_configure("hdr", foreground="#4ec9b0", font=(MONO[0], MONO[1], "bold"))
        self.console.tag_configure("err", foreground="#f44747")

    def _bg(self) -> str:
        try:
            return ttk.Style(self).lookup("TFrame", "background") or "#f0f0f0"
        except tk.TclError:
            return "#f0f0f0"

    def _bind_keys(self):
        def only_main(fn):
            def _h(e):
                if e.widget.winfo_toplevel() is self:
                    fn()
            return _h
        self.bind_all("<F5>", only_main(lambda: (self.refresh(), self.load_history())))
        self.bind_all("<Control-f>", only_main(lambda: (self.nb.select(0), self.filter_entry.focus_set())))
        self.bind_all("<Control-l>", only_main(self._clear_log))
        self.filter_entry.bind("<Escape>", lambda e: self.filter_var.set(""))

    # ================================================================== plumbing
    def ui(self, fn, *a):
        self.calls.put((fn, a))

    def bg(self, fn, done=None, label: str | None = None):
        if label:
            self.set_status(label)
        self.busy_ops += 1

        def worker():
            res, err = None, None
            try:
                res = fn()
            except Exception as e:
                err = e
            self.ui(self._bg_done, done, res, err)

        threading.Thread(target=worker, daemon=True).start()

    def _bg_done(self, done, res, err):
        self.busy_ops -= 1
        if done:
            done(res, err)
        elif err:
            self.console_write(f"Error: {err}", "err")
            self.set_status(f"Error: {err}")

    def _pump(self):
        try:
            while True:
                fn, a = self.calls.get_nowait()
                try:
                    fn(*a)
                except Exception as e:
                    self.console_write(f"UI error: {e!r}", "err")
        except queue.Empty:
            pass
        self._drain_logs()
        self.after(100, self._pump)

    def set_status(self, text: str):
        self.status.config(text=text)

    def console_write(self, text: str, tag: str | None = None):
        self.console.configure(state="normal")
        self.console.insert("end", f"[{time.strftime('%H:%M:%S')}] {text}\n", (tag,) if tag else ())
        self.console.see("end")
        self.console.configure(state="disabled")

    def log_from_thread(self, text: str, tag: str | None = None):
        self.ui(self.console_write, text, tag)

    def _save_notify(self):
        self.cfg["notify"] = self.notify_var.get()
        core.save_config(self.cfg)

    # ================================================================== runners
    def selected(self) -> RunnerInfo | None:
        sel = self.tree.selection()
        return self.runners.get(sel[0]) if sel else None

    def refresh(self):
        if self.refreshing:
            return
        self.refreshing = True
        cfg_snap = copy.deepcopy(self.cfg)
        self.bg(lambda: core.discover(cfg_snap), self._refresh_done)

    def _row_values(self, r: RunnerInfo):
        job = r.current_job if r.status == "Busy" else (f"last: {r.last_result}" if r.last_result else "")
        st = self.stats.get(r.listener_pid or -1)
        cpu = f"{st[0]:.0f}%" if st and r.online else ""
        mem = fmt_bytes(st[1]) if st and r.online else ""
        gh = self.gh_info.get(r.key)
        ghs = (gh["status"] + (" ●" if gh.get("busy") else "")) if gh else ""
        ver = r.version
        if ver and self.latest_version and core.version_tuple(self.latest_version) > core.version_tuple(ver):
            ver += f" → {self.latest_version}"
        return (r.name, r.url.replace("https://github.com/", ""), r.mode, r.status, ghs, job, cpu, mem, ver,
                str(r.root))

    def _refresh_done(self, res, err):
        self.refreshing = False
        if err:
            self.set_status(f"Discovery failed: {err}")
            return
        prev = self.tree.selection()
        self.runners = {r.key: r for r in res}
        existing = set(self.tree.get_children())
        for r in res:
            tag = "Stopped" if r.status not in ("Busy", "Idle") else r.status
            if r.key in existing:
                self.tree.item(r.key, values=self._row_values(r), tags=(tag,))
            else:
                self.tree.insert("", "end", iid=r.key, values=self._row_values(r), tags=(tag,))
        for iid in existing - set(self.runners):
            self.tree.delete(iid)
        if not (prev and prev[0] in self.runners):
            if res:
                self.tree.selection_set(res[0].key)
            elif self.tailer:
                self.tailer.stop()
                self.tailer = None
                self.tail_key = None
        online = sum(r.online for r in res)
        busy = sum(r.status == "Busy" for r in res)
        self.summary.config(text=f"{len(res)} runner(s) · {online} online · {busy} busy")
        if not self.busy_ops:
            self.set_status(f"Refreshed {time.strftime('%H:%M:%S')}")
        self._notify_transitions(res)
        self._update_buttons()
        if self.first_refresh:
            self.first_refresh = False
            self.load_history()
        with self._managed_lock:
            for k, proc in list(self.managed.items()):
                if proc.poll() is not None:
                    self.managed.pop(k, None)
        if self._pending_start_key and self._pending_start_key in self.runners:
            key = self._pending_start_key
            self._pending_start_key = None
            self._start_key(key)

    def _notify_transitions(self, res: list[RunnerInfo]):
        for r in res:
            prev = self.prev_state.get(r.key)
            now = (r.status, r.current_job)
            self.prev_state[r.key] = now
            if self.first_refresh or prev is None:
                continue
            if prev[0] in ("Idle", "Busy") and now[0] not in ("Idle", "Busy"):
                self._notify(f"⚠ {r.name} went offline", f"Status: {now[0]}")
                self.console_write(f"{r.name}: went offline ({now[0]})", "err")
            elif prev[0] != "Busy" and now[0] == "Busy":
                self._notify(f"▶ {r.name}: job started", r.current_job or "")
                self.console_write(f"{r.name}: job started — {r.current_job}", "hdr")
            elif prev[0] == "Busy" and now[0] == "Idle":
                icon = "✔" if r.last_result == "Succeeded" else "✖"
                self._notify(f"{icon} {r.name}: job {r.last_result or 'finished'}", prev[1] or "")
                self.console_write(f"{r.name}: job finished ({r.last_result}) — {prev[1]}",
                                   "hdr" if r.last_result == "Succeeded" else "err")
                self.after(1500, self.load_history)

    def _notify(self, title, msg):
        if self.notify_var.get():
            try:
                PLATFORM.notify(title, msg)
            except Exception:
                pass

    def _schedule_auto_refresh(self):
        if self.auto_var.get():
            self.refresh()
        self.after(int(self.cfg.get("refresh_seconds", 5)) * 1000, self._schedule_auto_refresh)

    def _stats_loop(self):
        while not self._stats_stop.is_set():
            pids = [r.listener_pid for r in list(self.runners.values()) if r.listener_pid]
            try:
                stats = PLATFORM.process_stats(pids)
            except Exception:
                stats = {}
            if self._stats_stop.is_set():
                break
            self.ui(self._apply_stats, stats)
            self._stats_stop.wait(4)

    def _apply_stats(self, stats):
        self.stats = stats
        for r in self.runners.values():
            if self.tree.exists(r.key):
                vals = self._row_values(r)
                self.tree.set(r.key, "cpu", vals[6])
                self.tree.set(r.key, "mem", vals[7])

    def _on_select(self):
        self._update_buttons()
        r = self.selected()
        if r and r.key != self.tail_key and not self.history_mode:
            self.start_tail(r)
        if self.h_scope.get() == "Selected runner":
            self.render_history()
        if self.nb.index("current") == 2:
            self.refresh_github_tab()

    def _update_buttons(self):
        r = self.selected()

        def state(ok):
            return "normal" if ok else "disabled"
        self.btns["start"].config(state=state(r and not r.online))
        self.btns["stop"].config(state=state(r and r.online))
        self.btns["restart"].config(state=state(r and r.online))
        self.btns["startup"].config(state=state(r and r.service))
        self.btns["labels"].config(state=state(r and core.gh_available()))
        for k in ("maint", "folder", "web", "remove", "debug"):
            self.btns[k].config(state=state(r))

    def _context_menu(self, event):
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        self.tree.selection_set(iid)
        r = self.runners[iid]
        m = tk.Menu(self, tearoff=False)
        m.add_command(label="Start", command=lambda: self.runner_action("start"), state="disabled" if r.online else "normal")
        m.add_command(label="Stop", command=lambda: self.runner_action("stop"), state="normal" if r.online else "disabled")
        m.add_command(label="Restart", command=lambda: self.runner_action("restart"), state="normal" if r.online else "disabled")
        m.add_separator()
        m.add_command(label="Show job history", command=lambda: (self.h_scope.set("Selected runner"),
                                                                self.render_history(), self.nb.select(1)))
        m.add_command(label="Disk & cleanup…", command=self.open_maintenance)
        m.add_command(label="Open folder", command=self.open_folder)
        m.add_command(label="Open _diag folder", command=self.open_diag)
        m.add_command(label="Open on GitHub", command=self.open_github)
        m.tk_popup(event.x_root, event.y_root)

    def _confirm_busy(self, r: RunnerInfo, action: str) -> bool:
        if action in ("stop", "restart") and r.status == "Busy":
            return messagebox.askyesno("Runner is busy", f"'{r.name}' is running a job ({r.current_job or 'unknown'}).\n"
                                       f"{action.title()} anyway? The job will be cancelled/fail.")
        return True

    def _do_action(self, r: RunnerInfo, action: str):
        if r.service:
            PLATFORM.service_action(r.service, action, r.root)
            return
        if action in ("stop", "restart"):
            pids = []
            with self._managed_lock:
                p = self.managed.pop(r.key, None)
            if p is not None and p.poll() is None and IS_WIN:
                pids.append(p.pid)
            if r.listener_pid:
                pids.append(r.listener_pid)
            if not pids:
                raise RuntimeError("No running listener process found for this runner.")
            PLATFORM.stop_interactive(pids)
            self.log_from_thread(f"{r.name}: stopped process(es) {pids}")
        if action in ("start", "restart"):
            if action == "restart":
                time.sleep(1.5)
            if not (r.root / PLATFORM.run_script).exists():
                raise RuntimeError(f"{PLATFORM.run_script} not found in {r.root}")
            proc = PLATFORM.start_interactive(r.root)
            with self._managed_lock:
                self.managed[r.key] = proc
            self.log_from_thread(f"{r.name}: started interactively.")

    def runner_action(self, action: str, r: RunnerInfo | None = None):
        r = r or self.selected()
        if not r or not self._confirm_busy(r, action):
            return

        def done(res, err):
            if err:
                self.console_write(f"{action} '{r.name}' failed: {err}", "err")
                messagebox.showerror("Runner", f"{action.title()} failed:\n{err}")
            else:
                self.console_write(f"{action} '{r.name}': done", "hdr")
            self.after(1200, self.refresh)

        self.console_write(f"{action} '{r.name}' ({r.mode})...", "hdr")
        self.bg(lambda: self._do_action(r, action), done, label=f"{action.title()}ing {r.name}...")

    def all_action(self, action: str):
        targets = [r for r in self.runners.values() if (not r.online if action == "start" else r.online)]
        if not targets:
            self.set_status(f"Nothing to {action}.")
            return
        names = ", ".join(r.name for r in targets)
        busy = [r.name for r in targets if r.status == "Busy"]
        msg = f"{action.title()} {len(targets)} runner(s)?\n\n{names}"
        if busy:
            msg += f"\n\n⚠ Busy (job will be cancelled): {', '.join(busy)}"
        if not messagebox.askyesno(f"{action.title()} all", msg):
            return

        def do():
            errors = []
            svc_targets = [r for r in targets if r.service]
            int_targets = [r for r in targets if not r.service]
            if svc_targets:
                try:
                    PLATFORM.service_actions_batch([r.service for r in svc_targets if r.service], action)
                    for r in svc_targets:
                        self.log_from_thread(f"{action} '{r.name}': done", "hdr")
                except Exception as e:
                    errors.append(f"Services: {e}")
                    self.log_from_thread(f"{action} services failed: {e}", "err")
            for r in int_targets:
                try:
                    self._do_action(r, action)
                    self.log_from_thread(f"{action} '{r.name}': done", "hdr")
                except Exception as e:
                    errors.append(f"{r.name}: {e}")
                    self.log_from_thread(f"{action} '{r.name}' failed: {e}", "err")
            if errors:
                raise RuntimeError("\n".join(errors))

        self.bg(do, lambda res, err: (err and messagebox.showerror(f"{action.title()} all", str(err)),
                                      self.after(1200, self.refresh)), label=f"{action.title()}ing all runners...")

    def set_startup(self, mode: str):
        r = self.selected()
        if not r or not r.service:
            return
        self.bg(lambda: PLATFORM.set_startup(r.service, mode),
                lambda res, err: (messagebox.showerror("Startup type", str(err)) if err
                                  else self.console_write(f"{r.name}: startup type → {mode}", "hdr"), self.refresh()),
                label="Changing startup type...")

    def open_maintenance(self):
        if r := self.selected():
            MaintenanceDialog(self, r)

    def _safe_open_path(self, p: Path):
        try:
            PLATFORM.open_path(p)
        except OSError as e:
            messagebox.showerror("Open path", str(e))

    def _safe_open_url(self, url: str):
        try:
            PLATFORM.open_url(url)
        except (OSError, ValueError) as e:
            messagebox.showerror("Open URL", str(e))

    def open_folder(self):
        if r := self.selected():
            self._safe_open_path(r.root)

    def open_diag(self):
        r = self.runners.get(self.tail_key or "") or self.selected()
        if r and (r.root / "_diag").exists():
            self._safe_open_path(r.root / "_diag")

    def open_github(self):
        r = self.selected()
        page = core.runners_page_url(r.url) if r and r.url else ""
        if page:
            self._safe_open_url(page)

    def _add_extra_runner(self, path: Path):
        key = core._norm(path)
        existing = {core._norm(Path(p)) for p in self.cfg["extra_runners"]}
        if key not in existing:
            self.cfg["extra_runners"].append(str(path.resolve()))
            core.save_config(self.cfg)

    def add_folder(self):
        d = filedialog.askdirectory(title="Select a runner folder (contains .runner)")
        if not d:
            return
        p = Path(d)
        if not (p / ".runner").exists():
            messagebox.showwarning("Not a runner", "That folder has no .runner file (not a configured runner).")
            return
        self._add_extra_runner(p)
        self.refresh()

    # ================================================================== register / remove
    def register_runner(self):
        dlg = RegisterDialog(self)
        self.wait_window(dlg)
        o = dlg.result
        if not o:
            return
        self.nb.select(3)

        def do():
            root = Path(o["dir"])
            root.mkdir(parents=True, exist_ok=True)
            if not (root / PLATFORM.config_script).exists():
                if not o["download"]:
                    raise RuntimeError(f"{PLATFORM.config_script} not found in {root}; enable download "
                                       "or extract the runner there.")
                core.download_runner(root, self.log_from_thread)
            args = ["--unattended", "--url", o["url"].rstrip("/"), "--token", o["token"], "--name", o["name"],
                    "--work", o["work"] or "_work"]
            if o["labels"]:
                args += ["--labels", o["labels"]]
            if o["group"]:
                args += ["--runnergroup", o["group"]]
            if o["replace"]:
                args.append("--replace")
            code = PLATFORM.configure(root, args, o["service"], self.log_from_thread, o["token"])
            if code != 0 or not (root / ".runner").exists():
                raise RuntimeError(f"{PLATFORM.config_script} exited with code {code}")
            return root

        def done(root, err):
            if err:
                self.console_write(f"Registration failed: {err}", "err")
                messagebox.showerror("Register runner", str(err))
                return
            self._add_extra_runner(Path(root))
            self.console_write(f"Runner registered in {root}", "hdr")
            if o["service"]:
                self.refresh()
                messagebox.showinfo("Registered", "Runner registered and installed as a service.")
            elif messagebox.askyesno("Registered", "Runner registered. Start it now (interactive)?"):
                self._pending_start_key = core._norm(Path(root))
                self.refresh()
            else:
                self.refresh()

        self.console_write(f"Registering runner '{o['name']}' for {o['url']}...", "hdr")
        self.bg(do, done, label="Registering runner...")

    def _start_key(self, key):
        if key in self.runners:
            self.tree.selection_set(key)
            self.runner_action("start", self.runners[key])

    def remove_runner(self):
        r = self.selected()
        if not r:
            return
        if not messagebox.askyesno("Remove runner",
                                   f"Unregister '{r.name}' from {r.url} and remove its local configuration"
                                   f"{' and service' if r.service else ''}?\n\nThe folder's files stay on disk."):
            return

        def start_removal(token: str | None):
            if not token:
                token = simpledialog.askstring(
                    "Removal token",
                    "Paste a removal token (GitHub → Settings → Actions → Runners → runner → Remove):",
                    show="•", parent=self,
                )
            if not token:
                return
            self.nb.select(3)

            def do():
                if not r.service and r.online:
                    self._do_action(r, "stop")
                    time.sleep(1)
                code = PLATFORM.unconfigure(r.root, token, bool(r.service), self.log_from_thread)
                if code != 0:
                    raise RuntimeError(f"{PLATFORM.config_script} remove exited with code {code}")

            def done(_, err):
                if err:
                    messagebox.showerror("Remove runner", str(err))
                else:
                    self.cfg["extra_runners"] = [
                        k for k in self.cfg["extra_runners"] if core._norm(Path(k)) != r.key
                    ]
                    core.save_config(self.cfg)
                    self.console_write(f"Runner '{r.name}' removed.", "hdr")
                self.refresh()

            self.bg(do, done, label=f"Removing {r.name}...")

        if core.gh_available():
            def got_tok(tok, err):
                if err:
                    self.console_write(f"gh could not fetch a removal token: {err}", "err")
                    start_removal(None)
                else:
                    self.console_write("Fetched removal token via gh.")
                    start_removal(tok)
            self.bg(lambda: core.gh_token(r.url, "remove-token"), got_tok, label="Fetching removal token...")
        else:
            start_removal(None)

    # ================================================================== labels / debug
    def edit_labels(self):
        r = self.selected()
        if not r:
            return

        def fetch():
            for g in core.gh_runners(r.url):
                if g.get("id") == r.agent_id or g.get("name") == r.name:
                    return g
            raise RuntimeError("This runner was not found on GitHub.")

        def got(g, err):
            if err:
                messagebox.showerror("Labels", str(err))
                return
            builtin = [l["name"] for l in g["labels"] if l.get("type") == "read-only"]
            custom = [l["name"] for l in g["labels"] if l.get("type") != "read-only"]
            new = simpledialog.askstring(
                "Edit labels", f"Built-in labels (fixed): {', '.join(builtin)}\n\n"
                               "Custom labels, comma separated (empty = remove all):",
                initialvalue=", ".join(custom), parent=self)
            if new is None:
                return
            labels = [x.strip() for x in new.split(",") if x.strip()]
            self.bg(lambda: core.gh_set_labels(r.url, g["id"], labels),
                    lambda res, e: (messagebox.showerror("Labels", str(e)) if e else
                                    self.console_write(f"{r.name}: labels now {', '.join(res)}", "hdr"),
                                    self.refresh_gh_status()))

        self.bg(fetch, got, label="Fetching labels...")

    def set_verbose(self, enable: bool):
        r = self.selected()
        if not r:
            return
        lines = [l for l in core.read_env_file(r.root) if l.split("=", 1)[0].strip().upper() not in DEBUG_KEYS]
        if enable:
            lines += [f"{k}=true" for k in DEBUG_KEYS]
        content = (("\n".join(lines) + "\n") if lines else "").encode("utf-8")
        env_path = r.root / ".env"

        def do():
            from rm_platform import is_reparse_or_symlink
            if is_reparse_or_symlink(env_path):
                raise RuntimeError(f"Refusing to write symlink: {env_path}")
            try:
                env_path.write_bytes(content)
            except PermissionError:
                b64 = base64.b64encode(content).decode()
                if IS_WIN:
                    from rm_platform import ps_quote
                    qp = ps_quote(env_path)
                    script = (
                        f"if ((Test-Path -LiteralPath {qp}) -and "
                        f"((Get-Item -LiteralPath {qp} -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) "
                        "{ throw 'Refusing to write reparse point' }; "
                        f"[IO.File]::WriteAllBytes({qp}, [Convert]::FromBase64String('{b64}'))"
                    )
                else:
                    import shlex
                    qp = shlex.quote(str(env_path))
                    script = f"[ ! -L {qp} ] && printf '%s' {b64} | base64 -d > {qp}"
                code, text = PLATFORM.run_elevated(script)
                if code != 0:
                    raise RuntimeError(text)

        def done(_, err):
            if err:
                messagebox.showerror("Verbose logging", str(err))
                return
            self.console_write(f"{env_path}: debug variables {'enabled' if enable else 'removed'}.", "hdr")
            if r.online and messagebox.askyesno("Restart needed",
                                                "The runner reads .env at startup. Restart it now to apply?"):
                self.runner_action("restart", r)
            else:
                self.refresh()

        self.bg(do, done)

    def set_repo_debug(self, enable: bool):
        r = self.selected()
        if not r:
            return
        p = core.parse_github_url(r.url)
        if not core.gh_available():
            messagebox.showwarning("gh not found", "Install and authenticate the GitHub CLI (gh auth login).")
            return
        if not p or not p[1]:
            messagebox.showwarning("Repo only", "This works for repository-level runners only.")
            return
        repo = f"{p[0]}/{p[1]}"
        verb = "set" if enable else "delete"
        if not messagebox.askyesno(
                "Repository debug variables",
                f"This will {verb} the Actions variables ACTIONS_STEP_DEBUG and ACTIONS_RUNNER_DEBUG on {repo}.\n\n"
                "With them set, every new workflow run in that repo produces step-level debug output. Continue?"):
            return

        def do():
            out = []
            for k in DEBUG_KEYS:
                try:
                    core.gh(["variable", verb, k, "-R", repo] + (["--body", "true"] if enable else []))
                    out.append(f"{k}: ok")
                except Exception as e:
                    out.append(f"{k}: {e}")
            return "\n".join(out)

        self.bg(do, lambda res, err: self.console_write(f"gh variable {verb} on {repo}:\n{res or err}", "hdr"))

    # ================================================================== GitHub data
    def _schedule_gh_refresh(self):
        self.refresh_gh_status()
        if self.nb.index("current") == 2:
            self.refresh_github_tab()
        self.after(int(self.cfg.get("github_refresh_seconds", 30)) * 1000, self._schedule_gh_refresh)

    def refresh_gh_status(self):
        if not core.gh_available() or not self.runners:
            return
        runners = list(self.runners.values())

        def do():
            info, errors = {}, []
            by_url: dict[str, list[RunnerInfo]] = {}
            for r in runners:
                if core.api_base(r.url):
                    by_url.setdefault(r.url, []).append(r)
            for url, rs in by_url.items():
                try:
                    gl = core.gh_runners(url)
                except Exception as e:
                    errors.append(str(e))
                    continue
                for r in rs:
                    for g in gl:
                        if g.get("id") == r.agent_id or g.get("name") == r.name:
                            info[r.key] = g
            return info, "; ".join(errors)

        def done(res, err):
            if res:
                self.gh_info, self.gh_error = res
                for r in self.runners.values():
                    if self.tree.exists(r.key):
                        self.tree.set(r.key, "github", self._row_values(r)[4])
        self.bg(do, done)

    def _on_tab(self, _e=None):
        if self.nb.index("current") == 2:
            self.refresh_github_tab()

    def refresh_github_tab(self):
        r = self.selected()
        if not core.gh_available():
            self.gh_msg.config(text="GitHub CLI (gh) not found. Install it and run 'gh auth login' to see "
                                    "runner status, workflow runs and labels.")
            return
        if not r:
            return
        p = core.parse_github_url(r.url)
        target_base = core.api_base(r.url)
        self.gh_title.config(text=f"{r.url.replace('https://github.com/', '')}")
        self.gh_tab_gen += 1
        req_gen = self.gh_tab_gen

        def do():
            runners = core.gh_runners(r.url)
            runs = core.gh_runs(r.url) if p and p[1] else []
            return runners, runs

        def done(res, err):
            if req_gen != self.gh_tab_gen:
                return
            if err:
                self.gh_msg.config(text=f"GitHub: {err}")
                return
            self.gh_msg.config(text="" if p and p[1] else "Organization runner: workflow runs are listed per repository.")
            runners, runs = res
            local_ids = {
                x.agent_id for x in self.runners.values()
                if x.agent_id is not None and core.api_base(x.url) == target_base
            }
            self.gh_rtree.delete(*self.gh_rtree.get_children())
            for g in runners:
                self.gh_rtree.insert("", "end", iid=str(g["id"]), tags=(g.get("status", ""),), values=(
                    g.get("name"), g.get("id"), g.get("status"), "yes" if g.get("busy") else "",
                    g.get("os"), ", ".join(l["name"] for l in g.get("labels", [])),
                    "yes" if g.get("id") in local_ids else ""))
            self.gh_runs_data = runs
            self.render_runs()
        self.bg(do, done)

    def render_runs(self):
        flt = self.runs_filter.get()
        self.gh_runs.delete(*self.gh_runs.get_children())
        for run in self.gh_runs_data:
            status, concl = run.get("status"), run.get("conclusion")
            if flt == "Queued / running" and status == "completed":
                continue
            if flt == "Failed" and concl != "failure":
                continue
            state = concl if status == "completed" else status
            created = run.get("created_at", "")
            start = core.ts_to_dt(created.replace("T", " ")) if created else None
            end = core.ts_to_dt(run.get("updated_at", "").replace("T", " ")) if status == "completed" else None
            self.gh_runs.insert("", "end", iid=str(run["id"]), tags=(state or "",), values=(
                run.get("run_number"), run.get("name"), run.get("display_title"), run.get("head_branch"),
                run.get("event"), state, (run.get("actor") or {}).get("login", ""), local_time(start),
                fmt_duration(start, end)))

    def _selected_run(self) -> dict | None:
        sel = self.gh_runs.selection()
        if not sel:
            messagebox.showinfo("Workflow runs", "Select a run first.")
            return None
        return next((x for x in self.gh_runs_data if str(x["id"]) == sel[0]), None)

    def run_open(self):
        if run := self._selected_run():
            self._safe_open_url(run.get("html_url", ""))

    def run_cancel(self):
        run = self._selected_run()
        if not run or not messagebox.askyesno("Cancel run", f"Cancel run #{run['run_number']} ({run['name']})?"):
            return
        repo = run["repository"]["full_name"]
        self.bg(lambda: core.gh_json(f"repos/{repo}/actions/runs/{run['id']}/cancel", "POST"),
                lambda res, err: (err and messagebox.showerror("Cancel", str(err)),
                                  self.after(2000, self.refresh_github_tab)))

    def run_rerun(self, failed_only: bool):
        run = self._selected_run()
        if not run:
            return
        what = "failed jobs of" if failed_only else "all jobs of"
        if not messagebox.askyesno("Re-run", f"Re-run {what} run #{run['run_number']} ({run['name']})?"):
            return
        repo = run["repository"]["full_name"]
        ep = "rerun-failed-jobs" if failed_only else "rerun"
        self.bg(lambda: core.gh_json(f"repos/{repo}/actions/runs/{run['id']}/{ep}", "POST"),
                lambda res, err: (err and messagebox.showerror("Re-run", str(err)),
                                  self.after(2000, self.refresh_github_tab)))

    def _open_actions_page(self):
        r = self.selected()
        p = core.parse_github_url(r.url) if r else None
        if p:
            self._safe_open_url(f"https://github.com/{p[0]}/{p[1]}/actions" if p[1] else f"https://github.com/{p[0]}")

    # ================================================================== history
    def load_history(self):
        runners = list(self.runners.values())
        self.bg(lambda: core.load_history(runners), self._history_loaded)

    def _history_loaded(self, recs, err):
        if err:
            self.console_write(f"History: {err}", "err")
            return
        self.history = recs or []
        self.render_history()

    def _filtered_history(self) -> list[core.JobRecord]:
        recs = self.history
        if self.h_scope.get() == "Selected runner" and (r := self.selected()):
            recs = [x for x in recs if core._norm(x.path.parent.parent) == r.key]
        res = self.h_result.get()
        if res != "All":
            recs = [x for x in recs if x.result == res]
        q = self.h_search.get().strip().lower()
        if q:
            recs = [x for x in recs if q in " ".join([x.job, x.runner, *x.meta.values(), *x.failed_steps]).lower()]
        return recs

    def render_history(self):
        recs = self._filtered_history()
        self.htree.delete(*self.htree.get_children())
        for i, x in enumerate(recs):
            self.htree.insert("", "end", iid=str(i), tags=(x.result,), values=(
                local_time(x.start), x.runner, x.meta.get("workflow", ""), x.job, x.meta.get("ref_name", ""),
                x.meta.get("event_name", ""), x.meta.get("run_number", ""), x.result,
                fmt_duration(x.start, x.end if x.result != "Running" else None), x.steps,
                ", ".join(x.failed_steps)))
        self._shown_history = recs
        done = [x for x in recs if x.result in ("Succeeded", "Failed", "Canceled", "Abandoned")]
        ok = sum(x.result == "Succeeded" for x in done)
        fin = [x.duration_s for x in done if x.result == "Succeeded" and x.duration_s]
        day = core.utcnow() - timedelta(days=1)
        last24 = sum(1 for x in recs if x.start and x.start > day)
        rate = f"{ok * 100 / len(done):.0f}%" if done else "—"
        avg = fmt_duration(datetime(2000, 1, 1), datetime(2000, 1, 1) + timedelta(seconds=sum(fin) / len(fin))) if fin else "—"
        self.h_stats.config(text=f"{len(recs)} jobs · {last24} in last 24h · success {rate} · avg successful run {avg}")
        self._draw_history_chart()

    def _draw_history_chart(self):
        c = self.h_canvas
        c.delete("all")
        recs = list(reversed(getattr(self, "_shown_history", [])[:60]))
        if not recs:
            c.create_text(8, 28, anchor="w", text="No jobs yet", fill="gray")
            return
        w, h = max(c.winfo_width(), 200), 56
        # Scale to the 90th percentile so one very long job can't flatten the rest (outliers are capped).
        ds = sorted(x.duration_s ** 0.5 for x in recs)
        maxd = ds[min(len(ds) - 1, int(len(ds) * 0.9))] or 1
        bw = min(18, (w - 200) / max(len(recs), 1))
        c.create_text(4, 4, anchor="nw", text=f"Last {len(recs)} jobs, oldest → newest", fill="gray", font=UI)
        c.create_text(4, 22, anchor="nw", text="bar height = duration", fill="gray", font=UI)
        for i, x in enumerate(recs):
            bh = max(3, min(1.0, x.duration_s ** 0.5 / maxd) * (h - 6))
            x0 = 190 + i * bw
            col = RESULT_COLORS.get(x.result, "#8c959f")
            c.create_rectangle(x0, h - 2 - bh, x0 + bw - 2, h - 2, fill=col, outline="",
                               tags=(f"bar{i}",))
            tip = f"{local_time(x.start)}  {x.job}  {x.result}  {fmt_duration(x.start, x.end)}"
            c.tag_bind(f"bar{i}", "<Enter>", lambda e, t=tip: self.set_status(t))

    def _history_menu(self, event):
        iid = self.htree.identify_row(event.y)
        if not iid:
            return
        self.htree.selection_set(iid)
        x = self._shown_history[int(iid)]
        m = tk.Menu(self, tearoff=False)
        m.add_command(label="View log & steps", command=self.view_history_job)
        m.add_command(label="Open run on GitHub", command=lambda: self._safe_open_url(x.run_url),
                      state="normal" if x.run_url else "disabled")
        m.add_command(label="Open log file", command=lambda: self._safe_open_path(x.path))
        m.tk_popup(event.x_root, event.y_root)

    def view_history_job(self):
        sel = self.htree.selection()
        if not sel:
            return
        x = self._shown_history[int(sel[0])]
        root = x.path.parent.parent
        r = self.runners.get(core._norm(root)) or RunnerInfo(root=root, name=x.runner)
        self.start_tail(r, static=[x.path])
        self.log_title.config(text=f"History: {x.job}  —  {x.path.name}")
        self.nb.select(0)

    def back_to_live(self):
        if r := self.selected():
            self.start_tail(r)

    # ================================================================== log viewer
    def start_tail(self, r: RunnerInfo, static: list[Path] | None = None):
        if self.tailer:
            self.tailer.stop()
        self.tail_gen += 1
        self.tail_key = r.key
        self.history_mode = static is not None
        self.tail_live = False
        self.buffer.clear()
        self.tracker.reset()
        self._render_job()
        self.logtext.configure(state="normal")
        self.logtext.delete("1.0", "end")
        self.logtext.configure(state="disabled")
        if self.history_mode:
            self.live_btn.pack(side="right")
        else:
            self.live_btn.pack_forget()
            self.log_title.config(text=f"{r.name}  —  {r.root / '_diag'}  (live)")
        if not (r.root / "_diag").exists():
            self._append([("!", "No _diag folder yet — the runner has not been started.", "dim")])
            return
        self.tailer = LogTailer(r.root, self.logq, self.tail_gen, static_files=static)
        self.tailer.start()

    def _drain_logs(self):
        batch = []
        budget = 5000
        try:
            while budget > 0:
                ev = self.logq.get_nowait()
                if ev[0] != self.tail_gen:
                    continue
                kind = ev[1]
                if kind == "lines":
                    src, lines = ev[2], ev[3]
                    for line in lines:
                        self.tracker.feed(src, line, self.tail_live)
                        item = (src, line, classify(src, line))
                        self.buffer.append(item)
                        batch.append(item)
                    budget -= len(lines)
                elif kind == "file":
                    src, path, initial = ev[2], ev[3], ev[4]
                    if src == "W" and not initial:
                        self.tracker.reset(self.tracker.job if self.tracker.job and not self.tracker.steps else "")
                    if src in ("R", "W"):
                        item = ("·", f"──── {Path(path).name} ────", "dim")
                        self.buffer.append(item)
                        batch.append(item)
                elif kind == "backfill_done":
                    self.tail_live = True
                    item = ("·", "──── end of file ────" if self.history_mode else "──── live ────", "job")
                    self.buffer.append(item)
                    batch.append(item)
        except queue.Empty:
            pass
        if batch and not self.pause_var.get():
            self._append([b for b in batch if self._visible(b)])
        if self.tracker.changed:
            self._render_job()

    def _visible(self, item) -> bool:
        src, line, tag = item
        if src in self.src_vars and not self.src_vars[src].get():
            return False
        lvl = self.level_var.get()
        if lvl == "Hide JSON/continuation" and tag == "dim":
            return False
        if lvl == "Jobs & steps" and tag not in ("step", "job", "stepout", "err", "warn"):
            return False
        if lvl == "Warnings + errors" and tag not in ("err", "warn"):
            return False
        flt = self.filter_var.get().strip().lower()
        return not flt or flt in line.lower()

    def _append(self, items):
        if not items:
            return
        t = self.logtext
        at_bottom = t.yview()[1] >= 0.999
        args = []
        for src, line, tag in items:
            args += [f"{src}│ ", "src", line + "\n", tag]
        t.configure(state="normal")
        start_idx = t.index("end-1c")
        t.insert("end", *args)
        flt = self.filter_var.get().strip()
        if flt:
            idx = start_idx
            while idx := t.search(flt, idx, stopindex="end", nocase=True):
                col = int(idx.split(".")[1])
                end = f"{idx}+{len(flt)}c"
                if col >= 3:
                    t.tag_add("hit", idx, end)
                idx = end
        n = int(t.index("end-1c").split(".")[0])
        if n > MAX_LOG_LINES:
            t.delete("1.0", f"{n - MAX_LOG_LINES + 1}.0")
        t.configure(state="disabled")
        if self.follow_var.get() and (at_bottom or len(items) > 50) and not self.history_mode:
            t.see("end")

    def _schedule_rerender(self):
        if self._rerender_after:
            self.after_cancel(self._rerender_after)
        self._rerender_after = self.after(250, self._rerender)

    def _rerender(self):
        self._rerender_after = None
        self.logtext.configure(state="normal")
        self.logtext.delete("1.0", "end")
        self.logtext.configure(state="disabled")
        self._append([b for b in self.buffer if self._visible(b)])
        self.logtext.see("end")

    def _clear_log(self):
        self.buffer.clear()
        self._rerender()

    def _save_log(self):
        p = filedialog.asksaveasfilename(defaultextension=".log", filetypes=[("Log", "*.log"), ("All", "*.*")])
        if p:
            try:
                Path(p).write_text("\n".join(f"{s}| {l}" for s, l, t in self.buffer if self._visible((s, l, t))),
                                   encoding="utf-8")
            except OSError as e:
                messagebox.showerror("Save log", str(e))

    def _format_job_header(self) -> str:
        tr = self.tracker
        if not tr.job:
            return "— no job seen in the current worker log —"
        state = tr.result or ("Running" if tr.steps else "Starting")
        done = sum(1 for s in tr.steps if s["status"] != "Running")
        meta = tr.meta
        extra = " · ".join(x for x in [meta.get("workflow"), meta.get("repository"),
                                       meta.get("ref_name") and f"branch {meta['ref_name']}",
                                       meta.get("run_number") and f"run #{meta['run_number']}",
                                       meta.get("event_name"), meta.get("actor") and f"by {meta['actor']}"] if x)
        return (f"{tr.job}\n{extra}\n{state} · {done}/{len(tr.steps)} steps · "
                f"{fmt_duration(tr.started, tr.ended if tr.result else None)}")

    def _render_job(self):
        tr = self.tracker
        tr.changed = False
        self.job_label.config(text=self._format_job_header())
        self.run_btn.config(state="normal" if tr.run_url else "disabled")
        self.steps.delete(*self.steps.get_children())
        for i, s in enumerate(tr.steps):
            self.steps.insert("", "end", iid=str(i), tags=(s["status"],),
                              values=(s["name"], s["status"], fmt_duration(s["start"], s["end"])))
        if tr.steps:
            self.steps.see(str(len(tr.steps) - 1))

    def _open_tracked_run(self):
        if self.tracker.run_url:
            self._safe_open_url(self.tracker.run_url)

    def _tick_job_durations(self):
        tr = self.tracker
        if tr.job and not tr.result and tr.started:
            self.job_label.config(text=self._format_job_header())
        for i, s in enumerate(tr.steps):
            if s["status"] == "Running" and self.steps.exists(str(i)):
                self.steps.set(str(i), "dur", fmt_duration(s["start"], None))
        self.after(1000, self._tick_job_durations)

    def _jump_to_step(self, _event):
        sel = self.steps.selection()
        if not sel:
            return
        name = self.tracker.steps[int(sel[0])]["name"]
        idx = self.logtext.search(f"DisplayName='{name}'", "1.0", stopindex="end")
        if idx:
            self.logtext.see(idx)
            self.logtext.tag_remove("sel", "1.0", "end")
            self.logtext.tag_add("sel", idx, f"{idx} lineend")

    def _on_close(self):
        self._stats_stop.set()
        if self.tailer:
            self.tailer.stop()
        self.destroy()


# ==============================================================================
def set_window_icon(app: tk.Tk) -> None:
    try:
        if IS_WIN:
            ico = core.APP_DIR / "runner_manager.ico"
            if not ico.exists():
                core.write_ico(ico)
            app.iconbitmap(default=str(ico))
        else:
            imgs = [tk.PhotoImage(data=base64.b64encode(core.png_bytes(n)).decode()) for n in (32, 64)]
            app.iconphoto(True, *imgs)
            app._icons = imgs
    except (OSError, tk.TclError):
        pass


def main():
    args = sys.argv[1:]
    if len(args) == 2 and args[0] == "--write-icon":
        core.write_ico(Path(args[1]))
        return
    if len(args) == 3 and args[0] == "--write-png":
        Path(args[2]).write_bytes(core.png_bytes(int(args[1])))
        return
    if args and args[0] in ("--version", "-V"):
        print(f"{APP_NAME} {APP_VERSION}")
        return
    if IS_WIN:
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("GitHubRunnerManager")
        except Exception:
            pass
    app = App()
    set_window_icon(app)
    app.mainloop()


if __name__ == "__main__":
    main()

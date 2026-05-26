"""
autofire.py
===========

Dark-mode GUI front-end for the rekordbox cue -> Synesthesia OSC bridge.

You name a hot/memory cue in rekordbox like "S#2".  When the playhead
crosses that cue, autofire sends /playlist/position 2 to Synesthesia.

The GUI lets you:
  - Edit settings (paths, ports, deck) without touching JSON
  - Launch and quit rkbx_link from inside autofire
  - Reload the rekordbox XML, browse cues, run the test simulation
  - Start/stop the bridge live, watching everything in a log

Requires: python-osc (autofire will offer to pip-install it on first run).
Single file -- no companion script needed.

Run:
    python autofire.py
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from datetime import datetime
from dataclasses import dataclass, field
from pathlib import Path
import re
import xml.etree.ElementTree as ET
from tkinter import filedialog, messagebox, scrolledtext, simpledialog, ttk

def _import_osc():
    """Import python-osc names into module globals. Returns True on success."""
    global Dispatcher, ThreadingOSCUDPServer, SimpleUDPClient
    try:
        from pythonosc.dispatcher import Dispatcher as _D
        from pythonosc.osc_server import ThreadingOSCUDPServer as _S
        from pythonosc.udp_client import SimpleUDPClient as _C
    except ImportError:
        return False
    Dispatcher = _D
    ThreadingOSCUDPServer = _S
    SimpleUDPClient = _C
    return True


if not _import_osc():
    # python-osc is missing; offer a one-click install via tkinter.
    import tkinter as tk
    from tkinter import messagebox
    _r = tk.Tk()
    _r.withdraw()
    if messagebox.askyesno(
            "autofire — missing dependency",
            "python-osc is not installed yet.\n\n"
            "Install it now? This will run:\n\n"
            f"  {sys.executable} -m pip install python-osc"):
        import subprocess
        ret = subprocess.run(
            [sys.executable, "-m", "pip", "install", "python-osc"])
        if ret.returncode != 0 or not _import_osc():
            messagebox.showerror(
                "autofire",
                "pip install didn't succeed. Try running this in a terminal:\n\n"
                f"  {sys.executable} -m pip install python-osc")
            _r.destroy()
            sys.exit(1)
    else:
        _r.destroy()
        sys.exit(0)
    _r.destroy()

# ---------------------------------------------------------------------------
# Bridge logic (merged from rkbx_cue_bridge.py)
# ---------------------------------------------------------------------------

HERE = Path(__file__).parent
CONFIG_PATH = HERE / "rkbx_cue_bridge.config.json"

DEFAULT_CONFIG = {
    # Path to a rekordbox collection exported as XML
    # (rekordbox: File > Export Collection in xml format).
    "collection_xml": "rekordbox.xml",
    # Where rkbx_link sends its OSC (its osc.destination). We listen here.
    "rkbx_link_listen_host": "127.0.0.1",
    "rkbx_link_listen_port": 4460,
    # Synesthesia's OSC Input host/port (set in Synesthesia Settings > OSC).
    "synesthesia_host": "127.0.0.1",
    "synesthesia_port": 7000,
    # Which rkbx_link deck drives scenes: "master" (the audible deck) or
    # "1".."4" for a specific deck.
    "deck": "master",
    # Seconds: how close the playhead must get to a cue time to count as a
    # crossing. Covers both playing through and jumping onto a cue.
    "trigger_window_sec": 0.20,
}


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        with CONFIG_PATH.open() as f:
            text = f.read()
        try:
            cfg.update(json.loads(text))
        except json.JSONDecodeError as e:
            sys.exit(
                f"Could not read {CONFIG_PATH}:\n  {e}\n\n"
                "Most likely a Windows path with single backslashes. In JSON "
                "either use forward slashes:\n"
                '  "collection_xml": "B:/folder/rkbx.xml"\n'
                "or double every backslash:\n"
                '  "collection_xml": "B:\\\\folder\\\\rkbx.xml"')
    else:
        with CONFIG_PATH.open("w") as f:
            json.dump(DEFAULT_CONFIG, f, indent=2)
        print(f"Wrote default config to {CONFIG_PATH} -- edit it, then re-run.")
    return cfg


# ---------------------------------------------------------------------------
# rekordbox collection XML
# ---------------------------------------------------------------------------

@dataclass
class Cue:
    start: float       # seconds into the track
    name: str          # the cue's name/comment, e.g. "S#2"
    num: int           # hot cue index (-1 = memory cue, 0=A, 1=B, ...)


@dataclass
class Track:
    title: str
    artist: str
    album: str
    cues: list = field(default_factory=list)


def _norm(s):
    """Normalise a title/artist string for matching."""
    return (s or "").strip().lower()


def parse_collection(xml_path):
    """Parse a rekordbox collection XML. Returns dict keyed by
    (norm_title, norm_artist) -> Track."""
    path = Path(xml_path)
    if not path.exists():
        sys.exit(f"Collection XML not found: {path}\n"
                 "In rekordbox: File > Export Collection in xml format, "
                 "then point collection_xml in the config at it.")
    tree = ET.parse(path)
    root = tree.getroot()
    tracks = {}
    for tr in root.iter("TRACK"):
        # COLLECTION TRACKs have a Location attribute; PLAYLIST TRACKs are
        # just references (only a Key attribute). Skip the reference ones.
        if tr.get("Location") is None and tr.get("Name") is None:
            continue
        title = tr.get("Name", "")
        artist = tr.get("Artist", "")
        album = tr.get("Album", "")
        cues = []
        for pm in tr.findall("POSITION_MARK"):
            # Type 0 = cue point. Other types: 1 fade-in, 2 fade-out,
            # 3 load, 4 loop. We only care about cue points.
            try:
                start = float(pm.get("Start", "0"))
            except ValueError:
                continue
            name = pm.get("Name", "") or ""
            try:
                num = int(pm.get("Num", "-1"))
            except ValueError:
                num = -1
            cues.append(Cue(start=start, name=name, num=num))
        cues.sort(key=lambda c: c.start)
        t = Track(title=title, artist=artist, album=album, cues=cues)
        tracks[(_norm(title), _norm(artist))] = t
    return tracks


# ---------------------------------------------------------------------------
# Cue name -> OSC command
# ---------------------------------------------------------------------------

# Cue name -> Synesthesia OSC command.
# Only S#N / "Scene N" cues fire OSC. Playlist switching is done from the
# autofire GUI (Settings -> Synesthesia playlist), not from cue names.
SCENE_RE = re.compile(r"^\s*s(?:cene)?\s*#?\s*(\d+)\s*$", re.IGNORECASE)


def cue_to_osc(cue_name):
    """Translate a rekordbox cue name into an (osc_address, args) command
    for Synesthesia, or None if the name isn't a recognised command."""
    m = SCENE_RE.match((cue_name or "").strip())
    if m:
        return ("/playlist/position", [int(m.group(1))])
    return None


# ---------------------------------------------------------------------------
# Crossing detector
# ---------------------------------------------------------------------------

class DeckTracker:
    """Tracks one deck: its loaded track, playhead position, and which cues
    are "armed" to fire. A cue fires when the playhead enters a small window
    around the cue time; it re-arms once the playhead leaves that window."""

    def __init__(self, window_sec):
        self.window = window_sec
        self.title = ""
        self.artist = ""
        self.track = None          # Track object, or None if unmatched
        self.armed = {}            # cue index -> bool
        self._warned_missing = False

    def set_track(self, title, artist, collection):
        if _norm(title) == _norm(self.title) and \
           _norm(artist) == _norm(self.artist):
            return False  # no change
        self.title = title
        self.artist = artist
        self.track = collection.get((_norm(title), _norm(artist)))
        self.armed = {}
        self._warned_missing = False
        return True

    def crossings(self, pos):
        """Given the current playhead position (seconds), return a list of
        cue names that should fire this update."""
        fired = []
        if self.track is None:
            return fired
        for i, cue in enumerate(self.track.cues):
            in_zone = cue.start <= pos < cue.start + self.window
            armed = self.armed.get(i, True)
            if in_zone and armed:
                fired.append(cue.name)
                self.armed[i] = False
            elif not in_zone:
                self.armed[i] = True
        return fired


# ---------------------------------------------------------------------------
# Live bridge
# ---------------------------------------------------------------------------

def parse_osc_address(address):
    """Pull (deck, kind) out of an rkbx_link OSC address.
    Handles /1/time, /master/time, /time/master, /1/track/title, etc."""
    tokens = address.strip("/").split("/")
    deck = None
    for t in tokens:
        if t == "master" or t.isdigit():
            deck = t
            break
    if "time" in tokens:
        return deck, "time"
    if "track" in tokens and "title" in tokens:
        return deck, "title"
    if "track" in tokens and "artist" in tokens:
        return deck, "artist"
    return deck, None



# ---------------------------------------------------------------------------
# Theme
# ---------------------------------------------------------------------------

DARK = {
    "bg_deep":     "#16151a",   # window background
    "bg_panel":    "#1f1e25",   # frame surfaces
    "bg_input":    "#2a2932",   # entries / spinboxes
    "bg_log":      "#0f0e13",   # log area
    "fg":          "#e8e6ed",
    "fg_dim":      "#8a8693",
    "accent":      "#ff5c8a",   # the autofire pink
    "accent_dim":  "#c14571",
    "ok":          "#7fd682",
    "warn":        "#f0b76a",
    "border":      "#34323d",
}


def apply_theme(root):
    root.configure(bg=DARK["bg_deep"])
    s = ttk.Style()
    s.theme_use("clam")
    base = dict(background=DARK["bg_deep"], foreground=DARK["fg"],
                fieldbackground=DARK["bg_input"], bordercolor=DARK["border"],
                lightcolor=DARK["border"], darkcolor=DARK["border"],
                troughcolor=DARK["bg_panel"], focuscolor=DARK["accent"])
    s.configure(".", **base, font=("Segoe UI", 10))
    s.configure("TFrame", background=DARK["bg_deep"])
    s.configure("Panel.TFrame", background=DARK["bg_panel"])
    s.configure("TLabel", background=DARK["bg_deep"], foreground=DARK["fg"])
    s.configure("Panel.TLabel", background=DARK["bg_panel"], foreground=DARK["fg"])
    s.configure("Dim.TLabel", background=DARK["bg_deep"], foreground=DARK["fg_dim"])
    s.configure("Status.TLabel", background=DARK["bg_panel"], foreground=DARK["fg_dim"],
                font=("Segoe UI", 10))
    s.configure("StatusOn.TLabel", background=DARK["bg_panel"], foreground=DARK["ok"],
                font=("Segoe UI", 11, "bold"))
    s.configure("StatusOff.TLabel", background=DARK["bg_panel"], foreground=DARK["fg_dim"],
                font=("Segoe UI", 11, "bold"))
    s.configure("Heading.TLabel", background=DARK["bg_deep"], foreground=DARK["accent"],
                font=("Segoe UI", 10, "bold"))
    s.configure("Title.TLabel", background=DARK["bg_deep"], foreground=DARK["accent"],
                font=("Segoe UI", 18, "bold"))
    s.configure("Subtitle.TLabel", background=DARK["bg_deep"], foreground=DARK["fg_dim"],
                font=("Segoe UI", 10))
    s.configure("Credit.TLabel", background=DARK["bg_deep"], foreground=DARK["accent"],
                font=("Segoe UI", 12, "bold"))
    s.configure("TLabelframe", background=DARK["bg_panel"],
                bordercolor=DARK["border"], lightcolor=DARK["border"],
                darkcolor=DARK["border"])
    s.configure("TLabelframe.Label", background=DARK["bg_deep"],
                foreground=DARK["accent"], font=("Segoe UI", 10, "bold"))
    # Buttons
    s.configure("TButton", background=DARK["bg_panel"], foreground=DARK["fg"],
                bordercolor=DARK["border"], lightcolor=DARK["border"],
                darkcolor=DARK["border"], padding=(12, 6),
                font=("Segoe UI", 10))
    s.map("TButton",
          background=[("active", DARK["accent_dim"]), ("pressed", DARK["accent"])],
          foreground=[("active", "#ffffff")])
    s.configure("Accent.TButton", background=DARK["accent"], foreground="#ffffff",
                padding=(14, 7), font=("Segoe UI", 10, "bold"))
    s.map("Accent.TButton",
          background=[("active", DARK["accent_dim"]), ("pressed", DARK["accent_dim"])])
    s.configure("Danger.TButton", background=DARK["bg_panel"], foreground=DARK["warn"])
    s.map("Danger.TButton",
          background=[("active", DARK["warn"]), ("pressed", DARK["warn"])],
          foreground=[("active", "#000000")])
    # Inputs
    s.configure("TEntry", fieldbackground=DARK["bg_input"], foreground=DARK["fg"],
                insertcolor=DARK["fg"], bordercolor=DARK["border"])
    s.configure("TSpinbox", fieldbackground=DARK["bg_input"], foreground=DARK["fg"],
                arrowcolor=DARK["fg"], bordercolor=DARK["border"])
    s.configure("TCombobox", fieldbackground=DARK["bg_input"], foreground=DARK["fg"],
                background=DARK["bg_input"], arrowcolor=DARK["fg"])
    s.map("TCombobox", fieldbackground=[("readonly", DARK["bg_input"])])
    # Treeview (cue list popup)
    s.configure("Treeview", background=DARK["bg_input"], foreground=DARK["fg"],
                fieldbackground=DARK["bg_input"], bordercolor=DARK["border"])
    s.configure("Treeview.Heading", background=DARK["bg_panel"],
                foreground=DARK["accent"], font=("Segoe UI", 9, "bold"))
    s.map("Treeview", background=[("selected", DARK["accent_dim"])])


def now_ts():
    return datetime.now().strftime("%H:%M:%S")


# ---------------------------------------------------------------------------
# rkbx_link config editor
# ---------------------------------------------------------------------------

class RkbxConfigEditor:
    """Scrollable in-app editor for rkbx_link's plain-text config file.
    Preserves comment lines and blank lines so the file stays readable."""

    def __init__(self, parent, exe_path):
        self.config_path = Path(exe_path).parent / "config"
        if not self.config_path.exists():
            messagebox.showerror("rkbx_link config",
                                 f"Config not found:\n{self.config_path}")
            return
        try:
            text = self.config_path.read_text(encoding="utf-8")
        except Exception as e:
            messagebox.showerror("rkbx_link config",
                                 f"Couldn't read: {e}")
            return
        self.lines = self._parse(text)
        self.vars = {}
        self.dlg = tk.Toplevel(parent)
        self.dlg.title("rkbx_link config")
        self.dlg.geometry("820x680")
        self.dlg.configure(bg=DARK["bg_deep"])
        self.dlg.transient(parent)
        self._build()

    def _parse(self, text):
        out = []
        for raw in text.splitlines():
            s = raw.strip()
            if not s:
                out.append({"t": "blank", "raw": raw})
            elif s.startswith("#"):
                out.append({"t": "cmt", "raw": raw})
            else:
                parts = raw.split(None, 1)
                key = parts[0]
                val = parts[1].strip() if len(parts) > 1 else ""
                out.append({"t": "set", "key": key, "value": val})
        return out

    def _build(self):
        # Toolbar
        bar = ttk.Frame(self.dlg, padding=(10, 10, 10, 6))
        bar.pack(fill="x")
        ttk.Label(bar, text=str(self.config_path),
                  style="Subtitle.TLabel").pack(side="left")
        ttk.Button(bar, text="✕  Cancel",
                   command=self.dlg.destroy).pack(side="right", padx=(6, 0))
        ttk.Button(bar, text="💾  Save",
                   command=self._save,
                   style="Accent.TButton").pack(side="right")

        # Scrollable form
        outer = ttk.Frame(self.dlg)
        outer.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        canvas = tk.Canvas(outer, bg=DARK["bg_deep"], highlightthickness=0,
                           bd=0)
        sb = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=sb.set)
        canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        form = ttk.Frame(canvas, padding=4)
        win_id = canvas.create_window((0, 0), window=form, anchor="nw")

        def on_configure(_e=None):
            canvas.configure(scrollregion=canvas.bbox("all"))
            canvas.itemconfigure(win_id, width=canvas.winfo_width())
        form.bind("<Configure>", on_configure)
        canvas.bind("<Configure>", on_configure)

        def on_wheel(e):
            canvas.yview_scroll(int(-1 * (e.delta / 120)), "units")
        self.dlg.bind("<MouseWheel>", on_wheel)

        form.columnconfigure(1, weight=1)
        pending_cmts = []
        row = 0
        for ln in self.lines:
            if ln["t"] == "cmt":
                pending_cmts.append(ln["raw"].lstrip("#").strip())
            elif ln["t"] == "blank":
                pending_cmts = []
                # Add a thin spacer
                ttk.Frame(form, height=6).grid(row=row, column=0,
                                               columnspan=2, sticky="we")
                row += 1
            elif ln["t"] == "set":
                # Strip out any section-header comments (== ... ==) used as
                # group headers and render them bigger.
                grp_header = None
                normal_cmts = []
                for c in pending_cmts:
                    if c.startswith("==") and c.endswith("=="):
                        grp_header = c.strip("= ").strip()
                    else:
                        normal_cmts.append(c)
                pending_cmts = []
                if grp_header is not None:
                    ttk.Label(form, text=grp_header.upper(),
                              style="Heading.TLabel"
                              ).grid(row=row, column=0, columnspan=2,
                                     sticky="w", padx=4, pady=(10, 4))
                    row += 1
                for cmt in normal_cmts:
                    ttk.Label(form, text=cmt,
                              style="Dim.TLabel",
                              wraplength=720,
                              justify="left"
                              ).grid(row=row, column=0, columnspan=2,
                                     sticky="w", padx=4, pady=(4, 0))
                    row += 1
                var = tk.StringVar(value=ln["value"])
                self.vars[ln["key"]] = var
                ttk.Label(form, text=ln["key"]
                          ).grid(row=row, column=0, sticky="e",
                                 padx=(4, 8), pady=2)
                ttk.Entry(form, textvariable=var
                          ).grid(row=row, column=1, sticky="we",
                                 padx=4, pady=2)
                row += 1

    def _save(self):
        out = []
        for ln in self.lines:
            if ln["t"] == "set":
                new_val = self.vars[ln["key"]].get().strip()
                if new_val:
                    out.append(f"{ln['key']} {new_val}")
                else:
                    out.append(ln["key"])
            else:
                out.append(ln["raw"])
        try:
            self.config_path.write_text("\n".join(out) + "\n", encoding="utf-8")
        except Exception as e:
            messagebox.showerror("Save", f"Couldn't save: {e}")
            return
        self.dlg.destroy()
        messagebox.showinfo("Saved",
            "Saved. Restart rkbx_link for changes to take effect.")


# ---------------------------------------------------------------------------
# Autofire main window
# ---------------------------------------------------------------------------

class Autofire:
    def __init__(self, root):
        self.root = root
        root.title("autofire — rekordbox → Synesthesia")
        root.geometry("840x740")
        root.minsize(740, 600)
        apply_theme(root)

        self.cfg = load_config()
        # Extended config: keep rkbx_link.exe path too
        if "rkbx_link_exe" not in self.cfg:
            self.cfg["rkbx_link_exe"] = ""
        # If files live in the same folder as autofire.py, fill them in.
        self._autodetect_local_files()

        self.collection = {}
        self.tracker = None
        self.server = None
        self.worker_thread = None
        self.test_thread = None
        self.test_stop = threading.Event()
        self.rkbx_proc = None
        self.log_q = queue.Queue()
        # Auto-start bridge after launching rkbx_link
        self.autostart_var = tk.BooleanVar(value=bool(self.cfg.get("autostart_bridge", False)))
        # Heartbeat: when did we last receive any OSC from rkbx_link?
        self.last_osc_t = None

        self._build_ui()
        self._set_bridge_running(False)
        self._set_rkbx_running(False)
        self._reload_collection(silent=True)
        self.root.after(100, self._drain_log)
        self.root.after(750, self._poll_rkbx)
        self.root.after(500, self._update_heartbeat)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _autodetect_local_files(self):
        """If paths in the config are empty or missing on disk, look for
        sensible defaults in the same folder as autofire.py (the user can
        just drop everything in one folder and have it Just Work)."""
        # rkbx_link.exe next door
        exe = self.cfg.get("rkbx_link_exe", "")
        if not exe or not Path(exe).exists():
            local_exe = HERE / "rkbx_link.exe"
            if local_exe.exists():
                self.cfg["rkbx_link_exe"] = str(local_exe)

        # Collection XML next door (any of the common names)
        xml = self.cfg.get("collection_xml", "")
        if not xml or not Path(xml).exists():
            for name in ("rekordbox.xml", "rkbx.xml", "rkbox.xml",
                         "collection.xml"):
                cand = HERE / name
                if cand.exists():
                    self.cfg["collection_xml"] = str(cand)
                    break

    # ------------------------------------------------------------------
    # UI
    # ------------------------------------------------------------------

    def _build_ui(self):
        outer = ttk.Frame(self.root, padding=14)
        outer.pack(fill="both", expand=True)

        # Header — left: title block, right: credit ribbon
        head = ttk.Frame(outer)
        head.pack(fill="x", pady=(0, 10))
        left_head = ttk.Frame(head)
        left_head.pack(side="left", anchor="w")
        ttk.Label(left_head, text="autofire",
                  style="Title.TLabel").pack(anchor="w")
        ttk.Label(left_head, text="rekordbox cue → Synesthesia OSC bridge",
                  style="Subtitle.TLabel").pack(anchor="w")
        right_head = ttk.Frame(head)
        right_head.pack(side="right", anchor="e")
        ttk.Label(right_head, text="made by Alto",
                  style="Credit.TLabel").pack(anchor="e")
        ttk.Label(right_head, text="built with Claude  ✨",
                  style="Subtitle.TLabel").pack(anchor="e")

        # Settings
        sf = ttk.LabelFrame(outer, text="  Settings  ", padding=10)
        sf.pack(fill="x", pady=(0, 8))
        self._build_settings(sf)

        # rkbx_link launcher
        rf = ttk.LabelFrame(outer, text="  rkbx_link  ", padding=10)
        rf.pack(fill="x", pady=(0, 8))
        self._build_rkbx(rf)

        # Action row
        ar = ttk.Frame(outer)
        ar.pack(fill="x", pady=(0, 8))
        self.start_btn = ttk.Button(ar, text="▶  Start bridge",
                                    style="Accent.TButton", command=self._start)
        self.start_btn.pack(side="left")
        self.stop_btn = ttk.Button(ar, text="■  Stop", command=self._stop)
        self.stop_btn.pack(side="left", padx=(6, 12))
        ttk.Button(ar, text="↻  Reload XML",
                   command=self._reload_collection).pack(side="left", padx=(0, 6))
        ttk.Button(ar, text="📃  List cues",
                   command=self._show_cues).pack(side="left", padx=(0, 6))
        ttk.Button(ar, text="❔  Naming guide",
                   command=self._show_naming_help).pack(side="left", padx=(0, 6))
        ttk.Button(ar, text="🧪  Test track",
                   command=self._test).pack(side="left", padx=(0, 6))
        ttk.Button(ar, text="💾  Save settings",
                   command=self._save_config).pack(side="right")
        ttk.Button(ar, text="📦  Update deps",
                   command=self._update_deps).pack(side="right", padx=(0, 6))

        # Status panel
        st = ttk.Frame(outer, style="Panel.TFrame", padding=10)
        st.pack(fill="x", pady=(0, 8))
        self.state_var = tk.StringVar(value="● Idle")
        self.state_lbl = ttk.Label(st, textvariable=self.state_var,
                                   style="StatusOff.TLabel")
        self.state_lbl.grid(row=0, column=0, sticky="w")
        self.coll_var = tk.StringVar(value="No collection loaded.")
        ttk.Label(st, textvariable=self.coll_var,
                  style="Status.TLabel").grid(row=1, column=0, sticky="w", pady=(4, 0))
        self.track_var = tk.StringVar(value="No track loaded.")
        ttk.Label(st, textvariable=self.track_var,
                  style="Status.TLabel").grid(row=2, column=0, sticky="w", pady=(2, 0))
        self.hb_var = tk.StringVar(value="")
        self.hb_lbl = ttk.Label(st, textvariable=self.hb_var, style="Status.TLabel")
        self.hb_lbl.grid(row=3, column=0, sticky="w", pady=(2, 0))

        # Log
        lf = ttk.LabelFrame(outer, text="  Log  ", padding=8)
        lf.pack(fill="both", expand=True)
        self.log = scrolledtext.ScrolledText(
            lf, height=12, wrap="word",
            bg=DARK["bg_log"], fg=DARK["fg"],
            insertbackground=DARK["fg"],
            selectbackground=DARK["accent_dim"],
            relief="flat", borderwidth=0,
            font=("Consolas", 9))
        self.log.pack(fill="both", expand=True)
        self.log.configure(state="disabled")
        # Tags so we can colour different kinds of log lines
        self.log.tag_config("fire", foreground=DARK["accent"])
        self.log.tag_config("ok",   foreground=DARK["ok"])
        self.log.tag_config("warn", foreground=DARK["warn"])
        self.log.tag_config("dim",  foreground=DARK["fg_dim"])

    def _build_settings(self, parent):
        # Use a grid for tidy alignment
        parent.columnconfigure(1, weight=1)
        r = 0
        ttk.Label(parent, text="Collection XML:", style="Panel.TLabel"
                  ).grid(row=r, column=0, sticky="e", padx=(0, 8), pady=3)
        self.xml_var = tk.StringVar(value=self.cfg["collection_xml"])
        ttk.Entry(parent, textvariable=self.xml_var
                  ).grid(row=r, column=1, sticky="we", pady=3)
        ttk.Button(parent, text="Browse…",
                   command=self._browse_xml).grid(row=r, column=2, padx=(8, 0))
        r += 1
        ttk.Label(parent, text="rkbx_link listen port:", style="Panel.TLabel"
                  ).grid(row=r, column=0, sticky="e", padx=(0, 8), pady=3)
        self.rk_port_var = tk.IntVar(value=int(self.cfg["rkbx_link_listen_port"]))
        ttk.Spinbox(parent, from_=1, to=65535, textvariable=self.rk_port_var,
                    width=8).grid(row=r, column=1, sticky="w", pady=3)
        r += 1
        ttk.Label(parent, text="Synesthesia host : port:", style="Panel.TLabel"
                  ).grid(row=r, column=0, sticky="e", padx=(0, 8), pady=3)
        sub = ttk.Frame(parent)
        sub.grid(row=r, column=1, sticky="w", pady=3)
        self.syn_host_var = tk.StringVar(value=self.cfg["synesthesia_host"])
        ttk.Entry(sub, textvariable=self.syn_host_var, width=18).pack(side="left")
        ttk.Label(sub, text="   :   ", style="Panel.TLabel").pack(side="left")
        self.syn_port_var = tk.IntVar(value=int(self.cfg["synesthesia_port"]))
        ttk.Spinbox(sub, from_=1, to=65535, textvariable=self.syn_port_var,
                    width=8).pack(side="left")
        r += 1
        ttk.Label(parent, text="Deck:", style="Panel.TLabel"
                  ).grid(row=r, column=0, sticky="e", padx=(0, 8), pady=3)
        self.deck_var = tk.StringVar(value=str(self.cfg["deck"]))
        ttk.Combobox(parent, textvariable=self.deck_var, width=10,
                     values=["master", "1", "2", "3", "4"], state="readonly"
                     ).grid(row=r, column=1, sticky="w", pady=3)
        r += 1
        ttk.Label(parent, text="Trigger window (sec):", style="Panel.TLabel"
                  ).grid(row=r, column=0, sticky="e", padx=(0, 8), pady=3)
        self.window_var = tk.DoubleVar(value=float(self.cfg["trigger_window_sec"]))
        ttk.Spinbox(parent, from_=0.05, to=2.0, increment=0.05,
                    textvariable=self.window_var, width=8
                    ).grid(row=r, column=1, sticky="w", pady=3)
        r += 1
        ttk.Label(parent, text="Synesthesia playlist:", style="Panel.TLabel"
                  ).grid(row=r, column=0, sticky="e", padx=(0, 8), pady=3)
        plrow = ttk.Frame(parent)
        plrow.grid(row=r, column=1, sticky="we", pady=3)
        plrow.columnconfigure(0, weight=1)
        self.playlist_var = tk.StringVar(
            value=str(self.cfg.get("synesthesia_playlist", "")))
        plentry = ttk.Entry(plrow, textvariable=self.playlist_var)
        plentry.grid(row=0, column=0, sticky="we")
        plentry.bind("<Return>", lambda e: self._switch_playlist())
        ttk.Button(plrow, text="Switch now",
                   command=self._switch_playlist
                   ).grid(row=0, column=1, padx=(6, 0))

    def _build_rkbx(self, parent):
        parent.columnconfigure(1, weight=1)
        ttk.Label(parent, text="Executable:", style="Panel.TLabel"
                  ).grid(row=0, column=0, sticky="e", padx=(0, 8), pady=3)
        self.exe_var = tk.StringVar(value=self.cfg.get("rkbx_link_exe", ""))
        ttk.Entry(parent, textvariable=self.exe_var
                  ).grid(row=0, column=1, sticky="we", pady=3)
        ttk.Button(parent, text="Browse…",
                   command=self._browse_exe).grid(row=0, column=2, padx=(8, 0))
        btn_row = ttk.Frame(parent)
        btn_row.grid(row=1, column=0, columnspan=3, sticky="w", pady=(8, 0))
        self.rkbx_launch_btn = ttk.Button(btn_row, text="▶  Launch rkbx_link",
                                          command=self._launch_rkbx,
                                          style="Accent.TButton")
        self.rkbx_launch_btn.pack(side="left")
        self.rkbx_quit_btn = ttk.Button(btn_row, text="■  Quit rkbx_link",
                                        command=self._quit_rkbx)
        self.rkbx_quit_btn.pack(side="left", padx=(6, 6))
        ttk.Button(btn_row, text="📝  Edit config…",
                   command=self._edit_rkbx_config).pack(side="left", padx=(0, 12))
        self.rkbx_status_var = tk.StringVar(value="● not running")
        self.rkbx_status_lbl = ttk.Label(btn_row, textvariable=self.rkbx_status_var,
                                         style="Status.TLabel")
        self.rkbx_status_lbl.pack(side="left")
        # Auto-start row
        ttk.Checkbutton(parent,
                        text="Auto-start bridge when launching rkbx_link",
                        variable=self.autostart_var
                        ).grid(row=2, column=0, columnspan=3, sticky="w",
                               padx=4, pady=(8, 0))

    # ------------------------------------------------------------------
    # Logging
    # ------------------------------------------------------------------

    def _log(self, msg, tag=None):
        self.log_q.put((f"{now_ts()}  {msg}", tag))

    def _drain_log(self):
        try:
            while True:
                line, tag = self.log_q.get_nowait()
                self.log.configure(state="normal")
                self.log.insert("end", line + "\n", tag or "")
                self.log.see("end")
                self.log.configure(state="disabled")
        except queue.Empty:
            pass
        self.root.after(100, self._drain_log)

    # ------------------------------------------------------------------
    # Config helpers
    # ------------------------------------------------------------------

    def _ui_to_cfg(self):
        self.cfg["collection_xml"] = self.xml_var.get().strip()
        self.cfg["rkbx_link_listen_port"] = int(self.rk_port_var.get())
        self.cfg["synesthesia_host"] = self.syn_host_var.get().strip()
        self.cfg["synesthesia_port"] = int(self.syn_port_var.get())
        self.cfg["deck"] = self.deck_var.get().strip()
        self.cfg["trigger_window_sec"] = float(self.window_var.get())
        self.cfg["rkbx_link_exe"] = self.exe_var.get().strip()
        self.cfg["autostart_bridge"] = bool(self.autostart_var.get())
        self.cfg["synesthesia_playlist"] = self.playlist_var.get().strip()
        return self.cfg

    def _save_config(self):
        self._ui_to_cfg()
        with CONFIG_PATH.open("w") as f:
            json.dump(self.cfg, f, indent=2)
        self._log(f"Saved {CONFIG_PATH.name}", "dim")

    def _browse_xml(self):
        p = filedialog.askopenfilename(title="Pick rekordbox collection XML",
                                       filetypes=[("XML", "*.xml"), ("All", "*.*")])
        if p:
            self.xml_var.set(p)

    def _browse_exe(self):
        p = filedialog.askopenfilename(title="Find rkbx_link.exe",
                                       filetypes=[("Executable", "*.exe"),
                                                  ("All", "*.*")])
        if p:
            self.exe_var.set(p)

    # ------------------------------------------------------------------
    # Collection / cues
    # ------------------------------------------------------------------

    def _reload_collection(self, silent=False):
        self._ui_to_cfg()
        path = self.cfg["collection_xml"]
        if not path or not Path(path).exists():
            self.coll_var.set("No collection XML loaded.")
            if not silent:
                self._log(f"Collection XML not found: {path}", "warn")
            return
        try:
            self.collection = parse_collection(path)
        except SystemExit as e:
            self._log(f"XML parse error: {e}", "warn")
            return
        except Exception as e:
            self._log(f"XML parse error: {e}", "warn")
            return
        n_tracks = len(self.collection)
        n_scene = sum(1 for tr in self.collection.values()
                      for c in tr.cues if cue_to_osc(c.name))
        self.coll_var.set(
            f"{n_tracks} tracks loaded • {n_scene} scene cue(s) total")
        if not silent:
            self._log(f"Loaded {n_tracks} tracks ({n_scene} scene cues) from "
                      f"{Path(path).name}", "ok")

    def _show_cues(self):
        if not self.collection:
            messagebox.showinfo("Cues", "No collection loaded.")
            return
        win = tk.Toplevel(self.root)
        win.title("Scene cues")
        win.geometry("760x540")
        win.configure(bg=DARK["bg_deep"])
        frame = ttk.Frame(win, padding=8)
        frame.pack(fill="both", expand=True)
        tree = ttk.Treeview(frame, columns=("time", "name", "osc"),
                            show="tree headings")
        tree.heading("#0", text="Track")
        tree.heading("time", text="Time")
        tree.heading("name", text="Cue")
        tree.heading("osc", text="OSC")
        tree.column("#0", width=340)
        tree.column("time", width=70, anchor="center")
        tree.column("name", width=80, anchor="center")
        tree.column("osc", width=200)
        sb = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        total = 0
        for (_, _), tr in sorted(self.collection.items()):
            scene_cues = [c for c in tr.cues if cue_to_osc(c.name)]
            if not scene_cues:
                continue
            parent = tree.insert("", "end", text=f"{tr.title} — {tr.artist}",
                                 open=False)
            for c in scene_cues:
                cmd = cue_to_osc(c.name)
                mm, ss = divmod(c.start, 60)
                tree.insert(parent, "end",
                            values=(f"{int(mm):02d}:{ss:05.2f}",
                                    c.name, f"{cmd[0]} {cmd[1]}"))
                total += 1
        ttk.Label(win,
                  text=f"{total} scene cue(s) across the collection.",
                  style="Dim.TLabel").pack(side="bottom", anchor="w",
                                           padx=10, pady=4)

    # ------------------------------------------------------------------
    # Bridge start/stop
    # ------------------------------------------------------------------

    def _set_bridge_running(self, running):
        self.bridge_running = running
        self.start_btn.configure(state="disabled" if running else "normal")
        self.stop_btn.configure(state="normal" if running else "disabled")
        if running:
            self.state_var.set("● Running")
            self.state_lbl.configure(style="StatusOn.TLabel")
        else:
            self.state_var.set("● Idle")
            self.state_lbl.configure(style="StatusOff.TLabel")

    def _start(self):
        self._save_config()
        if not self.collection:
            self._reload_collection()
            if not self.collection:
                messagebox.showerror("Bridge",
                                     "Can't start without a collection XML.")
                return
        cfg = self.cfg
        try:
            self.syn_client = SimpleUDPClient(cfg["synesthesia_host"],
                                              int(cfg["synesthesia_port"]))
        except Exception as e:
            messagebox.showerror("Bridge", f"Synesthesia OSC client failed: {e}")
            return

        self.tracker = DeckTracker(float(cfg["trigger_window_sec"]))
        target_deck = str(cfg["deck"])

        def osc_handler(address, *args):
            self.last_osc_t = time.monotonic()
            deck, kind = parse_osc_address(address)
            if deck != target_deck or kind is None:
                return
            if kind == "title" and args:
                if self.tracker.set_track(str(args[0]),
                                          self.tracker.artist,
                                          self.collection):
                    self._announce_track()
            elif kind == "artist" and args:
                if self.tracker.set_track(self.tracker.title,
                                          str(args[0]),
                                          self.collection):
                    self._announce_track()
            elif kind == "time" and args:
                try:
                    pos = float(args[0])
                except (TypeError, ValueError):
                    return
                for cue_name in self.tracker.crossings(pos):
                    cmd = cue_to_osc(cue_name)
                    if cmd is None:
                        continue
                    addr, payload = cmd
                    try:
                        self.syn_client.send_message(addr, payload)
                    except Exception as e:
                        self._log(f"OSC send error: {e}", "warn")
                        continue
                    self._log(f"🔥 CUE '{cue_name}' → {addr} {payload}", "fire")

        disp = Dispatcher()
        disp.set_default_handler(osc_handler)
        try:
            self.server = ThreadingOSCUDPServer(
                (cfg["rkbx_link_listen_host"], int(cfg["rkbx_link_listen_port"])),
                disp)
        except OSError as e:
            messagebox.showerror("Bridge",
                f"Couldn't bind UDP port {cfg['rkbx_link_listen_port']}: {e}")
            return

        self._log(f"Listening on {cfg['rkbx_link_listen_host']}:"
                  f"{cfg['rkbx_link_listen_port']} (deck '{target_deck}')",
                  "ok")
        self._log(f"Synesthesia → {cfg['synesthesia_host']}:"
                  f"{cfg['synesthesia_port']}", "dim")
        # If the user has typed a playlist name, lock it in at bridge start.
        if self.playlist_var.get().strip():
            self._switch_playlist(silent=True)
        self.worker_thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.worker_thread.start()
        self._set_bridge_running(True)

    def _stop(self):
        if self.server:
            try:
                self.server.shutdown()
                self.server.server_close()
            except Exception:
                pass
            self.server = None
        self.worker_thread = None
        self._set_bridge_running(False)
        self.track_var.set("No track loaded.")
        self.last_osc_t = None
        self._log("Bridge stopped.", "dim")

    def _ui_call(self, fn):
        self.root.after(0, fn)

    def _announce_track(self):
        if self.tracker.track is None:
            text = (f"♪ '{self.tracker.title}' / '{self.tracker.artist}'"
                    "  — not in collection XML")
            self._ui_call(lambda: self.track_var.set(text))
            self._log(f"Track loaded: '{self.tracker.title}' / "
                      f"'{self.tracker.artist}' (not in XML, re-export?)",
                      "warn")
            return
        n = len(self.tracker.track.cues)
        n_scene = sum(1 for c in self.tracker.track.cues if cue_to_osc(c.name))
        text = (f"♪ '{self.tracker.title}' / '{self.tracker.artist}'  "
                f"— {n} cues • {n_scene} scene cue(s)")
        self._ui_call(lambda: self.track_var.set(text))
        self._log(f"Track loaded: '{self.tracker.title}'  "
                  f"({n_scene} scene cue(s))", "ok")

    # ------------------------------------------------------------------
    # Test mode
    # ------------------------------------------------------------------

    def _test(self):
        query = simpledialog.askstring("Test track",
            "Track title (substring) to simulate:", parent=self.root)
        if not query:
            return
        if not self.collection:
            self._reload_collection()
        match = None
        for tr in self.collection.values():
            if query.lower() in tr.title.lower():
                match = tr
                break
        if match is None:
            messagebox.showinfo("Test", f"No track matches '{query}'.")
            return
        self._ui_to_cfg()
        client = SimpleUDPClient(self.cfg["synesthesia_host"],
                                 int(self.cfg["synesthesia_port"]))
        tracker = DeckTracker(float(self.cfg["trigger_window_sec"]))
        tracker.title = match.title
        tracker.artist = match.artist
        tracker.track = match
        self._log(f"TEST: simulating '{match.title}' / '{match.artist}' @4x",
                  "ok")
        if self.test_thread and self.test_thread.is_alive():
            self.test_stop.set()
            self.test_thread.join(timeout=1)
        self.test_stop.clear()

        def worker():
            if not match.cues:
                self._log("(track has no cues)", "dim")
                return
            end = match.cues[-1].start + 2.0
            pos = 0.0
            step = 1.0 / 60
            while pos < end and not self.test_stop.is_set():
                for cue_name in tracker.crossings(pos):
                    cmd = cue_to_osc(cue_name)
                    if cmd:
                        client.send_message(cmd[0], cmd[1])
                        self._log(f"TEST t={pos:6.2f}s  🔥 '{cue_name}' "
                                  f"→ {cmd[0]} {cmd[1]}", "fire")
                pos += step * 4.0
                time.sleep(step)
            self._log("TEST done.", "dim")
        self.test_thread = threading.Thread(target=worker, daemon=True)
        self.test_thread.start()

    # ------------------------------------------------------------------
    # rkbx_link launcher
    # ------------------------------------------------------------------

    def _set_rkbx_running(self, running):
        self.rkbx_running = running
        if running:
            self.rkbx_launch_btn.configure(state="disabled")
            self.rkbx_quit_btn.configure(state="normal")
            self.rkbx_status_var.set("● running")
            self.rkbx_status_lbl.configure(style="StatusOn.TLabel")
        else:
            self.rkbx_launch_btn.configure(state="normal")
            self.rkbx_quit_btn.configure(state="disabled")
            self.rkbx_status_var.set("● not running")
            self.rkbx_status_lbl.configure(style="StatusOff.TLabel")

    def _launch_rkbx(self):
        exe = self.exe_var.get().strip()
        if not exe:
            messagebox.showerror("rkbx_link",
                                 "Pick the rkbx_link.exe file first.")
            return
        if not Path(exe).exists():
            messagebox.showerror("rkbx_link", f"Not found: {exe}")
            return
        self._save_config()
        cwd = str(Path(exe).parent)
        try:
            # Capture stdout so we can mirror rkbx_link output in our log.
            creationflags = 0
            if os.name == "nt":
                # CREATE_NO_WINDOW so no second terminal pops open
                creationflags = 0x08000000
            self.rkbx_proc = subprocess.Popen(
                [exe], cwd=cwd,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                bufsize=1, text=True, creationflags=creationflags)
        except Exception as e:
            messagebox.showerror("rkbx_link", f"Couldn't launch: {e}")
            return
        self._log(f"Launched rkbx_link from {cwd}", "ok")
        self._set_rkbx_running(True)
        if self.autostart_var.get() and not self.bridge_running:
            # Give rkbx_link a moment to bind its OSC source socket, then start.
            self.root.after(1500, self._start)

        # Reader thread — pipes rkbx_link output into our log
        def reader():
            try:
                for line in iter(self.rkbx_proc.stdout.readline, ''):
                    line = line.rstrip()
                    if not line:
                        continue
                    tag = None
                    low = line.lower()
                    if "connected to rekordbox" in low:
                        tag = "ok"
                    elif "failed" in low or "error" in low:
                        tag = "warn"
                    self._log(f"[rkbx_link] {line}", tag)
            except Exception:
                pass
        threading.Thread(target=reader, daemon=True).start()

    def _quit_rkbx(self):
        if self.rkbx_proc and self.rkbx_proc.poll() is None:
            try:
                self.rkbx_proc.terminate()
                self.rkbx_proc.wait(timeout=2)
            except Exception:
                try:
                    self.rkbx_proc.kill()
                except Exception:
                    pass
        self.rkbx_proc = None
        self._set_rkbx_running(False)
        self._log("rkbx_link stopped.", "dim")

    def _edit_rkbx_config(self):
        exe = self.exe_var.get().strip()
        if not exe:
            messagebox.showerror("rkbx_link", "Pick rkbx_link.exe first.")
            return
        if not Path(exe).exists():
            messagebox.showerror("rkbx_link", f"Not found: {exe}")
            return
        RkbxConfigEditor(self.root, exe)

    def _poll_rkbx(self):
        # Detect rkbx_link exiting on its own (e.g. user closed its window)
        if self.rkbx_proc and self.rkbx_proc.poll() is not None:
            self._log("rkbx_link exited.", "dim")
            self.rkbx_proc = None
            self._set_rkbx_running(False)
        self.root.after(750, self._poll_rkbx)

    # ------------------------------------------------------------------
    # Playlist switching (Synesthesia side)
    # ------------------------------------------------------------------

    def _switch_playlist(self, silent=False):
        """Send /playlist/select to Synesthesia with the current entry's
        value. Called from the Switch button, Enter in the entry, and once
        automatically when the bridge starts."""
        self._ui_to_cfg()
        name = self.playlist_var.get().strip()
        if not name:
            if not silent:
                self._log("Playlist name is empty.", "warn")
            return
        try:
            client = SimpleUDPClient(self.cfg["synesthesia_host"],
                                     int(self.cfg["synesthesia_port"]))
            client.send_message("/playlist/select", [name])
        except Exception as e:
            self._log(f"Switch failed: {e}", "warn")
            return
        self._log(f"Switched to Synesthesia playlist '{name}'", "ok")

    # ------------------------------------------------------------------
    # Heartbeat
    # ------------------------------------------------------------------

    def _update_heartbeat(self):
        if not self.bridge_running:
            self.hb_var.set("")
        elif self.last_osc_t is None:
            self.hb_var.set("◌  waiting for rkbx_link OSC…")
            self.hb_lbl.configure(style="Status.TLabel")
        else:
            dt = time.monotonic() - self.last_osc_t
            if dt < 1.5:
                self.hb_var.set(f"●  OSC alive  ({dt * 1000:5.0f} ms ago)")
                self.hb_lbl.configure(style="StatusOn.TLabel")
            else:
                self.hb_var.set(f"○  no OSC for {dt:.1f}s")
                self.hb_lbl.configure(style="StatusOff.TLabel")
        self.root.after(500, self._update_heartbeat)

    # ------------------------------------------------------------------
    # Naming help
    # ------------------------------------------------------------------

    def _show_naming_help(self):
        win = tk.Toplevel(self.root)
        win.title("Cue naming guide")
        win.geometry("620x540")
        win.configure(bg=DARK["bg_deep"])
        win.transient(self.root)
        outer = ttk.Frame(win, padding=18)
        outer.pack(fill="both", expand=True)
        ttk.Label(outer, text="Cue naming guide",
                  style="Title.TLabel").pack(anchor="w", pady=(0, 4))
        ttk.Label(outer,
                  text="Name a hot or memory cue in rekordbox using one of "
                       "these patterns. When the playhead crosses the cue, "
                       "autofire fires the matching OSC message to Synesthesia.",
                  style="Subtitle.TLabel", wraplength=560, justify="left"
                  ).pack(anchor="w", pady=(0, 14))

        def section(title):
            ttk.Label(outer, text=title, style="Heading.TLabel"
                      ).pack(anchor="w", pady=(10, 4))

        def row(name, fires, note=""):
            f = ttk.Frame(outer)
            f.pack(fill="x", pady=2)
            ttk.Label(f, text=f"  {name}", width=18,
                      style="Credit.TLabel").pack(side="left")
            ttk.Label(f, text=f"→  {fires}",
                      style="Panel.TLabel").pack(side="left")
            if note:
                ttk.Label(f, text=f"   {note}",
                          style="Subtitle.TLabel").pack(side="left")

        section("Jump to a scene")
        row("S#1", "/playlist/position 1")
        row("S#7", "/playlist/position 7")
        row("Scene 12", "/playlist/position 12", "(same as S#12)")

        section("Switch playlist")
        ttk.Label(outer,
                  text="  Playlists are NOT picked from cue names anymore. "
                       "Type the Synesthesia playlist name into the "
                       "\"Synesthesia playlist\" field in Settings and "
                       "click \"Switch now\" (or press Enter). The bridge "
                       "also auto-sends the current value once when you "
                       "click Start bridge.",
                  style="Subtitle.TLabel", wraplength=560, justify="left"
                  ).pack(anchor="w", padx=4, pady=4)

        section("Ignored (no fire)")
        ttk.Label(outer,
                  text="  Default time-based names (00:42), labels like "
                       "\"breakdown\" or \"drop\" — anything that "
                       "isn't an S#N / \"Scene N\" pattern.",
                  style="Subtitle.TLabel", wraplength=560, justify="left"
                  ).pack(anchor="w", padx=4, pady=4)

        section("Workflow tip")
        ttk.Label(outer,
                  text="  Build one Synesthesia playlist per set/mood. "
                       "Type its name in the GUI before pressing Start. "
                       "In rekordbox just keep cue names short: S#1, S#2, "
                       "S#3 … — the same S#N cues work for every playlist.",
                  style="Subtitle.TLabel", wraplength=560, justify="left"
                  ).pack(anchor="w", padx=4, pady=4)

        ttk.Button(outer, text="Got it",
                   command=win.destroy,
                   style="Accent.TButton").pack(anchor="e", pady=(18, 0))

    # ------------------------------------------------------------------
    # Update dependencies
    # ------------------------------------------------------------------

    def _update_deps(self):
        """Run `pip install --upgrade python-osc` in a worker thread and
        stream pip's output line-by-line into the log."""
        self._log("Updating dependencies: python-osc", "ok")
        cmd = [sys.executable, "-m", "pip", "install", "--upgrade", "python-osc"]

        def worker():
            try:
                proc = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    bufsize=1, text=True)
                for line in iter(proc.stdout.readline, ''):
                    line = line.rstrip()
                    if line:
                        self._log(f"[pip] {line}", "dim")
                proc.wait()
                if proc.returncode == 0:
                    self._log("Dependencies up to date ✓", "ok")
                else:
                    self._log(f"pip exited with code {proc.returncode}", "warn")
            except Exception as e:
                self._log(f"Update failed: {e}", "warn")
        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------------
    # Close
    # ------------------------------------------------------------------

    def _on_close(self):
        self.test_stop.set()
        if self.server:
            try:
                self.server.shutdown()
                self.server.server_close()
            except Exception:
                pass
        if self.rkbx_proc and self.rkbx_proc.poll() is None:
            try:
                self.rkbx_proc.terminate()
                self.rkbx_proc.wait(timeout=1)
            except Exception:
                try:
                    self.rkbx_proc.kill()
                except Exception:
                    pass
        self.root.destroy()


def main():
    root = tk.Tk()
    Autofire(root)
    root.mainloop()


if __name__ == "__main__":
    main()

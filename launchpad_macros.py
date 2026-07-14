"""
Launchpad Pro (MK1) -> Windows macro pad.

A self-contained Tkinter app that turns the 8x8 grid into a hotkey / macro pad.
Click a cell in the on-screen grid (or just press the physical pad) to assign:
  - a keyboard shortcut   (e.g. ctrl+shift+s)
  - typed text            (e.g. your email address)
  - open a file / app     (any .exe, document, folder, URL, or shortcut)
  - run a command line     (e.g. launching a Store app via its AUMID)

Pads light up color-coded by action type. Two modes:
  EDIT  - pressing a pad opens its editor (map by feel)
  RUN   - pressing a pad fires its command

Bindings are stored in bindings.json next to this file and can be hand-edited.
"""

import ctypes
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
from ctypes import wintypes
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import keyboard

try:
    import mido                            # generic MIDI backend (any controller)
except Exception:
    mido = None

try:
    # Optional: only needed for the Novation Launchpad 8x8 grid + RGB view.
    import launchpad_py as launchpad
    import launchpad_py.launchpad as lp_core   # submodule holding the Midi singleton
    import pygame.midi as pgmidi
except Exception:
    launchpad = None
    lp_core = None
    pgmidi = None

HERE = os.path.dirname(os.path.abspath(__file__))
BINDINGS_PATH = os.path.join(HERE, "bindings.json")
EXAMPLE_PATH = os.path.join(HERE, "bindings.example.json")
CONFIG_PATH = os.path.join(HERE, "config.json")   # remembers the chosen input device

# Sentinel for "auto-detect a Launchpad and use the 8x8 grid + RGB".
LAUNCHPAD_AUTO = "Launchpad (auto)"


def midi_input_ports():
    """All MIDI input port names visible via the generic backend (mido/rtmidi)."""
    if mido is None:
        return []
    try:
        return list(dict.fromkeys(mido.get_input_names()))   # de-duped, order-preserved
    except Exception:
        return []


def signature_of(msg):
    """A stable binding key for an incoming MIDI message, or None if not mappable.
    e.g. a pad/note -> 'note:60', a knob/button CC -> 'cc:21'."""
    if msg.type == "note_on" and getattr(msg, "velocity", 0) > 0:
        return f"note:{msg.note}"
    if msg.type == "control_change":
        return f"cc:{msg.control}"
    return None


def signature_label(sig):
    """Human label for a generic signature key, e.g. 'note:60' -> 'Note 60'."""
    if sig.startswith("note:"):
        return f"Note {sig.split(':', 1)[1]}"
    if sig.startswith("cc:"):
        return f"CC {sig.split(':', 1)[1]}"
    return sig

# Path of the "launch on login" shortcut in the user's Startup folder.
STARTUP_LNK = os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows",
                           "Start Menu", "Programs", "Startup", "Launchpad Macro Pad.lnk")


def _pythonw_path():
    """Prefer pythonw.exe (no console window) for the autostart shortcut."""
    exe = sys.executable
    if os.path.basename(exe).lower() == "python.exe":
        cand = os.path.join(os.path.dirname(exe), "pythonw.exe")
        if os.path.exists(cand):
            return cand
    return exe

# The 8x8 grid maps to device coordinates x=0..7 (left->right), y=1..8 (top->bottom).
# (Press-to-map confirms this orientation on your unit.)
GRID_COLS = 8
GRID_ROWS = 8

# Set False (or launch with --no-leds) to disable ALL output to the device LEDs.
# The on-screen grid still works. Useful as a safety/diagnostic if LED output ever
# destabilises the USB stack.
DEVICE_LEDS = "--no-leds" not in sys.argv

# Action type -> default pad LED color (Launchpad Pro RGB is 0..63 per channel)
# and the on-screen cell color.
TYPE_STYLE = {
    "none":   {"led": (0, 0, 0),    "bg": "#2b2b2b", "fg": "#777777", "tag": ""},
    "hotkey": {"led": (0, 45, 0),   "bg": "#1f7a1f", "fg": "#ffffff", "tag": "KEY"},
    "text":   {"led": (0, 30, 45),  "bg": "#1f5f7a", "fg": "#ffffff", "tag": "TXT"},
    "open":   {"led": (0, 0, 55),   "bg": "#2233aa", "fg": "#ffffff", "tag": "APP"},
    "run":    {"led": (55, 28, 0),  "bg": "#aa6a1f", "fg": "#ffffff", "tag": "RUN"},
}
TYPE_LABELS = {
    "none": "(empty)",
    "hotkey": "Keyboard shortcut",
    "text": "Type text",
    "open": "Open file / app",
    "run": "Run command",
}


def key_for(x, y):
    return f"{x},{y}"


# --- live MIDI-input enumeration via Windows winmm ---------------------------
# pygame/PortMidi caches its device list at init and does not reliably report a
# device being unplugged or powered off. winmm.midiInGetNumDevs() is a *live*
# query, so we use it to detect the Launchpad disappearing/reappearing.
try:
    _winmm = ctypes.WinDLL("winmm")

    class _MIDIINCAPSW(ctypes.Structure):
        _fields_ = [
            ("wMid", wintypes.WORD),
            ("wPid", wintypes.WORD),
            ("vDriverVersion", wintypes.UINT),
            ("szPname", wintypes.WCHAR * 32),
            ("dwSupport", wintypes.DWORD),
        ]

    def midi_input_names():
        names = []
        try:
            for i in range(_winmm.midiInGetNumDevs()):
                caps = _MIDIINCAPSW()
                if _winmm.midiInGetDevCapsW(i, ctypes.byref(caps), ctypes.sizeof(caps)) == 0:
                    names.append(caps.szPname)
        except Exception:
            pass
        return names
except Exception:
    def midi_input_names():
        return []


def launchpad_present():
    """True if Windows currently lists a Launchpad MIDI input (live, uncached)."""
    return any("launchpad" in n.lower() for n in midi_input_names())


class MacroApp:
    def __init__(self, root):
        self.root = root
        root.title("MIDI Macro Pad")
        root.configure(bg="#1a1a1a")

        self.bindings = {}          # "x,y" -> {"type":..., "value":..., "color":[r,g,b] (optional)}
        self.lp = None              # launchpad device handle
        self.mode = tk.StringVar(value="run")    # start live; "edit" or "run"
        self.midi_lock = threading.Lock()        # serialize all MIDI device access
        self._mgr_running = False                # connection-manager thread alive?
        self._mgr_gen = 0                         # bumped each (re)start so stale loops exit
        self.conn_thread = None
        self.pressed = set()        # pads currently held (debounce pressure events)
        self.events = queue.Queue() # (x, y) presses from the connection thread
        self.ui_queue = queue.Queue()            # (kind, payload) UI updates from that thread
        self.cells = {}             # "x,y" -> Tk Button

        # drag-to-move state
        self._drag_src = None
        self._drag_moved = False
        self._drag_target = None
        # connection indicator state
        self._conn_state = "off"    # "off" | "searching" | "connected"
        self._pulse_on = False

        # input-device selection (Launchpad grid vs generic MIDI-learn)
        self.input_device = LAUNCHPAD_AUTO   # LAUNCHPAD_AUTO or a mido input port name
        self.mido_in = None                  # open generic MIDI input (mido) or None
        self.learning = False                # armed to capture the next control?
        self.generic_tree = None
        self._load_config()

        self.tray_icon = None
        self._build_ui()
        self.load_bindings(silent=True)
        self.root.after(20, self._process_events)
        self.root.after(350, self._pulse)
        self.start_manager()        # auto-connect + auto-reconnect from launch
        self._setup_tray()
        if self.tray_icon is not None:
            self.root.protocol("WM_DELETE_WINDOW", self._hide_to_tray)
            self.root.bind("<Unmap>", self._on_unmap)
        else:
            self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        if "--tray" in sys.argv:                 # launched on boot -> start hidden in tray
            self.root.after(150, self.root.withdraw)

    # ---------- UI ----------
    def _build_ui(self):
        top = tk.Frame(self.root, bg="#1a1a1a")
        top.pack(fill="x", padx=10, pady=8)

        self.connect_btn = tk.Button(top, text="Connect device", width=14,
                                     command=self.toggle_connect)
        self.connect_btn.pack(side="left", padx=3)

        self.led_dot = tk.Label(top, text="●", fg="#777", bg="#1a1a1a", font=("", 13))
        self.led_dot.pack(side="left", padx=(4, 0))

        tk.Label(top, text="Mode:", bg="#1a1a1a", fg="#ddd").pack(side="left", padx=(12, 2))
        tk.Radiobutton(top, text="Edit", variable=self.mode, value="edit",
                       bg="#1a1a1a", fg="#ddd", selectcolor="#444",
                       command=self._mode_changed).pack(side="left")
        tk.Radiobutton(top, text="Run", variable=self.mode, value="run",
                       bg="#1a1a1a", fg="#ddd", selectcolor="#444",
                       command=self._mode_changed).pack(side="left")

        tk.Button(top, text="Save", width=8, command=lambda: self.save_bindings()).pack(side="right", padx=3)
        tk.Button(top, text="Reload", width=8, command=lambda: self.load_bindings()).pack(side="right", padx=3)

        self.autostart_var = tk.BooleanVar(value=self._autostart_enabled())
        tk.Checkbutton(top, text="Start on login", variable=self.autostart_var,
                       command=lambda: self._set_autostart(self.autostart_var.get()),
                       bg="#1a1a1a", fg="#ddd", selectcolor="#444",
                       activebackground="#1a1a1a", activeforeground="#fff").pack(side="right", padx=(12, 6))

        # --- input device row ---
        dev = tk.Frame(self.root, bg="#1a1a1a")
        dev.pack(fill="x", padx=10, pady=(0, 4))
        tk.Label(dev, text="Input:", bg="#1a1a1a", fg="#ddd").pack(side="left", padx=(2, 4))
        self.device_var = tk.StringVar(value=self.input_device)
        self.device_combo = ttk.Combobox(dev, textvariable=self.device_var,
                                          state="readonly", width=32)
        self.device_combo.pack(side="left")
        self.device_combo.bind("<<ComboboxSelected>>", lambda e: self._on_device_selected())
        tk.Button(dev, text="↻", width=2, command=self._refresh_devices).pack(side="left", padx=4)
        self.learn_btn = tk.Button(dev, text="＋ Learn control", command=self._start_learn)
        self.learn_btn.pack(side="left", padx=8)

        self.status = tk.Label(self.root, text="Starting…", bg="#1a1a1a", fg="#9ad", anchor="w")
        self.status.pack(fill="x", padx=12)

        self.hint = tk.Label(self.root, text="", bg="#1a1a1a", fg="#666", anchor="w")
        self.hint.pack(fill="x", padx=12)

        # --- body: holds either the Launchpad 8x8 grid or the generic MIDI list ---
        self.body = tk.Frame(self.root, bg="#1a1a1a")
        self.body.pack(padx=12, pady=12, fill="both", expand=True)

        self.grid_frame = tk.Frame(self.body, bg="#1a1a1a")
        for r in range(GRID_ROWS):       # r=0 top
            for c in range(GRID_COLS):   # c=0 left
                x, y = c, r + 1
                b = tk.Button(self.grid_frame, width=9, height=3, relief="flat")
                b.xy = (x, y)
                b.grid(row=r, column=c, padx=2, pady=2)
                b.bind("<ButtonPress-1>", lambda e, x=x, y=y: self._on_press(e, x, y))
                b.bind("<B1-Motion>", self._on_motion)
                b.bind("<ButtonRelease-1>", self._on_release)
                b.bind("<ButtonPress-3>", lambda e, x=x, y=y: self._on_right_click(e, x, y))
                self.cells[key_for(x, y)] = b
                self._refresh_cell(x, y)

        self._build_generic_view()      # creates self.generic_frame + self.generic_tree
        self._refresh_devices()
        self._show_view()               # display the right body for the current device

    def _friendly(self, action):
        """A short, human label for what a pad does, regardless of action type."""
        if action.get("label"):
            return action["label"]
        t = action.get("type", "none")
        v = (action.get("value") or "").strip()
        if not v:
            return ""
        if t == "open":
            if "://" in v:                                  # a URL -> show the domain
                return v.split("://", 1)[1].split("/", 1)[0]
            name = os.path.basename(v.rstrip("\\/")) or v   # strip path
            base, _ext = os.path.splitext(name)             # drop .exe / .lnk etc.
            return base or name
        # hotkey / text / run: show the value itself (e.g. "ctrl+shift+s")
        return v

    def _refresh_cell(self, x, y):
        b = self.cells[key_for(x, y)]
        action = self.bindings.get(key_for(x, y), {"type": "none"})
        style = TYPE_STYLE.get(action.get("type", "none"), TYPE_STYLE["none"])
        disp = self._friendly(action)
        if len(disp) > 16:
            disp = disp[:15] + "…"
        if style["tag"] and disp:
            label = f"{style['tag']}\n{disp}"
        else:
            label = disp or style["tag"] or "·"
        b.configure(text=label, bg=style["bg"], fg=style["fg"],
                    activebackground=style["bg"])

    def _set_status(self, msg, color="#9ad"):
        self.status.configure(text=msg, fg=color)

    # ---------- drag to move / swap ----------
    def _cell_under(self, event):
        w = self.root.winfo_containing(event.x_root, event.y_root)
        return getattr(w, "xy", None)

    def _on_press(self, event, x, y):
        self._drag_src = (x, y)
        self._drag_moved = False
        self._drag_target = None

    def _on_motion(self, event):
        if not self._drag_src:
            return
        tgt = self._cell_under(event)
        if tgt and tgt != self._drag_src:
            self._drag_moved = True
        if tgt != self._drag_target:
            if self._drag_target:                       # un-highlight previous target
                self._refresh_cell(*self._drag_target)
            if tgt and tgt != self._drag_src:
                self.cells[key_for(*tgt)].configure(bg="#d8c24a", fg="#000")
            self._drag_target = tgt if tgt != self._drag_src else None

    def _on_release(self, event):
        src = self._drag_src
        self._drag_src = None
        if self._drag_target:
            self._refresh_cell(*self._drag_target)
            self._drag_target = None
        if not src:
            return
        tgt = self._cell_under(event)
        if tgt is None or tgt == src:
            if not self._drag_moved:                    # a plain click -> edit
                self.open_editor(*src)
            return
        self._move_or_swap(src, tgt)

    def _on_right_click(self, event, x, y):
        has = key_for(x, y) in self.bindings
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(label="Edit…", command=lambda: self.open_editor(x, y))
        menu.add_command(label="Clear pad", state=("normal" if has else "disabled"),
                         command=lambda: self._clear_pad(x, y))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _clear_pad(self, x, y):
        if self.bindings.pop(key_for(x, y), None) is None:
            return
        self._refresh_cell(x, y)
        self._light_pad(x, y)
        self.save_bindings()
        self._set_status(f"Cleared pad {x},{y}", "#9ad")

    def _move_or_swap(self, src, tgt):
        ks, kt = key_for(*src), key_for(*tgt)
        bs, bt = self.bindings.get(ks), self.bindings.get(kt)
        if bs is None and bt is None:
            return
        if bt is None:                                  # move into an empty pad
            self.bindings[kt] = bs
            self.bindings.pop(ks, None)
            verb = "Moved"
        elif bs is None:                                # drag empty onto full = pull it back
            self.bindings[ks] = bt
            self.bindings.pop(kt, None)
            verb = "Moved"
        else:                                           # both full -> swap
            self.bindings[ks], self.bindings[kt] = bt, bs
            verb = "Swapped"
        for pad in (src, tgt):
            self._refresh_cell(*pad)
            self._light_pad(*pad)
        self.save_bindings()
        self._set_status(f"{verb} pad {src[0]},{src[1]} <-> {tgt[0]},{tgt[1]}", "#9f9")

    # ---------- connection indicator pulse ----------
    def _pulse(self):
        if self._conn_state == "searching":
            self._pulse_on = not self._pulse_on
            self.led_dot.configure(fg="#ffae42" if self._pulse_on else "#5a3d10")
        elif self._conn_state == "connected":
            self.led_dot.configure(fg="#4caf50")
        else:
            self.led_dot.configure(fg="#777")
        self.root.after(350, self._pulse)

    def _mode_changed(self):
        if self.mode.get() == "run":
            self._set_status("RUN mode: press a pad to fire its command.", "#9f9")
        else:
            self._set_status("EDIT mode: press a pad (or click a cell) to map it.", "#9ad")

    # ---------- bindings persistence ----------
    def load_bindings(self, silent=False):
        # First run (e.g. fresh clone): seed from the shipped example, since the
        # personal bindings.json is gitignored and won't exist yet.
        if not os.path.exists(BINDINGS_PATH) and os.path.exists(EXAMPLE_PATH):
            try:
                with open(EXAMPLE_PATH, "r", encoding="utf-8") as src, \
                     open(BINDINGS_PATH, "w", encoding="utf-8") as dst:
                    dst.write(src.read())
            except Exception:
                pass
        if os.path.exists(BINDINGS_PATH):
            try:
                with open(BINDINGS_PATH, "r", encoding="utf-8") as f:
                    self.bindings = json.load(f)
            except Exception as e:
                if not silent:
                    messagebox.showerror("Load failed", str(e))
                return
        for r in range(GRID_ROWS):
            for c in range(GRID_COLS):
                self._refresh_cell(c, r + 1)
        self.refresh_leds()
        if not silent:
            self._set_status(f"Loaded {len(self.bindings)} bindings from bindings.json", "#9f9")

    def save_bindings(self):
        clean = {k: v for k, v in self.bindings.items() if v.get("type", "none") != "none"}
        with open(BINDINGS_PATH, "w", encoding="utf-8") as f:
            json.dump(clean, f, indent=2)
        self._set_status(f"Saved {len(clean)} bindings to bindings.json", "#9f9")

    # ---------- editor dialog ----------
    def open_editor(self, x, y):
        self.open_editor_key(key_for(x, y), f"Pad {x},{y}",
                             on_saved=lambda: (self._refresh_cell(x, y), self._light_pad(x, y)))

    def open_editor_key(self, bind_key, title=None, on_saved=None):
        """Edit the action bound to `bind_key` ('x,y' grid cell or 'note:'/'cc:' signature)."""
        title = title or bind_key
        action = self.bindings.get(bind_key, {"type": "none", "value": ""})
        dlg = tk.Toplevel(self.root)
        dlg.title(title)
        dlg.configure(bg="#222")
        dlg.transient(self.root)
        dlg.grab_set()

        tk.Label(dlg, text=title, bg="#222", fg="#fff",
                 font=("", 11, "bold")).grid(row=0, column=0, columnspan=3, pady=(10, 6), padx=10)

        tk.Label(dlg, text="Action:", bg="#222", fg="#ddd").grid(row=1, column=0, sticky="e", padx=6, pady=4)
        type_var = tk.StringVar(value=action.get("type", "none"))
        type_menu = ttk.Combobox(dlg, textvariable=type_var, state="readonly", width=22,
                                 values=[TYPE_LABELS[t] for t in TYPE_LABELS])
        type_menu.set(TYPE_LABELS[action.get("type", "none")])
        type_menu.grid(row=1, column=1, columnspan=2, sticky="w", padx=6, pady=4)

        tk.Label(dlg, text="Value:", bg="#222", fg="#ddd").grid(row=2, column=0, sticky="e", padx=6, pady=4)
        value_var = tk.StringVar(value=action.get("value", ""))
        value_entry = tk.Entry(dlg, textvariable=value_var, width=34)
        value_entry.grid(row=2, column=1, sticky="w", padx=6, pady=4)

        def browse():
            path = filedialog.askopenfilename(parent=dlg, title="Pick an app, file or shortcut")
            if path:
                value_var.set(path)
        browse_btn = tk.Button(dlg, text="Browse…", command=browse)
        browse_btn.grid(row=2, column=2, padx=6, pady=4)

        tk.Label(dlg, text="Label:", bg="#222", fg="#ddd").grid(row=3, column=0, sticky="e", padx=6, pady=4)
        label_var = tk.StringVar(value=action.get("label", ""))
        tk.Entry(dlg, textvariable=label_var, width=34).grid(row=3, column=1, sticky="w", padx=6, pady=4)
        tk.Label(dlg, text="(optional name shown on the pad)", bg="#222", fg="#666").grid(
            row=3, column=2, sticky="w", padx=2)

        hint = tk.Label(dlg, text="", bg="#222", fg="#9ad", wraplength=320, justify="left")
        hint.grid(row=4, column=0, columnspan=3, padx=10, pady=(2, 8), sticky="w")

        def label_to_type(label):
            for t, lbl in TYPE_LABELS.items():
                if lbl == label:
                    return t
            return "none"

        HINTS = {
            "none": "Pad does nothing.",
            "hotkey": "A key combo, e.g.  ctrl+c   alt+tab   ctrl+shift+s   media play/pause",
            "text": "Text that gets typed out, e.g. your email or a code snippet.",
            "open": "Full path to an .exe, document, folder, or a URL. Use Browse…",
            "run": "A command line, e.g.  notepad   or  explorer shell:AppsFolder\\<AUMID>",
        }

        def on_type_change(*_):
            t = label_to_type(type_var.get())
            hint.configure(text=HINTS.get(t, ""))
            browse_btn.configure(state="normal" if t in ("open", "run") else "disabled")
        type_var.trace_add("write", on_type_change)
        on_type_change()

        btns = tk.Frame(dlg, bg="#222")
        btns.grid(row=5, column=0, columnspan=3, pady=(4, 10))

        def save_and_close():
            t = label_to_type(type_var.get())
            if t == "none":
                self.bindings.pop(bind_key, None)
            else:
                entry = {"type": t, "value": value_var.get().strip()}
                lbl = label_var.get().strip()
                if lbl:
                    entry["label"] = lbl
                self.bindings[bind_key] = entry
            if on_saved:
                on_saved()
            self.save_bindings()
            dlg.destroy()

        def clear_and_close():
            self.bindings.pop(bind_key, None)
            if on_saved:
                on_saved()
            self.save_bindings()
            dlg.destroy()

        tk.Button(btns, text="Save", width=9, command=save_and_close).pack(side="left", padx=4)
        tk.Button(btns, text="Clear", width=9, command=clear_and_close).pack(side="left", padx=4)
        tk.Button(btns, text="Cancel", width=9, command=dlg.destroy).pack(side="left", padx=4)

        value_entry.focus_set()
        dlg.bind("<Return>", lambda e: save_and_close())
        dlg.bind("<Escape>", lambda e: dlg.destroy())

    # ---------- input device selection ----------
    def _load_config(self):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                dev = json.load(f).get("input_device")
            if isinstance(dev, str) and dev:
                self.input_device = dev
        except Exception:
            pass

    def _save_config(self):
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump({"input_device": self.input_device}, f, indent=2)
        except Exception:
            pass

    def _is_launchpad_mode(self, device=None):
        d = device if device is not None else self.input_device
        return d == LAUNCHPAD_AUTO or (isinstance(d, str) and "launchpad" in d.lower())

    def _refresh_devices(self):
        values = [LAUNCHPAD_AUTO] + midi_input_ports()
        if self.input_device not in values:      # keep an offline selection visible
            values.append(self.input_device)
        self.device_combo.configure(values=values)
        self.device_var.set(self.input_device)

    def _on_device_selected(self):
        new = self.device_var.get()
        if new == self.input_device:
            return
        self.input_device = new
        self._save_config()
        was = self._mgr_running
        if was:
            self.stop_manager()
        self._show_view()
        if was:
            self.start_manager()

    def _show_view(self):
        self.generic_frame.pack_forget()
        self.grid_frame.pack_forget()
        if self._is_launchpad_mode():
            self.grid_frame.pack()
            self.hint.configure(text="Click a pad to edit · drag a pad onto another to move/swap it")
            self.learn_btn.configure(state="disabled")
        else:
            self.generic_frame.pack(fill="both", expand=True)
            self.hint.configure(text="Press “＋ Learn control”, then hit a pad/key/knob on your "
                                     "controller to map it. Double-click a row to edit; Delete removes it.")
            self.learn_btn.configure(state="normal")
            self._refresh_generic_view()

    # ---------- generic MIDI (any controller) view ----------
    def _build_generic_view(self):
        self.generic_frame = tk.Frame(self.body, bg="#1a1a1a")
        cols = ("trigger", "label", "type", "value")
        tree = ttk.Treeview(self.generic_frame, columns=cols, show="headings", height=14)
        for c, w in (("trigger", 90), ("label", 150), ("type", 90), ("value", 330)):
            tree.heading(c, text=c.capitalize())
            tree.column(c, width=w, anchor="w")
        tree.pack(side="left", fill="both", expand=True)
        sb = ttk.Scrollbar(self.generic_frame, orient="vertical", command=tree.yview)
        sb.pack(side="left", fill="y")
        tree.configure(yscrollcommand=sb.set)
        tree.bind("<Double-1>", lambda e: self._edit_selected_generic())
        tree.bind("<Delete>", lambda e: self._delete_selected_generic())
        self.generic_tree = tree

    def _generic_bindings(self):
        return {k: v for k, v in self.bindings.items()
                if k.startswith("note:") or k.startswith("cc:")}

    def _refresh_generic_view(self):
        tree = self.generic_tree
        if tree is None:
            return
        tree.delete(*tree.get_children())

        def sortkey(kv):
            kind, num = kv[0].split(":", 1)
            return (kind, int(num) if num.isdigit() else 0)

        for k, a in sorted(self._generic_bindings().items(), key=sortkey):
            tree.insert("", "end", iid=k, values=(
                signature_label(k), a.get("label", ""), a.get("type", ""), a.get("value", "")))

    def _edit_selected_generic(self):
        sel = self.generic_tree.selection()
        if sel:
            self.open_editor_key(sel[0], signature_label(sel[0]),
                                 on_saved=self._refresh_generic_view)

    def _delete_selected_generic(self):
        for k in self.generic_tree.selection():
            self.bindings.pop(k, None)
        self._refresh_generic_view()
        self.save_bindings()

    def _start_learn(self):
        if self._is_launchpad_mode():
            return
        self.learning = True
        self._set_status("Learning… press a pad / key / knob on your controller.", "#fc9")

    def _handle_generic(self, sig):
        if self.learning:
            self.learning = False
            self._set_status(f"Learned {signature_label(sig)} — assign an action.", "#9f9")
            self.open_editor_key(sig, signature_label(sig), on_saved=self._refresh_generic_view)
            return
        if self.mode.get() == "run":
            action = self.bindings.get(sig)
            if action and action.get("type") != "none":
                self._run_action(action, signature_label(sig))
        else:
            self.open_editor_key(sig, signature_label(sig), on_saved=self._refresh_generic_view)

    def _generic_loop(self, gen=0):
        """Listen to the selected generic MIDI input via mido; emit signatures."""
        announced = False
        while self._mgr_running and self._mgr_gen == gen:
            if self.mido_in is None:
                names = midi_input_ports()
                match = next((n for n in names if n == self.input_device), None)
                if match is None and self.input_device:
                    match = next((n for n in names if self.input_device.lower() in n.lower()), None)
                if match is None:
                    if not announced:
                        self._ui("state", "searching")
                        self._ui("status", f"Waiting for MIDI device: {self.input_device}", "#fc9")
                        announced = True
                    time.sleep(1.0)
                    continue
                try:
                    self.mido_in = mido.open_input(match)
                except Exception:
                    time.sleep(1.0)
                    continue
                self._ui("state", "connected")
                self._ui("status", f"Connected: {match} — press a control.", "#9f9")
                announced = False
            try:
                msg = self.mido_in.poll()
            except Exception:
                try:
                    self.mido_in.close()
                except Exception:
                    pass
                self.mido_in = None
                self._ui("state", "searching")
                self._ui("status", "MIDI device disconnected — reconnecting…", "#fc9")
                announced = True
                continue
            if msg is None:
                time.sleep(0.003)
                continue
            sig = signature_of(msg)
            if sig:
                self.events.put(("sig", sig))

    # ---------- device / connection manager ----------
    def toggle_connect(self):
        if self._mgr_running:
            self.stop_manager()
        else:
            self.start_manager()

    def start_manager(self):
        if self._mgr_running:
            return
        self._mgr_running = True
        self._mgr_gen += 1
        gen = self._mgr_gen
        self._conn_state = "searching"
        self.connect_btn.configure(text="Disconnect")
        # Launchpad devices use the grid + RGB path; anything else the generic path.
        target = self._conn_loop if self._is_launchpad_mode() else self._generic_loop
        self.conn_thread = threading.Thread(target=target, args=(gen,), daemon=True)
        self.conn_thread.start()

    def stop_manager(self):
        self._mgr_running = False
        with self.midi_lock:
            try:
                if self.lp and DEVICE_LEDS:
                    self.lp.Reset()
            except Exception:
                pass
            self._close_midi(self.lp)
            self.lp = None
        try:
            if self.mido_in:
                self.mido_in.close()
        except Exception:
            pass
        self.mido_in = None
        self._conn_state = "off"
        self.connect_btn.configure(text="Connect device")
        self._set_status("Disconnected (auto-reconnect off). Click Connect device to resume.", "#9ad")

    def _try_open(self):
        """Open the Launchpad, fully re-initialising MIDI first.

        pygame caches the device list at midi.init() time and launchpad_py only
        inits once via a singleton, so a replugged device is invisible unless we
        tear MIDI down and bring it back up. Doing the hard reset on every attempt
        is what makes auto-reconnect actually detect the device coming back.
        """
        if launchpad is None or pgmidi is None:      # optional libs not installed
            return False
        with self.midi_lock:
            self._close_midi(self.lp)
            self.lp = None
            try:
                pgmidi.quit()
            except Exception:
                pass
            lp_core.Midi.instanceMidi = None         # force re-init on next instance
            try:
                lp = launchpad.LaunchpadPro()        # recreates singleton -> midi.init()
            except Exception:
                return False
            opened = False
            for args in [(0,), (1,), (0, "Standalone"), (0, "pro")]:
                try:
                    if lp.Open(*args):
                        opened = True
                        break
                except Exception:
                    continue
            if not opened:
                return False
            self.lp = lp
            if DEVICE_LEDS:
                try:
                    self.lp.Reset()             # clear any stale LEDs (1 message)
                except Exception:
                    pass
        return True

    def _close_midi(self, lp):
        """Cleanly close the PortMidi streams. launchpad_py leaves them open
        (its .close() calls are commented out), which makes the next quit/init
        cycle — and therefore reconnect — unreliable. Closing them first fixes that."""
        if not lp:
            return
        for stream in ("devIn", "devOut"):
            try:
                obj = getattr(lp.midi, stream, None)
                if obj is not None:
                    obj.close()
            except Exception:
                pass
        try:
            lp.Close()
        except Exception:
            pass

    def _drop_connection(self, msg):
        self._ui("state", "searching")
        self._ui("status", msg, "#fc9")
        with self.midi_lock:
            self._close_midi(self.lp)
            self.lp = None
        self.pressed.clear()

    def _conn_loop(self, gen=0):
        announced_search = False
        last_probe = 0.0
        while self._mgr_running and self._mgr_gen == gen:
            if self.lp is None:
                # Only touch MIDI once Windows actually reports the device present
                # (live winmm query) — avoids churning the driver while it's off.
                if not launchpad_present():
                    if not announced_search:
                        self._ui("state", "searching")
                        self._ui("status", "Searching for Launchpad… (turn it on / plug it in)", "#fc9")
                        announced_search = True
                    time.sleep(1.0)
                    continue
                # Device just appeared. Let Windows finish USB enumeration BEFORE we
                # open it or send any data. Hammering an MK1 mid-enumeration can stall
                # the USB stack and freeze ALL system input (keyboard + mouse).
                self._ui("state", "searching")
                self._ui("status", "Launchpad detected — initializing…", "#fc9")
                time.sleep(1.5)                      # USB settle window
                if not self._mgr_running:
                    break
                if self._try_open():
                    self.pressed.clear()
                    time.sleep(0.4)                  # brief settle before first output
                    if self.lp is not None:
                        self.refresh_leds()          # gentle, throttled — never a burst
                    self._ui("state", "connected")
                    self._ui("status", "Connected. RUN mode is live — press a pad to fire its command.", "#9f9")
                    announced_search = False
                    last_probe = time.monotonic()
                else:
                    time.sleep(1.0)                  # present but not openable yet; retry
                continue
            try:
                with self.midi_lock:
                    ev = self.lp.ButtonStateXY() if self.lp else []
            except Exception:
                self._drop_connection("Launchpad disconnected — reconnecting…")
                announced_search = True
                continue
            if ev and len(ev) >= 3:
                x, y, vel = ev[0], ev[1], ev[2]
                k = key_for(x, y)
                if vel > 0:
                    if k not in self.pressed:        # rising edge only (ignore pressure spam)
                        self.pressed.add(k)
                        if 0 <= x <= 7 and 1 <= y <= 8:
                            self.events.put(("pad", x, y))
                else:
                    self.pressed.discard(k)
            else:
                # No event: periodically verify the device still exists (catches a
                # silent power-off that PortMidi never reports as an error).
                now = time.monotonic()
                if now - last_probe >= 1.0:
                    last_probe = now
                    if not launchpad_present():
                        self._drop_connection("Launchpad turned off — reconnecting…")
                        announced_search = True
                        continue
                time.sleep(0.004)

    def _ui(self, kind, *payload):
        self.ui_queue.put((kind, payload))

    def _led_for(self, action):
        if not action:
            return (0, 0, 0)
        if "color" in action and isinstance(action["color"], list) and len(action["color"]) == 3:
            return tuple(action["color"])
        return TYPE_STYLE.get(action.get("type", "none"), TYPE_STYLE["none"])["led"]

    def _light_pad(self, x, y):
        if not DEVICE_LEDS:
            return
        r, g, b = self._led_for(self.bindings.get(key_for(x, y)))
        with self.midi_lock:
            if not self.lp:
                return
            try:
                self.lp.LedCtrlXY(x, y, r, g, b)
            except Exception:
                pass

    def refresh_leds(self):
        if not DEVICE_LEDS:
            return
        throttle = self.lp is not None
        for r in range(GRID_ROWS):
            for c in range(GRID_COLS):
                self._light_pad(c, r + 1)
                if throttle:
                    time.sleep(0.003)      # trickle out — never blast the USB-MIDI device

    # ---------- main-thread event pump ----------
    def _process_events(self):
        # UI updates marshalled from the connection thread
        try:
            while True:
                kind, payload = self.ui_queue.get_nowait()
                if kind == "status":
                    self._set_status(*payload)
                elif kind == "btn":
                    self.connect_btn.configure(text=payload[0])
                elif kind == "state":
                    self._conn_state = payload[0]
        except queue.Empty:
            pass
        # input events (grid presses OR generic MIDI signatures)
        try:
            while True:
                item = self.events.get_nowait()
                if item[0] == "pad":
                    _, x, y = item
                    if self.mode.get() == "run":
                        self._fire(x, y)
                    else:
                        self.open_editor(x, y)
                elif item[0] == "sig":
                    self._handle_generic(item[1])
        except queue.Empty:
            pass
        self.root.after(20, self._process_events)

    # ---------- action execution ----------
    def _fire(self, x, y):
        action = self.bindings.get(key_for(x, y))
        if not action or action.get("type") == "none":
            return
        self._flash(x, y)
        self._run_action(action, f"pad {x},{y}")

    def _run_action(self, action, source="control"):
        """Execute a binding's action. Device-agnostic (grid or generic MIDI)."""
        t, v = action.get("type"), action.get("value", "")
        try:
            if t == "hotkey":
                keyboard.send(v)
            elif t == "text":
                keyboard.write(v)
            elif t == "open":
                os.startfile(v)
            elif t == "run":
                # Launch via cmd's `start` so console apps (powershell, cmd) get
                # their own window, and GUI apps launch without a console flash.
                subprocess.Popen(f'start "" {v}', shell=True)
            else:
                return
            self._set_status(f"Fired {source}: {TYPE_LABELS.get(t, t)} -> {v}", "#9f9")
        except Exception as e:
            self._set_status(f"{source} error: {e}", "#f99")

    def _flash(self, x, y):
        if not DEVICE_LEDS:
            return
        with self.midi_lock:
            if not self.lp:
                return
            try:
                self.lp.LedCtrlXY(x, y, 63, 63, 63)   # white flash
            except Exception:
                return
        self.root.after(120, lambda: self._light_pad(x, y))

    # ---------- launch-on-login (autostart) ----------
    def _autostart_enabled(self):
        return os.path.exists(STARTUP_LNK)

    def _set_autostart(self, enable):
        try:
            if enable:
                self._create_startup_shortcut()
                self._set_status("Autostart ON — launches to the tray on login.", "#9f9")
            elif os.path.exists(STARTUP_LNK):
                os.remove(STARTUP_LNK)
                self._set_status("Autostart OFF — won't launch on login.", "#9ad")
        except Exception as e:
            self._set_status(f"Autostart change failed: {e}", "#f99")
        self.autostart_var.set(self._autostart_enabled())

    def _create_startup_shortcut(self):
        """Create the Startup-folder shortcut via a throwaway VBS (no extra deps)."""
        script = os.path.abspath(__file__)
        pyw = _pythonw_path()
        vbs = (
            'Set ws = CreateObject("WScript.Shell")\r\n'
            f'Set s = ws.CreateShortcut("{STARTUP_LNK}")\r\n'
            f's.TargetPath = "{pyw}"\r\n'
            f's.Arguments = """{script}"" --tray"\r\n'
            f's.WorkingDirectory = "{HERE}"\r\n'
            's.Description = "Launchpad Macro Pad (auto-start, tray)"\r\n'
            's.Save\r\n'
        )
        tmp = os.path.join(tempfile.gettempdir(), "_lp_mklnk.vbs")
        with open(tmp, "w", encoding="mbcs", errors="replace") as f:
            f.write(vbs)
        subprocess.run(["cscript", "//nologo", tmp],
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            os.remove(tmp)
        except Exception:
            pass

    def _tray_toggle_autostart(self, icon=None, item=None):
        self.root.after(0, lambda: self._set_autostart(not self._autostart_enabled()))

    # ---------- system tray ----------
    def _make_tray_image(self):
        from PIL import Image, ImageDraw
        img = Image.new("RGBA", (64, 64), (26, 26, 26, 255))
        d = ImageDraw.Draw(img)
        colors = [(76, 175, 80), (31, 95, 122), (34, 51, 170), (170, 106, 31)]
        for r in range(4):
            for c in range(4):
                x0, y0 = 6 + c * 14, 6 + r * 14
                d.rectangle([x0, y0, x0 + 10, y0 + 10], fill=colors[(r + c) % 4])
        return img

    def _setup_tray(self):
        try:
            import pystray
            menu = pystray.Menu(
                pystray.MenuItem("Show", self._tray_show, default=True),
                pystray.MenuItem("Start on login", self._tray_toggle_autostart,
                                 checked=lambda item: self._autostart_enabled()),
                pystray.MenuItem("Quit", self._tray_quit),
            )
            self.tray_icon = pystray.Icon("midi_macropad", self._make_tray_image(),
                                          "MIDI Macro Pad", menu)
            threading.Thread(target=self.tray_icon.run, daemon=True).start()
        except Exception:
            self.tray_icon = None

    def _tray_show(self, icon=None, item=None):
        self.root.after(0, self._do_show)

    def _do_show(self):
        self.root.deiconify()
        try:
            self.root.state("normal")
        except Exception:
            pass
        self.root.lift()
        self.root.focus_force()

    def _hide_to_tray(self):
        self.root.withdraw()
        self._set_status("Minimized to tray — still running. Click the tray icon to reopen.", "#9ad")

    def _on_unmap(self, event):
        if event.widget is self.root and self.root.state() == "iconic" and self.tray_icon is not None:
            self.root.withdraw()           # turn a minimize into a hide-to-tray

    def _tray_quit(self, icon=None, item=None):
        self.root.after(0, self._do_quit)

    def _do_quit(self):
        self._on_close()

    def _on_close(self):
        self.stop_manager()
        if self.tray_icon is not None:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    MacroApp(root)
    root.mainloop()

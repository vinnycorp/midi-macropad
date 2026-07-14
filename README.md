# MIDI Macro Pad

Turn **any MIDI controller** — pads, keys, knobs — into a Windows hotkey / macro pad.
Press a control to fire a keyboard shortcut, type text, open an app/file, or run a command.
Works with any class-compliant MIDI device, with a **first-class 8×8 grid + RGB mode for the
Novation Launchpad**.

No third-party middleware — just this script and a small Python runtime.

## Install & run
```powershell
pip install -r requirements.txt
python launchpad_macros.py
```
> `launchpad_py` + `pygame` are optional — they only enable the Launchpad grid/RGB view.
> Without them, the generic MIDI-learn mode still works with any other controller.

## Pick your controller
Use the **Input** dropdown at the top:
- **`Launchpad (auto)`** — auto-detects a connected Novation Launchpad and shows the 8×8
  colored grid (see *Launchpad mode* below).
- **Any other MIDI input** — switches to **generic MIDI-learn** mode (a mappings list).

Your choice is remembered in `config.json`.

## Generic mode (any controller) — MIDI learn
1. Pick your device from the **Input** dropdown (hit **↻** to rescan).
2. Click **`＋ Learn control`**, then **press a pad / play a key / turn a knob** on your
   controller. The app captures its MIDI signature (`Note 60`, `CC 21`, …).
3. Assign an **action** in the editor that pops up.
4. In **Run** mode, using that control fires the action. **Double-click** a row to edit it;
   **Delete** removes it.

Notes fire on press (note-on); note-off is ignored. Knobs/faders map by their CC number.

## Launchpad mode — 8×8 grid + RGB
With a Launchpad selected you get the full grid:
- **Auto-connects** and **auto-reconnects** on unplug/replug.
- **Edit** mode: press a physical pad (or click a cell) to map it; **drag** a cell onto
  another to move/swap. Pads light up **color-coded by action type**, and each cell shows a
  friendly preview (e.g. `ctrl+shift+s`).
- **Run** mode: pressing a pad fires its command.
- Color code: green = shortcut · cyan = type text · blue = open app/file · amber = run.

## Action types (both modes)
- **Keyboard shortcut** — `ctrl+c`, `alt+tab`, `ctrl+shift+s`, `play/pause media`, …
- **Type text** — types out an email, snippet, signature, etc.
- **Open file / app** — **Browse…** to any `.exe`, document, folder, or paste a URL.
- **Run command** — a command line, e.g. `notepad`, or a Windows Store app via
  `explorer shell:AppsFolder\<AUMID>`. Find an AUMID with:
  ```powershell
  Get-StartApps | Where-Object { $_.Name -like "*spotify*" }
  ```

## System tray & launch-on-login
- The app lives in the **system tray** and keeps running while hidden. Minimize or close (X)
  hides it (macros stay live). Tray menu → **Show** / **Quit**.
- **Start on login**: toggle via the checkbox in the window or the tray menu (checked =
  launches to the tray on login). It's just a Startup-folder shortcut, so **Task Manager →
  Startup apps** reflects it too.

## Files
- `launchpad_macros.py` — the app
- `bindings.example.json` — shipped example map (copied to `bindings.json` on first run)
- `bindings.json` — your personal map (git-ignored; safe to hand-edit)
- `config.json` — remembers your selected input device (git-ignored)

## Bindings format
Flat JSON keyed by trigger. Launchpad grid cells use `"x,y"` (x 0–7 left→right, y 1–8
top→bottom); generic controls use `"note:<n>"` or `"cc:<n>"`. Both can coexist.
```json
{
  "note:60": { "type": "hotkey", "value": "ctrl+c", "label": "Copy" },
  "0,1":     { "type": "run",    "value": "notepad", "label": "Notepad" }
}
```

## Troubleshooting
- **Sending keystrokes to elevated (admin) apps** requires running this script as admin too.
- **Device not found:** hit **↻** to rescan; make sure no other app (a DAW, etc.) is holding
  the device's MIDI ports.

### ⚠️ A USB-powered controller freezes the whole PC (keyboard + mouse) on power-on
Not a software bug — a **USB power-budget** problem. Power-hungry bus-powered controllers
(e.g. a Launchpad with 64 RGB LEDs) can, on power-on inrush, brown out a shared USB
controller/hub — and any keyboard/mouse on that same controller freeze with it until it
recovers.
- **Recovery:** unplug the controller's USB — input returns instantly.
- **Fix:** plug the controller into a **rear motherboard port** (separate controller) or a
  **powered USB hub**; don't share a front-port power budget with another hungry device
  (external HDD, etc.).

The app also softens its side: on connect it waits ~1.5s for USB enumeration, trickles LED
writes instead of blasting, and closes MIDI streams cleanly. `--no-leds` disables all device
LED output as a safety/diagnostic (the on-screen grid still works):
```powershell
python launchpad_macros.py --no-leds
```

## License
MIT — see [LICENSE](LICENSE).

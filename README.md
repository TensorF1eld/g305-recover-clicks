# G305 Low Debounce

A Windows tray app for the **Logitech G305 (Lightspeed)** that recovers real double-clicks the mouse's ~20 ms firmware debounce swallows. It reads the mouse's raw switch pins over HID++ (`0x1803`, `NRF_P0->IN`) and emits the missed click. Every recovered click comes from a real hardware bounce, not a timer or macro.

> [!WARNING]
> **Use at your own risk.** The app temporarily enables Logitech's hidden HID++ feature (`0x1E00`) and sets the mouse to 1000 Hz. It restores `0x1E00=0` on exit and never sends firmware/DFU commands, but it is unofficial and not affiliated with Logitech. Don't run it together with other tools that talk HID++ to the receiver (for example G HUB's exclusive use).

## Features

- Dark GUI with system tray icon, ACTIVE/PAUSED toggle and live CPS / recovered-bounce stats
- Left / right / both buttons, adjustable hold window, single-bounce-per-tap cap
- Idle battery saver, optional "Start with Windows" (minimized to tray)
- **Native C++20 engine** (Win32 overlapped HID I/O, `WM_INPUT`, `SendInput`) used automatically when `g305_native.dll` is present. Otherwise it falls back to the pure-Python engine.

Honest latency note: a recovered click arrives about 5.5-9 ms after the physical bounce. Most of that is the Lightspeed radio and USB return trip, which software can't remove.

## How it works

### The problem
The G305 has a ~20 ms firmware debounce. If a switch bounces or you double-click faster than that, the mouse swallows the second press and Windows never sees it. The raw switch state still exists inside the mouse, so this app reads it.

### The trick: read the switch pins directly
The G305's hidden HID++ 2.0 feature `0x1E00` unlocks `0x1803` (GPIO access). That returns the nRF52 `NRF_P0->IN` register, which holds the raw, **pre-debounce** state of the switch pins:

| Button | Pin | Mask |
|---|---|---|
| Left (LMB) | `P0.15` | `0x00008000` |
| Right (RMB) | `P0.16` | `0x00010000` |

The pins are active-low (0 = pressed). The app learns or confirms the pin on your first click.

### Where "333 Hz" comes from
One `0x1803` read is a wireless round trip: PC → receiver → mouse → receiver → PC. That takes about 12-16 ms. With one request in flight at a time, that gives roughly 100 Hz (about 10 ms between samples, measured).

So the app **pipelines** requests. It keeps **4 requests in flight** (`pipeline_depth = 4`), each tagged with a rotating software ID (1-15) so replies can be matched to requests. Replies then arrive about every **3 ms, which is about 333 Hz**. Measured on a G305: median 3.02 ms, max 3.99 ms. Depth 2 gives about 110 Hz and uses less battery ("Eco" in the app).

The mouse itself already reports to Windows at 1000 Hz, and the app makes sure `0x8060` is set to 1 ms. The 333 Hz stream is only for the extra raw-pin samples, not for normal clicks.

### Detecting a swallowed bounce (edge-stream state machine)
Windows tells the app about *real* button events through `WM_INPUT` Raw Input. The raw pin stream then reveals what the firmware hid:

1. **IMPACT:** while a button is held, the stream goes CLOSED → OPEN → CLOSED. That means a second contact happened that Windows never saw. The app emits a quick release-and-press.
2. **REPRESS:** after a real release, the pin goes CLOSED again while Windows still shows the button up. The app emits a press-and-release.

Guards stop false positives. Each sample's time is estimated from the calibrated one-way delay (`rx_est`, about 5.5-6 ms), stale packets from before the release are ignored, and a click that is too long (more than the hold window, 140 ms by default) is never treated as a bounce. "Single bounce per tap" caps recovery at one extra click, so you never get a triple click. A stuck-down failsafe releases the button if the stream shows it open twice while Windows thinks it is down. Every recovered click comes from a **real** pin transition, not a timer.

### Latency
- Normal clicks go straight over the mouse's own 1000 Hz link. The app adds **0 ms** to them.
- A recovered click lands about **5.5-9 ms** after the physical bounce. Roughly 5.5-6 ms of that is the one-way radio and USB return trip, plus up to ~3 ms waiting for the next 333 Hz slot. Software can't remove the radio leg.

### Components

```
 G305 mouse (nRF52) ──Lightspeed RF──> USB receiver ──HID++ 0x11/0x10──> PC
        │ NRF_P0->IN via 0x1803                                           │
        └───────────────────── 333 Hz pipelined reads ───────────────────┘
```

| Component | Role |
|---|---|
| `g305_app.pyw` | Tkinter dark GUI, Win32 tray icon, settings (`g305_settings.json`), picks the native or Python engine |
| `native/g305_native.cpp` → `g305_native.dll` | C++20 engine. Win32 **overlapped** `ReadFile`/`WriteFile` on the HID++ collections, so the next read is always pre-posted and writes never block. Also does `WM_INPUT`, `QueryPerformanceCounter` timing, `SendInput` (0.15 ms pulse) and the state machine |
| `g305_low_debounce.py` | Same engine in pure Python (`hidapi`). Used as fallback and for CLI testing |
| `hidpp_fw_info.py` | Read-only HID++ helpers (feature lookup, calls) |

The app **restores `0x1E00=0` on exit** and never sends DFU/firmware commands. When you leave the PC idle for 45 s, an idle battery saver pauses the 333 Hz polling and resumes it the moment you move or click.

### Limits
- Only clicks that the firmware actually swallowed *and* that the pin saw can be recovered.
- It depends on the mouse's hidden `0x1803` feature, so it only targets the G305 (Lightspeed).
- It is not a change to the mouse's firmware. To get a ~1 ms debounce you'd need a mouse that lets you configure it.

## Requirements

- Windows 10/11, Logitech G305 with its Lightspeed receiver (`VID 046D`, `PID C53F`)
- [Python 3.11+](https://www.python.org/downloads/) (tick **Add python.exe to PATH**)
- *Optional, for the native engine:* Visual Studio 2022 Build Tools (C++ workload + Windows SDK)

## Install

```powershell
git clone https://github.com/TensorF1eld/g305-recover-clicks.git
cd g305-recover-clicks
python -m pip install -r requirements.txt
```

### (Optional) Build the native engine

```powershell
powershell -ExecutionPolicy Bypass -File native\build.ps1
```

This produces `g305_native.dll` and `g305_native.exe` in the repo root. The app picks up the DLL automatically. The subtitle then reads **"Hardware 0x1803 · Native C++ Overlapped I/O"**. Set the environment variable `G305_FORCE_PYTHON=1` to force the Python engine.

### Put it on your Desktop

```powershell
powershell -ExecutionPolicy Bypass -File install_shortcut.ps1
```

This creates a **G305 Low Debounce** shortcut on your Desktop (OneDrive Desktops included). Double-click it to launch. Closing the window hides it to the tray. Right-click the tray icon to pause or quit. Tick **Start with Windows** in the app to launch it minimized at login.

You can also run it directly: `pythonw g305_app.pyw`.

## Command-line tools

```powershell
python g305_low_debounce.py --self-test     # Python engine live latency test
g305_native.exe --unit-test                  # offline C++ state-machine tests
g305_native.exe --self-test                  # native engine live latency test
```

Close the tray app before running a live `--self-test`, because only one program should talk to the receiver at a time.

## Files

| File | Purpose |
|---|---|
| `g305_app.pyw` | Tray/GUI app and controller (native or Python backend) |
| `g305_low_debounce.py` | Pure-Python engine and CLI |
| `native/` | C++20 engine, CLI and `build.ps1` |
| `hidpp_fw_info.py` | Read-only HID++ helper used by the Python engine |
| `install_shortcut.ps1` | Creates the Desktop shortcut |

## License

[MIT](LICENSE)

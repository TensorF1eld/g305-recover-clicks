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

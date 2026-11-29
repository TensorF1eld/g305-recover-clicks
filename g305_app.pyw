"""Standalone windowless Windows desktop app & system tray controller for G305 Low Debounce."""

from __future__ import annotations

import atexit
import ctypes
import ctypes.wintypes as wintypes
import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Any, Callable

APP_DIR = os.path.dirname(os.path.abspath(__file__))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

SETTINGS_PATH = os.path.join(APP_DIR, "g305_settings.json")
NATIVE_DLL_PATH = os.path.join(APP_DIR, "g305_native.dll")
ACTIVE_ICON_PATH = os.path.join(APP_DIR, "g305_app.ico")
PAUSED_ICON_PATH = os.path.join(APP_DIR, "g305_paused.ico")
MUTEX_NAME = "Local\\G305LowDebounceAppMutex"
TRAY_WND_CLASS = "G305LowDebounceTrayWnd"


class _SafeStream:
    """Thread-safe fallback stdio stream for pythonw.exe where stdout/stderr are None."""

    encoding = "utf-8"

    def __init__(self, sink: Callable[[str], None] | None = None) -> None:
        self._lock = threading.Lock()
        self._sink = sink
        self._buf = ""

    def set_sink(self, sink: Callable[[str], None] | None) -> None:
        with self._lock:
            self._sink = sink

    def write(self, data: str) -> int:
        if not data:
            return 0
        lines: list[str] = []
        with self._lock:
            sink = self._sink
            self._buf += data
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                stripped = line.rstrip("\r")
                if stripped:
                    lines.append(stripped)
        if sink is not None:
            for line in lines:
                try:
                    sink(line)
                except Exception:
                    pass
        return len(data)

    def flush(self) -> None:
        line = ""
        with self._lock:
            sink = self._sink
            if self._buf:
                line = self._buf.rstrip("\r\n")
                self._buf = ""
        if line and sink is not None:
            try:
                sink(line)
            except Exception:
                pass

    def isatty(self) -> bool:
        return False


_STDOUT_FALLBACK: _SafeStream | None = None
_STDERR_FALLBACK: _SafeStream | None = None


def install_stdio_fallback(sink: Callable[[str], None] | None = None) -> None:
    """Install non-crashing stdout/stderr streams when launched via pythonw.exe."""
    global _STDOUT_FALLBACK, _STDERR_FALLBACK
    if sys.stdout is None:
        _STDOUT_FALLBACK = _SafeStream(sink=sink)
        sys.stdout = _STDOUT_FALLBACK  # type: ignore[assignment]
    elif isinstance(sys.stdout, _SafeStream):
        sys.stdout.set_sink(sink)
    if sys.stderr is None:
        _STDERR_FALLBACK = _SafeStream(sink=sink)
        sys.stderr = _STDERR_FALLBACK  # type: ignore[assignment]
    elif isinstance(sys.stderr, _SafeStream):
        sys.stderr.set_sink(sink)


install_stdio_fallback()

import g305_low_debounce as g305  # noqa: E402

try:
    from PIL import Image, ImageDraw
except ImportError:  # pragma: no cover - Pillow verified present
    Image = None
    ImageDraw = None


DEFAULT_SETTINGS: dict[str, Any] = {
    "button": "both",
    "hold_ms": 140.0,
    "burst_ms": 45.0,
    "pipeline_depth": 4,
    "single_bounce_per_tap": True,
    "continuous_gpio": True,
    "idle_sleep_s": 45.0,
    "monitor_only": False,
}


def sanitize_settings(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Return validated settings dictionary with safe bounds."""
    data = dict(DEFAULT_SETTINGS)
    if isinstance(raw, dict):
        btn = raw.get("button", data["button"])
        if btn in ("both", "left", "right"):
            data["button"] = btn
        try:
            hold_ms = float(raw.get("hold_ms", data["hold_ms"]))
            data["hold_ms"] = round(max(40.0, min(200.0, hold_ms)), 1)
        except (TypeError, ValueError):
            pass
        try:
            burst_ms = float(raw.get("burst_ms", data["burst_ms"]))
            data["burst_ms"] = round(max(10.0, min(200.0, burst_ms)), 1)
        except (TypeError, ValueError):
            pass
        try:
            depth = int(raw.get("pipeline_depth", data["pipeline_depth"]))
            data["pipeline_depth"] = 4 if depth >= 3 else 2 if depth == 2 else 1
        except (TypeError, ValueError):
            pass
        data["single_bounce_per_tap"] = bool(
            raw.get("single_bounce_per_tap", data["single_bounce_per_tap"])
        )
        data["continuous_gpio"] = bool(raw.get("continuous_gpio", data["continuous_gpio"]))
        try:
            idle_s = float(raw.get("idle_sleep_s", data["idle_sleep_s"]))
            data["idle_sleep_s"] = 0.0 if idle_s <= 0.0 else round(max(5.0, min(600.0, idle_s)), 1)
        except (TypeError, ValueError):
            pass
        data["monitor_only"] = bool(raw.get("monitor_only", data["monitor_only"]))
    return data


def load_settings(path: str = SETTINGS_PATH) -> dict[str, Any]:
    """Load persisted settings JSON or return clean defaults."""
    if not os.path.isfile(path):
        return dict(DEFAULT_SETTINGS)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return sanitize_settings(json.load(fh))
    except Exception:
        return dict(DEFAULT_SETTINGS)


def save_settings(settings: dict[str, Any], path: str = SETTINGS_PATH) -> None:
    """Persist validated settings JSON atomically where possible."""
    clean = sanitize_settings(settings)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(clean, fh, indent=2)
    os.replace(tmp_path, path)


def _render_icon_ico(path: str, active: bool) -> None:
    """Render a crisp multi-resolution Windows .ico badge with PIL."""
    if Image is None or ImageDraw is None:
        return
    size = 256
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Dark rounded background badge
    draw.rounded_rectangle(
        (12, 12, 244, 244),
        radius=56,
        fill=(18, 22, 31, 255),
        outline=(54, 65, 86, 255),
        width=8,
    )

    # Minimal G305 teardrop mouse silhouette
    body_fill = (35, 43, 58, 255)
    body_outline = (226, 232, 240, 255) if active else (148, 163, 184, 255)
    draw.rounded_rectangle((68, 46, 188, 210), radius=58, fill=body_fill, outline=body_outline, width=10)
    # Button split seam and scroll wheel
    draw.line((68, 114, 188, 114), fill=body_outline, width=7)
    draw.line((128, 46, 128, 114), fill=body_outline, width=7)
    wheel_color = (16, 185, 129, 255) if active else (107, 114, 128, 255)
    draw.rounded_rectangle((119, 64, 137, 98), radius=9, fill=wheel_color)

    # Corner status indicator dot
    dot_fill = (16, 185, 129, 255) if active else (107, 114, 128, 255)
    dot_hi = (110, 231, 183, 255) if active else (156, 163, 175, 255)
    draw.ellipse((168, 164, 234, 230), fill=dot_fill, outline=(18, 22, 31, 255), width=8)
    draw.ellipse((184, 178, 204, 198), fill=dot_hi)

    img.save(path, format="ICO", sizes=[(16, 16), (32, 32), (48, 48), (64, 64)])


def ensure_app_icons(app_dir: str = APP_DIR, force: bool = False) -> tuple[str, str]:
    """Ensure active and paused .ico files exist and return their paths."""
    active_path = os.path.join(app_dir, "g305_app.ico")
    paused_path = os.path.join(app_dir, "g305_paused.ico")
    if force or not os.path.isfile(active_path):
        _render_icon_ico(active_path, active=True)
    if force or not os.path.isfile(paused_path):
        _render_icon_ico(paused_path, active=False)
    return active_path, paused_path


def get_startup_shortcut_path() -> str:
    """Return the per-user Windows Startup folder shortcut path."""
    appdata = os.environ.get("APPDATA", "")
    return os.path.join(
        appdata, "Microsoft", "Windows", "Start Menu", "Programs", "Startup", "G305 Low Debounce.lnk"
    )


def is_start_with_windows_enabled(path: str | None = None) -> bool:
    lnk = path or get_startup_shortcut_path()
    return bool(lnk) and os.path.isfile(lnk)


def _find_pythonw_exe() -> str:
    cand = os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "pythonw.exe")
    if os.path.isfile(cand):
        return cand
    local_app = os.environ.get("LOCALAPPDATA", "")
    alias = os.path.join(local_app, "Microsoft", "WindowsApps", "pythonw.exe")
    if os.path.isfile(alias):
        return alias
    return "pythonw.exe"


def set_start_with_windows(enabled: bool, path: str | None = None) -> bool:
    """Create or remove a --minimized Startup shortcut without touching Registry keys."""
    lnk = path or get_startup_shortcut_path()
    if not lnk:
        return False
    if not enabled:
        if os.path.isfile(lnk):
            os.remove(lnk)
        return False

    os.makedirs(os.path.dirname(lnk), exist_ok=True)
    pythonw = _find_pythonw_exe()
    script_path = os.path.join(APP_DIR, "g305_app.pyw")
    ps_esc = lambda s: s.replace("'", "''")
    ps_script = (
        "$wsh = New-Object -ComObject WScript.Shell; "
        f"$sc = $wsh.CreateShortcut('{ps_esc(lnk)}'); "
        f"$sc.TargetPath = '{ps_esc(pythonw)}'; "
        f"$sc.Arguments = '\"{ps_esc(script_path)}\" --minimized'; "
        f"$sc.WorkingDirectory = '{ps_esc(APP_DIR)}'; "
        f"$sc.IconLocation = '{ps_esc(ACTIVE_ICON_PATH)},0'; "
        "$sc.Description = 'G305 Hardware Low-Debounce Helper'; "
        "$sc.Save()"
    )
    res = subprocess.run(
        ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        timeout=10,
    )
    if res.returncode != 0 or not os.path.isfile(lnk):
        raise RuntimeError(res.stderr.strip() or f"Failed to create Startup shortcut ({res.returncode})")
    return True


# ---------------------------------------------------------------------------
# Win32 types & prototypes (64-bit safe)
# ---------------------------------------------------------------------------

LRESULT = ctypes.c_ssize_t
ULONG_PTR = ctypes.c_size_t
ERROR_ALREADY_EXISTS = 183

WM_NULL = 0x0000
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_QUERYENDSESSION = 0x0011
WM_ENDSESSION = 0x0016
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_APP = 0x8000
WM_APP_TRAY = WM_APP + 1
WM_APP_SHOW = WM_APP + 2
WM_APP_UPDATE_TRAY = WM_APP + 3

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002
NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004

IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010
LR_DEFAULTSIZE = 0x00000040

MF_STRING = 0x00000000
MF_SEPARATOR = 0x00000800
TPM_LEFTALIGN = 0x0000
TPM_BOTTOMALIGN = 0x0020
TPM_RIGHTBUTTON = 0x0002
TPM_NONOTIFY = 0x0080
TPM_RETURNCMD = 0x0100

ID_MENU_SHOW = 1001
ID_MENU_TOGGLE = 1002
ID_MENU_QUIT = 1003

WNDPROC = ctypes.WINFUNCTYPE(
    LRESULT,
    wintypes.HWND,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
)


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", GUID),
        ("hBalloonIcon", wintypes.HICON),
    ]


_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_u32 = ctypes.WinDLL("user32", use_last_error=True)
_s32 = ctypes.WinDLL("shell32", use_last_error=True)

_k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
_k32.CreateMutexW.restype = wintypes.HANDLE
_k32.CloseHandle.argtypes = [wintypes.HANDLE]
_k32.CloseHandle.restype = wintypes.BOOL
_k32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
_k32.GetModuleHandleW.restype = wintypes.HINSTANCE

_u32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
_u32.RegisterWindowMessageW.restype = wintypes.UINT
_u32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
_u32.RegisterClassExW.restype = wintypes.ATOM
_u32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
_u32.UnregisterClassW.restype = wintypes.BOOL
_u32.CreateWindowExW.argtypes = [
    wintypes.DWORD,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.DWORD,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HWND,
    wintypes.HMENU,
    wintypes.HINSTANCE,
    ctypes.c_void_p,
]
_u32.CreateWindowExW.restype = wintypes.HWND
_u32.DestroyWindow.argtypes = [wintypes.HWND]
_u32.DestroyWindow.restype = wintypes.BOOL
_u32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_u32.DefWindowProcW.restype = LRESULT
_u32.GetMessageW.argtypes = [
    ctypes.POINTER(wintypes.MSG),
    wintypes.HWND,
    wintypes.UINT,
    wintypes.UINT,
]
_u32.GetMessageW.restype = wintypes.BOOL
_u32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
_u32.TranslateMessage.restype = wintypes.BOOL
_u32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
_u32.DispatchMessageW.restype = LRESULT
_u32.PostQuitMessage.argtypes = [ctypes.c_int]
_u32.PostQuitMessage.restype = None
_u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_u32.PostMessageW.restype = wintypes.BOOL
_u32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
_u32.FindWindowW.restype = wintypes.HWND
_u32.LoadImageW.argtypes = [
    wintypes.HINSTANCE,
    wintypes.LPCWSTR,
    wintypes.UINT,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.UINT,
]
_u32.LoadImageW.restype = wintypes.HANDLE
_u32.DestroyIcon.argtypes = [wintypes.HICON]
_u32.DestroyIcon.restype = wintypes.BOOL
_u32.CreatePopupMenu.argtypes = []
_u32.CreatePopupMenu.restype = wintypes.HMENU
_u32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ULONG_PTR, wintypes.LPCWSTR]
_u32.AppendMenuW.restype = wintypes.BOOL
_u32.TrackPopupMenu.argtypes = [
    wintypes.HMENU,
    wintypes.UINT,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HWND,
    ctypes.c_void_p,
]
_u32.TrackPopupMenu.restype = ctypes.c_int
_u32.DestroyMenu.argtypes = [wintypes.HMENU]
_u32.DestroyMenu.restype = wintypes.BOOL
_u32.SetForegroundWindow.argtypes = [wintypes.HWND]
_u32.SetForegroundWindow.restype = wintypes.BOOL
_u32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
_u32.GetCursorPos.restype = wintypes.BOOL

_s32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
_s32.Shell_NotifyIconW.restype = wintypes.BOOL


class SingleInstanceGuard:
    """Prevents two copies of the app from contending over USB HID++ 0x1E00."""

    def __init__(self, mutex_name: str = MUTEX_NAME, wnd_class: str = TRAY_WND_CLASS) -> None:
        self._mutex_name = mutex_name
        self._wnd_class = wnd_class
        self._handle: int | None = None

    def acquire(self) -> bool:
        handle = _k32.CreateMutexW(None, False, self._mutex_name)
        err = ctypes.get_last_error()
        if not handle:
            return False
        if err == ERROR_ALREADY_EXISTS:
            _k32.CloseHandle(handle)
            return False
        self._handle = int(handle)
        return True

    def notify_existing(self) -> bool:
        hwnd = _u32.FindWindowW(self._wnd_class, None)
        if hwnd:
            _u32.PostMessageW(hwnd, WM_APP_SHOW, 0, 0)
            return True
        return False

    def release(self) -> None:
        if self._handle:
            _k32.CloseHandle(self._handle)
            self._handle = None


class _G305Config(ctypes.Structure):
    _fields_ = [
        ("struct_size", wintypes.UINT),
        ("button_mode", ctypes.c_int32),
        ("hold_ms", ctypes.c_double),
        ("burst_ms", ctypes.c_double),
        ("pipeline_depth", ctypes.c_int32),
        ("max_bounces_per_tap", ctypes.c_int32),
        ("continuous_gpio", ctypes.c_int32),
        ("_pad0", ctypes.c_int32),
        ("idle_sleep_s", ctypes.c_double),
        ("monitor_only", ctypes.c_int32),
        ("always_bounce", ctypes.c_int32),
        ("verbose_gpio", ctypes.c_int32),
        ("force_poll", ctypes.c_int32),
        ("dev_index", ctypes.c_int32),
        ("lmb_pin", ctypes.c_int32),
        ("rmb_pin", ctypes.c_int32),
        ("_reserved", ctypes.c_int32),
    ]


class _G305Snapshot(ctypes.Structure):
    _fields_ = [
        ("struct_size", wintypes.UINT),
        ("enabled", ctypes.c_int32),
        ("monitor_only", ctypes.c_int32),
        ("rate_hz", ctypes.c_int32),
        ("battery_pct", ctypes.c_int32),
        ("phys_cps", ctypes.c_int32),
        ("eff_cps", ctypes.c_int32),
        ("bounce_count", ctypes.c_int32),
        ("lmb_pin", ctypes.c_int32),
        ("lmb_confirmed", ctypes.c_int32),
        ("lmb_active", ctypes.c_int32),
        ("rmb_pin", ctypes.c_int32),
        ("rmb_confirmed", ctypes.c_int32),
        ("rmb_active", ctypes.c_int32),
        ("rx_est_ms", ctypes.c_double),
        ("conn_state", ctypes.c_char * 32),
        ("conn_detail", ctypes.c_char * 128),
    ]


class LowDebounceController:
    """Thread-safe headless engine controller managing HID++ 0x1803 + polling threads."""

    backend = "python"

    def __init__(
        self,
        settings: dict[str, Any] | None = None,
        gpio_worker_fn: Callable[..., None] | None = None,
        polling_fn: Callable[..., int] | None = None,
    ) -> None:
        self.settings = sanitize_settings(settings)
        self.args = g305.parse_args([])
        self.args.button = "both"
        self.buttons = g305.build_buttons(self.args)
        self.state_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.enabled_ref = [True]
        self.activity_ref = [time.perf_counter()]
        self.status_ref: dict[str, Any] = {
            "state": "idle",
            "detail": "Starting...",
            "rate_hz": None,
            "battery_pct": None,
        }
        self.log_queue: queue.SimpleQueue[str] = queue.SimpleQueue()
        self._gpio_worker_fn = gpio_worker_fn or g305.gpio_worker
        self._polling_fn = polling_fn or g305.run_polling_loop
        self._timer_ctx: g305.HighResTimer | None = None
        self._logger_ctx: g305.AsyncLogger | None = None
        self._worker_thread: threading.Thread | None = None
        self._poll_thread: threading.Thread | None = None
        self._bounce_offset = 0
        self._running = False

        self.apply_settings(self.settings, log=False)

    def _enqueue_log(self, msg: str) -> None:
        self.log_queue.put(f"{time.strftime('%H:%M:%S')}  {msg}")

    def append_log(self, msg: str) -> None:
        self._enqueue_log(msg)

    def _sync_button_flags(self) -> None:
        choice = self.settings["button"]
        for btn in self.buttons:
            if choice == "both":
                btn.active = True
            elif choice == "left":
                btn.active = btn.name == "LMB"
            else:
                btn.active = btn.name == "RMB"

    def start(self) -> None:
        if self._running:
            return
        self.stop_event.clear()
        install_stdio_fallback(sink=self._enqueue_log)
        self._timer_ctx = g305.HighResTimer()
        self._timer_ctx.__enter__()
        self._logger_ctx = g305.AsyncLogger(sink=self._enqueue_log)
        self._logger_ctx.__enter__()
        self._running = True

        pt = wintypes.POINT()
        if not g305.user32.GetCursorPos(ctypes.byref(pt)):
            err = ctypes.GetLastError()
            self._enqueue_log(
                f"[WARN] GetCursorPos denied (error {err}) — Windows desktop input unavailable here."
            )

        self._worker_thread = threading.Thread(
            target=self._gpio_worker_fn,
            args=(
                self.stop_event,
                self.buttons,
                self.state_lock,
                self.enabled_ref,
                self.args,
                self.status_ref,
                self.activity_ref,
            ),
            daemon=True,
        )
        self._poll_thread = threading.Thread(
            target=self._polling_fn,
            args=(self.buttons, self.state_lock, self.enabled_ref, self.args),
            kwargs={"stop_event": self.stop_event, "activity_ref": self.activity_ref},
            daemon=True,
        )
        self._worker_thread.start()
        self._poll_thread.start()
        self._enqueue_log(
            f"[APP] Started | buttons={self.settings['button']} hold_ms={self.args.hold_ms:.0f} "
            f"depth={self.args.pipeline_depth} continuous={self.args.continuous_gpio}"
        )

    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        self.stop_event.set()
        if self._poll_thread is not None:
            self._poll_thread.join(timeout=2.0)
            self._poll_thread = None
        if self._worker_thread is not None:
            self._worker_thread.join(timeout=2.5)
            self._worker_thread = None
        if self._logger_ctx is not None:
            self._logger_ctx.__exit__(None, None, None)
            self._logger_ctx = None
        if self._timer_ctx is not None:
            self._timer_ctx.__exit__(None, None, None)
            self._timer_ctx = None
        install_stdio_fallback(sink=None)

    def set_enabled(self, enabled: bool) -> bool:
        with self.state_lock:
            self.enabled_ref[0] = bool(enabled)
            state_str = "ACTIVE" if self.enabled_ref[0] else "PAUSED"
        if self._running:
            self._enqueue_log(f"[STATE] Low-debounce helper is now {state_str}")
        return self.enabled_ref[0]

    def toggle_enabled(self) -> bool:
        with self.state_lock:
            self.enabled_ref[0] = not self.enabled_ref[0]
            new_val = self.enabled_ref[0]
        if self._running:
            self._enqueue_log(
                f"[STATE] Low-debounce helper is now {'ACTIVE' if new_val else 'PAUSED'}"
            )
        return new_val

    def apply_settings(self, new_settings: dict[str, Any], log: bool = True) -> dict[str, Any]:
        clean = sanitize_settings(new_settings)
        with self.state_lock:
            self.settings = clean
            self.args.button = clean["button"]
            self.args.hold_ms = clean["hold_ms"]
            self.args.burst_ms = clean["burst_ms"]
            self.args.pipeline_depth = clean["pipeline_depth"]
            self.args.max_bounces_per_tap = 1 if clean["single_bounce_per_tap"] else 0
            self.args.continuous_gpio = clean["continuous_gpio"]
            self.args.idle_sleep_s = clean["idle_sleep_s"]
            self.args.monitor_only = clean["monitor_only"]
            self._sync_button_flags()
        if log and self._running:
            self._enqueue_log(
                f"[SETTINGS] buttons={clean['button']} hold={clean['hold_ms']:.0f}ms "
                f"depth={clean['pipeline_depth']} cap1={clean['single_bounce_per_tap']} "
                f"continuous={clean['continuous_gpio']} idle={clean['idle_sleep_s']:.0f}s "
                f"monitor={clean['monitor_only']}"
            )
        return dict(clean)

    def reset_counters(self) -> None:
        with self.state_lock:
            self._bounce_offset = sum(b.hw_bounce_count for b in self.buttons)
            for btn in self.buttons:
                btn.phys_times.clear()
                btn.eff_times.clear()

    def get_snapshot(self) -> dict[str, Any]:
        now = time.perf_counter()
        with self.state_lock:
            active_buttons = [b for b in self.buttons if b.active]
            phys_cps = sum(g305.prune_cps(b.phys_times, now) for b in active_buttons)
            eff_cps = sum(g305.prune_cps(b.eff_times, now) for b in active_buttons)
            total_bounces = max(0, sum(b.hw_bounce_count for b in self.buttons) - self._bounce_offset)
            pins = {
                b.name: {
                    "pin": (b.bit_mask.bit_length() - 1) if b.bit_mask else None,
                    "confirmed": b.pin_confirmed,
                    "active": b.active,
                }
                for b in self.buttons
            }
            return {
                "enabled": bool(self.enabled_ref[0]),
                "monitor_only": bool(self.args.monitor_only),
                "conn_state": str(self.status_ref.get("state", "idle")),
                "conn_detail": str(self.status_ref.get("detail", "Idle")),
                "rate_hz": self.status_ref.get("rate_hz"),
                "battery_pct": self.status_ref.get("battery_pct"),
                "phys_cps": phys_cps,
                "eff_cps": eff_cps,
                "bounce_count": total_bounces,
                "pins": pins,
            }

    def drain_logs(self, max_items: int = 80) -> list[str]:
        items: list[str] = []
        for _ in range(max_items):
            try:
                items.append(self.log_queue.get_nowait())
            except queue.Empty:
                break
        return items


class NativeEngineController:
    """Native C++20 Overlapped Win32 HID++ engine wrapper matching LowDebounceController."""

    backend = "native"
    EXPECTED_ABI_VERSION = 1

    def __init__(
        self,
        settings: dict[str, Any] | None = None,
        dll_path: str = NATIVE_DLL_PATH,
        dev_index: int = 1,
    ) -> None:
        if ctypes.sizeof(_G305Config) != 80 or ctypes.sizeof(_G305Snapshot) != 224:
            raise RuntimeError("Native C ABI struct size mismatch.")

        self.settings = sanitize_settings(settings)
        self._dev_index = int(dev_index)
        self._lock = threading.Lock()
        self._running = False
        self._dll = ctypes.CDLL(dll_path)
        self._bind_abi(self._dll)

        abi_ver = int(self._dll.g305_abi_version())
        if abi_ver != self.EXPECTED_ABI_VERSION:
            raise RuntimeError(f"Unsupported g305_native ABI version {abi_ver}")

        cfg = self._to_native_config(self.settings)
        handle = self._dll.g305_engine_create(ctypes.byref(cfg))
        if not handle:
            raise RuntimeError("g305_engine_create() returned null.")
        self._handle: int | None = int(handle)

    @staticmethod
    def _bind_abi(dll: ctypes.CDLL) -> None:
        dll.g305_abi_version.argtypes = []
        dll.g305_abi_version.restype = ctypes.c_int32

        dll.g305_engine_create.argtypes = [ctypes.POINTER(_G305Config)]
        dll.g305_engine_create.restype = ctypes.c_void_p

        dll.g305_engine_destroy.argtypes = [ctypes.c_void_p]
        dll.g305_engine_destroy.restype = None

        dll.g305_engine_start.argtypes = [ctypes.c_void_p]
        dll.g305_engine_start.restype = ctypes.c_int32

        dll.g305_engine_stop.argtypes = [ctypes.c_void_p]
        dll.g305_engine_stop.restype = None

        dll.g305_engine_set_config.argtypes = [ctypes.c_void_p, ctypes.POINTER(_G305Config), ctypes.c_int32]
        dll.g305_engine_set_config.restype = ctypes.c_int32

        dll.g305_engine_set_enabled.argtypes = [ctypes.c_void_p, ctypes.c_int32]
        dll.g305_engine_set_enabled.restype = ctypes.c_int32

        dll.g305_engine_toggle_enabled.argtypes = [ctypes.c_void_p]
        dll.g305_engine_toggle_enabled.restype = ctypes.c_int32

        dll.g305_engine_reset_counters.argtypes = [ctypes.c_void_p]
        dll.g305_engine_reset_counters.restype = None

        dll.g305_engine_get_snapshot.argtypes = [ctypes.c_void_p, ctypes.POINTER(_G305Snapshot)]
        dll.g305_engine_get_snapshot.restype = ctypes.c_int32

        dll.g305_engine_pop_log.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int32]
        dll.g305_engine_pop_log.restype = ctypes.c_int32

        dll.g305_engine_push_log.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        dll.g305_engine_push_log.restype = None

    def _to_native_config(self, clean: dict[str, Any]) -> _G305Config:
        cfg = _G305Config()
        cfg.struct_size = ctypes.sizeof(_G305Config)
        cfg.button_mode = {"both": 0, "left": 1, "right": 2}[clean["button"]]
        cfg.hold_ms = float(clean["hold_ms"])
        cfg.burst_ms = float(clean["burst_ms"])
        cfg.pipeline_depth = int(clean["pipeline_depth"])
        cfg.max_bounces_per_tap = 1 if clean["single_bounce_per_tap"] else 0
        cfg.continuous_gpio = 1 if clean["continuous_gpio"] else 0
        cfg._pad0 = 0
        cfg.idle_sleep_s = float(clean["idle_sleep_s"])
        cfg.monitor_only = 1 if clean["monitor_only"] else 0
        cfg.always_bounce = 0
        cfg.verbose_gpio = 0
        cfg.force_poll = 0
        cfg.dev_index = int(self._dev_index)
        cfg.lmb_pin = -1
        cfg.rmb_pin = -1
        cfg._reserved = 0
        return cfg

    def start(self) -> None:
        with self._lock:
            if not self._handle or self._running:
                return
            if not self._dll.g305_engine_start(self._handle):
                raise RuntimeError("g305_engine_start() failed.")
            self._running = True

    def stop(self) -> None:
        with self._lock:
            handle = self._handle
            was_running = self._running
            self._running = False
        if handle and was_running:
            self._dll.g305_engine_stop(handle)

    def close(self) -> None:
        with self._lock:
            handle = self._handle
            self._handle = None
            self._running = False
        if handle:
            self._dll.g305_engine_destroy(handle)

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def append_log(self, msg: str) -> None:
        with self._lock:
            handle = self._handle
        if handle:
            self._dll.g305_engine_push_log(handle, msg.encode("utf-8", errors="replace"))

    def set_enabled(self, enabled: bool) -> bool:
        with self._lock:
            handle = self._handle
        if not handle:
            return bool(enabled)
        return bool(self._dll.g305_engine_set_enabled(handle, 1 if enabled else 0))

    def toggle_enabled(self) -> bool:
        with self._lock:
            handle = self._handle
        if not handle:
            return False
        return bool(self._dll.g305_engine_toggle_enabled(handle))

    def apply_settings(self, new_settings: dict[str, Any], log: bool = True) -> dict[str, Any]:
        clean = sanitize_settings(new_settings)
        cfg = self._to_native_config(clean)
        with self._lock:
            self.settings = clean
            handle = self._handle
        if handle:
            self._dll.g305_engine_set_config(handle, ctypes.byref(cfg), 1 if log else 0)
        return dict(clean)

    def reset_counters(self) -> None:
        with self._lock:
            handle = self._handle
        if handle:
            self._dll.g305_engine_reset_counters(handle)

    def get_snapshot(self) -> dict[str, Any]:
        with self._lock:
            handle = self._handle
            settings_copy = dict(self.settings)
        if not handle:
            return {
                "enabled": False,
                "monitor_only": bool(settings_copy["monitor_only"]),
                "conn_state": "stopped",
                "conn_detail": "Stopped",
                "rate_hz": None,
                "battery_pct": None,
                "phys_cps": 0,
                "eff_cps": 0,
                "bounce_count": 0,
                "pins": {
                    "LMB": {"pin": 15, "confirmed": False, "active": settings_copy["button"] != "right"},
                    "RMB": {"pin": 16, "confirmed": False, "active": settings_copy["button"] != "left"},
                },
            }

        snap = _G305Snapshot()
        snap.struct_size = ctypes.sizeof(_G305Snapshot)
        self._dll.g305_engine_get_snapshot(handle, ctypes.byref(snap))
        return {
            "enabled": bool(snap.enabled),
            "monitor_only": bool(snap.monitor_only),
            "conn_state": snap.conn_state.decode("utf-8", errors="replace"),
            "conn_detail": snap.conn_detail.decode("utf-8", errors="replace"),
            "rate_hz": None if snap.rate_hz < 0 else int(snap.rate_hz),
            "battery_pct": None if snap.battery_pct < 0 else int(snap.battery_pct),
            "phys_cps": int(snap.phys_cps),
            "eff_cps": int(snap.eff_cps),
            "bounce_count": int(snap.bounce_count),
            "pins": {
                "LMB": {
                    "pin": None if snap.lmb_pin < 0 else int(snap.lmb_pin),
                    "confirmed": bool(snap.lmb_confirmed),
                    "active": bool(snap.lmb_active),
                },
                "RMB": {
                    "pin": None if snap.rmb_pin < 0 else int(snap.rmb_pin),
                    "confirmed": bool(snap.rmb_confirmed),
                    "active": bool(snap.rmb_active),
                },
            },
        }

    def drain_logs(self, max_items: int = 80) -> list[str]:
        with self._lock:
            handle = self._handle
        if not handle:
            return []
        items: list[str] = []
        buf = ctypes.create_string_buffer(512)
        for _ in range(max_items):
            if not self._dll.g305_engine_pop_log(handle, buf, len(buf)):
                break
            items.append(buf.value.decode("utf-8", errors="replace"))
        return items


def create_controller(
    settings: dict[str, Any] | None = None,
) -> LowDebounceController | NativeEngineController:
    """Use native C++ Overlapped I/O backend when available, falling back cleanly to Python."""
    if os.environ.get("G305_FORCE_PYTHON") != "1" and os.path.isfile(NATIVE_DLL_PATH):
        try:
            return NativeEngineController(settings=settings)
        except Exception:
            pass
    return LowDebounceController(settings=settings)


class Win32TrayIcon:
    """Native Windows notification area icon using ctypes Shell_NotifyIconW."""

    def __init__(
        self,
        active_icon_path: str,
        paused_icon_path: str,
        tooltip: str,
        on_show: Callable[[], None],
        on_toggle: Callable[[], None],
        on_quit: Callable[[], None],
        is_enabled_fn: Callable[[], bool],
    ) -> None:
        self._active_icon_path = active_icon_path
        self._paused_icon_path = paused_icon_path
        self._tooltip = tooltip[:127]
        self._is_active = True
        self._on_show = on_show
        self._on_toggle = on_toggle
        self._on_quit = on_quit
        self._is_enabled_fn = is_enabled_fn

        self._lock = threading.Lock()
        self._hwnd: int | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._hicon_active: int | None = None
        self._hicon_paused: int | None = None
        self._hinstance = _k32.GetModuleHandleW(None)
        self._wm_taskbar_created = _u32.RegisterWindowMessageW("TaskbarCreated")
        self._wndproc_ref = WNDPROC(self._wndproc)
        self._nid_added = False

    def start(self) -> None:
        if self._thread is not None:
            return
        self._ready.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=2.0)

    def stop(self) -> None:
        hwnd = self._hwnd
        if hwnd:
            _u32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def update(self, active: bool, tooltip: str) -> None:
        with self._lock:
            self._is_active = bool(active)
            self._tooltip = tooltip[:127]
            hwnd = self._hwnd
        if hwnd:
            _u32.PostMessageW(hwnd, WM_APP_UPDATE_TRAY, 0, 0)

    def _build_nid(self, hwnd: int, flags: int) -> NOTIFYICONDATAW:
        with self._lock:
            hicon = self._hicon_active if self._is_active else self._hicon_paused
            tip = self._tooltip
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = flags
        nid.uCallbackMessage = WM_APP_TRAY
        nid.hIcon = hicon
        nid.szTip = tip
        return nid

    def _add_or_refresh_icon(self, hwnd: int, modify_only: bool) -> None:
        flags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid = self._build_nid(hwnd, flags)
        if modify_only and self._nid_added:
            if not _s32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid)):
                self._nid_added = bool(_s32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)))
        else:
            self._nid_added = bool(_s32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)))

    def _show_context_menu(self, hwnd: int) -> None:
        hmenu = _u32.CreatePopupMenu()
        if not hmenu:
            return
        try:
            toggle_label = "Pause Protection" if self._is_enabled_fn() else "Enable Protection"
            _u32.AppendMenuW(hmenu, MF_STRING, ID_MENU_SHOW, "Open Window")
            _u32.AppendMenuW(hmenu, MF_STRING, ID_MENU_TOGGLE, toggle_label)
            _u32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            _u32.AppendMenuW(hmenu, MF_STRING, ID_MENU_QUIT, "Quit")

            pt = wintypes.POINT()
            _u32.GetCursorPos(ctypes.byref(pt))
            _u32.SetForegroundWindow(hwnd)
            cmd = _u32.TrackPopupMenu(
                hmenu,
                TPM_LEFTALIGN | TPM_BOTTOMALIGN | TPM_RIGHTBUTTON | TPM_RETURNCMD | TPM_NONOTIFY,
                pt.x,
                pt.y,
                0,
                hwnd,
                None,
            )
            _u32.PostMessageW(hwnd, WM_NULL, 0, 0)
        finally:
            _u32.DestroyMenu(hmenu)

        if cmd == ID_MENU_SHOW:
            self._on_show()
        elif cmd == ID_MENU_TOGGLE:
            self._on_toggle()
        elif cmd == ID_MENU_QUIT:
            self._on_quit()

    def _wndproc(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        if msg == WM_APP_TRAY:
            mouse_msg = lparam & 0xFFFF
            if mouse_msg in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                self._on_show()
                return 0
            if mouse_msg == WM_RBUTTONUP:
                self._show_context_menu(hwnd)
                return 0
        elif msg == WM_APP_SHOW:
            self._on_show()
            return 0
        elif msg == WM_APP_UPDATE_TRAY:
            self._add_or_refresh_icon(hwnd, modify_only=True)
            return 0
        elif msg == self._wm_taskbar_created and self._wm_taskbar_created:
            self._add_or_refresh_icon(hwnd, modify_only=False)
            return 0
        elif msg in (WM_QUERYENDSESSION, WM_ENDSESSION):
            self._on_quit()
            return 1
        elif msg == WM_CLOSE:
            if self._nid_added:
                nid = NOTIFYICONDATAW()
                nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
                nid.hWnd = hwnd
                nid.uID = 1
                _s32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
                self._nid_added = False
            _u32.DestroyWindow(hwnd)
            return 0
        elif msg == WM_DESTROY:
            _u32.PostQuitMessage(0)
            return 0
        return _u32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _run_loop(self) -> None:
        self._hicon_active = _u32.LoadImageW(
            None,
            self._active_icon_path,
            IMAGE_ICON,
            0,
            0,
            LR_LOADFROMFILE | LR_DEFAULTSIZE,
        )
        self._hicon_paused = _u32.LoadImageW(
            None,
            self._paused_icon_path,
            IMAGE_ICON,
            0,
            0,
            LR_LOADFROMFILE | LR_DEFAULTSIZE,
        )

        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = self._hinstance
        wc.lpszClassName = TRAY_WND_CLASS
        atom = _u32.RegisterClassExW(ctypes.byref(wc))

        hwnd = _u32.CreateWindowExW(
            0,
            TRAY_WND_CLASS,
            "G305 Tray Helper",
            0,
            0,
            0,
            0,
            0,
            None,
            None,
            self._hinstance,
            None,
        )
        self._hwnd = int(hwnd) if hwnd else None
        if hwnd:
            self._add_or_refresh_icon(hwnd, modify_only=False)
        self._ready.set()

        if hwnd:
            msg = wintypes.MSG()
            while _u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                _u32.TranslateMessage(ctypes.byref(msg))
                _u32.DispatchMessageW(ctypes.byref(msg))

        self._hwnd = None
        if atom:
            _u32.UnregisterClassW(TRAY_WND_CLASS, self._hinstance)
        if self._hicon_active:
            _u32.DestroyIcon(self._hicon_active)
            self._hicon_active = None
        if self._hicon_paused:
            _u32.DestroyIcon(self._hicon_paused)
            self._hicon_paused = None


# ---------------------------------------------------------------------------
# Dark-mode Tkinter UI
# ---------------------------------------------------------------------------

BG_ROOT = "#11151E"
BG_CARD = "#1A202D"
BG_SUBCARD = "#141923"
BORDER = "#293246"
TEXT_MAIN = "#F3F6FC"
TEXT_MUTED = "#8B97AD"
EMERALD = "#10B981"
EMERALD_DARK = "#062A1F"
AMBER = "#F59E0B"
AMBER_DARK = "#241600"
SLATE_BTN = "#252D3F"
SLATE_HOVER = "#303A50"
DANGER_BG = "#331920"
DANGER_FG = "#FCA5A5"
SKY = "#38BDF8"


def _enable_dpi_and_dark_titlebar(root: tk.Tk | None = None) -> None:
    if root is None:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
        return
    try:
        hwnd = _u32.GetParent(root.winfo_id()) or root.winfo_id()
        val = ctypes.c_int(1)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            wintypes.HWND(hwnd),
            20,
            ctypes.byref(val),
            ctypes.sizeof(val),
        )
    except Exception:
        pass


class G305DesktopApp:
    """Tkinter + Win32 system tray desktop software for G305 low-debounce recovery."""

    def __init__(self, start_minimized: bool = False, controller: Any | None = None) -> None:
        _enable_dpi_and_dark_titlebar(None)
        self.active_icon_path, self.paused_icon_path = ensure_app_icons(APP_DIR)
        self.settings = load_settings(SETTINGS_PATH)
        self.controller = controller if controller is not None else create_controller(settings=self.settings)

        self.root = tk.Tk()
        self.root.title("G305 Low Debounce")
        self.root.configure(bg=BG_ROOT)
        self.root.resizable(False, False)
        if os.path.isfile(self.active_icon_path):
            try:
                self.root.iconbitmap(self.active_icon_path)
            except Exception:
                pass

        self._shutting_down = False
        self._after_id: str | None = None
        self._last_tray_state: tuple[bool, str] | None = None

        self.var_button = tk.StringVar(value=self.settings["button"])
        self.var_hold_ms = tk.DoubleVar(value=self.settings["hold_ms"])
        self.var_depth = tk.IntVar(value=self.settings["pipeline_depth"])
        self.var_single_bounce = tk.BooleanVar(value=self.settings["single_bounce_per_tap"])
        self.var_continuous = tk.BooleanVar(value=self.settings["continuous_gpio"])
        self.var_idle_saver = tk.BooleanVar(value=self.settings["idle_sleep_s"] > 0.0)
        self.var_monitor = tk.BooleanVar(value=self.settings["monitor_only"])
        self.var_startup = tk.BooleanVar(value=is_start_with_windows_enabled())

        self._build_ui()
        self.root.update_idletasks()
        width = max(460, self.root.winfo_reqwidth())
        height = max(690, self.root.winfo_reqheight())
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        pos_x = max(0, (screen_w - width) // 2)
        pos_y = max(0, (screen_h - height) // 3)
        self.root.geometry(f"{width}x{height}+{pos_x}+{pos_y}")
        _enable_dpi_and_dark_titlebar(self.root)

        self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)

        self.tray = Win32TrayIcon(
            active_icon_path=self.active_icon_path,
            paused_icon_path=self.paused_icon_path,
            tooltip="G305 Low Debounce — Starting...",
            on_show=lambda: self._safe_after(self.show_window),
            on_toggle=lambda: self._safe_after(self.on_toggle_power),
            on_quit=lambda: self._safe_after(self.quit_app),
            is_enabled_fn=lambda: self.controller.get_snapshot()["enabled"],
        )

        self.controller.start()
        self.tray.start()
        if start_minimized:
            self.root.withdraw()
        self._after_id = self.root.after(100, self._refresh_ui)

    def _safe_after(self, fn: Callable[[], None]) -> None:
        if self._shutting_down:
            return
        try:
            self.root.after(0, fn)
        except Exception:
            pass

    def _make_card(self, parent: tk.Widget) -> tk.Frame:
        return tk.Frame(
            parent,
            bg=BG_CARD,
            highlightbackground=BORDER,
            highlightthickness=1,
            padx=14,
            pady=12,
        )

    def _build_ui(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure(
            "Dark.Horizontal.TScale",
            background=BG_CARD,
            troughcolor=BG_SUBCARD,
            sliderthickness=16,
            borderwidth=0,
        )

        wrap = tk.Frame(self.root, bg=BG_ROOT, padx=16, pady=14)
        wrap.pack(fill="both", expand=True)

        # Header
        header = tk.Frame(wrap, bg=BG_ROOT)
        header.pack(fill="x", pady=(0, 12))

        title_col = tk.Frame(header, bg=BG_ROOT)
        title_col.pack(side="left", fill="x", expand=True)
        tk.Label(
            title_col,
            text="G305 Low Debounce",
            bg=BG_ROOT,
            fg=TEXT_MAIN,
            font=("Segoe UI Semibold", 15),
            anchor="w",
        ).pack(anchor="w")
        subtitle_text = (
            "Hardware 0x1803 · Native C++ Overlapped I/O"
            if getattr(self.controller, "backend", "python") == "native"
            else "Hardware 0x1803 Switch Recovery (Python)"
        )
        self.lbl_subtitle = tk.Label(
            title_col,
            text=subtitle_text,
            bg=BG_ROOT,
            fg=TEXT_MUTED,
            font=("Segoe UI", 9),
            anchor="w",
        )
        self.lbl_subtitle.pack(anchor="w")

        self.lbl_status_pill = tk.Label(
            header,
            text="● Connecting...",
            bg=BG_CARD,
            fg=AMBER,
            font=("Segoe UI Semibold", 9),
            padx=10,
            pady=5,
            highlightbackground=BORDER,
            highlightthickness=1,
        )
        self.lbl_status_pill.pack(side="right", anchor="center")

        # Main Power Button
        self.btn_power = tk.Button(
            wrap,
            text="ACTIVE  —  Click to Pause",
            bg=EMERALD,
            fg=EMERALD_DARK,
            activebackground="#34D399",
            activeforeground=EMERALD_DARK,
            font=("Segoe UI Semibold", 11),
            bd=0,
            relief="flat",
            cursor="hand2",
            pady=11,
            command=self.on_toggle_power,
        )
        self.btn_power.pack(fill="x", pady=(0, 12))

        # Live Metrics Strip
        metrics_head = tk.Frame(wrap, bg=BG_ROOT)
        metrics_head.pack(fill="x", pady=(0, 4))
        tk.Label(
            metrics_head,
            text="LIVE TELEMETRY",
            bg=BG_ROOT,
            fg=TEXT_MUTED,
            font=("Segoe UI Semibold", 8),
        ).pack(side="left")
        self.lbl_pins = tk.Label(
            metrics_head,
            text="LMB: P0.15  ·  RMB: P0.16",
            bg=BG_ROOT,
            fg=TEXT_MUTED,
            font=("Segoe UI", 8),
        )
        self.lbl_pins.pack(side="right")

        metrics_row = tk.Frame(wrap, bg=BG_ROOT)
        metrics_row.pack(fill="x", pady=(0, 12))
        metrics_row.columnconfigure((0, 1, 2), weight=1, uniform="stat")

        self.lbl_phys_cps = self._build_stat_box(metrics_row, 0, "Physical CPS", TEXT_MAIN)
        self.lbl_eff_cps = self._build_stat_box(metrics_row, 1, "Effective CPS", EMERALD)
        self.lbl_bounces = self._build_stat_box(
            metrics_row, 2, "Recovered", SKY, action=("Reset", self.on_reset_counters)
        )

        # Settings Card
        settings_card = self._make_card(wrap)
        settings_card.pack(fill="x", pady=(0, 12))

        # Button selector
        btn_row = tk.Frame(settings_card, bg=BG_CARD)
        btn_row.pack(fill="x", pady=(0, 10))
        tk.Label(
            btn_row,
            text="Active Buttons",
            bg=BG_CARD,
            fg=TEXT_MAIN,
            font=("Segoe UI Semibold", 9),
        ).pack(side="left")

        seg_btn_wrap = tk.Frame(btn_row, bg=BG_CARD)
        seg_btn_wrap.pack(side="right")
        self._btn_mode_widgets: dict[str, tk.Button] = {}
        for value, label in (("both", "Both"), ("left", "Left"), ("right", "Right")):
            b = tk.Button(
                seg_btn_wrap,
                text=label,
                font=("Segoe UI Semibold", 9),
                bd=0,
                relief="flat",
                cursor="hand2",
                padx=11,
                pady=4,
                command=lambda v=value: self._set_button_mode(v),
            )
            b.pack(side="left", padx=(4, 0))
            self._btn_mode_widgets[value] = b

        # Hold-ms slider
        hold_head = tk.Frame(settings_card, bg=BG_CARD)
        hold_head.pack(fill="x")
        tk.Label(
            hold_head,
            text="Max Hold Window",
            bg=BG_CARD,
            fg=TEXT_MAIN,
            font=("Segoe UI Semibold", 9),
        ).pack(side="left")
        self.lbl_hold_val = tk.Label(
            hold_head,
            text=f"{self.var_hold_ms.get():.0f} ms",
            bg=BG_CARD,
            fg=EMERALD,
            font=("Segoe UI Semibold", 9),
        )
        self.lbl_hold_val.pack(side="right")

        self.scale_hold = ttk.Scale(
            settings_card,
            from_=40.0,
            to=200.0,
            orient="horizontal",
            style="Dark.Horizontal.TScale",
            variable=self.var_hold_ms,
            command=self._on_hold_slider_changed,
        )
        self.scale_hold.pack(fill="x", pady=(4, 2))
        self.scale_hold.bind("<ButtonRelease-1>", self._on_hold_slider_commit)
        self.scale_hold.bind("<KeyRelease>", self._on_hold_slider_commit)
        tk.Label(
            settings_card,
            text="Recovers hardware bounces only for taps held at or under this limit",
            bg=BG_CARD,
            fg=TEXT_MUTED,
            font=("Segoe UI", 8),
            anchor="w",
        ).pack(fill="x", pady=(0, 10))

        # Pipeline depth selector
        depth_row = tk.Frame(settings_card, bg=BG_CARD)
        depth_row.pack(fill="x", pady=(0, 10))
        tk.Label(
            depth_row,
            text="HID++ Pipeline",
            bg=BG_CARD,
            fg=TEXT_MAIN,
            font=("Segoe UI Semibold", 9),
        ).pack(side="left")

        seg_depth_wrap = tk.Frame(depth_row, bg=BG_CARD)
        seg_depth_wrap.pack(side="right")
        self._depth_widgets: dict[int, tk.Button] = {}
        for value, label in ((4, "4 · 333 Hz (Fast)"), (2, "2 · 110 Hz (Eco)")):
            b = tk.Button(
                seg_depth_wrap,
                text=label,
                font=("Segoe UI Semibold", 9),
                bd=0,
                relief="flat",
                cursor="hand2",
                padx=10,
                pady=4,
                command=lambda v=value: self._set_pipeline_depth(v),
            )
            b.pack(side="left", padx=(4, 0))
            self._depth_widgets[value] = b

        # Checkboxes
        for text, var, cmd in (
            ("Single bounce per tap (clean 2x, no triple-click)", self.var_single_bounce, self._apply_and_save_settings),
            ("Continuous 0x1803 polling (zero Click #1 wake lag)", self.var_continuous, self._apply_and_save_settings),
            ("Idle battery saver (pause polling after 45s idle)", self.var_idle_saver, self._apply_and_save_settings),
            ("Monitor-only mode (log bounces without clicking)", self.var_monitor, self._apply_and_save_settings),
            ("Start with Windows (minimized to tray)", self.var_startup, self._on_toggle_startup),
        ):
            chk = tk.Checkbutton(
                settings_card,
                text=text,
                variable=var,
                onvalue=True,
                offvalue=False,
                command=cmd,
                bg=BG_CARD,
                fg=TEXT_MAIN,
                activebackground=BG_CARD,
                activeforeground=TEXT_MAIN,
                selectcolor=BG_SUBCARD,
                highlightthickness=0,
                bd=0,
                font=("Segoe UI", 9),
                anchor="w",
                cursor="hand2",
            )
            chk.pack(fill="x", pady=(2, 0))

        self._refresh_segmented_buttons()

        # Activity Log Card
        log_card = self._make_card(wrap)
        log_card.pack(fill="both", expand=True, pady=(0, 12))

        log_head = tk.Frame(log_card, bg=BG_CARD)
        log_head.pack(fill="x", pady=(0, 6))
        tk.Label(
            log_head,
            text="ACTIVITY LOG",
            bg=BG_CARD,
            fg=TEXT_MUTED,
            font=("Segoe UI Semibold", 8),
        ).pack(side="left")
        tk.Button(
            log_head,
            text="Clear",
            bg=SLATE_BTN,
            fg=TEXT_MUTED,
            activebackground=SLATE_HOVER,
            activeforeground=TEXT_MAIN,
            font=("Segoe UI", 8),
            bd=0,
            padx=8,
            pady=2,
            cursor="hand2",
            command=self._clear_log,
        ).pack(side="right")

        log_frame = tk.Frame(log_card, bg=BG_SUBCARD)
        log_frame.pack(fill="both", expand=True)
        self.txt_log = tk.Text(
            log_frame,
            height=7,
            bg=BG_SUBCARD,
            fg="#CBD5E1",
            insertbackground=TEXT_MAIN,
            font=("Consolas", 8),
            bd=0,
            padx=8,
            pady=6,
            wrap="word",
            state="disabled",
        )
        scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.txt_log.yview)
        self.txt_log.configure(yscrollcommand=scroll.set)
        self.txt_log.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

        # Footer
        footer = tk.Frame(wrap, bg=BG_ROOT)
        footer.pack(fill="x")
        tk.Button(
            footer,
            text="Hide to Tray",
            bg=SLATE_BTN,
            fg=TEXT_MAIN,
            activebackground=SLATE_HOVER,
            activeforeground=TEXT_MAIN,
            font=("Segoe UI Semibold", 9),
            bd=0,
            padx=14,
            pady=7,
            cursor="hand2",
            command=self.hide_to_tray,
        ).pack(side="left")

        tk.Label(
            footer,
            text="Closing [X] minimizes to tray",
            bg=BG_ROOT,
            fg=TEXT_MUTED,
            font=("Segoe UI", 8),
        ).pack(side="left", padx=(10, 0))

        tk.Button(
            footer,
            text="Quit",
            bg=DANGER_BG,
            fg=DANGER_FG,
            activebackground="#4C1D24",
            activeforeground="#FEE2E2",
            font=("Segoe UI Semibold", 9),
            bd=0,
            padx=14,
            pady=7,
            cursor="hand2",
            command=self.quit_app,
        ).pack(side="right")

    def _build_stat_box(
        self,
        parent: tk.Frame,
        col: int,
        label: str,
        value_fg: str,
        action: tuple[str, Callable[[], None]] | None = None,
    ) -> tk.Label:
        padx = (0, 6) if col == 0 else (6, 0) if col == 2 else (3, 3)
        card = tk.Frame(
            parent,
            bg=BG_CARD,
            highlightbackground=BORDER,
            highlightthickness=1,
            padx=10,
            pady=8,
        )
        card.grid(row=0, column=col, sticky="nsew", padx=padx)

        top = tk.Frame(card, bg=BG_CARD)
        top.pack(fill="x")
        tk.Label(
            top,
            text=label,
            bg=BG_CARD,
            fg=TEXT_MUTED,
            font=("Segoe UI", 8),
        ).pack(side="left")
        if action is not None:
            tk.Button(
                top,
                text=action[0],
                bg=BG_CARD,
                fg=TEXT_MUTED,
                activebackground=BG_CARD,
                activeforeground=TEXT_MAIN,
                font=("Segoe UI", 7),
                bd=0,
                cursor="hand2",
                command=action[1],
            ).pack(side="right")

        val_lbl = tk.Label(
            card,
            text="0",
            bg=BG_CARD,
            fg=value_fg,
            font=("Segoe UI Bold", 18),
            anchor="w",
        )
        val_lbl.pack(anchor="w", pady=(2, 0))
        return val_lbl

    def _refresh_segmented_buttons(self) -> None:
        cur_btn = self.var_button.get()
        for val, widget in self._btn_mode_widgets.items():
            selected = val == cur_btn
            widget.configure(
                bg=EMERALD if selected else SLATE_BTN,
                fg=EMERALD_DARK if selected else TEXT_MUTED,
                activebackground="#34D399" if selected else SLATE_HOVER,
                activeforeground=EMERALD_DARK if selected else TEXT_MAIN,
            )
        cur_depth = int(self.var_depth.get())
        for val, widget in self._depth_widgets.items():
            selected = val == cur_depth
            widget.configure(
                bg=EMERALD if selected else SLATE_BTN,
                fg=EMERALD_DARK if selected else TEXT_MUTED,
                activebackground="#34D399" if selected else SLATE_HOVER,
                activeforeground=EMERALD_DARK if selected else TEXT_MAIN,
            )

    def _set_button_mode(self, mode: str) -> None:
        self.var_button.set(mode)
        self._refresh_segmented_buttons()
        self._apply_and_save_settings()

    def _set_pipeline_depth(self, depth: int) -> None:
        self.var_depth.set(depth)
        self._refresh_segmented_buttons()
        self._apply_and_save_settings()

    def _snap_hold_ms(self, raw_val: float | str) -> float:
        snapped = round(float(raw_val) / 5.0) * 5.0
        return max(40.0, min(200.0, snapped))

    def _on_hold_slider_changed(self, raw_val: str) -> None:
        snapped = self._snap_hold_ms(raw_val)
        self.lbl_hold_val.configure(text=f"{snapped:.0f} ms")
        self.controller.apply_settings({**self.settings, "hold_ms": snapped}, log=False)

    def _on_hold_slider_commit(self, _event: tk.Event | None = None) -> None:
        snapped = self._snap_hold_ms(self.var_hold_ms.get())
        self.var_hold_ms.set(snapped)
        self.lbl_hold_val.configure(text=f"{snapped:.0f} ms")
        self._apply_and_save_settings()

    def _on_toggle_startup(self) -> None:
        want = bool(self.var_startup.get())
        try:
            actual = set_start_with_windows(want)
            self.var_startup.set(actual)
            self.controller.append_log(f"[APP] Start with Windows: {'ON' if actual else 'OFF'}")
        except Exception as exc:
            self.var_startup.set(is_start_with_windows_enabled())
            messagebox.showerror("G305 Low Debounce", f"Could not update Startup shortcut:\n{exc}")

    def _apply_and_save_settings(self) -> None:
        new_settings = {
            "button": self.var_button.get(),
            "hold_ms": float(self.var_hold_ms.get()),
            "burst_ms": self.settings.get("burst_ms", 45.0),
            "pipeline_depth": int(self.var_depth.get()),
            "single_bounce_per_tap": bool(self.var_single_bounce.get()),
            "continuous_gpio": bool(self.var_continuous.get()),
            "idle_sleep_s": 45.0 if self.var_idle_saver.get() else 0.0,
            "monitor_only": bool(self.var_monitor.get()),
        }
        self.settings = self.controller.apply_settings(new_settings)
        try:
            save_settings(self.settings, SETTINGS_PATH)
        except Exception:
            pass

    def _clear_log(self) -> None:
        self.txt_log.configure(state="normal")
        self.txt_log.delete("1.0", "end")
        self.txt_log.configure(state="disabled")

    def on_toggle_power(self) -> None:
        self.controller.toggle_enabled()

    def on_reset_counters(self) -> None:
        self.controller.reset_counters()

    def hide_to_tray(self) -> None:
        if not self._shutting_down:
            self.root.withdraw()

    def show_window(self) -> None:
        if self._shutting_down:
            return
        self.root.deiconify()
        self.root.state("normal")
        self.root.lift()
        self.root.focus_force()

    def quit_app(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        if self._after_id is not None:
            try:
                self.root.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None
        try:
            self.tray.stop()
        finally:
            try:
                self.controller.stop()
            finally:
                close_fn = getattr(self.controller, "close", None)
                if close_fn is not None:
                    close_fn()
            try:
                self.root.destroy()
            except Exception:
                pass

    def _append_logs(self, lines: list[str]) -> None:
        if not lines:
            return
        self.txt_log.configure(state="normal")
        for line in lines:
            self.txt_log.insert("end", line + "\n")
        total_lines = int(self.txt_log.index("end-1c").split(".")[0])
        if total_lines > 160:
            self.txt_log.delete("1.0", f"{total_lines - 150}.0")
        self.txt_log.see("end")
        self.txt_log.configure(state="disabled")

    def _refresh_ui(self) -> None:
        if self._shutting_down:
            return
        snap = self.controller.get_snapshot()

        # Connection status pill
        conn_state = snap["conn_state"]
        pill_fg = (
            EMERALD if conn_state == "connected"
            else SKY if conn_state == "idle_sleep"
            else AMBER
        )
        batt_pct = snap.get("battery_pct")
        batt_txt = f" · {batt_pct}%" if batt_pct is not None else ""
        status_txt = f"{snap['conn_detail']}{batt_txt}"
        self.lbl_status_pill.configure(text=f"● {status_txt}", fg=pill_fg)

        # Primary power button state
        is_on = snap["enabled"] and not snap["monitor_only"]
        if snap["monitor_only"] and snap["enabled"]:
            self.btn_power.configure(
                text="MONITOR ONLY  —  Logging Without Clicking",
                bg=AMBER,
                fg=AMBER_DARK,
                activebackground="#FBBF24",
                activeforeground=AMBER_DARK,
            )
            tray_active = True
            tray_tip = f"G305 Low Debounce [MONITOR] · {status_txt}"
        elif is_on:
            self.btn_power.configure(
                text="ACTIVE  —  Click to Pause",
                bg=EMERALD,
                fg=EMERALD_DARK,
                activebackground="#34D399",
                activeforeground=EMERALD_DARK,
            )
            tray_active = True
            tray_tip = f"G305 Low Debounce [ACTIVE] · {status_txt}"
        else:
            self.btn_power.configure(
                text="PAUSED  —  Click to Enable",
                bg=SLATE_BTN,
                fg=TEXT_MAIN,
                activebackground=SLATE_HOVER,
                activeforeground=TEXT_MAIN,
            )
            tray_active = False
            tray_tip = f"G305 Low Debounce [PAUSED] · {status_txt}"

        # Telemetry numbers
        self.lbl_phys_cps.configure(text=str(snap["phys_cps"]))
        self.lbl_eff_cps.configure(text=str(snap["eff_cps"]))
        self.lbl_bounces.configure(text=str(snap["bounce_count"]))

        pin_parts = []
        for btn_name in ("LMB", "RMB"):
            info = snap["pins"].get(btn_name)
            if info and info["pin"] is not None:
                tag = "" if info["confirmed"] else "?"
                off = "" if info["active"] else " (off)"
                pin_parts.append(f"{btn_name}: P0.{info['pin']}{tag}{off}")
        self.lbl_pins.configure(text="  ·  ".join(pin_parts))

        if self._last_tray_state != (tray_active, tray_tip):
            self._last_tray_state = (tray_active, tray_tip)
            self.tray.update(tray_active, tray_tip)

        self._append_logs(self.controller.drain_logs())
        self._after_id = self.root.after(100, self._refresh_ui)

    def run(self) -> int:
        try:
            self.root.mainloop()
        finally:
            self.quit_app()
        return 0


def main(argv: list[str] | None = None) -> int:
    start_minimized = "--minimized" in (argv if argv is not None else sys.argv[1:])
    guard = SingleInstanceGuard()
    if not guard.acquire():
        if not guard.notify_existing():
            try:
                root = tk.Tk()
                root.withdraw()
                messagebox.showinfo(
                    "G305 Low Debounce",
                    "G305 Low Debounce is already running (check your system tray).",
                )
                root.destroy()
            except Exception:
                pass
        return 0

    atexit.register(guard.release)
    app = G305DesktopApp(start_minimized=start_minimized)
    try:
        return app.run()
    finally:
        guard.release()


if __name__ == "__main__":
    sys.exit(main())

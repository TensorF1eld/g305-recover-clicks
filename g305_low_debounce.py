"""G305 real hardware-pin low-debounce helper using HID++ 0x1803 (NRF_P0->IN).

Default mode unlocks hidden features (0x1E00) on the G305 and burst-polls the
raw NRF_P0->IN switch register via 0x1803 for 45 ms whenever LMB/RMB is pressed
or released (zero idle wireless traffic while aiming). When the raw switch pin
opens/closes again while the G305's ~20 ms firmware debounce swallows the USB
report, the script emits the missed click on Windows.

Optional modes:
  --continuous-gpio : Poll 0x1803 continuously instead of 45 ms burst windows.
  --monitor-only    : Log click timing and raw GPIO pin transitions without clicking.
  --self-test       : Verify 0x1E00/0x1803 fast latency, restore 0x1E00=0, and exit.
"""
import argparse
import ctypes
import ctypes.wintypes
import queue
import struct
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable

import hidpp_fw_info as h

VK_LBUTTON = 0x01
VK_RBUTTON = 0x02

MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010

SWITCH_BITS_MASK = 0x003F8000
CREATE_WAITABLE_TIMER_HIGH_RESOLUTION = 0x00000002
TIMER_ALL_ACCESS = 0x001F0003

LRESULT = ctypes.c_ssize_t
WM_DESTROY = 0x0002
WM_TIMER = 0x0113
WM_INPUT = 0x00FF
RIM_TYPEMOUSE = 0
RID_INPUT = 0x10000003
RIDEV_INPUTSINK = 0x00000100
RIDEV_REMOVE = 0x00000001
RI_MOUSE_LEFT_BUTTON_DOWN = 0x0001
RI_MOUSE_LEFT_BUTTON_UP = 0x0002
RI_MOUSE_RIGHT_BUTTON_DOWN = 0x0004
RI_MOUSE_RIGHT_BUTTON_UP = 0x0008

WNDPROC = ctypes.WINFUNCTYPE(
    LRESULT,
    ctypes.wintypes.HWND,
    ctypes.wintypes.UINT,
    ctypes.wintypes.WPARAM,
    ctypes.wintypes.LPARAM,
)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.wintypes.UINT),
        ("style", ctypes.wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", ctypes.wintypes.HINSTANCE),
        ("hIcon", ctypes.wintypes.HICON),
        ("hCursor", ctypes.wintypes.HANDLE),
        ("hbrBackground", ctypes.wintypes.HBRUSH),
        ("lpszMenuName", ctypes.wintypes.LPCWSTR),
        ("lpszClassName", ctypes.wintypes.LPCWSTR),
        ("hIconSm", ctypes.wintypes.HICON),
    ]


class RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [
        ("usUsagePage", ctypes.wintypes.USHORT),
        ("usUsage", ctypes.wintypes.USHORT),
        ("dwFlags", ctypes.wintypes.DWORD),
        ("hwndTarget", ctypes.wintypes.HWND),
    ]


class RAWINPUTHEADER(ctypes.Structure):
    _fields_ = [
        ("dwType", ctypes.wintypes.DWORD),
        ("dwSize", ctypes.wintypes.DWORD),
        ("hDevice", ctypes.wintypes.HANDLE),
        ("wParam", ctypes.wintypes.WPARAM),
    ]


class _RAWMOUSE_BUTTONS(ctypes.Structure):
    _fields_ = [
        ("usButtonFlags", ctypes.wintypes.USHORT),
        ("usButtonData", ctypes.wintypes.USHORT),
    ]


class _RAWMOUSE_UNION(ctypes.Union):
    _fields_ = [
        ("ulButtons", ctypes.wintypes.ULONG),
        ("buttons", _RAWMOUSE_BUTTONS),
    ]


class RAWMOUSE(ctypes.Structure):
    _anonymous_ = ("_u",)
    _fields_ = [
        ("usFlags", ctypes.wintypes.USHORT),
        ("_pad", ctypes.wintypes.USHORT),
        ("_u", _RAWMOUSE_UNION),
        ("ulRawButtons", ctypes.wintypes.ULONG),
        ("lLastX", ctypes.wintypes.LONG),
        ("lLastY", ctypes.wintypes.LONG),
        ("ulExtraInformation", ctypes.wintypes.ULONG),
    ]


class RAWINPUT_MOUSE(ctypes.Structure):
    _fields_ = [
        ("header", RAWINPUTHEADER),
        ("mouse", RAWMOUSE),
    ]


user32 = ctypes.windll.user32
winmm = ctypes.windll.winmm
kernel32 = ctypes.windll.kernel32

user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.GetCursorPos.argtypes = [ctypes.POINTER(ctypes.wintypes.POINT)]
user32.GetCursorPos.restype = ctypes.wintypes.BOOL
user32.mouse_event.argtypes = [
    ctypes.wintypes.DWORD,
    ctypes.wintypes.DWORD,
    ctypes.wintypes.DWORD,
    ctypes.wintypes.DWORD,
    ctypes.c_size_t,
]
user32.mouse_event.restype = None


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.wintypes.UINT),
        ("dwTime", ctypes.wintypes.DWORD),
    ]


user32.GetLastInputInfo.argtypes = [ctypes.POINTER(LASTINPUTINFO)]
user32.GetLastInputInfo.restype = ctypes.wintypes.BOOL
user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.RegisterClassExW.restype = ctypes.wintypes.ATOM
user32.UnregisterClassW.argtypes = [ctypes.wintypes.LPCWSTR, ctypes.wintypes.HINSTANCE]
user32.UnregisterClassW.restype = ctypes.wintypes.BOOL
user32.CreateWindowExW.argtypes = [
    ctypes.wintypes.DWORD,
    ctypes.wintypes.LPCWSTR,
    ctypes.wintypes.LPCWSTR,
    ctypes.wintypes.DWORD,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.wintypes.HWND,
    ctypes.wintypes.HMENU,
    ctypes.wintypes.HINSTANCE,
    ctypes.c_void_p,
]
user32.CreateWindowExW.restype = ctypes.wintypes.HWND
user32.DestroyWindow.argtypes = [ctypes.wintypes.HWND]
user32.DestroyWindow.restype = ctypes.wintypes.BOOL
user32.DefWindowProcW.argtypes = [
    ctypes.wintypes.HWND,
    ctypes.wintypes.UINT,
    ctypes.wintypes.WPARAM,
    ctypes.wintypes.LPARAM,
]
user32.DefWindowProcW.restype = LRESULT
user32.GetMessageW.argtypes = [
    ctypes.POINTER(ctypes.wintypes.MSG),
    ctypes.wintypes.HWND,
    ctypes.wintypes.UINT,
    ctypes.wintypes.UINT,
]
user32.GetMessageW.restype = ctypes.wintypes.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(ctypes.wintypes.MSG)]
user32.TranslateMessage.restype = ctypes.wintypes.BOOL
user32.DispatchMessageW.argtypes = [ctypes.POINTER(ctypes.wintypes.MSG)]
user32.DispatchMessageW.restype = LRESULT
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.PostQuitMessage.restype = None
user32.SetTimer.argtypes = [
    ctypes.wintypes.HWND,
    ctypes.c_size_t,
    ctypes.wintypes.UINT,
    ctypes.c_void_p,
]
user32.SetTimer.restype = ctypes.c_size_t
user32.KillTimer.argtypes = [ctypes.wintypes.HWND, ctypes.c_size_t]
user32.KillTimer.restype = ctypes.wintypes.BOOL
user32.RegisterRawInputDevices.argtypes = [
    ctypes.POINTER(RAWINPUTDEVICE),
    ctypes.wintypes.UINT,
    ctypes.wintypes.UINT,
]
user32.RegisterRawInputDevices.restype = ctypes.wintypes.BOOL
user32.GetRawInputData.argtypes = [
    ctypes.wintypes.HANDLE,
    ctypes.wintypes.UINT,
    ctypes.c_void_p,
    ctypes.POINTER(ctypes.wintypes.UINT),
    ctypes.wintypes.UINT,
]
user32.GetRawInputData.restype = ctypes.wintypes.UINT

winmm.timeBeginPeriod.argtypes = [ctypes.wintypes.UINT]
winmm.timeBeginPeriod.restype = ctypes.wintypes.UINT
winmm.timeEndPeriod.argtypes = [ctypes.wintypes.UINT]
winmm.timeEndPeriod.restype = ctypes.wintypes.UINT

kernel32.GetModuleHandleW.argtypes = [ctypes.wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = ctypes.wintypes.HINSTANCE
kernel32.GetCurrentProcess.argtypes = []
kernel32.GetCurrentProcess.restype = ctypes.wintypes.HANDLE
kernel32.GetTickCount.argtypes = []
kernel32.GetTickCount.restype = ctypes.wintypes.DWORD
kernel32.SetPriorityClass.argtypes = [ctypes.wintypes.HANDLE, ctypes.wintypes.DWORD]
kernel32.SetPriorityClass.restype = ctypes.wintypes.BOOL
kernel32.CreateWaitableTimerExW.argtypes = [
    ctypes.c_void_p,
    ctypes.wintypes.LPCWSTR,
    ctypes.wintypes.DWORD,
    ctypes.wintypes.DWORD,
]
kernel32.CreateWaitableTimerExW.restype = ctypes.wintypes.HANDLE
kernel32.SetWaitableTimer.argtypes = [
    ctypes.wintypes.HANDLE,
    ctypes.POINTER(ctypes.c_longlong),
    ctypes.wintypes.LONG,
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.wintypes.BOOL,
]
kernel32.SetWaitableTimer.restype = ctypes.wintypes.BOOL
kernel32.WaitForSingleObject.argtypes = [ctypes.wintypes.HANDLE, ctypes.wintypes.DWORD]
kernel32.WaitForSingleObject.restype = ctypes.wintypes.DWORD
kernel32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
kernel32.CloseHandle.restype = ctypes.wintypes.BOOL

print_lock = threading.Lock()
_log_queue: "queue.SimpleQueue[str | None] | None" = None


def safe_print(msg: str) -> None:
    q = _log_queue
    if q is not None:
        q.put(msg)
        return
    if sys.stdout is None:
        return
    with print_lock:
        print(msg, flush=True)


class AsyncLogger:
    """Routes safe_print() calls to a background thread so console I/O never stalls input threads."""

    def __init__(self, sink: Callable[[str], None] | None = None) -> None:
        self._sink = sink
        self._queue: queue.SimpleQueue[str | None] = queue.SimpleQueue()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "AsyncLogger":
        global _log_queue
        _log_queue = self._queue
        self._thread = threading.Thread(target=self._drain, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        global _log_queue
        _log_queue = None
        self._queue.put(None)
        if self._thread is not None:
            self._thread.join(timeout=1.0)

    def _drain(self) -> None:
        while True:
            msg = self._queue.get()
            if msg is None:
                break
            if self._sink is not None:
                try:
                    self._sink(msg)
                except Exception:
                    pass
            elif sys.stdout is not None:
                with print_lock:
                    print(msg, flush=True)


@dataclass
class ButtonState:
    name: str
    vk: int
    down_flag: int
    up_flag: int
    bit_mask: int | None = None
    pin_confirmed: bool = False
    ri_down_flag: int = 0
    ri_up_flag: int = 0
    active: bool = True
    is_down: bool = False
    down_ts: float = 0.0
    last_phys_up_ts: float = 0.0
    last_hold_ms: float = 0.0
    phys_up_seq: int = 0
    gap_ms: float = float("inf")
    burst_until_ts: float = 0.0
    ignore_until_ts: float = 0.0
    saw_clean_raw_up_after_release: bool = False
    mid_press_stage: int = 0
    stream_saw_open_since_up: bool = True
    emitting_pulse: bool = False
    phys_up_during_pulse: bool = False
    synthetic_midpress_down: bool = False
    open_reads_since_midpress: int = 0
    impact_done_ts: float = 0.0
    hw_bounce_fired: bool = False
    tap_bounce_count: int = 0
    hw_bounce_count: int = 0
    last_hw_bounce_ts: float = 0.0
    phys_times: deque = field(default_factory=deque)
    eff_times: deque = field(default_factory=deque)


def prune_cps(q: deque, now: float) -> int:
    cutoff = now - 1.0
    while q and q[0] < cutoff:
        q.popleft()
    return len(q)


def is_vk_down(vk: int) -> bool:
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


def get_system_idle_seconds() -> float | None:
    """Return seconds since last OS mouse/keyboard input via GetLastInputInfo, or None if denied."""
    lii = LASTINPUTINFO()
    lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if not user32.GetLastInputInfo(ctypes.byref(lii)):
        return None
    elapsed_ms = (kernel32.GetTickCount() - lii.dwTime) & 0xFFFFFFFF
    return elapsed_ms / 1000.0


def emit_synthetic_pulse(first_flag: int, second_flag: int, pulse_ms: float = 0.15) -> None:
    user32.mouse_event(first_flag, 0, 0, 0, 0)
    if pulse_ms > 0.0:
        end_ts = time.perf_counter() + (pulse_ms / 1000.0)
        while time.perf_counter() < end_ts:
            pass
    user32.mouse_event(second_flag, 0, 0, 0, 0)


class HighResTimer:
    """Requests 1 ms Windows timer resolution and high process priority."""

    def __enter__(self) -> "HighResTimer":
        winmm.timeBeginPeriod(1)
        kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), 0x00000080)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        winmm.timeEndPeriod(1)


class HighResSleeper:
    """Sub-millisecond Windows waitable timer for low-CPU high-rate polling."""

    def __init__(self) -> None:
        self._timer = None

    def __enter__(self) -> "HighResSleeper":
        handle = kernel32.CreateWaitableTimerExW(
            None, None, CREATE_WAITABLE_TIMER_HIGH_RESOLUTION, TIMER_ALL_ACCESS
        )
        self._timer = handle if handle else None
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self._timer:
            kernel32.CloseHandle(self._timer)
            self._timer = None

    def sleep_us(self, us: int) -> None:
        if self._timer:
            due = ctypes.c_longlong(-int(us * 10))
            if kernel32.SetWaitableTimer(self._timer, ctypes.byref(due), 0, None, None, False):
                kernel32.WaitForSingleObject(self._timer, 0xFFFFFFFF)
                return
        time.sleep(us / 1_000_000.0)


class RawGpioReader:
    """Manages unlocking 0x1E00 and tight-loop reading of NRF_P0->IN via 0x1803."""

    def __init__(self, dev: int = 1) -> None:
        self.dev = dev
        self.short = None
        self.long_ = None
        self.idx_1e00: int = 20
        self.idx_1803: int = 13
        self.idx_1000: int | None = None
        self.battery_pct: int | None = None
        self.one_way_rx_s: float = 0.007
        self.report_rate_ms: int | None = None
        self.unlocked = False
        self._swid: int = 0
        self._in_flight: dict[int, float] = {}
        self._read_req: list[int] = []

    def __enter__(self) -> "RawGpioReader":
        self.short, self.long_ = h.open_hidpp()
        if self.short is None or self.long_ is None:
            raise RuntimeError("Could not open Logitech HID++ receiver collections.")

        self.idx_1e00, self.idx_1803, idx_8060, self.idx_1000 = self._resolve_feature_indices()
        if idx_8060 is not None:
            self._ensure_1000hz_report_rate(idx_8060)
        self.read_battery_pct()
        res = h.hidpp2_call(self.long_, self.short, self.dev, self.idx_1e00, 1, b"\x01")
        if res is None:
            raise RuntimeError(f"Failed to unlock hidden features (0x1E00 idx={self.idx_1e00}).")
        self.unlocked = True
        self._read_req = [
            0x11,
            self.dev,
            self.idx_1803,
            (2 << 4) | h.SWID,
            0x00,
            0xFF,
            0xFF,
            0xFF,
            0xFF,
        ] + [0] * 11
        while self.long_.read(32):
            pass
        set_nb = getattr(self.long_, "set_nonblocking", None)
        if set_nb is not None:
            set_nb(False)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        try:
            self._in_flight.clear()
            if self.long_ is not None:
                set_nb = getattr(self.long_, "set_nonblocking", None)
                if set_nb is not None:
                    set_nb(True)
            if self.unlocked and self.long_ is not None:
                h.hidpp2_call(self.long_, self.short, self.dev, self.idx_1e00, 1, b"\x00")
        finally:
            if self.short is not None:
                self.short.close()
            if self.long_ is not None:
                self.long_.close()

    def _ensure_1000hz_report_rate(self, idx_8060: int) -> None:
        """Query 0x8060 report rate and switch to 1 ms (1000 Hz) HI mode if needed."""
        rate_resp = h.hidpp2_call(self.long_, self.short, self.dev, idx_8060, 1)
        if rate_resp is None:
            return
        rate_ms = rate_resp[0]
        if rate_ms != 1:
            set_resp = h.hidpp2_call(self.long_, self.short, self.dev, idx_8060, 2, b"\x01")
            if set_resp is not None:
                rate_ms = 1
        self.report_rate_ms = rate_ms

    def read_battery_pct(self) -> int | None:
        """Query 0x1000 Battery status safely and return percentage (0..100)."""
        if self.idx_1000 is None or self.long_ is None:
            return None
        if self._in_flight:
            self.reset_pipeline()
        set_nb = getattr(self.long_, "set_nonblocking", None)
        if set_nb is not None and self.unlocked:
            set_nb(True)
        try:
            resp = h.hidpp2_call(self.long_, self.short, self.dev, self.idx_1000, 0)
            while self.long_.read(32):
                pass
            if resp and 0 <= resp[0] <= 100:
                self.battery_pct = int(resp[0])
                return self.battery_pct
            return None
        except Exception:
            return None
        finally:
            if set_nb is not None and self.unlocked:
                set_nb(False)

    def _resolve_feature_indices(self) -> tuple[int, int, int | None, int | None]:
        idx_fs = h.get_feature_index(self.long_, self.short, self.dev, 0x0001)
        found: dict[int, int] = {}
        if idx_fs is not None:
            count_resp = h.hidpp2_call(self.long_, self.short, self.dev, idx_fs, 0)
            if count_resp is not None:
                for i in range(count_resp[0] + 1):
                    entry = h.hidpp2_call(self.long_, self.short, self.dev, idx_fs, 1, bytes([i]))
                    if entry is not None:
                        fid = (entry[0] << 8) | entry[1]
                        if fid in (0x1E00, 0x1803, 0x8060, 0x1000):
                            found[fid] = i
        return found.get(0x1E00, 20), found.get(0x1803, 13), found.get(0x8060), found.get(0x1000)

    def _read_hid_packet(self, timeout_ms: int) -> list[int]:
        try:
            return self.long_.read(32, timeout_ms)
        except TypeError:
            return self.long_.read(32)

    def _send_1803_req(self) -> tuple[int, float]:
        for _ in range(15):
            self._swid = (self._swid % 15) + 1
            if self._swid not in self._in_flight:
                break
        self._read_req[3] = (2 << 4) | self._swid
        sent_ts = time.perf_counter()
        self.long_.write(self._read_req)
        return self._swid, sent_ts

    def reset_pipeline(self) -> None:
        self._in_flight.clear()
        set_nb = getattr(self.long_, "set_nonblocking", None)
        if set_nb is not None:
            set_nb(True)
        try:
            while self.long_.read(32):
                pass
        finally:
            if set_nb is not None:
                set_nb(False)

    def read_p0_in_fast(self, timeout: float = 0.025) -> int | None:
        self.reset_pipeline()
        swid, sent_ts = self._send_1803_req()
        expected_sub = (2 << 4) | swid
        deadline = sent_ts + timeout
        while True:
            rem = deadline - time.perf_counter()
            if rem <= 0:
                return None
            d = self._read_hid_packet(max(1, int(rem * 1000.0)))
            if not d:
                if getattr(self.long_, "set_nonblocking", None) is None:
                    time.sleep(0)
                continue
            if len(d) < 4 or d[1] != self.dev:
                continue
            if (d[2] == 0xFF and d[3] == self.idx_1803) or d[2] == 0x8F:
                return None
            if d[2] == self.idx_1803 and d[3] == expected_sub and len(d) >= 13:
                return struct.unpack(">I", bytes(d[9:13]))[0]

    def calibrate_one_way_rx(self, samples: int = 7) -> float:
        """Measure unqueued depth=1 0x1803 RTTs to estimate one-way MCU->PC return time."""
        rtts: list[float] = []
        for _ in range(max(1, samples)):
            t0 = time.perf_counter()
            val = self.read_p0_in_fast()
            t1 = time.perf_counter()
            if val is not None:
                rtts.append(t1 - t0)
        if not rtts:
            self.one_way_rx_s = 0.007
            return self.one_way_rx_s
        if len(rtts) >= 3:
            rtts = rtts[1:]
        rtts.sort()
        med_rtt = rtts[len(rtts) // 2]
        self.one_way_rx_s = max(0.004, min(0.012, (med_rtt * 0.5) + 0.0005))
        return self.one_way_rx_s

    def read_p0_in_pipelined(self, depth: int = 4, timeout: float = 0.040) -> tuple[int, float] | None:
        now = time.perf_counter()
        expired = [k for k, ts in self._in_flight.items() if (now - ts) > timeout]
        for k in expired:
            del self._in_flight[k]
        while len(self._in_flight) < depth:
            swid, sent_ts = self._send_1803_req()
            self._in_flight[swid] = sent_ts

        deadline = time.perf_counter() + timeout
        while True:
            rem = deadline - time.perf_counter()
            if rem <= 0:
                self._in_flight.clear()
                return None
            d = self._read_hid_packet(max(1, int(rem * 1000.0)))
            if not d:
                if getattr(self.long_, "set_nonblocking", None) is None:
                    time.sleep(0)
                continue
            if len(d) < 4 or d[1] != self.dev:
                continue
            if d[2] == 0x8F:
                self._in_flight.clear()
                return None
            if d[2] == 0xFF and d[3] == self.idx_1803:
                self._in_flight.clear()
                return None
            if d[2] == self.idx_1803 and (d[3] >> 4) == 2 and len(d) >= 13:
                swid = d[3] & 0x0F
                sent_ts = self._in_flight.pop(swid, None)
                if sent_ts is None:
                    continue
                stale = [k for k, ts in self._in_flight.items() if ts < sent_ts]
                for k in stale:
                    del self._in_flight[k]
                # Refill happens at the top of the next read so bounce clicks fire before USB OUT hid_write()
                return struct.unpack(">I", bytes(d[9:13]))[0], sent_ts


def single_bit_index(mask: int) -> int | None:
    if mask and (mask & (mask - 1)) == 0:
        return mask.bit_length() - 1
    return None


def try_learn_button_pin(
    buttons: list[ButtonState],
    p0_in: int,
    idle_bits: int,
    state_lock: threading.Lock,
) -> None:
    active_low = (idle_bits & ~p0_in) & SWITCH_BITS_MASK
    bit_idx = single_bit_index(active_low)
    if bit_idx is None:
        return

    with state_lock:
        pressed = [b for b in buttons if b.is_down]
        if len(pressed) != 1 or pressed[0].pin_confirmed:
            return
        btn = pressed[0]
        for other in buttons:
            if other is not btn and other.bit_mask == active_low:
                if other.pin_confirmed:
                    return
                other.bit_mask = btn.bit_mask
        btn.bit_mask = active_low
        btn.pin_confirmed = True
        safe_print(
            f"[GPIO 0x1803] Confirmed {btn.name} -> P0.{bit_idx} (mask 0x{active_low:08X})"
        )


def is_eligible_bounce_tap(
    btn: ButtonState,
    hold_ms: float,
    args: argparse.Namespace,
) -> bool:
    """Return True if a tap qualifies for bounce recovery uniformly across all clicks."""
    return args.always_bounce or (hold_ms <= args.hold_ms)


def _finish_hw_bounce_emit(
    btn: ButtonState,
    first_flag: int,
    second_flag: int,
    label: str,
    p0_in: int,
    args: argparse.Namespace,
    state_lock: threading.Lock,
) -> None:
    """Emit a confirmed hardware-bounce synthetic pulse and update CPS/cooldown state."""
    release_after_pulse = False
    try:
        emit_synthetic_pulse(first_flag, second_flag)
    finally:
        done_ts = time.perf_counter()
        with state_lock:
            btn.emitting_pulse = False
            btn.ignore_until_ts = done_ts + 0.0015
            btn.burst_until_ts = max(btn.burst_until_ts, done_ts + (args.burst_ms / 1000.0))
            if label == "IMPACT":
                btn.impact_done_ts = done_ts
                if btn.phys_up_during_pulse:
                    btn.phys_up_during_pulse = False
                    btn.synthetic_midpress_down = False
                    btn.open_reads_since_midpress = 0
                    btn.mid_press_stage = 0
                    btn.is_down = False
                    btn.last_phys_up_ts = done_ts
                    btn.phys_up_seq += 1
                    btn.saw_clean_raw_up_after_release = True
                    btn.stream_saw_open_since_up = True
                    release_after_pulse = True
            btn.hw_bounce_count += 1
            btn.eff_times.append(done_ts)
            phys_cps = prune_cps(btn.phys_times, done_ts)
            eff_cps = prune_cps(btn.eff_times, done_ts)
    if release_after_pulse:
        user32.mouse_event(btn.up_flag, 0, 0, 0, 0)
    safe_print(
        f"[{btn.name} HW-BOUNCE {label}] NRF_P0->IN=0x{p0_in:08X} | "
        f"phys_cps={phys_cps:2d} eff_cps={eff_cps:2d}"
    )


def process_button_gpio(
    btn: ButtonState,
    p0_in: int,
    read_start_ts: float,
    now: float,
    enabled: bool,
    args: argparse.Namespace,
    state_lock: threading.Lock,
    rx_est_s: float | None = None,
) -> None:
    if btn.bit_mask is None:
        return

    raw_down = (p0_in & btn.bit_mask) == 0
    # Approximate time the mouse MCU sampled NRF_P0->IN along the pipelined RTT
    rtt = max(0.0, now - read_start_ts)
    if rx_est_s is not None:
        excess = max(0.0, rtt - max(0.018, rx_est_s * 3.0))
        est_rx = min(rtt, rx_est_s + excess)
    else:
        est_rx = max(0.007, rtt * 0.55)
    sample_ts_est = max(read_start_ts, now - est_rx)
    max_bounces = max(0, getattr(args, "max_bounces_per_tap", 1))
    release_stuck = False
    impact_emit = False

    with state_lock:
        if not btn.active and not btn.synthetic_midpress_down:
            return
        if now < btn.ignore_until_ts or btn.emitting_pulse:
            return
        win_down = btn.is_down
        prev_up_seq = btn.phys_up_seq

        if win_down:
            if btn.synthetic_midpress_down:
                if sample_ts_est > btn.impact_done_ts or read_start_ts > btn.last_hw_bounce_ts:
                    if raw_down:
                        btn.open_reads_since_midpress = 0
                    else:
                        btn.open_reads_since_midpress += 1
                        if btn.open_reads_since_midpress >= 2 and is_vk_down(btn.vk):
                            btn.synthetic_midpress_down = False
                            btn.open_reads_since_midpress = 0
                            btn.mid_press_stage = 0
                            btn.is_down = False
                            btn.last_phys_up_ts = now
                            btn.phys_up_seq += 1
                            btn.saw_clean_raw_up_after_release = True
                            btn.stream_saw_open_since_up = True
                            btn.ignore_until_ts = max(btn.ignore_until_ts, time.perf_counter() + 0.0015)
                            release_stuck = True

            if not btn.active:
                if not release_stuck:
                    return
            elif not release_stuck:
                if max_bounces > 0 and btn.tap_bounce_count >= max_bounces:
                    return

                # On ultra-fast consecutive clicks, ignore trailing CLOSED reads from the prior click
                if not btn.stream_saw_open_since_up:
                    if (
                        not raw_down
                        and (btn.last_phys_up_ts <= 0.0 or sample_ts_est > btn.last_phys_up_ts)
                    ) or (read_start_ts > btn.down_ts):
                        btn.stream_saw_open_since_up = True
                    else:
                        return

                if btn.mid_press_stage == 0:
                    if raw_down:
                        btn.mid_press_stage = 1
                    elif read_start_ts > btn.down_ts:
                        btn.mid_press_stage = 2
                    return
                if btn.mid_press_stage == 1:
                    if not raw_down:
                        btn.mid_press_stage = 2
                    return
                if (
                    btn.mid_press_stage == 2
                    and raw_down
                    and is_eligible_bounce_tap(btn, (now - btn.down_ts) * 1000.0, args)
                    and (now - btn.last_hw_bounce_ts) >= 0.006
                ):
                    btn.mid_press_stage = 1
                    if not is_vk_down(btn.vk) or not btn.is_down:
                        return
                    if args.monitor_only or not enabled:
                        btn.tap_bounce_count += 1
                        btn.hw_bounce_fired = True
                        btn.last_hw_bounce_ts = now
                        safe_print(
                            f"[{btn.name} HW-DETECT IMPACT] NRF_P0->IN=0x{p0_in:08X} (swallowed by FW)"
                        )
                        return
                    after = time.perf_counter()
                    btn.emitting_pulse = True
                    btn.synthetic_midpress_down = True
                    btn.open_reads_since_midpress = 0
                    btn.tap_bounce_count += 1
                    btn.hw_bounce_fired = True
                    btn.last_hw_bounce_ts = after
                    btn.burst_until_ts = max(btn.burst_until_ts, after + (args.burst_ms / 1000.0))
                    btn.ignore_until_ts = after + 0.015
                    impact_emit = True
                else:
                    return
        else:
            if not btn.active:
                return
            if btn.last_phys_up_ts <= 0.0:
                if not raw_down:
                    btn.stream_saw_open_since_up = True
                return
            if sample_ts_est <= btn.last_phys_up_ts:
                return
            if not raw_down:
                btn.saw_clean_raw_up_after_release = True
                btn.stream_saw_open_since_up = True
                return
            if max_bounces > 0 and btn.tap_bounce_count >= max_bounces:
                return

            elapsed_ms = (now - btn.last_phys_up_ts) * 1000.0
            case1 = (
                btn.saw_clean_raw_up_after_release
                and is_eligible_bounce_tap(btn, btn.last_hold_ms, args)
                and (0.5 <= elapsed_ms <= args.burst_ms)
            )
            if not case1 or (now - btn.last_hw_bounce_ts) < 0.006:
                return

    if release_stuck:
        user32.mouse_event(btn.up_flag, 0, 0, 0, 0)
        return
    if impact_emit:
        _finish_hw_bounce_emit(btn, btn.up_flag, btn.down_flag, "IMPACT", p0_in, args, state_lock)
        return

    after = time.perf_counter()
    now_vk_down = is_vk_down(btn.vk)

    with state_lock:
        if btn.emitting_pulse or now_vk_down or btn.is_down or btn.phys_up_seq != prev_up_seq:
            return
        if not btn.saw_clean_raw_up_after_release:
            return
        if max_bounces > 0 and btn.tap_bounce_count >= max_bounces:
            return

        btn.tap_bounce_count += 1
        btn.hw_bounce_fired = True
        btn.saw_clean_raw_up_after_release = False
        btn.last_hw_bounce_ts = after
        btn.burst_until_ts = max(btn.burst_until_ts, after + (args.burst_ms / 1000.0))

        if args.monitor_only or not enabled:
            safe_print(
                f"[{btn.name} HW-DETECT REPRESS] NRF_P0->IN=0x{p0_in:08X} (swallowed by FW)"
            )
            return

        btn.emitting_pulse = True
        btn.ignore_until_ts = time.perf_counter() + 0.015

    _finish_hw_bounce_emit(btn, btn.down_flag, btn.up_flag, "REPRESS", p0_in, args, state_lock)


def _update_status(
    status_ref: dict[str, object] | None,
    state_lock: threading.Lock,
    state: str,
    detail: str,
    rate_hz: int | None = None,
    battery_pct: int | None = None,
) -> None:
    if status_ref is None:
        return
    with state_lock:
        status_ref["state"] = state
        status_ref["detail"] = detail
        status_ref["rate_hz"] = rate_hz
        if battery_pct is not None:
            status_ref["battery_pct"] = battery_pct


def gpio_worker(
    stop_event: threading.Event,
    buttons: list[ButtonState],
    state_lock: threading.Lock,
    enabled_ref: list[bool],
    args: argparse.Namespace,
    status_ref: dict[str, object] | None = None,
    activity_ref: list[float] | None = None,
) -> None:
    try:
        while not stop_event.is_set():
            disconnected_reason: str | None = None
            _update_status(status_ref, state_lock, "connecting", "Connecting to G305 receiver...")
            try:
                with RawGpioReader(dev=args.dev) as gpio:
                    idle_p0 = None
                    for _ in range(5):
                        idle_p0 = gpio.read_p0_in_fast()
                        if idle_p0 is not None:
                            break
                    if idle_p0 is None:
                        raise RuntimeError("Could not read initial NRF_P0->IN from 0x1803.")

                    idle_bits = idle_p0 & SWITCH_BITS_MASK
                    prev_p0 = idle_p0
                    cal = getattr(gpio, "calibrate_one_way_rx", None)
                    rx_est_s = cal() if cal is not None else None
                    rate_hz = (1000 // gpio.report_rate_ms) if gpio.report_rate_ms else 1000
                    batt_pct = getattr(gpio, "battery_pct", None)
                    _update_status(
                        status_ref,
                        state_lock,
                        "connected",
                        f"Connected · {rate_hz} Hz",
                        rate_hz=rate_hz,
                        battery_pct=batt_pct,
                    )
                    rate_str = (
                        f" | rate={1000 // gpio.report_rate_ms}Hz ({gpio.report_rate_ms}ms)"
                        if gpio.report_rate_ms
                        else ""
                    )
                    batt_str = f" | batt={batt_pct}%" if batt_pct is not None else ""
                    rx_str = f" | rx_est={rx_est_s * 1000.0:.1f}ms" if rx_est_s is not None else ""
                    safe_print(
                        f"[GPIO 0x1803] 0x1E00 unlocked (idx={gpio.idx_1e00}, 0x1803 idx={gpio.idx_1803})"
                        f"{rate_str}{batt_str}{rx_str} | NRF_P0->IN=0x{idle_p0:08X} | bits[20:15]=0b{(idle_p0 >> 15) & 0x3F:06b}"
                    )
                    if any(not b.pin_confirmed for b in buttons):
                        safe_print(
                            "[GPIO 0x1803] Defaulting LMB=P0.15, RMB=P0.16 (auto-verifies on first click)."
                        )

                    consecutive_misses = 0
                    in_idle_sleep = False
                    last_idle_check = 0.0
                    last_batt_check = time.perf_counter()
                    while not stop_event.is_set():
                        now = time.perf_counter()
                        with state_lock:
                            continuous_gpio = bool(args.continuous_gpio)
                            burst_active = continuous_gpio or any(
                                now <= b.burst_until_ts for b in buttons
                            )
                            any_btn_active = any(b.is_down or (now <= b.burst_until_ts) for b in buttons)
                            enabled = enabled_ref[0]
                            monitor_only = bool(args.monitor_only)
                            idle_limit = max(0.0, float(getattr(args, "idle_sleep_s", 45.0)))
                            last_act = activity_ref[0] if activity_ref is not None else now
                            pipeline_depth = max(1, min(5, int(args.pipeline_depth)))

                        paused_by_user = (not enabled) and (not monitor_only)
                        if paused_by_user:
                            if gpio._in_flight:
                                gpio.reset_pipeline()
                            stop_event.wait(0.025)
                            continue

                        if continuous_gpio and idle_limit > 0.0 and (not any_btn_active):
                            if (now - last_idle_check) >= 0.25 or in_idle_sleep:
                                last_idle_check = now
                                sys_idle = get_system_idle_seconds()
                                act_idle = max(0.0, now - last_act)
                                eff_idle = min(sys_idle, act_idle) if sys_idle is not None else act_idle
                                want_sleep = eff_idle >= idle_limit
                                if want_sleep and not in_idle_sleep:
                                    in_idle_sleep = True
                                    if gpio._in_flight:
                                        gpio.reset_pipeline()
                                    _update_status(
                                        status_ref,
                                        state_lock,
                                        "idle_sleep",
                                        "Idle Sleep",
                                        rate_hz=rate_hz,
                                        battery_pct=getattr(gpio, "battery_pct", None),
                                    )
                                    safe_print(
                                        f"[GPIO 0x1803] Idle > {idle_limit:.0f}s — battery saver paused 0x1803 polling"
                                    )
                                elif (not want_sleep) and in_idle_sleep:
                                    in_idle_sleep = False
                                    _update_status(
                                        status_ref,
                                        state_lock,
                                        "connected",
                                        f"Connected · {rate_hz} Hz",
                                        rate_hz=rate_hz,
                                        battery_pct=getattr(gpio, "battery_pct", None),
                                    )
                                    safe_print("[GPIO 0x1803] Activity detected — resumed 0x1803 polling")
                        elif in_idle_sleep:
                            in_idle_sleep = False
                            _update_status(
                                status_ref,
                                state_lock,
                                "connected",
                                f"Connected · {rate_hz} Hz",
                                rate_hz=rate_hz,
                                battery_pct=getattr(gpio, "battery_pct", None),
                            )
                            safe_print("[GPIO 0x1803] Activity detected — resumed 0x1803 polling")

                        if in_idle_sleep or not burst_active:
                            if gpio._in_flight:
                                gpio.reset_pipeline()
                            stop_event.wait(0.025 if in_idle_sleep else 0.001)
                            continue

                        if (now - last_batt_check) >= 120.0 and (not any_btn_active):
                            last_batt_check = now
                            read_batt = getattr(gpio, "read_battery_pct", None)
                            if read_batt is not None:
                                batt = read_batt()
                                if batt is not None and status_ref is not None:
                                    with state_lock:
                                        status_ref["battery_pct"] = batt

                        res = gpio.read_p0_in_pipelined(depth=pipeline_depth)
                        if res is None:
                            consecutive_misses += 1
                            if consecutive_misses >= 50:
                                disconnected_reason = "50 consecutive missed reads"
                                break
                            continue
                        consecutive_misses = 0
                        p0_in, read_start_ts = res

                        now = time.perf_counter()
                        if args.verbose_gpio:
                            changed = (p0_in ^ prev_p0) & SWITCH_BITS_MASK
                            if changed:
                                flips = [
                                    f"P0.{bit}:{(prev_p0 >> bit) & 1}->{(p0_in >> bit) & 1}"
                                    for bit in range(15, 21)
                                    if changed & (1 << bit)
                                ]
                                safe_print(f"[GPIO 0x1803] 0x{p0_in:08X} ({', '.join(flips)})")
                                prev_p0 = p0_in

                        try_learn_button_pin(buttons, p0_in, idle_bits, state_lock)
                        for btn in buttons:
                            process_button_gpio(
                                btn, p0_in, read_start_ts, now, enabled, args, state_lock, rx_est_s=rx_est_s
                            )
            except Exception as exc:
                if not stop_event.is_set():
                    disconnected_reason = str(exc)

            if stop_event.is_set():
                break
            if disconnected_reason is not None:
                _update_status(
                    status_ref,
                    state_lock,
                    "reconnecting",
                    f"Reconnecting ({disconnected_reason})...",
                )
                safe_print(
                    f"[GPIO 0x1803] Disconnected/asleep ({disconnected_reason}), retrying in 1.0s..."
                )
                stop_event.wait(1.0)
    finally:
        _update_status(status_ref, state_lock, "stopped", "Stopped (0x1E00 restored)")
        safe_print("[GPIO 0x1803] Restored 0x1E00=0 and closed HID++ handles.")


def terminal_input_worker(
    stop_event: threading.Event,
    state_lock: threading.Lock,
    enabled_ref: list[bool],
    monitor_only: bool = False,
) -> None:
    """Read terminal commands: Enter toggles ON/OFF, on/off sets state, q/quit exits."""
    while not stop_event.is_set():
        try:
            line = sys.stdin.readline()
        except (EOFError, OSError):
            break
        if not line:
            break
        cmd = line.strip().lower()
        if cmd in ("q", "quit", "exit"):
            safe_print("[TERMINAL] Quitting...")
            stop_event.set()
            break
        if monitor_only:
            safe_print("[TERMINAL] Running in --monitor-only mode (type q to quit)")
            continue
        with state_lock:
            if cmd == "":
                enabled_ref[0] = not enabled_ref[0]
            elif cmd == "on":
                enabled_ref[0] = True
            elif cmd == "off":
                enabled_ref[0] = False
            else:
                safe_print("[TERMINAL] Commands: Enter (toggle), on, off, q (quit)")
                continue
            state_str = "ON" if enabled_ref[0] else "OFF"
        safe_print(f"[STATE] Low-debounce helper is now {state_str}")


def _handle_button_edge_locked(
    btn: ButtonState,
    is_press: bool,
    now: float,
    args: argparse.Namespace,
    activity_ref: list[float] | None,
) -> None:
    """Update physical button timing state inside state_lock on DOWN/UP edge."""
    if is_press:
        btn.is_down = True
        if activity_ref is not None:
            activity_ref[0] = now
        btn.down_ts = now
        btn.gap_ms = (
            (now - btn.last_phys_up_ts) * 1000.0
            if btn.last_phys_up_ts > 0.0
            else float("inf")
        )
        btn.saw_clean_raw_up_after_release = False
        btn.mid_press_stage = 0
        btn.tap_bounce_count = 0
        btn.impact_done_ts = 0.0
        btn.phys_up_during_pulse = False
        btn.synthetic_midpress_down = False
        btn.open_reads_since_midpress = 0
        btn.hw_bounce_fired = False
        # Pre-arm high-speed 0x1803 polling on press so gpio_worker is awake before release
        btn.burst_until_ts = now + ((args.hold_ms + args.burst_ms) / 1000.0)
        return

    hold_ms = (now - btn.down_ts) * 1000.0
    btn.is_down = False
    if activity_ref is not None:
        activity_ref[0] = now
    btn.last_phys_up_ts = now
    btn.last_hold_ms = hold_ms
    btn.phys_up_seq += 1
    btn.saw_clean_raw_up_after_release = False
    btn.stream_saw_open_since_up = False
    btn.phys_up_during_pulse = False
    btn.synthetic_midpress_down = False
    btn.open_reads_since_midpress = 0
    btn.hw_bounce_fired = False
    btn.burst_until_ts = now + max(args.burst_ms / 1000.0, 0.250)

    btn.phys_times.append(now)
    btn.eff_times.append(now)
    phys_cps = prune_cps(btn.phys_times, now)
    eff_cps = prune_cps(btn.eff_times, now)
    gap_str = f"{btn.gap_ms:6.1f}ms" if btn.gap_ms != float("inf") else "    inf "
    safe_print(
        f"[{btn.name} PHYS] hold={hold_ms:5.1f}ms gap={gap_str} "
        f"| phys_cps={phys_cps:2d} eff_cps={eff_cps:2d}"
    )


def _run_raw_input_loop(
    buttons: list[ButtonState],
    state_lock: threading.Lock,
    args: argparse.Namespace,
    stop_event: threading.Event,
    activity_ref: list[float] | None = None,
) -> bool:
    """Wait in Windows kernel via WM_INPUT for <0.1ms real-hardware button wakeups."""
    hinstance = kernel32.GetModuleHandleW(None)
    class_name = f"G305RawInputWnd_{threading.get_ident()}"
    header_size = ctypes.sizeof(RAWINPUTHEADER)
    buf = (ctypes.c_ubyte * 64)()
    buf_size = ctypes.wintypes.UINT()
    last_move_ts = [0.0]

    def wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        if msg == WM_INPUT:
            buf_size.value = 64
            copied = user32.GetRawInputData(
                ctypes.wintypes.HANDLE(lparam),
                RID_INPUT,
                ctypes.byref(buf),
                ctypes.byref(buf_size),
                header_size,
            )
            if copied == 0xFFFFFFFF or copied < ctypes.sizeof(RAWINPUT_MOUSE):
                return user32.DefWindowProcW(hwnd, msg, wparam, lparam)
            raw = RAWINPUT_MOUSE.from_buffer(buf)
            if raw.header.dwType != RIM_TYPEMOUSE or not raw.header.hDevice:
                return 0
            now = time.perf_counter()
            btn_flags = raw.mouse.buttons.usButtonFlags
            if btn_flags == 0:
                if activity_ref is not None and (now - last_move_ts[0]) >= 0.05:
                    last_move_ts[0] = now
                    with state_lock:
                        activity_ref[0] = now
                return 0

            for btn in buttons:
                is_press = bool(btn_flags & btn.ri_down_flag)
                is_rel = bool(btn_flags & btn.ri_up_flag)
                if not is_press and not is_rel:
                    continue
                with state_lock:
                    if is_press:
                        if (
                            (btn.active or btn.is_down)
                            and not btn.is_down
                            and not btn.emitting_pulse
                            and now >= btn.ignore_until_ts
                        ):
                            _handle_button_edge_locked(btn, True, now, args, activity_ref)
                    if is_rel:
                        if btn.emitting_pulse:
                            btn.phys_up_during_pulse = True
                        elif btn.is_down:
                            _handle_button_edge_locked(btn, False, now, args, activity_ref)
            return 0
        if msg == WM_TIMER:
            now = time.perf_counter()
            if stop_event.is_set():
                user32.DestroyWindow(hwnd)
                return 0
            with state_lock:
                for btn in buttons:
                    if btn.is_down:
                        btn.burst_until_ts = max(
                            btn.burst_until_ts, now + (args.burst_ms / 1000.0)
                        )
            return 0
        if msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    wndproc_ref = WNDPROC(wndproc)
    wc = WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
    wc.lpfnWndProc = wndproc_ref
    wc.hInstance = hinstance
    wc.lpszClassName = class_name
    atom = user32.RegisterClassExW(ctypes.byref(wc))
    if not atom:
        return False

    hwnd = user32.CreateWindowExW(
        0, class_name, "G305 Raw Input", 0, 0, 0, 0, 0, None, None, hinstance, None
    )
    if not hwnd:
        user32.UnregisterClassW(class_name, hinstance)
        return False

    rid = RAWINPUTDEVICE()
    rid.usUsagePage = 0x01
    rid.usUsage = 0x02
    rid.dwFlags = RIDEV_INPUTSINK
    rid.hwndTarget = hwnd
    if not user32.RegisterRawInputDevices(ctypes.byref(rid), 1, ctypes.sizeof(RAWINPUTDEVICE)):
        user32.DestroyWindow(hwnd)
        user32.UnregisterClassW(class_name, hinstance)
        return False

    timer_id = user32.SetTimer(hwnd, 1, 50, None)
    safe_print("[INPUT] Event-driven Raw Input (WM_INPUT) active (<0.1ms wake, ignores synthetic clicks)")
    try:
        msg = ctypes.wintypes.MSG()
        while not stop_event.is_set():
            res = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if res <= 0:
                break
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
    finally:
        rid_rem = RAWINPUTDEVICE()
        rid_rem.usUsagePage = 0x01
        rid_rem.usUsage = 0x02
        rid_rem.dwFlags = RIDEV_REMOVE
        rid_rem.hwndTarget = None
        user32.RegisterRawInputDevices(ctypes.byref(rid_rem), 1, ctypes.sizeof(RAWINPUTDEVICE))
        if timer_id:
            user32.KillTimer(hwnd, 1)
        user32.UnregisterClassW(class_name, hinstance)
    return True


def run_polling_loop(
    buttons: list[ButtonState],
    state_lock: threading.Lock,
    enabled_ref: list[bool],
    args: argparse.Namespace,
    duration_s: float | None = None,
    stop_event: threading.Event | None = None,
    activity_ref: list[float] | None = None,
) -> int:
    if (
        duration_s is None
        and stop_event is not None
        and not getattr(args, "force_poll", False)
    ):
        if _run_raw_input_loop(buttons, state_lock, args, stop_event, activity_ref):
            return 0
        if not stop_event.is_set():
            safe_print("[INPUT] Raw Input registration failed — falling back to high-res polling")

    t_start = time.perf_counter()
    ticks = 0
    last_cursor_pos: tuple[int, int] | None = None
    last_cursor_check = 0.0

    with HighResSleeper() as sleeper:
        while True:
            if stop_event is not None and stop_event.is_set():
                break
            now = time.perf_counter()
            if duration_s is not None and (now - t_start) >= duration_s:
                break

            ticks += 1

            if activity_ref is not None and (now - last_cursor_check) >= 0.05:
                last_cursor_check = now
                pt = ctypes.wintypes.POINT()
                if user32.GetCursorPos(ctypes.byref(pt)):
                    pos = (pt.x, pt.y)
                    if last_cursor_pos is None:
                        last_cursor_pos = pos
                    elif pos != last_cursor_pos:
                        last_cursor_pos = pos
                        with state_lock:
                            activity_ref[0] = now

            for btn in buttons:
                with state_lock:
                    if btn.emitting_pulse or time.perf_counter() < btn.ignore_until_ts:
                        continue
                    if not btn.active and not btn.is_down:
                        continue
                    down_now = is_vk_down(btn.vk)
                    if down_now and not btn.is_down:
                        _handle_button_edge_locked(btn, True, now, args, activity_ref)
                    elif down_now and btn.is_down:
                        btn.burst_until_ts = now + (args.burst_ms / 1000.0)
                    elif not down_now and btn.is_down:
                        _handle_button_edge_locked(btn, False, now, args, activity_ref)

            with state_lock:
                in_burst = args.continuous_gpio or any(now <= b.burst_until_ts for b in buttons)
            sleeper.sleep_us(500 if in_burst else 1000)

    return ticks


def build_buttons(args: argparse.Namespace) -> list[ButtonState]:
    lmb_mask = 1 << (args.lmb_pin if args.lmb_pin is not None else 15)
    rmb_mask = 1 << (args.rmb_pin if args.rmb_pin is not None else 16)
    all_buttons = [
        ButtonState(
            "LMB",
            VK_LBUTTON,
            MOUSEEVENTF_LEFTDOWN,
            MOUSEEVENTF_LEFTUP,
            bit_mask=lmb_mask,
            pin_confirmed=args.lmb_pin is not None,
            ri_down_flag=RI_MOUSE_LEFT_BUTTON_DOWN,
            ri_up_flag=RI_MOUSE_LEFT_BUTTON_UP,
        ),
        ButtonState(
            "RMB",
            VK_RBUTTON,
            MOUSEEVENTF_RIGHTDOWN,
            MOUSEEVENTF_RIGHTUP,
            bit_mask=rmb_mask,
            pin_confirmed=args.rmb_pin is not None,
            ri_down_flag=RI_MOUSE_RIGHT_BUTTON_DOWN,
            ri_up_flag=RI_MOUSE_RIGHT_BUTTON_UP,
        ),
    ]
    if args.button == "left":
        return [all_buttons[0]]
    if args.button == "right":
        return [all_buttons[1]]
    return all_buttons


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="G305 real hardware-pin (0x1803) low-debounce helper")
    p.add_argument("--button", choices=("both", "left", "right"), default="both",
                   help="Which mouse button(s) to monitor (default: both)")
    p.add_argument("--burst-ms", type=float, default=45.0,
                   help="Burst-poll duration (ms) after press/release (default: 45.0)")
    p.add_argument("--continuous-gpio", dest="continuous_gpio", action="store_true", default=True,
                   help="Poll 0x1803 continuously so Click #1 has zero wake-up lag (default: on)")
    p.add_argument("--no-continuous-gpio", dest="continuous_gpio", action="store_false",
                   help="Only poll 0x1803 during click burst windows")
    p.add_argument("--verbose-gpio", action="store_true",
                   help="Print every NRF_P0->IN bit flip observed on 0x1803")
    p.add_argument("--lmb-pin", type=int, default=None,
                   help="Optional manual P0 bit index (0..31) for LMB")
    p.add_argument("--rmb-pin", type=int, default=None,
                   help="Optional manual P0 bit index (0..31) for RMB")
    p.add_argument("--always-bounce", action="store_true", default=False,
                   help="Allow bounce recovery even on isolated single clicks (may double-click on switch chatter)")
    p.add_argument("--hold-ms", type=float, default=140.0,
                   help="Max hold duration (ms) for bounce recovery (default: 140.0)")
    p.add_argument("--pipeline-depth", type=int, default=4,
                   help="HID++ 0x1803 in-flight pipeline depth 1..5 (default: 4)")
    p.add_argument("--max-bounces-per-tap", type=int, default=1,
                   help="Max recovered bounces per physical click (default: 1, 0 = unlimited)")
    p.add_argument("--idle-sleep-s", type=float, default=45.0,
                   help="Pause continuous 0x1803 polling after N idle seconds (default: 45.0, 0 = off)")
    p.add_argument("--monitor-only", action="store_true",
                   help="Log physical clicks and swallowed bounces without emitting synthetic clicks")
    p.add_argument("--force-poll", action="store_true", default=False,
                   help="Force 1000 Hz GetAsyncKeyState polling instead of event-driven WM_INPUT Raw Input")
    p.add_argument("--dev", type=int, default=1,
                   help="HID++ device index on receiver (default: 1)")
    p.add_argument("--self-test", action="store_true",
                   help="Measure fast 0x1803 read latency, restore 0x1E00=0, poll 0.5s, and exit")
    args = p.parse_args(argv)
    args.pipeline_depth = max(1, min(5, args.pipeline_depth))
    args.max_bounces_per_tap = max(0, args.max_bounces_per_tap)
    args.idle_sleep_s = max(0.0, float(args.idle_sleep_s))
    return args


def main() -> int:
    args = parse_args()
    buttons = build_buttons(args)
    state_lock = threading.Lock()
    enabled_ref = [not args.monitor_only]

    with HighResTimer():
        if args.self_test:
            intervals_ms: list[float] = []
            rtts_ms: list[float] = []
            last_val = None
            batt_pct = None
            with RawGpioReader(dev=args.dev) as gpio:
                batt_pct = getattr(gpio, "battery_pct", None)
                rx_est_s = gpio.calibrate_one_way_rx()
                for _ in range(5):
                    gpio.read_p0_in_pipelined(depth=args.pipeline_depth)
                prev_t = time.perf_counter()
                for _ in range(25):
                    res = gpio.read_p0_in_pipelined(depth=args.pipeline_depth)
                    now_t = time.perf_counter()
                    if res is not None:
                        last_val, sent_t = res
                        intervals_ms.append((now_t - prev_t) * 1000.0)
                        rtts_ms.append((now_t - sent_t) * 1000.0)
                    prev_t = now_t
            if last_val is None or not intervals_ms:
                raise RuntimeError("0x1803 read_p0_in_pipelined() returned no valid replies.")
            intervals_ms.sort()
            rtts_ms.sort()
            med_int = intervals_ms[len(intervals_ms) // 2]
            med_rtt = rtts_ms[len(rtts_ms) // 2]
            batt_txt = f" | batt={batt_pct}%" if batt_pct is not None else ""
            safe_print(
                f"[SELF-TEST] 0x1E00 unlocked & restored{batt_txt} | 0x1803 NRF_P0->IN=0x{last_val:08X} | "
                f"bits[20:15]=0b{(last_val >> 15) & 0x3F:06b} | depth={args.pipeline_depth} | "
                f"rx_est={rx_est_s * 1000.0:.2f}ms | "
                f"interval ({len(intervals_ms)}/25 ok): min={intervals_ms[0]:.2f}ms "
                f"median={med_int:.2f}ms max={intervals_ms[-1]:.2f}ms | rtt_med={med_rtt:.2f}ms"
            )
            ticks = run_polling_loop(buttons, state_lock, [False], args, duration_s=0.5)
            safe_print(f"[SELF-TEST] Polling loop ran {ticks} ticks in 0.5s (~{ticks * 2} Hz). OK.")
            return 0

        pt = ctypes.wintypes.POINT()
        if not user32.GetCursorPos(ctypes.byref(pt)):
            err = ctypes.GetLastError()
            safe_print(
                f"[ERROR] user32.GetCursorPos failed (error {err}: ERROR_ACCESS_DENIED).\n"
                "This shell is sandboxed from Windows user32 desktop input, so it cannot read or emit clicks.\n"
                "Please run run_low_debounce.bat or run:\n"
                '  python "c:\\Users\\ToniH\\Documents\\mouse tests\\g305_low_debounce.py"\n'
                "from your own terminal."
            )
            return 1

        stop_event = threading.Event()
        activity_ref = [time.perf_counter()]
        with AsyncLogger():
            worker = threading.Thread(
                target=gpio_worker,
                args=(stop_event, buttons, state_lock, enabled_ref, args, None, activity_ref),
                daemon=True,
            )
            worker.start()

            input_thread = threading.Thread(
                target=terminal_input_worker,
                args=(stop_event, state_lock, enabled_ref, args.monitor_only),
                daemon=True,
            )
            input_thread.start()

            if args.monitor_only:
                safe_print(
                    f"G305 Low-Debounce [MONITOR-ONLY] | button={args.button} burst={args.burst_ms}ms "
                    f"depth={args.pipeline_depth} | Type q to quit | Ctrl+C to quit"
                )
            else:
                safe_print(
                    f"G305 Low-Debounce [ON] | depth={args.pipeline_depth} | Press Enter (or type on / off / q) "
                    "in terminal to toggle | Ctrl+C to quit"
                )
            try:
                run_polling_loop(
                    buttons, state_lock, enabled_ref, args, stop_event=stop_event, activity_ref=activity_ref
                )
            except KeyboardInterrupt:
                safe_print("\nStopping...")
            finally:
                stop_event.set()
                worker.join(timeout=2.0)

    return 0


if __name__ == "__main__":
    sys.exit(main())

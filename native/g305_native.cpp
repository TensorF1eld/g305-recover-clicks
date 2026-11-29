#include <windows.h>

extern "C" {
#include <hidsdi.h>
#include <hidpi.h>
}

#include <setupapi.h>
#include <mmsystem.h>
#include <immintrin.h>

#include "g305_native.h"

#include <algorithm>
#include <array>
#include <atomic>
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <deque>
#include <functional>
#include <limits>
#include <mutex>
#include <optional>
#include <sstream>
#include <string>
#include <thread>
#include <vector>

static_assert(sizeof(G305Config) == 80, "G305Config layout must remain 80 bytes");
static_assert(sizeof(G305Snapshot) == 224, "G305Snapshot layout must remain 224 bytes");
static_assert(sizeof(G305SelfTestResult) == 336, "G305SelfTestResult layout must remain 336 bytes");

namespace {

constexpr uint16_t LOGITECH_VID = 0x046D;
constexpr uint16_t G305_RECEIVER_PID = 0xC53F;
constexpr uint8_t HIDPP_SWID = 0x0A;
constexpr uint32_t SWITCH_BITS_MASK = 0x003F8000U;

constexpr DWORD kCreateWaitableTimerHighRes = 0x00000002UL;
constexpr ULONG kRiMouseLeftDown = 0x0001UL;
constexpr ULONG kRiMouseLeftUp = 0x0002UL;
constexpr ULONG kRiMouseRightDown = 0x0004UL;
constexpr ULONG kRiMouseRightUp = 0x0008UL;
constexpr UINT_PTR kRawInputTimerId = 1;

void copy_cstr(char* dst, size_t dst_cap, const std::string& src) {
    if (!dst || dst_cap == 0) return;
    const size_t n = std::min(dst_cap - 1, src.size());
    if (n > 0) {
        std::memcpy(dst, src.data(), n);
    }
    dst[n] = '\0';
}

double qpc_now_s() {
    static const double inv_freq = []() {
        LARGE_INTEGER freq{};
        QueryPerformanceFrequency(&freq);
        return (freq.QuadPart > 0) ? (1.0 / static_cast<double>(freq.QuadPart)) : 1e-7;
    }();
    LARGE_INTEGER cnt{};
    QueryPerformanceCounter(&cnt);
    return static_cast<double>(cnt.QuadPart) * inv_freq;
}

bool win32_is_vk_down(int vk) {
    return (GetAsyncKeyState(vk) & 0x8000) != 0;
}

void win32_emit_mouse_flag(DWORD flag) {
    INPUT inp{};
    inp.type = INPUT_MOUSE;
    inp.mi.dwFlags = flag;
    SendInput(1, &inp, sizeof(INPUT));
}

void win32_emit_synthetic_pulse(DWORD first_flag, DWORD second_flag, double pulse_ms) {
    win32_emit_mouse_flag(first_flag);
    if (pulse_ms > 0.0) {
        const double end_ts = qpc_now_s() + (pulse_ms / 1000.0);
        while (qpc_now_s() < end_ts) {
            _mm_pause();
        }
    }
    win32_emit_mouse_flag(second_flag);
}

std::optional<double> get_system_idle_seconds() {
    LASTINPUTINFO lii{};
    lii.cbSize = sizeof(LASTINPUTINFO);
    if (!GetLastInputInfo(&lii)) {
        return std::nullopt;
    }
    const DWORD elapsed_ms = static_cast<DWORD>(GetTickCount() - lii.dwTime);
    return static_cast<double>(elapsed_ms) / 1000.0;
}

std::string format_log_timestamped(const std::string& msg) {
    SYSTEMTIME st{};
    GetLocalTime(&st);
    char prefix[16]{};
    std::snprintf(prefix, sizeof(prefix), "%02u:%02u:%02u  ",
                  static_cast<unsigned>(st.wHour),
                  static_cast<unsigned>(st.wMinute),
                  static_cast<unsigned>(st.wSecond));
    return std::string(prefix) + msg;
}

G305Config sanitize_config(const G305Config* in_cfg) {
    G305Config out{};
    g305_config_init(&out);
    if (!in_cfg) {
        return out;
    }
    if (in_cfg->button_mode >= 0 && in_cfg->button_mode <= 2) {
        out.button_mode = in_cfg->button_mode;
    }
    if (std::isfinite(in_cfg->hold_ms)) {
        out.hold_ms = std::clamp(in_cfg->hold_ms, 40.0, 200.0);
    }
    if (std::isfinite(in_cfg->burst_ms)) {
        out.burst_ms = std::clamp(in_cfg->burst_ms, 10.0, 200.0);
    }
    out.pipeline_depth = std::clamp(in_cfg->pipeline_depth, 1, 5);
    out.max_bounces_per_tap = std::max(0, in_cfg->max_bounces_per_tap);
    out.continuous_gpio = in_cfg->continuous_gpio ? 1 : 0;
    if (std::isfinite(in_cfg->idle_sleep_s)) {
        out.idle_sleep_s = (in_cfg->idle_sleep_s <= 0.0)
            ? 0.0
            : std::clamp(in_cfg->idle_sleep_s, 5.0, 600.0);
    }
    out.monitor_only = in_cfg->monitor_only ? 1 : 0;
    out.always_bounce = in_cfg->always_bounce ? 1 : 0;
    out.verbose_gpio = in_cfg->verbose_gpio ? 1 : 0;
    out.force_poll = in_cfg->force_poll ? 1 : 0;
    out.dev_index = (in_cfg->dev_index <= 0) ? 0 : std::clamp(in_cfg->dev_index, 1, 6);
    out.lmb_pin = (in_cfg->lmb_pin >= 0 && in_cfg->lmb_pin <= 31) ? in_cfg->lmb_pin : -1;
    out.rmb_pin = (in_cfg->rmb_pin >= 0 && in_cfg->rmb_pin <= 31) ? in_cfg->rmb_pin : -1;
    return out;
}

class HighResTimerGuard {
public:
    HighResTimerGuard() = default;
    ~HighResTimerGuard() { release(); }
    HighResTimerGuard(const HighResTimerGuard&) = delete;
    HighResTimerGuard& operator=(const HighResTimerGuard&) = delete;

    void acquire() {
        if (!active_) {
            timeBeginPeriod(1);
            SetPriorityClass(GetCurrentProcess(), HIGH_PRIORITY_CLASS);
            active_ = true;
        }
    }

    void release() {
        if (active_) {
            timeEndPeriod(1);
            active_ = false;
        }
    }

private:
    bool active_{false};
};

class HighResSleeper {
public:
    HighResSleeper() {
        timer_ = CreateWaitableTimerExW(
            nullptr, nullptr, kCreateWaitableTimerHighRes, TIMER_ALL_ACCESS);
    }

    ~HighResSleeper() {
        if (timer_) {
            CloseHandle(timer_);
            timer_ = nullptr;
        }
    }

    HighResSleeper(const HighResSleeper&) = delete;
    HighResSleeper& operator=(const HighResSleeper&) = delete;

    void sleep_us(int us) const {
        if (us <= 0) return;
        if (timer_) {
            LARGE_INTEGER due{};
            due.QuadPart = -static_cast<LONGLONG>(us) * 10LL;
            if (SetWaitableTimer(timer_, &due, 0, nullptr, nullptr, FALSE)) {
                WaitForSingleObject(timer_, INFINITE);
                return;
            }
        }
        Sleep(std::max<DWORD>(1, static_cast<DWORD>((us + 999) / 1000)));
    }

private:
    HANDLE timer_{nullptr};
};

class LogRing {
public:
    explicit LogRing(size_t max_entries = 512) : max_entries_(max_entries) {}

    void set_direct_stdout(bool enable) {
        std::lock_guard<std::mutex> lock(mtx_);
        direct_stdout_ = enable;
    }

    void push(const std::string& raw_msg) {
        const std::string line = format_log_timestamped(raw_msg);
        std::lock_guard<std::mutex> lock(mtx_);
        if (direct_stdout_) {
            std::printf("%s\n", line.c_str());
            std::fflush(stdout);
            return;
        }
        if (items_.size() >= max_entries_) {
            items_.pop_front();
        }
        items_.push_back(line);
    }

    bool pop(std::string& out) {
        std::lock_guard<std::mutex> lock(mtx_);
        if (items_.empty()) {
            return false;
        }
        out = std::move(items_.front());
        items_.pop_front();
        return true;
    }

private:
    std::mutex mtx_;
    std::deque<std::string> items_;
    size_t max_entries_;
    bool direct_stdout_{false};
};

// ============================================================================
// Direct Win32 Overlapped HID Pipe
// ============================================================================

enum class ReadStatus {
    Ok,
    Timeout,
    Stopped,
    Error,
};

class OverlappedHidPipe {
public:
    OverlappedHidPipe() = default;
    ~OverlappedHidPipe() { close(); }

    OverlappedHidPipe(const OverlappedHidPipe&) = delete;
    OverlappedHidPipe& operator=(const OverlappedHidPipe&) = delete;

    bool open(const std::wstring& path, uint16_t in_len, uint16_t out_len) {
        close();
        if (in_len == 0 || out_len == 0 || in_len > kBufCap || out_len > kBufCap) {
            return false;
        }
        HANDLE h = CreateFileW(
            path.c_str(),
            GENERIC_READ | GENERIC_WRITE,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            nullptr,
            OPEN_EXISTING,
            FILE_FLAG_OVERLAPPED,
            nullptr);
        if (h == INVALID_HANDLE_VALUE) {
            return false;
        }
        HidD_SetNumInputBuffers(h, 64);

        HANDLE rev = CreateEventW(nullptr, TRUE, FALSE, nullptr);
        HANDLE wev = CreateEventW(nullptr, TRUE, FALSE, nullptr);
        if (!rev || !wev) {
            if (rev) CloseHandle(rev);
            if (wev) CloseHandle(wev);
            CloseHandle(h);
            return false;
        }

        handle_ = h;
        read_ev_ = rev;
        write_ev_ = wev;
        in_len_ = in_len;
        out_len_ = out_len;
        arm_read();
        return !read_error_;
    }

    void close() {
        if (handle_ != INVALID_HANDLE_VALUE) {
            if (read_pending_ || write_pending_) {
                CancelIoEx(handle_, nullptr);
            }
            if (read_pending_) {
                DWORD bytes = 0;
                if (WaitForSingleObject(read_ev_, 200) == WAIT_OBJECT_0) {
                    GetOverlappedResult(handle_, &read_ov_, &bytes, FALSE);
                }
                read_pending_ = false;
            }
            if (write_pending_) {
                DWORD bytes = 0;
                if (WaitForSingleObject(write_ev_, 200) == WAIT_OBJECT_0) {
                    GetOverlappedResult(handle_, &write_ov_, &bytes, FALSE);
                }
                write_pending_ = false;
            }
            CloseHandle(handle_);
            handle_ = INVALID_HANDLE_VALUE;
        }
        if (read_ev_) {
            CloseHandle(read_ev_);
            read_ev_ = nullptr;
        }
        if (write_ev_) {
            CloseHandle(write_ev_);
            write_ev_ = nullptr;
        }
        read_ready_sync_ = false;
        read_error_ = false;
        sync_bytes_ = 0;
        in_len_ = 0;
        out_len_ = 0;
    }

    bool is_open() const { return handle_ != INVALID_HANDLE_VALUE; }
    HANDLE read_event() const { return read_ev_; }
    bool has_sync_read() const { return read_ready_sync_; }

    bool arm_read() {
        if (handle_ == INVALID_HANDLE_VALUE || read_error_) {
            return false;
        }
        if (read_ready_sync_ || read_pending_) {
            return true;
        }
        std::memset(&read_ov_, 0, sizeof(read_ov_));
        read_ov_.hEvent = read_ev_;
        ResetEvent(read_ev_);

        DWORD got = 0;
        if (ReadFile(handle_, read_buf_.data(), in_len_, &got, &read_ov_)) {
            read_ready_sync_ = true;
            sync_bytes_ = got;
            return true;
        }
        const DWORD err = GetLastError();
        if (err == ERROR_IO_PENDING) {
            read_pending_ = true;
            return true;
        }
        read_error_ = true;
        return false;
    }

    ReadStatus wait_read(uint8_t* out, uint32_t& out_bytes, DWORD timeout_ms, HANDLE stop_ev) {
        out_bytes = 0;
        if (handle_ == INVALID_HANDLE_VALUE || read_error_) {
            return ReadStatus::Error;
        }
        if (!read_ready_sync_ && !read_pending_) {
            if (!arm_read()) {
                return ReadStatus::Error;
            }
        }
        if (read_ready_sync_) {
            const uint32_t n = std::min<uint32_t>(sync_bytes_, static_cast<uint32_t>(kBufCap));
            std::memcpy(out, read_buf_.data(), n);
            out_bytes = n;
            read_ready_sync_ = false;
            sync_bytes_ = 0;
            arm_read();
            return ReadStatus::Ok;
        }

        if (timeout_ms == 0) {
            const DWORD w = WaitForSingleObject(read_ev_, 0);
            if (w == WAIT_TIMEOUT) {
                return ReadStatus::Timeout;
            }
            if (w != WAIT_OBJECT_0) {
                read_pending_ = false;
                read_error_ = true;
                return ReadStatus::Error;
            }
        } else if (stop_ev) {
            HANDLE handles[2] = { read_ev_, stop_ev };
            const DWORD w = WaitForMultipleObjects(2, handles, FALSE, timeout_ms);
            if (w == WAIT_TIMEOUT) {
                return ReadStatus::Timeout;
            }
            if (w == WAIT_OBJECT_0 + 1) {
                return ReadStatus::Stopped;
            }
            if (w != WAIT_OBJECT_0) {
                read_pending_ = false;
                read_error_ = true;
                return ReadStatus::Error;
            }
        } else {
            const DWORD w = WaitForSingleObject(read_ev_, timeout_ms);
            if (w == WAIT_TIMEOUT) {
                return ReadStatus::Timeout;
            }
            if (w != WAIT_OBJECT_0) {
                read_pending_ = false;
                read_error_ = true;
                return ReadStatus::Error;
            }
        }

        DWORD got = 0;
        if (!GetOverlappedResult(handle_, &read_ov_, &got, FALSE)) {
            read_pending_ = false;
            read_error_ = true;
            return ReadStatus::Error;
        }
        read_pending_ = false;
        const uint32_t n = std::min<uint32_t>(got, static_cast<uint32_t>(kBufCap));
        std::memcpy(out, read_buf_.data(), n);
        out_bytes = n;
        arm_read();
        return ReadStatus::Ok;
    }

    bool flush_write(DWORD timeout_ms = 25, HANDLE stop_ev = nullptr) {
        if (!write_pending_) {
            return true;
        }
        if (handle_ == INVALID_HANDLE_VALUE) {
            write_pending_ = false;
            return false;
        }
        if (!HasOverlappedIoCompleted(&write_ov_)) {
            if (stop_ev) {
                HANDLE handles[2] = { write_ev_, stop_ev };
                const DWORD w = WaitForMultipleObjects(2, handles, FALSE, timeout_ms);
                if (w != WAIT_OBJECT_0) {
                    return false;
                }
            } else {
                const DWORD w = WaitForSingleObject(write_ev_, timeout_ms);
                if (w != WAIT_OBJECT_0) {
                    return false;
                }
            }
        }
        DWORD written = 0;
        const BOOL ok = GetOverlappedResult(handle_, &write_ov_, &written, FALSE);
        write_pending_ = false;
        return ok != FALSE;
    }

    bool write_async(const uint8_t* data, size_t len, HANDLE stop_ev = nullptr) {
        if (handle_ == INVALID_HANDLE_VALUE || out_len_ == 0) {
            return false;
        }
        if (write_pending_ && !flush_write(25, stop_ev)) {
            return false;
        }
        write_buf_.fill(0);
        const size_t copy_n = std::min<size_t>(len, out_len_);
        if (copy_n > 0) {
            std::memcpy(write_buf_.data(), data, copy_n);
        }
        std::memset(&write_ov_, 0, sizeof(write_ov_));
        write_ov_.hEvent = write_ev_;
        ResetEvent(write_ev_);

        DWORD written = 0;
        if (WriteFile(handle_, write_buf_.data(), out_len_, &written, &write_ov_)) {
            write_pending_ = false;
            return true;
        }
        const DWORD err = GetLastError();
        if (err == ERROR_IO_PENDING) {
            write_pending_ = true;
            return true;
        }
        return false;
    }

    void drain(HANDLE stop_ev = nullptr) {
        if (handle_ == INVALID_HANDLE_VALUE) {
            return;
        }
        flush_write(25, stop_ev);
        HidD_FlushQueue(handle_);
        uint8_t tmp[kBufCap]{};
        uint32_t bytes = 0;
        for (int i = 0; i < 64; ++i) {
            if (wait_read(tmp, bytes, 0, nullptr) != ReadStatus::Ok) {
                break;
            }
        }
        arm_read();
    }

private:
    static constexpr size_t kBufCap = 64;

    HANDLE handle_{INVALID_HANDLE_VALUE};
    HANDLE read_ev_{nullptr};
    HANDLE write_ev_{nullptr};
    OVERLAPPED read_ov_{};
    OVERLAPPED write_ov_{};
    std::array<uint8_t, kBufCap> read_buf_{};
    std::array<uint8_t, kBufCap> write_buf_{};
    uint16_t in_len_{0};
    uint16_t out_len_{0};
    bool read_pending_{false};
    bool write_pending_{false};
    bool read_ready_sync_{false};
    bool read_error_{false};
    DWORD sync_bytes_{0};
};

struct HidCollectionCandidate {
    std::wstring path;
    uint16_t pid{0};
    uint16_t usage{0};
    uint16_t in_len{0};
    uint16_t out_len{0};
};

std::vector<HidCollectionCandidate> enumerate_logitech_hidpp_collections() {
    std::vector<HidCollectionCandidate> results;
    GUID hid_guid{};
    HidD_GetHidGuid(&hid_guid);

    HDEVINFO info = SetupDiGetClassDevsW(
        &hid_guid, nullptr, nullptr, DIGCF_PRESENT | DIGCF_DEVICEINTERFACE);
    if (info == INVALID_HANDLE_VALUE) {
        return results;
    }

    SP_DEVICE_INTERFACE_DATA if_data{};
    if_data.cbSize = sizeof(SP_DEVICE_INTERFACE_DATA);

    for (DWORD idx = 0; SetupDiEnumDeviceInterfaces(info, nullptr, &hid_guid, idx, &if_data); ++idx) {
        DWORD req_bytes = 0;
        SetupDiGetDeviceInterfaceDetailW(info, &if_data, nullptr, 0, &req_bytes, nullptr);
        if (req_bytes < sizeof(SP_DEVICE_INTERFACE_DETAIL_DATA_W)) {
            continue;
        }
        std::vector<uint8_t> detail_buf(req_bytes, 0);
        auto* detail = reinterpret_cast<SP_DEVICE_INTERFACE_DETAIL_DATA_W*>(detail_buf.data());
        detail->cbSize = sizeof(SP_DEVICE_INTERFACE_DETAIL_DATA_W);
        if (!SetupDiGetDeviceInterfaceDetailW(info, &if_data, detail, req_bytes, nullptr, nullptr)) {
            continue;
        }

        const std::wstring path(detail->DevicePath);
        HANDLE probe = CreateFileW(
            path.c_str(), 0, FILE_SHARE_READ | FILE_SHARE_WRITE, nullptr, OPEN_EXISTING, 0, nullptr);
        if (probe == INVALID_HANDLE_VALUE) {
            continue;
        }

        HIDD_ATTRIBUTES attrs{};
        attrs.Size = sizeof(HIDD_ATTRIBUTES);
        if (HidD_GetAttributes(probe, &attrs) && attrs.VendorID == LOGITECH_VID) {
            PHIDP_PREPARSED_DATA ppd = nullptr;
            if (HidD_GetPreparsedData(probe, &ppd) && ppd) {
                HIDP_CAPS caps{};
                if (HidP_GetCaps(ppd, &caps) == HIDP_STATUS_SUCCESS) {
                    if (caps.UsagePage == 0xFF00 && (caps.Usage == 0x0001 || caps.Usage == 0x0002)) {
                        HidCollectionCandidate cand;
                        cand.path = path;
                        cand.pid = attrs.ProductID;
                        cand.usage = caps.Usage;
                        cand.in_len = caps.InputReportByteLength;
                        cand.out_len = caps.OutputReportByteLength;
                        results.push_back(std::move(cand));
                    }
                }
                HidD_FreePreparsedData(ppd);
            }
        }
        CloseHandle(probe);
    }

    SetupDiDestroyDeviceInfoList(info);

    std::stable_sort(results.begin(), results.end(),
                     [](const HidCollectionCandidate& a, const HidCollectionCandidate& b) {
                         const bool a_g305 = (a.pid == G305_RECEIVER_PID);
                         const bool b_g305 = (b.pid == G305_RECEIVER_PID);
                         if (a_g305 != b_g305) return a_g305;
                         return a.pid < b.pid;
                     });
    return results;
}

// ============================================================================
// RawGpioSession: HID++ 2.0 setup, 0x1E00 unlock/restore, 0x1803 pipelined read
// ============================================================================

class RawGpioSession {
public:
    explicit RawGpioSession(int dev = 1, HANDLE stop_ev = nullptr)
        : dev_(static_cast<uint8_t>(std::clamp(dev, 1, 6))), stop_ev_(stop_ev) {}

    ~RawGpioSession() { close(); }

    RawGpioSession(const RawGpioSession&) = delete;
    RawGpioSession& operator=(const RawGpioSession&) = delete;

    bool connect(std::string& out_error) {
        close();
        const auto cands = enumerate_logitech_hidpp_collections();
        if (cands.empty()) {
            out_error = "Could not find Logitech HID++ receiver collections (0xFF00).";
            return false;
        }

        // Pair short (0x0001) and long (0x0002) collections sharing the same ProductID.
        const HidCollectionCandidate* best_short = nullptr;
        const HidCollectionCandidate* best_long = nullptr;
        for (const auto& sc : cands) {
            if (sc.usage != 0x0001) continue;
            for (const auto& lc : cands) {
                if (lc.usage == 0x0002 && lc.pid == sc.pid) {
                    best_short = &sc;
                    best_long = &lc;
                    break;
                }
            }
            if (best_short && best_long) break;
        }

        if (!best_short || !best_long) {
            out_error = "Could not open both short and long HID++ collections on same PID.";
            return false;
        }

        if (!short_pipe_.open(best_short->path, best_short->in_len, best_short->out_len) ||
            !long_pipe_.open(best_long->path, best_long->in_len, best_long->out_len)) {
            out_error = "CreateFileW overlapped HID open failed (device busy or disconnected).";
            close();
            return false;
        }

        short_pipe_.drain(stop_ev_);
        long_pipe_.drain(stop_ev_);

        resolve_feature_indices();
        if (idx_8060_.has_value()) {
            ensure_1000hz_report_rate(*idx_8060_);
        }
        read_battery_pct();

        const uint8_t unlock_arg = 0x01;
        std::array<uint8_t, 16> resp{};
        if (!hidpp2_call(idx_1e00_, 1, &unlock_arg, 1, resp, 1000, false)) {
            char msg[128]{};
            std::snprintf(msg, sizeof(msg),
                          "Failed to unlock hidden features (0x1E00 idx=%u).",
                          static_cast<unsigned>(idx_1e00_));
            out_error = msg;
            close();
            return false;
        }

        unlocked_ = true;
        read_req_.fill(0);
        read_req_[0] = 0x11;
        read_req_[1] = dev_;
        read_req_[2] = idx_1803_;
        read_req_[3] = static_cast<uint8_t>((2 << 4) | HIDPP_SWID);
        read_req_[4] = 0x00;
        read_req_[5] = 0xFF;
        read_req_[6] = 0xFF;
        read_req_[7] = 0xFF;
        read_req_[8] = 0xFF;

        long_pipe_.drain(stop_ev_);
        return true;
    }

    void close() {
        in_flight_.clear();
        if (unlocked_ && long_pipe_.is_open()) {
            // Always restore 0x1E00=0 ignoring stop_ev so Ctrl+C / Quit cannot abort cleanup.
            const uint8_t lock_arg = 0x00;
            std::array<uint8_t, 16> resp{};
            hidpp2_call(idx_1e00_, 1, &lock_arg, 1, resp, 500, true);
        }
        unlocked_ = false;
        long_pipe_.close();
        short_pipe_.close();
    }

    bool hidpp2_call(
        uint8_t feat_idx,
        uint8_t func,
        const uint8_t* params,
        size_t param_len,
        std::array<uint8_t, 16>& out_payload,
        DWORD timeout_ms = 1000,
        bool ignore_stop = false
    ) {
        if (!long_pipe_.is_open()) {
            return false;
        }
        HANDLE st = ignore_stop ? nullptr : stop_ev_;

        std::array<uint8_t, 20> msg{};
        msg[0] = 0x11;
        msg[1] = dev_;
        msg[2] = feat_idx;
        msg[3] = static_cast<uint8_t>((func << 4) | HIDPP_SWID);
        const size_t copy_n = std::min<size_t>(param_len, 16);
        if (copy_n > 0 && params) {
            std::memcpy(&msg[4], params, copy_n);
        }

        if (!long_pipe_.write_async(msg.data(), msg.size(), st) ||
            !long_pipe_.flush_write(50, st)) {
            return false;
        }

        const uint8_t expected_sub = static_cast<uint8_t>((func << 4) | HIDPP_SWID);
        const double deadline = qpc_now_s() + (static_cast<double>(timeout_ms) / 1000.0);

        auto check_packet = [&](const uint8_t* pkt, uint32_t bytes, bool& is_error) -> bool {
            is_error = false;
            if (bytes < 4 || pkt[1] != dev_) {
                return false;
            }
            if ((pkt[2] == 0xFF && pkt[3] == feat_idx) || pkt[2] == 0x8F) {
                is_error = true;
                return true;
            }
            if (pkt[2] == feat_idx && pkt[3] == expected_sub) {
                out_payload.fill(0);
                const uint32_t payload_n = std::min<uint32_t>(bytes - 4, 16);
                if (payload_n > 0) {
                    std::memcpy(out_payload.data(), pkt + 4, payload_n);
                }
                return true;
            }
            return false;
        };

        while (true) {
            if (st && WaitForSingleObject(st, 0) == WAIT_OBJECT_0) {
                return false;
            }

            uint8_t pkt[64]{};
            uint32_t bytes = 0;

            for (OverlappedHidPipe* p : { &long_pipe_, &short_pipe_ }) {
                if (!p->is_open()) continue;
                while (p->wait_read(pkt, bytes, 0, nullptr) == ReadStatus::Ok) {
                    bool is_err = false;
                    if (check_packet(pkt, bytes, is_err)) {
                        return !is_err;
                    }
                }
            }

            const double rem_s = deadline - qpc_now_s();
            if (rem_s <= 0.0) {
                return false;
            }
            const DWORD wait_ms = std::max<DWORD>(1, static_cast<DWORD>(rem_s * 1000.0));

            HANDLE wait_handles[3]{};
            DWORD handle_count = 0;
            wait_handles[handle_count++] = long_pipe_.read_event();
            if (short_pipe_.is_open() && short_pipe_.read_event()) {
                wait_handles[handle_count++] = short_pipe_.read_event();
            }
            if (st) {
                wait_handles[handle_count++] = st;
            }

            const DWORD w = WaitForMultipleObjects(handle_count, wait_handles, FALSE, wait_ms);
            if (w == WAIT_TIMEOUT) {
                return false;
            }
            if (st && w == (WAIT_OBJECT_0 + handle_count - 1)) {
                return false;
            }
            if (w >= WAIT_FAILED) {
                return false;
            }
        }
    }

    void reset_pipeline() {
        in_flight_.clear();
        long_pipe_.drain(stop_ev_);
    }

    std::optional<uint32_t> read_p0_in_fast(double timeout_s = 0.025) {
        reset_pipeline();
        const auto sent = send_1803_req();
        if (!sent.has_value()) {
            return std::nullopt;
        }
        const uint8_t swid = sent->first;
        const double sent_ts = sent->second;
        const uint8_t expected_sub = static_cast<uint8_t>((2 << 4) | swid);
        const double deadline = sent_ts + timeout_s;

        while (true) {
            const double rem = deadline - qpc_now_s();
            if (rem <= 0.0) {
                return std::nullopt;
            }
            uint8_t pkt[64]{};
            uint32_t bytes = 0;
            const DWORD ms = std::max<DWORD>(1, static_cast<DWORD>(rem * 1000.0));
            const ReadStatus st = long_pipe_.wait_read(pkt, bytes, ms, stop_ev_);
            if (st == ReadStatus::Timeout) {
                return std::nullopt;
            }
            if (st != ReadStatus::Ok) {
                return std::nullopt;
            }
            if (bytes < 4 || pkt[1] != dev_) {
                continue;
            }
            if ((pkt[2] == 0xFF && pkt[3] == idx_1803_) || pkt[2] == 0x8F) {
                return std::nullopt;
            }
            if (pkt[2] == idx_1803_ && pkt[3] == expected_sub && bytes >= 13) {
                return unpack_be_u32(&pkt[9]);
            }
        }
    }

    double calibrate_one_way_rx(int samples = 7) {
        std::vector<double> rtts;
        const int total = std::max(1, samples);
        for (int i = 0; i < total; ++i) {
            const double t0 = qpc_now_s();
            const auto val = read_p0_in_fast();
            const double t1 = qpc_now_s();
            if (val.has_value()) {
                rtts.push_back(t1 - t0);
            }
        }
        if (rtts.empty()) {
            one_way_rx_s_ = 0.007;
            return one_way_rx_s_;
        }
        if (rtts.size() >= 3) {
            rtts.erase(rtts.begin());
        }
        std::sort(rtts.begin(), rtts.end());
        const double med_rtt = rtts[rtts.size() / 2];
        one_way_rx_s_ = std::clamp((med_rtt * 0.5) + 0.0005, 0.004, 0.012);
        return one_way_rx_s_;
    }

    enum class PipelinedStatus {
        Ok,
        Miss,
        Stopped,
        FatalError,
    };

    PipelinedStatus read_p0_in_pipelined(
        int depth,
        uint32_t& out_p0_in,
        double& out_sent_ts,
        double timeout_s = 0.040
    ) {
        const double now = qpc_now_s();
        in_flight_.erase(
            std::remove_if(in_flight_.begin(), in_flight_.end(),
                           [now, timeout_s](const InFlightReq& r) { return (now - r.sent_ts) > timeout_s; }),
            in_flight_.end());

        while (static_cast<int>(in_flight_.size()) < depth) {
            const auto sent = send_1803_req();
            if (!sent.has_value()) {
                in_flight_.clear();
                return PipelinedStatus::FatalError;
            }
            in_flight_.push_back({ sent->first, sent->second });
        }

        const double deadline = qpc_now_s() + timeout_s;
        while (true) {
            const double rem = deadline - qpc_now_s();
            if (rem <= 0.0) {
                in_flight_.clear();
                return PipelinedStatus::Miss;
            }
            uint8_t pkt[64]{};
            uint32_t bytes = 0;
            const DWORD ms = std::max<DWORD>(1, static_cast<DWORD>(rem * 1000.0));
            const ReadStatus st = long_pipe_.wait_read(pkt, bytes, ms, stop_ev_);
            if (st == ReadStatus::Timeout) {
                in_flight_.clear();
                return PipelinedStatus::Miss;
            }
            if (st == ReadStatus::Stopped) {
                in_flight_.clear();
                return PipelinedStatus::Stopped;
            }
            if (st == ReadStatus::Error) {
                in_flight_.clear();
                return PipelinedStatus::FatalError;
            }

            if (bytes < 4 || pkt[1] != dev_) {
                continue;
            }
            if (pkt[2] == 0x8F || (pkt[2] == 0xFF && pkt[3] == idx_1803_)) {
                in_flight_.clear();
                return PipelinedStatus::Miss;
            }
            if (pkt[2] == idx_1803_ && (pkt[3] >> 4) == 2 && bytes >= 13) {
                const uint8_t swid = pkt[3] & 0x0F;
                auto it = std::find_if(in_flight_.begin(), in_flight_.end(),
                                       [swid](const InFlightReq& r) { return r.swid == swid; });
                if (it == in_flight_.end()) {
                    continue;
                }
                const double sent_ts = it->sent_ts;
                in_flight_.erase(it);
                in_flight_.erase(
                    std::remove_if(in_flight_.begin(), in_flight_.end(),
                                   [sent_ts](const InFlightReq& r) { return r.sent_ts < sent_ts; }),
                    in_flight_.end());
                out_p0_in = unpack_be_u32(&pkt[9]);
                out_sent_ts = sent_ts;
                return PipelinedStatus::Ok;
            }
        }
    }

    std::optional<int> read_battery_pct() {
        if (!idx_1000_.has_value() || !long_pipe_.is_open()) {
            return std::nullopt;
        }
        if (!in_flight_.empty()) {
            reset_pipeline();
        }
        std::array<uint8_t, 16> resp{};
        if (!hidpp2_call(*idx_1000_, 0, nullptr, 0, resp, 500, false)) {
            return std::nullopt;
        }
        long_pipe_.drain(stop_ev_);
        if (resp[0] <= 100) {
            battery_pct_ = static_cast<int>(resp[0]);
            return battery_pct_;
        }
        return std::nullopt;
    }

    bool has_in_flight() const { return !in_flight_.empty(); }
    uint8_t idx_1e00() const { return idx_1e00_; }
    uint8_t idx_1803() const { return idx_1803_; }
    std::optional<int> battery_pct() const { return battery_pct_; }
    std::optional<int> report_rate_ms() const { return report_rate_ms_; }
    double one_way_rx_s() const { return one_way_rx_s_; }

private:
    struct InFlightReq {
        uint8_t swid{0};
        double sent_ts{0.0};
    };

    static uint32_t unpack_be_u32(const uint8_t* p) {
        return (static_cast<uint32_t>(p[0]) << 24) |
               (static_cast<uint32_t>(p[1]) << 16) |
               (static_cast<uint32_t>(p[2]) << 8) |
               static_cast<uint32_t>(p[3]);
    }

    void resolve_feature_indices() {
        std::array<uint8_t, 16> resp{};
        const uint8_t fs_id[2] = { 0x00, 0x01 };
        if (!hidpp2_call(0x00, 0, fs_id, 2, resp, 1000, false) || resp[0] == 0) {
            return;
        }
        const uint8_t idx_fs = resp[0];
        if (!hidpp2_call(idx_fs, 0, nullptr, 0, resp, 1000, false)) {
            return;
        }
        const uint8_t count = resp[0];
        for (uint16_t i = 0; i <= static_cast<uint16_t>(count); ++i) {
            const uint8_t arg = static_cast<uint8_t>(i);
            if (!hidpp2_call(idx_fs, 1, &arg, 1, resp, 500, false)) {
                continue;
            }
            const uint16_t fid = static_cast<uint16_t>((resp[0] << 8) | resp[1]);
            if (fid == 0x1E00) idx_1e00_ = arg;
            else if (fid == 0x1803) idx_1803_ = arg;
            else if (fid == 0x8060) idx_8060_ = arg;
            else if (fid == 0x1000) idx_1000_ = arg;
        }
    }

    void ensure_1000hz_report_rate(uint8_t idx_8060) {
        std::array<uint8_t, 16> resp{};
        if (!hidpp2_call(idx_8060, 1, nullptr, 0, resp, 500, false)) {
            return;
        }
        int rate_ms = static_cast<int>(resp[0]);
        if (rate_ms != 1) {
            const uint8_t one = 0x01;
            if (hidpp2_call(idx_8060, 2, &one, 1, resp, 500, false)) {
                rate_ms = 1;
            }
        }
        report_rate_ms_ = rate_ms;
    }

    std::optional<std::pair<uint8_t, double>> send_1803_req() {
        for (int attempt = 0; attempt < 15; ++attempt) {
            swid_ = static_cast<uint8_t>((swid_ % 15) + 1);
            const bool busy = std::any_of(
                in_flight_.begin(), in_flight_.end(),
                [this](const InFlightReq& r) { return r.swid == swid_; });
            if (!busy) {
                break;
            }
        }
        read_req_[3] = static_cast<uint8_t>((2 << 4) | swid_);
        const double sent_ts = qpc_now_s();
        if (!long_pipe_.write_async(read_req_.data(), read_req_.size(), stop_ev_)) {
            return std::nullopt;
        }
        return std::make_pair(swid_, sent_ts);
    }

    uint8_t dev_{1};
    HANDLE stop_ev_{nullptr};
    OverlappedHidPipe short_pipe_;
    OverlappedHidPipe long_pipe_;

    uint8_t idx_1e00_{20};
    uint8_t idx_1803_{13};
    std::optional<uint8_t> idx_8060_;
    std::optional<uint8_t> idx_1000_;
    std::optional<int> battery_pct_;
    std::optional<int> report_rate_ms_;
    double one_way_rx_s_{0.007};
    bool unlocked_{false};
    uint8_t swid_{0};
    std::vector<InFlightReq> in_flight_;
    std::array<uint8_t, 20> read_req_{};
};

// ============================================================================
// Bounce State Machine & Runtime Core
// ============================================================================

struct ButtonState {
    std::string name;
    int vk{0};
    DWORD down_flag{0};
    DWORD up_flag{0};
    uint32_t bit_mask{0};
    bool pin_confirmed{false};
    ULONG ri_down_flag{0};
    ULONG ri_up_flag{0};

    bool active{true};
    bool is_down{false};
    double down_ts{0.0};
    double last_phys_up_ts{0.0};
    double last_hold_ms{0.0};
    uint64_t phys_up_seq{0};
    double gap_ms{std::numeric_limits<double>::infinity()};
    double burst_until_ts{0.0};
    double ignore_until_ts{0.0};
    bool saw_clean_raw_up_after_release{false};
    int mid_press_stage{0};
    bool stream_saw_open_since_up{true};
    bool emitting_pulse{false};
    bool phys_up_during_pulse{false};
    bool synthetic_midpress_down{false};
    int open_reads_since_midpress{0};
    double impact_done_ts{0.0};
    bool hw_bounce_fired{false};
    int tap_bounce_count{0};
    uint64_t hw_bounce_count{0};
    double last_hw_bounce_ts{0.0};
    std::deque<double> phys_times;
    std::deque<double> eff_times;
};

int prune_cps(std::deque<double>& q, double now) {
    const double cutoff = now - 1.0;
    while (!q.empty() && q.front() < cutoff) {
        q.pop_front();
    }
    return static_cast<int>(q.size());
}

std::optional<int> single_bit_index(uint32_t mask) {
    if (mask != 0 && (mask & (mask - 1)) == 0) {
        int idx = 0;
        uint32_t m = mask;
        while ((m & 1U) == 0U) {
            m >>= 1U;
            ++idx;
        }
        return idx;
    }
    return std::nullopt;
}

struct RuntimeHooks {
    std::function<double()> now_fn = qpc_now_s;
    std::function<bool(int)> is_vk_down_fn = win32_is_vk_down;
    std::function<void(DWORD, DWORD, double)> emit_pulse_fn = win32_emit_synthetic_pulse;
    std::function<void(DWORD)> emit_up_fn = win32_emit_mouse_flag;
    std::function<void(const std::string&)> log_fn;
};

class DebounceCore {
public:
    explicit DebounceCore(const G305Config* initial_cfg, RuntimeHooks hooks = {})
        : cfg_(sanitize_config(initial_cfg)), hooks_(std::move(hooks)) {
        init_buttons();
    }

    void set_config(const G305Config* cfg, bool log_change) {
        const G305Config clean = sanitize_config(cfg);
        {
            std::lock_guard<std::mutex> lock(mtx_);
            cfg_ = clean;
            sync_button_flags_locked();
        }
        if (log_change && hooks_.log_fn) {
            char buf[192]{};
            const char* btn_str = clean.button_mode == 1 ? "left" :
                                  clean.button_mode == 2 ? "right" : "both";
            std::snprintf(buf, sizeof(buf),
                          "[SETTINGS] buttons=%s hold=%.0fms depth=%d cap1=%s "
                          "continuous=%s idle=%.0fs monitor=%s",
                          btn_str, clean.hold_ms, clean.pipeline_depth,
                          (clean.max_bounces_per_tap == 1) ? "True" : "False",
                          clean.continuous_gpio ? "True" : "False",
                          clean.idle_sleep_s,
                          clean.monitor_only ? "True" : "False");
            hooks_.log_fn(buf);
        }
    }

    G305Config get_config() const {
        std::lock_guard<std::mutex> lock(mtx_);
        return cfg_;
    }

    bool set_enabled(bool enabled, bool log_change = true) {
        {
            std::lock_guard<std::mutex> lock(mtx_);
            enabled_ = enabled;
        }
        if (log_change && hooks_.log_fn) {
            hooks_.log_fn(std::string("[STATE] Low-debounce helper is now ") +
                          (enabled ? "ACTIVE" : "PAUSED"));
        }
        return enabled;
    }

    bool toggle_enabled(bool log_change = true) {
        bool now_val = false;
        {
            std::lock_guard<std::mutex> lock(mtx_);
            enabled_ = !enabled_;
            now_val = enabled_;
        }
        if (log_change && hooks_.log_fn) {
            hooks_.log_fn(std::string("[STATE] Low-debounce helper is now ") +
                          (now_val ? "ACTIVE" : "PAUSED"));
        }
        return now_val;
    }

    bool is_enabled() const {
        std::lock_guard<std::mutex> lock(mtx_);
        return enabled_;
    }

    void reset_counters() {
        std::lock_guard<std::mutex> lock(mtx_);
        uint64_t total = 0;
        for (auto& b : buttons_) {
            total += b.hw_bounce_count;
            b.phys_times.clear();
            b.eff_times.clear();
        }
        bounce_offset_ = total;
    }

    void set_status(
        const std::string& state,
        const std::string& detail,
        std::optional<int> rate_hz = std::nullopt,
        std::optional<int> battery_pct = std::nullopt,
        std::optional<double> rx_est_ms = std::nullopt
    ) {
        std::lock_guard<std::mutex> lock(mtx_);
        conn_state_ = state;
        conn_detail_ = detail;
        if (rate_hz.has_value()) {
            rate_hz_ = *rate_hz;
        } else if (state == "connecting" || state == "stopped" || state == "idle") {
            rate_hz_ = -1;
        }
        if (battery_pct.has_value()) {
            battery_pct_ = *battery_pct;
        }
        if (rx_est_ms.has_value()) {
            rx_est_ms_ = *rx_est_ms;
        }
    }

    void get_snapshot(G305Snapshot& out) {
        const double now = hooks_.now_fn();
        std::lock_guard<std::mutex> lock(mtx_);
        out.struct_size = sizeof(G305Snapshot);
        out.enabled = enabled_ ? 1 : 0;
        out.monitor_only = cfg_.monitor_only;
        out.rate_hz = rate_hz_;
        out.battery_pct = battery_pct_;

        int phys_cps = 0;
        int eff_cps = 0;
        uint64_t total_bounces = 0;
        for (auto& b : buttons_) {
            total_bounces += b.hw_bounce_count;
            if (b.active) {
                phys_cps += prune_cps(b.phys_times, now);
                eff_cps += prune_cps(b.eff_times, now);
            }
        }
        out.phys_cps = phys_cps;
        out.eff_cps = eff_cps;
        out.bounce_count = (total_bounces >= bounce_offset_)
            ? static_cast<int32_t>(total_bounces - bounce_offset_)
            : 0;

        auto fill_btn = [](const ButtonState& b, int32_t& pin, int32_t& conf, int32_t& act) {
            const auto bit = single_bit_index(b.bit_mask);
            pin = bit.has_value() ? *bit : -1;
            conf = b.pin_confirmed ? 1 : 0;
            act = b.active ? 1 : 0;
        };
        fill_btn(buttons_[0], out.lmb_pin, out.lmb_confirmed, out.lmb_active);
        fill_btn(buttons_[1], out.rmb_pin, out.rmb_confirmed, out.rmb_active);
        out.rx_est_ms = rx_est_ms_;
        copy_cstr(out.conn_state, sizeof(out.conn_state), conn_state_);
        copy_cstr(out.conn_detail, sizeof(out.conn_detail), conn_detail_);
    }

    void handle_button_edge(size_t btn_idx, bool is_press, double now) {
        if (btn_idx >= buttons_.size()) return;
        std::optional<std::string> log_line;
        {
            std::lock_guard<std::mutex> lock(mtx_);
            ButtonState& btn = buttons_[btn_idx];
            if (is_press) {
                if ((btn.active || btn.is_down) &&
                    !btn.is_down &&
                    !btn.emitting_pulse &&
                    now >= btn.ignore_until_ts) {
                    handle_button_edge_locked(btn, true, now, log_line);
                }
            } else {
                if (btn.emitting_pulse) {
                    btn.phys_up_during_pulse = true;
                } else if (btn.is_down) {
                    handle_button_edge_locked(btn, false, now, log_line);
                }
            }
        }
        if (log_line.has_value() && hooks_.log_fn) {
            hooks_.log_fn(*log_line);
        }
    }

    void handle_raw_mouse_event(ULONG btn_flags, double now) {
        if (btn_flags == 0) {
            std::lock_guard<std::mutex> lock(mtx_);
            if ((now - last_move_log_ts_) >= 0.05) {
                last_move_log_ts_ = now;
                last_activity_ts_ = now;
            }
            return;
        }
        for (size_t i = 0; i < buttons_.size(); ++i) {
            const bool is_press = (btn_flags & buttons_[i].ri_down_flag) != 0;
            const bool is_rel = (btn_flags & buttons_[i].ri_up_flag) != 0;
            if (is_press) {
                handle_button_edge(i, true, now);
            }
            if (is_rel) {
                handle_button_edge(i, false, now);
            }
        }
    }

    void poll_vk_tick(double now) {
        std::vector<std::string> logs;
        {
            std::lock_guard<std::mutex> lock(mtx_);
            const double now_chk = hooks_.now_fn();
            for (auto& btn : buttons_) {
                if (btn.emitting_pulse || now_chk < btn.ignore_until_ts) {
                    continue;
                }
                if (!btn.active && !btn.is_down) {
                    continue;
                }
                const bool down_now = hooks_.is_vk_down_fn(btn.vk);
                std::optional<std::string> line;
                if (down_now && !btn.is_down) {
                    handle_button_edge_locked(btn, true, now, line);
                } else if (down_now && btn.is_down) {
                    btn.burst_until_ts = now + (cfg_.burst_ms / 1000.0);
                } else if (!down_now && btn.is_down) {
                    handle_button_edge_locked(btn, false, now, line);
                }
                if (line.has_value()) {
                    logs.push_back(std::move(*line));
                }
            }
        }
        if (hooks_.log_fn) {
            for (const auto& l : logs) {
                hooks_.log_fn(l);
            }
        }
    }

    void extend_held_bursts(double now) {
        std::lock_guard<std::mutex> lock(mtx_);
        for (auto& b : buttons_) {
            if (b.is_down) {
                b.burst_until_ts = std::max(b.burst_until_ts, now + (cfg_.burst_ms / 1000.0));
            }
        }
    }

    void note_activity(double now) {
        std::lock_guard<std::mutex> lock(mtx_);
        last_activity_ts_ = now;
    }

    void try_learn_button_pin(uint32_t p0_in, uint32_t idle_bits) {
        const uint32_t active_low = (idle_bits & ~p0_in) & SWITCH_BITS_MASK;
        const auto bit_idx = single_bit_index(active_low);
        if (!bit_idx.has_value()) {
            return;
        }
        std::optional<std::string> learned_msg;
        {
            std::lock_guard<std::mutex> lock(mtx_);
            int pressed_count = 0;
            size_t pressed_idx = 0;
            for (size_t i = 0; i < buttons_.size(); ++i) {
                if (buttons_[i].is_down) {
                    ++pressed_count;
                    pressed_idx = i;
                }
            }
            if (pressed_count != 1 || buttons_[pressed_idx].pin_confirmed) {
                return;
            }
            ButtonState& btn = buttons_[pressed_idx];
            for (size_t i = 0; i < buttons_.size(); ++i) {
                if (i != pressed_idx && buttons_[i].bit_mask == active_low) {
                    if (buttons_[i].pin_confirmed) {
                        return;
                    }
                    buttons_[i].bit_mask = btn.bit_mask;
                }
            }
            btn.bit_mask = active_low;
            btn.pin_confirmed = true;
            char buf[96]{};
            std::snprintf(buf, sizeof(buf),
                          "[GPIO 0x1803] Confirmed %s -> P0.%d (mask 0x%08X)",
                          btn.name.c_str(), *bit_idx, active_low);
            learned_msg = buf;
        }
        if (learned_msg.has_value() && hooks_.log_fn) {
            hooks_.log_fn(*learned_msg);
        }
    }

    void process_gpio_sample(
        uint32_t p0_in,
        double read_start_ts,
        double now,
        std::optional<double> rx_est_s
    ) {
        for (size_t i = 0; i < buttons_.size(); ++i) {
            process_single_button_gpio(i, p0_in, read_start_ts, now, rx_est_s);
        }
    }

    struct WorkerTickState {
        G305Config cfg{};
        bool enabled{true};
        bool burst_active{false};
        bool any_btn_active{false};
        double last_activity_ts{0.0};
    };

    WorkerTickState sample_worker_state(double now) {
        std::lock_guard<std::mutex> lock(mtx_);
        WorkerTickState ws;
        ws.cfg = cfg_;
        ws.enabled = enabled_;
        ws.any_btn_active = std::any_of(
            buttons_.begin(), buttons_.end(),
            [now](const ButtonState& b) { return b.is_down || (now <= b.burst_until_ts); });
        ws.burst_active = (cfg_.continuous_gpio != 0) ||
            std::any_of(buttons_.begin(), buttons_.end(),
                        [now](const ButtonState& b) { return now <= b.burst_until_ts; });
        ws.last_activity_ts = last_activity_ts_;
        return ws;
    }

    bool any_pin_unconfirmed() const {
        std::lock_guard<std::mutex> lock(mtx_);
        return std::any_of(buttons_.begin(), buttons_.end(),
                           [](const ButtonState& b) { return !b.pin_confirmed; });
    }

    ButtonState debug_copy_button(size_t idx) const {
        std::lock_guard<std::mutex> lock(mtx_);
        return buttons_[idx];
    }

private:
    void init_buttons() {
        const int l_pin = (cfg_.lmb_pin >= 0) ? cfg_.lmb_pin : 15;
        const int r_pin = (cfg_.rmb_pin >= 0) ? cfg_.rmb_pin : 16;

        ButtonState lmb;
        lmb.name = "LMB";
        lmb.vk = VK_LBUTTON;
        lmb.down_flag = MOUSEEVENTF_LEFTDOWN;
        lmb.up_flag = MOUSEEVENTF_LEFTUP;
        lmb.bit_mask = 1U << static_cast<unsigned>(l_pin);
        lmb.pin_confirmed = (cfg_.lmb_pin >= 0);
        lmb.ri_down_flag = kRiMouseLeftDown;
        lmb.ri_up_flag = kRiMouseLeftUp;

        ButtonState rmb;
        rmb.name = "RMB";
        rmb.vk = VK_RBUTTON;
        rmb.down_flag = MOUSEEVENTF_RIGHTDOWN;
        rmb.up_flag = MOUSEEVENTF_RIGHTUP;
        rmb.bit_mask = 1U << static_cast<unsigned>(r_pin);
        rmb.pin_confirmed = (cfg_.rmb_pin >= 0);
        rmb.ri_down_flag = kRiMouseRightDown;
        rmb.ri_up_flag = kRiMouseRightUp;

        buttons_ = { std::move(lmb), std::move(rmb) };
        last_activity_ts_ = hooks_.now_fn();
        sync_button_flags_locked();
    }

    void sync_button_flags_locked() {
        if (cfg_.button_mode == 1) {
            buttons_[0].active = true;
            buttons_[1].active = false;
        } else if (cfg_.button_mode == 2) {
            buttons_[0].active = false;
            buttons_[1].active = true;
        } else {
            buttons_[0].active = true;
            buttons_[1].active = true;
        }
    }

    bool is_eligible_bounce_tap_locked(double hold_ms) const {
        return (cfg_.always_bounce != 0) || (hold_ms <= cfg_.hold_ms);
    }

    void handle_button_edge_locked(
        ButtonState& btn,
        bool is_press,
        double now,
        std::optional<std::string>& out_log
    ) {
        if (is_press) {
            btn.is_down = true;
            last_activity_ts_ = now;
            btn.down_ts = now;
            btn.gap_ms = (btn.last_phys_up_ts > 0.0)
                ? (now - btn.last_phys_up_ts) * 1000.0
                : std::numeric_limits<double>::infinity();
            btn.saw_clean_raw_up_after_release = false;
            btn.mid_press_stage = 0;
            btn.tap_bounce_count = 0;
            btn.impact_done_ts = 0.0;
            btn.phys_up_during_pulse = false;
            btn.synthetic_midpress_down = false;
            btn.open_reads_since_midpress = 0;
            btn.hw_bounce_fired = false;
            btn.burst_until_ts = now + ((cfg_.hold_ms + cfg_.burst_ms) / 1000.0);
            return;
        }

        const double hold_ms = (now - btn.down_ts) * 1000.0;
        btn.is_down = false;
        last_activity_ts_ = now;
        btn.last_phys_up_ts = now;
        btn.last_hold_ms = hold_ms;
        btn.phys_up_seq += 1;
        btn.saw_clean_raw_up_after_release = false;
        btn.stream_saw_open_since_up = false;
        btn.phys_up_during_pulse = false;
        btn.synthetic_midpress_down = false;
        btn.open_reads_since_midpress = 0;
        btn.hw_bounce_fired = false;
        btn.burst_until_ts = now + std::max(cfg_.burst_ms / 1000.0, 0.250);

        btn.phys_times.push_back(now);
        btn.eff_times.push_back(now);
        const int phys_cps = prune_cps(btn.phys_times, now);
        const int eff_cps = prune_cps(btn.eff_times, now);

        char gap_buf[16]{};
        if (std::isfinite(btn.gap_ms)) {
            std::snprintf(gap_buf, sizeof(gap_buf), "%6.1fms", btn.gap_ms);
        } else {
            std::snprintf(gap_buf, sizeof(gap_buf), "    inf ");
        }
        char line[160]{};
        std::snprintf(line, sizeof(line),
                      "[%s PHYS] hold=%5.1fms gap=%s | phys_cps=%2d eff_cps=%2d",
                      btn.name.c_str(), hold_ms, gap_buf, phys_cps, eff_cps);
        out_log = line;
    }

    void finish_hw_bounce_emit(
        size_t btn_idx,
        DWORD first_flag,
        DWORD second_flag,
        const char* label,
        uint32_t p0_in
    ) {
        bool release_after_pulse = false;
        DWORD up_flag = 0;
        int phys_cps = 0;
        int eff_cps = 0;
        double delta_ms = -1.0;
        std::string btn_name;

        // Emit pulse first without holding state mutex!
        hooks_.emit_pulse_fn(first_flag, second_flag, 0.15);

        const double done_ts = hooks_.now_fn();
        {
            std::lock_guard<std::mutex> lock(mtx_);
            ButtonState& btn = buttons_[btn_idx];
            btn_name = btn.name;
            up_flag = btn.up_flag;
            btn.emitting_pulse = false;
            btn.ignore_until_ts = done_ts + 0.0015;
            btn.burst_until_ts = std::max(btn.burst_until_ts, done_ts + (cfg_.burst_ms / 1000.0));
            if (std::strcmp(label, "IMPACT") == 0) {
                btn.impact_done_ts = done_ts;
                if (btn.phys_up_during_pulse) {
                    btn.phys_up_during_pulse = false;
                    btn.synthetic_midpress_down = false;
                    btn.open_reads_since_midpress = 0;
                    btn.mid_press_stage = 0;
                    btn.is_down = false;
                    btn.last_phys_up_ts = done_ts;
                    btn.phys_up_seq += 1;
                    btn.saw_clean_raw_up_after_release = true;
                    btn.stream_saw_open_since_up = true;
                    release_after_pulse = true;
                }
            }
            if (btn.down_ts > 0.0 && done_ts >= btn.down_ts) {
                delta_ms = (done_ts - btn.down_ts) * 1000.0;
            }
            btn.hw_bounce_count += 1;
            btn.eff_times.push_back(done_ts);
            phys_cps = prune_cps(btn.phys_times, done_ts);
            eff_cps = prune_cps(btn.eff_times, done_ts);
        }

        if (release_after_pulse) {
            hooks_.emit_up_fn(up_flag);
        }
        if (hooks_.log_fn) {
            char line[192]{};
            if (delta_ms >= 0.0) {
                std::snprintf(line, sizeof(line),
                              "[%s HW-BOUNCE %s +%.1fms] NRF_P0->IN=0x%08X | phys_cps=%2d eff_cps=%2d",
                              btn_name.c_str(), label, delta_ms, p0_in, phys_cps, eff_cps);
            } else {
                std::snprintf(line, sizeof(line),
                              "[%s HW-BOUNCE %s] NRF_P0->IN=0x%08X | phys_cps=%2d eff_cps=%2d",
                              btn_name.c_str(), label, p0_in, phys_cps, eff_cps);
            }
            hooks_.log_fn(line);
        }
    }

    void process_single_button_gpio(
        size_t btn_idx,
        uint32_t p0_in,
        double read_start_ts,
        double now,
        std::optional<double> rx_est_s
    ) {
        ButtonState& btn_ref_unsafe = buttons_[btn_idx];
        const uint32_t bit_mask = btn_ref_unsafe.bit_mask;
        if (bit_mask == 0) return;

        const bool raw_down = (p0_in & bit_mask) == 0;
        const double rtt = std::max(0.0, now - read_start_ts);
        double est_rx = 0.007;
        if (rx_est_s.has_value()) {
            const double excess = std::max(0.0, rtt - std::max(0.018, (*rx_est_s) * 3.0));
            est_rx = std::min(rtt, (*rx_est_s) + excess);
        } else {
            est_rx = std::max(0.007, rtt * 0.55);
        }
        const double sample_ts_est = std::max(read_start_ts, now - est_rx);

        bool release_stuck = false;
        bool impact_emit = false;
        DWORD first_flag = 0;
        DWORD second_flag = 0;
        DWORD up_flag = 0;
        uint64_t prev_up_seq = 0;
        std::optional<std::string> detect_log;

        {
            std::lock_guard<std::mutex> lock(mtx_);
            ButtonState& btn = buttons_[btn_idx];
            if (!btn.active && !btn.synthetic_midpress_down) {
                return;
            }
            if (now < btn.ignore_until_ts || btn.emitting_pulse) {
                return;
            }
            const bool win_down = btn.is_down;
            prev_up_seq = btn.phys_up_seq;
            const int max_bounces = std::max(0, cfg_.max_bounces_per_tap);

            if (win_down) {
                if (btn.synthetic_midpress_down) {
                    if (sample_ts_est > btn.impact_done_ts || read_start_ts > btn.last_hw_bounce_ts) {
                        if (raw_down) {
                            btn.open_reads_since_midpress = 0;
                        } else {
                            btn.open_reads_since_midpress += 1;
                            if (btn.open_reads_since_midpress >= 2 && hooks_.is_vk_down_fn(btn.vk)) {
                                btn.synthetic_midpress_down = false;
                                btn.open_reads_since_midpress = 0;
                                btn.mid_press_stage = 0;
                                btn.is_down = false;
                                btn.last_phys_up_ts = now;
                                btn.phys_up_seq += 1;
                                btn.saw_clean_raw_up_after_release = true;
                                btn.stream_saw_open_since_up = true;
                                btn.ignore_until_ts = std::max(btn.ignore_until_ts, hooks_.now_fn() + 0.0015);
                                up_flag = btn.up_flag;
                                release_stuck = true;
                            }
                        }
                    }
                }

                if (!btn.active) {
                    if (!release_stuck) return;
                } else if (!release_stuck) {
                    if (max_bounces > 0 && btn.tap_bounce_count >= max_bounces) {
                        return;
                    }
                    if (!btn.stream_saw_open_since_up) {
                        if ((!raw_down && (btn.last_phys_up_ts <= 0.0 || sample_ts_est > btn.last_phys_up_ts)) ||
                            (read_start_ts > btn.down_ts)) {
                            btn.stream_saw_open_since_up = true;
                        } else {
                            return;
                        }
                    }
                    if (btn.mid_press_stage == 0) {
                        if (raw_down) {
                            btn.mid_press_stage = 1;
                        } else if (read_start_ts > btn.down_ts) {
                            btn.mid_press_stage = 2;
                        }
                        return;
                    }
                    if (btn.mid_press_stage == 1) {
                        if (!raw_down) {
                            btn.mid_press_stage = 2;
                        }
                        return;
                    }
                    if (btn.mid_press_stage == 2 &&
                        raw_down &&
                        is_eligible_bounce_tap_locked((now - btn.down_ts) * 1000.0) &&
                        (now - btn.last_hw_bounce_ts) >= 0.006) {
                        btn.mid_press_stage = 1;
                        if (!hooks_.is_vk_down_fn(btn.vk) || !btn.is_down) {
                            return;
                        }
                        if (cfg_.monitor_only || !enabled_) {
                            btn.tap_bounce_count += 1;
                            btn.hw_bounce_fired = true;
                            btn.last_hw_bounce_ts = now;
                            char line[128]{};
                            std::snprintf(line, sizeof(line),
                                          "[%s HW-DETECT IMPACT] NRF_P0->IN=0x%08X (swallowed by FW)",
                                          btn.name.c_str(), p0_in);
                            detect_log = line;
                        } else {
                            const double after = hooks_.now_fn();
                            btn.emitting_pulse = true;
                            btn.synthetic_midpress_down = true;
                            btn.open_reads_since_midpress = 0;
                            btn.tap_bounce_count += 1;
                            btn.hw_bounce_fired = true;
                            btn.last_hw_bounce_ts = after;
                            btn.burst_until_ts = std::max(btn.burst_until_ts, after + (cfg_.burst_ms / 1000.0));
                            btn.ignore_until_ts = after + 0.015;
                            first_flag = btn.up_flag;
                            second_flag = btn.down_flag;
                            impact_emit = true;
                        }
                    } else {
                        return;
                    }
                }
            } else {
                if (!btn.active) {
                    return;
                }
                if (btn.last_phys_up_ts <= 0.0) {
                    if (!raw_down) {
                        btn.stream_saw_open_since_up = true;
                    }
                    return;
                }
                if (sample_ts_est <= btn.last_phys_up_ts) {
                    return;
                }
                if (!raw_down) {
                    btn.saw_clean_raw_up_after_release = true;
                    btn.stream_saw_open_since_up = true;
                    return;
                }
                if (max_bounces > 0 && btn.tap_bounce_count >= max_bounces) {
                    return;
                }
                const double elapsed_ms = (now - btn.last_phys_up_ts) * 1000.0;
                const bool case1 = btn.saw_clean_raw_up_after_release &&
                    is_eligible_bounce_tap_locked(btn.last_hold_ms) &&
                    (elapsed_ms >= 0.5 && elapsed_ms <= cfg_.burst_ms);
                if (!case1 || (now - btn.last_hw_bounce_ts) < 0.006) {
                    return;
                }
            }
        }

        if (detect_log.has_value()) {
            if (hooks_.log_fn) hooks_.log_fn(*detect_log);
            return;
        }
        if (release_stuck) {
            hooks_.emit_up_fn(up_flag);
            return;
        }
        if (impact_emit) {
            finish_hw_bounce_emit(btn_idx, first_flag, second_flag, "IMPACT", p0_in);
            return;
        }

        // REPRESS path
        const double after = hooks_.now_fn();
        int vk = 0;
        {
            std::lock_guard<std::mutex> lock(mtx_);
            vk = buttons_[btn_idx].vk;
        }
        const bool now_vk_down = hooks_.is_vk_down_fn(vk);
        bool emit_repress = false;
        {
            std::lock_guard<std::mutex> lock(mtx_);
            ButtonState& btn = buttons_[btn_idx];
            const int max_bounces = std::max(0, cfg_.max_bounces_per_tap);
            if (btn.emitting_pulse || now_vk_down || btn.is_down || btn.phys_up_seq != prev_up_seq) {
                return;
            }
            if (!btn.saw_clean_raw_up_after_release) {
                return;
            }
            if (max_bounces > 0 && btn.tap_bounce_count >= max_bounces) {
                return;
            }

            btn.tap_bounce_count += 1;
            btn.hw_bounce_fired = true;
            btn.saw_clean_raw_up_after_release = false;
            btn.last_hw_bounce_ts = after;
            btn.burst_until_ts = std::max(btn.burst_until_ts, after + (cfg_.burst_ms / 1000.0));

            if (cfg_.monitor_only || !enabled_) {
                char line[128]{};
                std::snprintf(line, sizeof(line),
                              "[%s HW-DETECT REPRESS] NRF_P0->IN=0x%08X (swallowed by FW)",
                              btn.name.c_str(), p0_in);
                detect_log = line;
            } else {
                btn.emitting_pulse = true;
                btn.ignore_until_ts = hooks_.now_fn() + 0.015;
                first_flag = btn.down_flag;
                second_flag = btn.up_flag;
                emit_repress = true;
            }
        }

        if (detect_log.has_value()) {
            if (hooks_.log_fn) hooks_.log_fn(*detect_log);
            return;
        }
        if (emit_repress) {
            finish_hw_bounce_emit(btn_idx, first_flag, second_flag, "REPRESS", p0_in);
        }
    }

    mutable std::mutex mtx_;
    G305Config cfg_{};
    RuntimeHooks hooks_;
    std::array<ButtonState, 2> buttons_{};
    bool enabled_{true};
    uint64_t bounce_offset_{0};
    double last_activity_ts_{0.0};
    double last_move_log_ts_{0.0};

    std::string conn_state_{"idle"};
    std::string conn_detail_{"Starting..."};
    int32_t rate_hz_{-1};
    int32_t battery_pct_{-1};
    double rx_est_ms_{-1.0};
};

// ============================================================================
// Raw Input (WM_INPUT) + High-Res Fallback Input Loop
// ============================================================================

struct RawWndContext {
    DebounceCore* core{nullptr};
    std::atomic<bool>* stop_flag{nullptr};
};

std::atomic<uint32_t> g_wnd_seq{0};

LRESULT CALLBACK raw_input_wndproc(HWND hwnd, UINT msg, WPARAM wparam, LPARAM lparam) {
    if (msg == WM_NCCREATE) {
        auto* cs = reinterpret_cast<CREATESTRUCTW*>(lparam);
        SetWindowLongPtrW(hwnd, GWLP_USERDATA, reinterpret_cast<LONG_PTR>(cs->lpCreateParams));
        return DefWindowProcW(hwnd, msg, wparam, lparam);
    }

    auto* ctx = reinterpret_cast<RawWndContext*>(GetWindowLongPtrW(hwnd, GWLP_USERDATA));
    if (msg == WM_INPUT && ctx && ctx->core) {
        alignas(8) uint8_t buf[128]{};
        UINT buf_size = sizeof(buf);
        const UINT copied = GetRawInputData(
            reinterpret_cast<HRAWINPUT>(lparam),
            RID_INPUT,
            buf,
            &buf_size,
            sizeof(RAWINPUTHEADER));
        const UINT min_mouse_sz = static_cast<UINT>(sizeof(RAWINPUTHEADER) + sizeof(RAWMOUSE));
        if (copied == static_cast<UINT>(-1) || copied < min_mouse_sz) {
            return DefWindowProcW(hwnd, msg, wparam, lparam);
        }
        const auto* raw = reinterpret_cast<const RAWINPUT*>(buf);
        if (raw->header.dwType != RIM_TYPEMOUSE || raw->header.hDevice == nullptr) {
            return 0;
        }
        const double now = qpc_now_s();
        ctx->core->handle_raw_mouse_event(raw->data.mouse.usButtonFlags, now);
        return 0;
    }

    if (msg == WM_TIMER && ctx) {
        if (ctx->stop_flag && ctx->stop_flag->load()) {
            DestroyWindow(hwnd);
            return 0;
        }
        if (ctx->core) {
            ctx->core->extend_held_bursts(qpc_now_s());
        }
        return 0;
    }

    if (msg == WM_CLOSE) {
        DestroyWindow(hwnd);
        return 0;
    }

    if (msg == WM_DESTROY) {
        PostQuitMessage(0);
        return 0;
    }

    return DefWindowProcW(hwnd, msg, wparam, lparam);
}

int run_fallback_polling_loop(
    DebounceCore& core,
    HANDLE stop_ev,
    double duration_s = -1.0
) {
    const double t_start = qpc_now_s();
    int ticks = 0;
    POINT last_pt{};
    bool has_last_pt = false;
    double last_cursor_chk = 0.0;
    HighResSleeper sleeper;

    while (true) {
        if (stop_ev && WaitForSingleObject(stop_ev, 0) == WAIT_OBJECT_0) {
            break;
        }
        const double now = qpc_now_s();
        if (duration_s > 0.0 && (now - t_start) >= duration_s) {
            break;
        }
        ++ticks;

        if ((now - last_cursor_chk) >= 0.05) {
            last_cursor_chk = now;
            POINT pt{};
            if (GetCursorPos(&pt)) {
                if (!has_last_pt) {
                    last_pt = pt;
                    has_last_pt = true;
                } else if (pt.x != last_pt.x || pt.y != last_pt.y) {
                    last_pt = pt;
                    core.note_activity(now);
                }
            }
        }

        core.poll_vk_tick(now);
        const auto ws = core.sample_worker_state(now);
        sleeper.sleep_us(ws.burst_active ? 500 : 1000);
    }
    return ticks;
}

}  // namespace

// ============================================================================
// G305Handle Engine Lifecycle
// ============================================================================

struct G305Handle {
    explicit G305Handle(const G305Config* cfg)
        : log_ring(512),
          core(cfg, RuntimeHooks{
              qpc_now_s,
              win32_is_vk_down,
              win32_emit_synthetic_pulse,
              win32_emit_mouse_flag,
              [this](const std::string& m) { log_ring.push(m); },
          }) {}

    ~G305Handle() { stop(); }

    int start() {
        std::lock_guard<std::mutex> op_lock(op_mtx);
        if (running.load()) {
            return 1;
        }
        stop_requested.store(false);
        if (!stop_ev) {
            stop_ev = CreateEventW(nullptr, TRUE, FALSE, nullptr);
            if (!stop_ev) {
                return 0;
            }
        } else {
            ResetEvent(stop_ev);
        }

        timer_guard.acquire();
        running.store(true);

        POINT pt{};
        if (!GetCursorPos(&pt)) {
            const DWORD err = GetLastError();
            char msg[160]{};
            std::snprintf(msg, sizeof(msg),
                          "[WARN] GetCursorPos denied (error %lu) — Windows desktop input unavailable here.",
                          static_cast<unsigned long>(err));
            log_ring.push(msg);
        }

        gpio_thread = std::thread(&G305Handle::gpio_worker, this);
        input_thread = std::thread(&G305Handle::input_worker, this);

        const G305Config cfg = core.get_config();
        const char* btn_str = cfg.button_mode == 1 ? "left" :
                              cfg.button_mode == 2 ? "right" : "both";
        char start_msg[192]{};
        std::snprintf(start_msg, sizeof(start_msg),
                      "[APP] Native C++ Overlapped I/O started | buttons=%s hold_ms=%.0f depth=%d continuous=%s",
                      btn_str, cfg.hold_ms, cfg.pipeline_depth,
                      cfg.continuous_gpio ? "True" : "False");
        log_ring.push(start_msg);
        return 1;
    }

    void stop() {
        std::lock_guard<std::mutex> op_lock(op_mtx);
        if (!running.load()) {
            if (stop_ev) {
                CloseHandle(stop_ev);
                stop_ev = nullptr;
            }
            timer_guard.release();
            return;
        }

        stop_requested.store(true);
        if (stop_ev) {
            SetEvent(stop_ev);
        }
        HWND hwnd = raw_hwnd.load();
        if (hwnd) {
            PostMessageW(hwnd, WM_CLOSE, 0, 0);
        }
        if (input_thread.joinable()) {
            input_thread.join();
        }
        if (gpio_thread.joinable()) {
            gpio_thread.join();
        }
        running.store(false);
        if (stop_ev) {
            CloseHandle(stop_ev);
            stop_ev = nullptr;
        }
        timer_guard.release();
    }

    void gpio_worker() {
        SetThreadPriority(GetCurrentThread(), THREAD_PRIORITY_TIME_CRITICAL);

        const auto init_cfg = core.get_config();
        if (init_cfg.dev_index <= 0) {
            core.set_status("idle", "Offline Test Mode");
            WaitForSingleObject(stop_ev, INFINITE);
            core.set_status("stopped", "Stopped");
            return;
        }

        while (!stop_requested.load()) {
            std::string disconnected_reason;
            core.set_status("connecting", "Connecting to G305 receiver...");

            {
                const int dev_idx = core.get_config().dev_index;
                RawGpioSession gpio(dev_idx, stop_ev);
                if (!gpio.connect(disconnected_reason)) {
                    if (stop_requested.load()) break;
                } else {
                    std::optional<uint32_t> idle_p0;
                    for (int attempt = 0; attempt < 5 && !stop_requested.load(); ++attempt) {
                        idle_p0 = gpio.read_p0_in_fast();
                        if (idle_p0.has_value()) break;
                    }
                    if (!idle_p0.has_value()) {
                        if (!stop_requested.load()) {
                            disconnected_reason = "Could not read initial NRF_P0->IN from 0x1803.";
                        }
                    } else {
                        const uint32_t idle_bits = (*idle_p0) & SWITCH_BITS_MASK;
                        uint32_t prev_p0 = *idle_p0;
                        const double rx_est_s = gpio.calibrate_one_way_rx();
                        const int rate_ms = gpio.report_rate_ms().value_or(1);
                        const int rate_hz = (rate_ms > 0) ? (1000 / rate_ms) : 1000;
                        const std::optional<int> batt_pct = gpio.battery_pct();

                        char detail[64]{};
                        std::snprintf(detail, sizeof(detail), "Connected \xC2\xB7 %d Hz", rate_hz);
                        core.set_status("connected", detail, rate_hz, batt_pct, rx_est_s * 1000.0);

                        {
                            char conn_msg[256]{};
                            char batt_part[32]{};
                            if (batt_pct.has_value()) {
                                std::snprintf(batt_part, sizeof(batt_part), " | batt=%d%%", *batt_pct);
                            }
                            uint32_t b20_15 = ((*idle_p0) >> 15) & 0x3FU;
                            char bits_str[8]{};
                            for (int bi = 5; bi >= 0; --bi) {
                                bits_str[5 - bi] = ((b20_15 >> bi) & 1U) ? '1' : '0';
                            }
                            std::snprintf(
                                conn_msg, sizeof(conn_msg),
                                "[GPIO 0x1803] Overlapped 0x1E00 unlocked (idx=%u, 0x1803 idx=%u) "
                                "| rate=%dHz (%dms)%s | rx_est=%.1fms | NRF_P0->IN=0x%08X | bits[20:15]=0b%s",
                                static_cast<unsigned>(gpio.idx_1e00()),
                                static_cast<unsigned>(gpio.idx_1803()),
                                rate_hz, rate_ms, batt_part,
                                rx_est_s * 1000.0, *idle_p0, bits_str);
                            log_ring.push(conn_msg);
                            if (core.any_pin_unconfirmed()) {
                                log_ring.push(
                                    "[GPIO 0x1803] Defaulting LMB=P0.15, RMB=P0.16 (auto-verifies on first click).");
                            }
                        }

                        int consecutive_misses = 0;
                        bool in_idle_sleep = false;
                        double last_idle_check = 0.0;
                        double last_batt_check = qpc_now_s();

                        while (!stop_requested.load()) {
                            double now = qpc_now_s();
                            const auto ws = core.sample_worker_state(now);
                            const bool continuous_gpio = (ws.cfg.continuous_gpio != 0);
                            const bool monitor_only = (ws.cfg.monitor_only != 0);
                            const bool paused_by_user = (!ws.enabled) && (!monitor_only);

                            if (paused_by_user) {
                                if (gpio.has_in_flight()) {
                                    gpio.reset_pipeline();
                                }
                                if (WaitForSingleObject(stop_ev, 25) == WAIT_OBJECT_0) break;
                                continue;
                            }

                            const double idle_limit = std::max(0.0, ws.cfg.idle_sleep_s);
                            if (continuous_gpio && idle_limit > 0.0 && !ws.any_btn_active) {
                                if ((now - last_idle_check) >= 0.25 || in_idle_sleep) {
                                    last_idle_check = now;
                                    const auto sys_idle = get_system_idle_seconds();
                                    const double act_idle = std::max(0.0, now - ws.last_activity_ts);
                                    const double eff_idle = sys_idle.has_value()
                                        ? std::min(*sys_idle, act_idle)
                                        : act_idle;
                                    const bool want_sleep = (eff_idle >= idle_limit);
                                    if (want_sleep && !in_idle_sleep) {
                                        in_idle_sleep = true;
                                        if (gpio.has_in_flight()) {
                                            gpio.reset_pipeline();
                                        }
                                        core.set_status("idle_sleep", "Idle Sleep", rate_hz, gpio.battery_pct());
                                        char msg[128]{};
                                        std::snprintf(msg, sizeof(msg),
                                                      "[GPIO 0x1803] Idle > %.0fs \xE2\x80\x94 battery saver paused 0x1803 polling",
                                                      idle_limit);
                                        log_ring.push(msg);
                                    } else if (!want_sleep && in_idle_sleep) {
                                        in_idle_sleep = false;
                                        core.set_status("connected", detail, rate_hz, gpio.battery_pct());
                                        log_ring.push("[GPIO 0x1803] Activity detected \xE2\x80\x94 resumed 0x1803 polling");
                                    }
                                }
                            } else if (in_idle_sleep) {
                                in_idle_sleep = false;
                                core.set_status("connected", detail, rate_hz, gpio.battery_pct());
                                log_ring.push("[GPIO 0x1803] Activity detected \xE2\x80\x94 resumed 0x1803 polling");
                            }

                            if (in_idle_sleep || !ws.burst_active) {
                                if (gpio.has_in_flight()) {
                                    gpio.reset_pipeline();
                                }
                                if (WaitForSingleObject(stop_ev, in_idle_sleep ? 25 : 1) == WAIT_OBJECT_0) break;
                                continue;
                            }

                            if ((now - last_batt_check) >= 120.0 && !ws.any_btn_active) {
                                last_batt_check = now;
                                const auto batt = gpio.read_battery_pct();
                                if (batt.has_value()) {
                                    core.set_status("connected", detail, rate_hz, batt);
                                }
                            }

                            uint32_t p0_in = 0;
                            double read_start_ts = 0.0;
                            const auto pstat = gpio.read_p0_in_pipelined(
                                ws.cfg.pipeline_depth, p0_in, read_start_ts);
                            if (pstat == RawGpioSession::PipelinedStatus::Stopped) {
                                break;
                            }
                            if (pstat == RawGpioSession::PipelinedStatus::FatalError) {
                                disconnected_reason = "HID overlapped I/O failure";
                                break;
                            }
                            if (pstat == RawGpioSession::PipelinedStatus::Miss) {
                                ++consecutive_misses;
                                if (consecutive_misses >= 50) {
                                    disconnected_reason = "50 consecutive missed reads";
                                    break;
                                }
                                continue;
                            }
                            consecutive_misses = 0;
                            now = qpc_now_s();

                            if (ws.cfg.verbose_gpio) {
                                const uint32_t changed = (p0_in ^ prev_p0) & SWITCH_BITS_MASK;
                                if (changed != 0U) {
                                    std::ostringstream oss;
                                    char hdr[32]{};
                                    std::snprintf(hdr, sizeof(hdr), "[GPIO 0x1803] 0x%08X (", p0_in);
                                    oss << hdr;
                                    bool first = true;
                                    for (int bit = 15; bit < 21; ++bit) {
                                        if (changed & (1U << bit)) {
                                            if (!first) oss << ", ";
                                            first = false;
                                            oss << "P0." << bit << ":"
                                                << ((prev_p0 >> bit) & 1U) << "->"
                                                << ((p0_in >> bit) & 1U);
                                        }
                                    }
                                    oss << ")";
                                    log_ring.push(oss.str());
                                    prev_p0 = p0_in;
                                }
                            }

                            core.try_learn_button_pin(p0_in, idle_bits);
                            core.process_gpio_sample(p0_in, read_start_ts, now, rx_est_s);
                        }
                    }
                }
            }  // RawGpioSession destructor restores 0x1E00=0 here!

            if (stop_requested.load()) {
                break;
            }
            if (!disconnected_reason.empty()) {
                core.set_status("reconnecting", "Reconnecting (" + disconnected_reason + ")...");
                log_ring.push(
                    "[GPIO 0x1803] Disconnected/asleep (" + disconnected_reason + "), retrying in 1.0s...");
                if (WaitForSingleObject(stop_ev, 1000) == WAIT_OBJECT_0) {
                    break;
                }
            }
        }

        core.set_status("stopped", "Stopped (0x1E00 restored)");
        if (init_cfg.dev_index > 0) {
            log_ring.push("[GPIO 0x1803] Restored 0x1E00=0 and closed HID++ handles.");
        }
    }

    void input_worker() {
        SetThreadPriority(GetCurrentThread(), THREAD_PRIORITY_HIGHEST);

        const auto cfg = core.get_config();
        if (!cfg.force_poll) {
            if (run_raw_input_loop()) {
                return;
            }
            if (!stop_requested.load()) {
                log_ring.push("[INPUT] Raw Input registration failed \xE2\x80\x94 falling back to high-res polling");
            }
        }
        run_fallback_polling_loop(core, stop_ev);
    }

    bool run_raw_input_loop() {
        const HINSTANCE hinstance = GetModuleHandleW(nullptr);
        wchar_t class_name[64]{};
        const uint32_t seq = g_wnd_seq.fetch_add(1) + 1;
        std::swprintf(class_name, 64, L"G305NativeRawWnd_%lu_%u",
                      static_cast<unsigned long>(GetCurrentThreadId()), seq);

        WNDCLASSEXW wc{};
        wc.cbSize = sizeof(WNDCLASSEXW);
        wc.lpfnWndProc = raw_input_wndproc;
        wc.hInstance = hinstance;
        wc.lpszClassName = class_name;
        const ATOM atom = RegisterClassExW(&wc);
        if (!atom) {
            return false;
        }

        RawWndContext wnd_ctx{ &core, &stop_requested };
        HWND hwnd = CreateWindowExW(
            0, class_name, L"G305 Native Raw Input", 0,
            0, 0, 0, 0, nullptr, nullptr, hinstance, &wnd_ctx);
        if (!hwnd) {
            UnregisterClassW(class_name, hinstance);
            return false;
        }

        RAWINPUTDEVICE rid{};
        rid.usUsagePage = 0x01;
        rid.usUsage = 0x02;
        rid.dwFlags = RIDEV_INPUTSINK;
        rid.hwndTarget = hwnd;
        if (!RegisterRawInputDevices(&rid, 1, sizeof(RAWINPUTDEVICE))) {
            DestroyWindow(hwnd);
            UnregisterClassW(class_name, hinstance);
            return false;
        }

        raw_hwnd.store(hwnd);
        if (stop_requested.load()) {
            DestroyWindow(hwnd);
        }

        const UINT_PTR timer_id = SetTimer(hwnd, kRawInputTimerId, 50, nullptr);
        log_ring.push("[INPUT] Event-driven Raw Input (WM_INPUT) active (<0.1ms wake, ignores synthetic clicks)");

        MSG msg{};
        while (!stop_requested.load()) {
            const BOOL r = GetMessageW(&msg, nullptr, 0, 0);
            if (r <= 0) {
                break;
            }
            TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }

        raw_hwnd.store(nullptr);
        RAWINPUTDEVICE rid_rem{};
        rid_rem.usUsagePage = 0x01;
        rid_rem.usUsage = 0x02;
        rid_rem.dwFlags = RIDEV_REMOVE;
        rid_rem.hwndTarget = nullptr;
        RegisterRawInputDevices(&rid_rem, 1, sizeof(RAWINPUTDEVICE));

        if (timer_id) {
            KillTimer(hwnd, kRawInputTimerId);
        }
        UnregisterClassW(class_name, hinstance);
        return true;
    }

    std::mutex op_mtx;
    LogRing log_ring;
    DebounceCore core;
    HighResTimerGuard timer_guard;
    HANDLE stop_ev{nullptr};
    std::atomic<bool> running{false};
    std::atomic<bool> stop_requested{false};
    std::atomic<HWND> raw_hwnd{nullptr};
    std::thread gpio_thread;
    std::thread input_thread;
};

// ============================================================================
// Internal Deterministic Unit Tests
// ============================================================================

namespace {

bool run_native_unit_tests_impl(std::string& report) {
    int passed = 0;
    int failed = 0;
    std::ostringstream oss;

    auto check = [&](bool cond, const char* name) {
        if (cond) {
            ++passed;
        } else {
            ++failed;
            oss << "FAIL: " << name << "\n";
        }
    };

    // 1. Struct layout / ABI invariants
    check(sizeof(G305Config) == 80, "sizeof(G305Config) == 80");
    check(sizeof(G305Snapshot) == 224, "sizeof(G305Snapshot) == 224");
    check(sizeof(G305SelfTestResult) == 336, "sizeof(G305SelfTestResult) == 336");

    struct Harness {
        double now{100.0};
        bool lmb_vk_down{false};
        bool rmb_vk_down{false};
        int pulses{0};
        int ups{0};
        DWORD last_first{0};
        DWORD last_second{0};
        std::vector<std::string> logs;
        DebounceCore core;

        explicit Harness(const G305Config& c)
            : core(&c, make_hooks()) {}

        RuntimeHooks make_hooks() {
            RuntimeHooks h;
            h.now_fn = [this]() { return now; };
            h.is_vk_down_fn = [this](int vk) {
                return (vk == VK_LBUTTON) ? lmb_vk_down : rmb_vk_down;
            };
            h.emit_pulse_fn = [this](DWORD f, DWORD s, double /*pulse_ms*/) {
                ++pulses;
                last_first = f;
                last_second = s;
                now += 0.0002;
            };
            h.emit_up_fn = [this](DWORD /*f*/) { ++ups; };
            h.log_fn = [this](const std::string& m) { logs.push_back(m); };
            return h;
        }
    };

    // Test 1: IMPACT bounce + single-bounce cap (max_bounces_per_tap = 1)
    {
        G305Config c{};
        g305_config_init(&c);
        c.max_bounces_per_tap = 1;
        Harness h(c);

        const uint32_t IDLE = 0x003F8000U;
        const uint32_t LMB_DOWN = IDLE & ~(1U << 15);

        h.lmb_vk_down = true;
        h.core.handle_raw_mouse_event(kRiMouseLeftDown, h.now);
        h.now += 0.010;
        h.core.process_gpio_sample(LMB_DOWN, h.now - 0.014, h.now, 0.006);  // CLOSED (stage -> 1)
        h.now += 0.003;
        h.core.process_gpio_sample(IDLE, h.now - 0.014, h.now, 0.006);      // OPEN (stage -> 2)
        h.now += 0.003;
        h.core.process_gpio_sample(LMB_DOWN, h.now - 0.014, h.now, 0.006);  // Bounce #1 -> IMPACT
        check(h.pulses == 1, "T1: IMPACT pulse emitted");
        check(h.last_first == MOUSEEVENTF_LEFTUP && h.last_second == MOUSEEVENTF_LEFTDOWN,
              "T1: IMPACT UP-then-DOWN flags");

        // Second mid-press bounce should be capped when max_bounces_per_tap == 1
        h.now += 0.020;
        h.core.process_gpio_sample(IDLE, h.now - 0.014, h.now, 0.006);
        h.now += 0.003;
        h.core.process_gpio_sample(LMB_DOWN, h.now - 0.014, h.now, 0.006);
        check(h.pulses == 1, "T1: single-bounce cap blocks 2nd IMPACT bounce");
    }

    // Test 2: Unlimited bounces (max_bounces_per_tap = 0) + 6 ms min gap
    {
        G305Config c{};
        g305_config_init(&c);
        c.max_bounces_per_tap = 0;
        Harness h(c);

        const uint32_t IDLE = 0x003F8000U;
        const uint32_t LMB_DOWN = IDLE & ~(1U << 15);

        h.lmb_vk_down = true;
        h.core.handle_raw_mouse_event(kRiMouseLeftDown, h.now);
        h.now += 0.005;
        h.core.process_gpio_sample(LMB_DOWN, h.now - 0.012, h.now, 0.006);
        h.now += 0.003;
        h.core.process_gpio_sample(IDLE, h.now - 0.012, h.now, 0.006);
        h.now += 0.003;
        h.core.process_gpio_sample(LMB_DOWN, h.now - 0.012, h.now, 0.006);
        check(h.pulses == 1, "T2: 1st unlimited bounce emitted");

        // Advance past ignore_until_ts (15ms) and 6ms gap, plus OPEN -> CLOSED
        h.now += 0.020;
        h.core.process_gpio_sample(IDLE, h.now - 0.012, h.now, 0.006);
        h.now += 0.003;
        h.core.process_gpio_sample(LMB_DOWN, h.now - 0.012, h.now, 0.006);
        check(h.pulses == 2, "T2: 2nd unlimited bounce emitted");
    }

    // Test 3: REPRESS bounce + stale sample_ts_est rejection + excess jitter widening guard
    {
        G305Config c{};
        g305_config_init(&c);
        Harness h(c);

        const uint32_t IDLE = 0x003F8000U;
        const uint32_t LMB_DOWN = IDLE & ~(1U << 15);

        h.lmb_vk_down = true;
        h.core.handle_raw_mouse_event(kRiMouseLeftDown, h.now);
        h.now += 0.025;  // hold 25ms (eligible <= 140ms)
        h.lmb_vk_down = false;
        h.core.handle_raw_mouse_event(kRiMouseLeftUp, h.now);
        const double up_ts = h.now;

        // Stale read sampled before physical release must NOT arm saw_clean_raw_up_after_release
        h.now += 0.002;
        h.core.process_gpio_sample(IDLE, up_ts - 0.020, h.now, 0.006);
        check(h.core.debug_copy_button(0).saw_clean_raw_up_after_release == false,
              "T3: stale sample_ts_est rejected");

        // Huge RTT spike (50ms) with rx_est=6ms triggers excess widening -> sample_ts_est <= up_ts -> rejected!
        h.now += 0.005;
        h.core.process_gpio_sample(IDLE, up_ts - 0.010, h.now, 0.006);
        // Clean post-release OPEN sample
        h.now += 0.010;
        h.core.process_gpio_sample(IDLE, h.now - 0.010, h.now, 0.006);
        check(h.core.debug_copy_button(0).saw_clean_raw_up_after_release == true,
              "T3: clean post-release OPEN sets saw_clean_raw_up_after_release");

        // Switch bounces CLOSED again while OS stays UP -> REPRESS fires!
        h.now += 0.005;
        h.core.process_gpio_sample(LMB_DOWN, h.now - 0.010, h.now, 0.006);
        check(h.pulses == 1, "T3: REPRESS pulse emitted");
        check(h.last_first == MOUSEEVENTF_LEFTDOWN && h.last_second == MOUSEEVENTF_LEFTUP,
              "T3: REPRESS DOWN-then-UP flags");
    }

    // Test 4: Hold-duration eligibility + always_bounce override
    {
        G305Config c{};
        g305_config_init(&c);
        c.hold_ms = 80.0;
        Harness h(c);

        const uint32_t IDLE = 0x003F8000U;
        const uint32_t LMB_DOWN = IDLE & ~(1U << 15);

        h.lmb_vk_down = true;
        h.core.handle_raw_mouse_event(kRiMouseLeftDown, h.now);
        h.now += 0.120;  // 120ms > 80ms limit -> dragged hold, NOT a bounce tap
        h.lmb_vk_down = false;
        h.core.handle_raw_mouse_event(kRiMouseLeftUp, h.now);

        h.now += 0.010;
        h.core.process_gpio_sample(IDLE, h.now - 0.010, h.now, 0.006);
        h.now += 0.005;
        h.core.process_gpio_sample(LMB_DOWN, h.now - 0.010, h.now, 0.006);
        check(h.pulses == 0, "T4: hold > hold_ms rejects REPRESS bounce");

        c.always_bounce = 1;
        h.core.set_config(&c, false);
        h.now += 0.005;
        h.core.process_gpio_sample(LMB_DOWN, h.now - 0.010, h.now, 0.006);
        check(h.pulses == 1, "T4: always_bounce overrides hold_ms");
    }

    // Test 5: Rapid consecutive clicks stream_saw_open_since_up guard
    {
        G305Config c{};
        g305_config_init(&c);
        Harness h(c);

        const uint32_t IDLE = 0x003F8000U;
        const uint32_t LMB_DOWN = IDLE & ~(1U << 15);

        // Click #1 press/release
        h.lmb_vk_down = true;
        h.core.handle_raw_mouse_event(kRiMouseLeftDown, h.now);
        h.now += 0.015;
        h.lmb_vk_down = false;
        h.core.handle_raw_mouse_event(kRiMouseLeftUp, h.now);

        // Immediate Click #2 (e.g. fast butterfly) before OPEN packet arrived in stream
        h.now += 0.008;
        const double click2_down = h.now;
        h.lmb_vk_down = true;
        h.core.handle_raw_mouse_event(kRiMouseLeftDown, h.now);

        // Trailing CLOSED packet from Click #1 with read_start_ts < click2_down must be ignored
        h.now += 0.003;
        h.core.process_gpio_sample(LMB_DOWN, click2_down - 0.005, h.now, 0.006);
        check(h.core.debug_copy_button(0).mid_press_stage == 0,
              "T5: trailing CLOSED before Click #2 ignored");

        // Fresh sample with read_start_ts > click2_down unlocks mid_press state machine
        h.now += 0.015;
        h.core.process_gpio_sample(LMB_DOWN, click2_down + 0.002, h.now, 0.006);
        check(h.core.debug_copy_button(0).mid_press_stage == 1,
              "T5: fresh post-down sample unlocks mid_press_stage");
    }

    // Test 6: phys_up_during_pulse + stuck-down failsafe
    {
        G305Config c{};
        g305_config_init(&c);
        c.max_bounces_per_tap = 0;

        const uint32_t IDLE = 0x003F8000U;
        const uint32_t LMB_DOWN = IDLE & ~(1U << 15);

        // 6a: phys_up_during_pulse when physical WM_INPUT release arrives mid-pulse
        {
            DebounceCore* core2_ptr = nullptr;
            double now2 = 100.0;
            bool vk2 = true;
            int pulses2 = 0;
            int ups2 = 0;
            RuntimeHooks hooks2;
            hooks2.now_fn = [&]() { return now2; };
            hooks2.is_vk_down_fn = [&](int) { return vk2; };
            hooks2.emit_pulse_fn = [&](DWORD, DWORD, double) {
                ++pulses2;
                vk2 = false;
                core2_ptr->handle_raw_mouse_event(kRiMouseLeftUp, now2 + 0.0001);
                now2 += 0.0002;
            };
            hooks2.emit_up_fn = [&](DWORD) { ++ups2; };
            DebounceCore core2(&c, hooks2);
            core2_ptr = &core2;

            core2.handle_raw_mouse_event(kRiMouseLeftDown, now2);
            now2 += 0.005;
            core2.process_gpio_sample(LMB_DOWN, now2 - 0.010, now2, 0.006);
            now2 += 0.003;
            core2.process_gpio_sample(IDLE, now2 - 0.010, now2, 0.006);
            now2 += 0.003;
            core2.process_gpio_sample(LMB_DOWN, now2 - 0.010, now2, 0.006);
            check(pulses2 == 1 && ups2 == 1 && !core2.debug_copy_button(0).is_down,
                  "T6a: phys_up_during_pulse emits immediate release UP after pulse");
        }

        // 6b: stuck-down failsafe after 2 OPEN reads post-IMPACT
        Harness h(c);
        h.lmb_vk_down = true;
        h.core.handle_raw_mouse_event(kRiMouseLeftDown, h.now);
        h.now += 0.005;
        h.core.process_gpio_sample(LMB_DOWN, h.now - 0.010, h.now, 0.006);
        h.now += 0.003;
        h.core.process_gpio_sample(IDLE, h.now - 0.010, h.now, 0.006);
        h.now += 0.003;
        h.core.process_gpio_sample(LMB_DOWN, h.now - 0.010, h.now, 0.006);
        check(h.pulses == 1 && h.core.debug_copy_button(0).synthetic_midpress_down,
              "T6b: IMPACT arms synthetic_midpress_down");

        h.now += 0.020;
        h.core.process_gpio_sample(IDLE, h.now - 0.010, h.now, 0.006);
        check(h.ups == 0, "T6b: 1st OPEN read alone waits for 2nd confirmation");
        h.now += 0.003;
        h.core.process_gpio_sample(IDLE, h.now - 0.010, h.now, 0.006);
        check(h.ups == 1 && !h.core.debug_copy_button(0).is_down,
              "T6b: 2nd consecutive OPEN read triggers stuck-down failsafe UP");
    }

    // Test 7: Pin auto-learning, active-button filtering, & monitor-only mode
    {
        G305Config c{};
        g305_config_init(&c);
        c.button_mode = 2;  // Right only
        c.monitor_only = 1;
        Harness h(c);

        // Press RMB -> pin P0.16 confirmed via idle_bits
        h.rmb_vk_down = true;
        h.core.handle_raw_mouse_event(kRiMouseRightDown, h.now);
        const uint32_t IDLE = 0x003F8000U;
        const uint32_t RMB_DOWN = IDLE & ~(1U << 16);
        h.core.try_learn_button_pin(RMB_DOWN, IDLE);

        G305Snapshot snap{};
        h.core.get_snapshot(snap);
        check(snap.rmb_pin == 16 && snap.rmb_confirmed == 1 && snap.rmb_active == 1 && snap.lmb_active == 0,
              "T7: pin learn + right-only filter");

        // Monitor-only detects IMPACT bounce without emitting synthetic pulse
        h.now += 0.005;
        h.core.process_gpio_sample(RMB_DOWN, h.now - 0.010, h.now, 0.006);
        h.now += 0.003;
        h.core.process_gpio_sample(IDLE, h.now - 0.010, h.now, 0.006);
        h.now += 0.003;
        h.core.process_gpio_sample(RMB_DOWN, h.now - 0.010, h.now, 0.006);
        check(h.pulses == 0 && !h.logs.empty() && h.logs.back().find("HW-DETECT IMPACT") != std::string::npos,
              "T7: monitor-only logs detection without pulse");
    }

    // Test 8: CPS sliding window & reset_counters()
    {
        G305Config c{};
        g305_config_init(&c);
        Harness h(c);

        const uint32_t IDLE = 0x003F8000U;
        const uint32_t LMB_DOWN = IDLE & ~(1U << 15);

        h.lmb_vk_down = true;
        h.core.handle_raw_mouse_event(kRiMouseLeftDown, h.now);
        h.now += 0.020;
        h.lmb_vk_down = false;
        h.core.handle_raw_mouse_event(kRiMouseLeftUp, h.now);
        h.now += 0.010;
        h.core.process_gpio_sample(IDLE, h.now - 0.010, h.now, 0.006);
        h.now += 0.004;
        h.core.process_gpio_sample(LMB_DOWN, h.now - 0.010, h.now, 0.006);

        G305Snapshot snap1{};
        h.core.get_snapshot(snap1);
        check(snap1.phys_cps == 1 && snap1.eff_cps == 2 && snap1.bounce_count == 1,
              "T8: CPS and bounce counter increment");

        h.core.reset_counters();
        G305Snapshot snap2{};
        h.core.get_snapshot(snap2);
        check(snap2.phys_cps == 0 && snap2.eff_cps == 0 && snap2.bounce_count == 0,
              "T8: reset_counters zeroes CPS and bounce offset");

        // 1.1s later any new snapshot window prunes old clicks
        h.lmb_vk_down = true;
        h.core.handle_raw_mouse_event(kRiMouseLeftDown, h.now);
        h.now += 0.010;
        h.lmb_vk_down = false;
        h.core.handle_raw_mouse_event(kRiMouseLeftUp, h.now);
        h.now += 1.1;
        G305Snapshot snap3{};
        h.core.get_snapshot(snap3);
        check(snap3.phys_cps == 0 && snap3.eff_cps == 0,
              "T8: 1s sliding window prunes aged clicks");
    }

    oss << "Native C++ Unit Tests: " << passed << " passed, " << failed << " failed.";
    report = oss.str();
    return failed == 0;
}

}  // namespace

// ============================================================================
// C ABI Exports
// ============================================================================

extern "C" {

G305_API int32_t g305_abi_version(void) {
    return G305_ABI_VERSION;
}

G305_API G305Handle* g305_engine_create(const G305Config* cfg) {
    return new G305Handle(cfg);
}

G305_API void g305_engine_destroy(G305Handle* h) {
    delete h;
}

G305_API int32_t g305_engine_start(G305Handle* h) {
    if (!h) return 0;
    return h->start();
}

G305_API void g305_engine_stop(G305Handle* h) {
    if (!h) return;
    h->stop();
}

G305_API int32_t g305_engine_set_config(G305Handle* h, const G305Config* cfg, int32_t log_change) {
    if (!h || !cfg) return 0;
    h->core.set_config(cfg, log_change != 0 && h->running.load());
    return 1;
}

G305_API int32_t g305_engine_set_enabled(G305Handle* h, int32_t enabled) {
    if (!h) return 0;
    return h->core.set_enabled(enabled != 0, h->running.load()) ? 1 : 0;
}

G305_API int32_t g305_engine_toggle_enabled(G305Handle* h) {
    if (!h) return 0;
    return h->core.toggle_enabled(h->running.load()) ? 1 : 0;
}

G305_API void g305_engine_reset_counters(G305Handle* h) {
    if (!h) return;
    h->core.reset_counters();
}

G305_API int32_t g305_engine_get_snapshot(G305Handle* h, G305Snapshot* out_snap) {
    if (!h || !out_snap) return 0;
    h->core.get_snapshot(*out_snap);
    return 1;
}

G305_API int32_t g305_engine_pop_log(G305Handle* h, char* out_buf, int32_t buf_len) {
    if (!h || !out_buf || buf_len <= 0) return 0;
    std::string line;
    if (!h->log_ring.pop(line)) {
        return 0;
    }
    copy_cstr(out_buf, static_cast<size_t>(buf_len), line);
    return 1;
}

G305_API void g305_engine_push_log(G305Handle* h, const char* msg) {
    if (!h || !msg) return;
    h->log_ring.push(msg);
}

G305_API int32_t g305_run_self_test(
    int32_t dev_index,
    int32_t pipeline_depth,
    G305SelfTestResult* out_res
) {
    if (!out_res) return 0;
    std::memset(out_res, 0, sizeof(G305SelfTestResult));
    out_res->struct_size = sizeof(G305SelfTestResult);
    out_res->battery_pct = -1;
    out_res->rate_hz = -1;
    out_res->depth = std::clamp(pipeline_depth, 1, 5);
    out_res->samples_total = 25;

    HighResTimerGuard timer_guard;
    timer_guard.acquire();

    uint32_t last_val = 0;
    bool got_any = false;
    std::vector<double> intervals_ms;
    std::vector<double> rtts_ms;

    {
        RawGpioSession gpio(std::clamp(dev_index, 1, 6), nullptr);
        std::string err;
        if (!gpio.connect(err)) {
            copy_cstr(out_res->error_msg, sizeof(out_res->error_msg), err);
            return 0;
        }
        out_res->battery_pct = gpio.battery_pct().value_or(-1);
        const int rms = gpio.report_rate_ms().value_or(1);
        out_res->rate_hz = (rms > 0) ? (1000 / rms) : 1000;
        const double rx_est_s = gpio.calibrate_one_way_rx();
        out_res->rx_est_ms = rx_est_s * 1000.0;

        uint32_t dummy_p0 = 0;
        double dummy_ts = 0.0;
        for (int i = 0; i < 5; ++i) {
            gpio.read_p0_in_pipelined(out_res->depth, dummy_p0, dummy_ts);
        }

        double prev_t = qpc_now_s();
        for (int i = 0; i < 25; ++i) {
            uint32_t p0_in = 0;
            double sent_ts = 0.0;
            const auto st = gpio.read_p0_in_pipelined(out_res->depth, p0_in, sent_ts);
            const double now_t = qpc_now_s();
            if (st == RawGpioSession::PipelinedStatus::Ok) {
                last_val = p0_in;
                got_any = true;
                intervals_ms.push_back((now_t - prev_t) * 1000.0);
                rtts_ms.push_back((now_t - sent_ts) * 1000.0);
            }
            prev_t = now_t;
        }
    }  // Restores 0x1E00=0 before returning!

    if (!got_any || intervals_ms.empty()) {
        copy_cstr(out_res->error_msg, sizeof(out_res->error_msg),
                  "0x1803 read_p0_in_pipelined() returned no valid replies.");
        return 0;
    }

    std::sort(intervals_ms.begin(), intervals_ms.end());
    std::sort(rtts_ms.begin(), rtts_ms.end());

    out_res->last_p0_in = last_val;
    out_res->samples_ok = static_cast<int32_t>(intervals_ms.size());
    out_res->interval_min_ms = intervals_ms.front();
    out_res->interval_med_ms = intervals_ms[intervals_ms.size() / 2];
    out_res->interval_max_ms = intervals_ms.back();
    out_res->rtt_med_ms = rtts_ms[rtts_ms.size() / 2];

    G305Config poll_cfg{};
    g305_config_init(&poll_cfg);
    poll_cfg.force_poll = 1;
    DebounceCore dummy_core(&poll_cfg);
    dummy_core.set_enabled(false, false);
    out_res->poll_ticks_500ms = run_fallback_polling_loop(dummy_core, nullptr, 0.5);
    out_res->ok = 1;
    return 1;
}

G305_API int32_t g305_run_unit_tests(char* out_report, int32_t report_len) {
    std::string report;
    const bool ok = run_native_unit_tests_impl(report);
    if (out_report && report_len > 0) {
        copy_cstr(out_report, static_cast<size_t>(report_len), report);
    }
    return ok ? 1 : 0;
}

}  // extern "C"

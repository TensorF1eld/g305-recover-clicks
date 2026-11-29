#include <windows.h>

#include "g305_native.h"

#include <atomic>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <iostream>
#include <string>
#include <thread>

namespace {

std::atomic<bool> g_stop_requested{false};
G305Handle* g_active_engine = nullptr;

BOOL WINAPI console_ctrl_handler(DWORD ctrl_type) {
    if (ctrl_type == CTRL_C_EVENT ||
        ctrl_type == CTRL_BREAK_EVENT ||
        ctrl_type == CTRL_CLOSE_EVENT ||
        ctrl_type == CTRL_LOGOFF_EVENT ||
        ctrl_type == CTRL_SHUTDOWN_EVENT) {
        g_stop_requested.store(true);
        if (g_active_engine) {
            g305_engine_stop(g_active_engine);
        }
        return TRUE;
    }
    return FALSE;
}

void print_help() {
    std::printf(
        "G305 Native C++20 Overlapped I/O Low-Debounce Helper (ABI v%d)\n"
        "Usage: g305_native.exe [options]\n\n"
        "Options:\n"
        "  --unit-test                 Run offline C++ state-machine unit tests\n"
        "  --self-test                 Measure live overlapped 0x1803 latency and restore 0x1E00=0\n"
        "  --button <both|left|right>  Monitored mouse button(s) (default: both)\n"
        "  --hold-ms <ms>              Max tap hold window in ms (default: 140)\n"
        "  --burst-ms <ms>             Burst duration after click in ms (default: 45)\n"
        "  --pipeline-depth <1..5>     HID++ 0x1803 in-flight depth (default: 4)\n"
        "  --max-bounces-per-tap <N>   Max recovered bounces per tap, 0=unlimited (default: 1)\n"
        "  --idle-sleep-s <sec>        Pause polling after N idle seconds, 0=off (default: 45)\n"
        "  --continuous-gpio           Poll 0x1803 continuously (default)\n"
        "  --no-continuous-gpio        Only poll 0x1803 during burst windows\n"
        "  --monitor-only              Log bounces without emitting synthetic clicks\n"
        "  --verbose-gpio              Print every NRF_P0->IN switch bit transition\n"
        "  --always-bounce             Allow bounce recovery even when hold > hold-ms\n"
        "  --force-poll                Force high-res WaitableTimer polling instead of WM_INPUT\n"
        "  --lmb-pin <0..31>           Override P0 bit index for LMB\n"
        "  --rmb-pin <0..31>           Override P0 bit index for RMB\n"
        "  --dev <1..6>                HID++ receiver device index (default: 1)\n"
        "  --help                      Show this help message\n",
        g305_abi_version());
}

void drain_engine_logs(G305Handle* eng) {
    char buf[512]{};
    while (g305_engine_pop_log(eng, buf, sizeof(buf))) {
        std::printf("%s\n", buf);
    }
    std::fflush(stdout);
}

}  // namespace

int main(int argc, char** argv) {
    G305Config cfg{};
    g305_config_init(&cfg);

    bool run_unit_test = false;
    bool run_self_test = false;

    for (int i = 1; i < argc; ++i) {
        const char* arg = argv[i];
        auto need_val = [&](const char* opt) -> const char* {
            if (i + 1 >= argc) {
                std::fprintf(stderr, "Missing value for %s\n", opt);
                std::exit(2);
            }
            return argv[++i];
        };

        if (std::strcmp(arg, "--help") == 0 || std::strcmp(arg, "-h") == 0) {
            print_help();
            return 0;
        }
        if (std::strcmp(arg, "--unit-test") == 0) {
            run_unit_test = true;
        } else if (std::strcmp(arg, "--self-test") == 0) {
            run_self_test = true;
        } else if (std::strcmp(arg, "--button") == 0) {
            const char* v = need_val(arg);
            if (std::strcmp(v, "left") == 0) cfg.button_mode = 1;
            else if (std::strcmp(v, "right") == 0) cfg.button_mode = 2;
            else if (std::strcmp(v, "both") == 0) cfg.button_mode = 0;
            else {
                std::fprintf(stderr, "Invalid --button value: %s\n", v);
                return 2;
            }
        } else if (std::strcmp(arg, "--hold-ms") == 0) {
            cfg.hold_ms = std::atof(need_val(arg));
        } else if (std::strcmp(arg, "--burst-ms") == 0) {
            cfg.burst_ms = std::atof(need_val(arg));
        } else if (std::strcmp(arg, "--pipeline-depth") == 0) {
            cfg.pipeline_depth = std::atoi(need_val(arg));
        } else if (std::strcmp(arg, "--max-bounces-per-tap") == 0) {
            cfg.max_bounces_per_tap = std::atoi(need_val(arg));
        } else if (std::strcmp(arg, "--idle-sleep-s") == 0) {
            cfg.idle_sleep_s = std::atof(need_val(arg));
        } else if (std::strcmp(arg, "--continuous-gpio") == 0) {
            cfg.continuous_gpio = 1;
        } else if (std::strcmp(arg, "--no-continuous-gpio") == 0) {
            cfg.continuous_gpio = 0;
        } else if (std::strcmp(arg, "--monitor-only") == 0) {
            cfg.monitor_only = 1;
        } else if (std::strcmp(arg, "--verbose-gpio") == 0) {
            cfg.verbose_gpio = 1;
        } else if (std::strcmp(arg, "--always-bounce") == 0) {
            cfg.always_bounce = 1;
        } else if (std::strcmp(arg, "--force-poll") == 0) {
            cfg.force_poll = 1;
        } else if (std::strcmp(arg, "--lmb-pin") == 0) {
            cfg.lmb_pin = std::atoi(need_val(arg));
        } else if (std::strcmp(arg, "--rmb-pin") == 0) {
            cfg.rmb_pin = std::atoi(need_val(arg));
        } else if (std::strcmp(arg, "--dev") == 0) {
            cfg.dev_index = std::atoi(need_val(arg));
        } else {
            std::fprintf(stderr, "Unknown option: %s\n", arg);
            return 2;
        }
    }

    if (run_unit_test) {
        char report[2048]{};
        const int32_t ok = g305_run_unit_tests(report, sizeof(report));
        std::printf("%s\n", report);
        return ok ? 0 : 1;
    }

    if (run_self_test) {
        G305SelfTestResult res{};
        const int32_t ok = g305_run_self_test(cfg.dev_index, cfg.pipeline_depth, &res);
        if (!ok) {
            std::fprintf(stderr, "[SELF-TEST ERROR] %s\n", res.error_msg);
            return 1;
        }
        char batt_txt[24]{};
        if (res.battery_pct >= 0) {
            std::snprintf(batt_txt, sizeof(batt_txt), " | batt=%d%%", res.battery_pct);
        }
        uint32_t b20_15 = (res.last_p0_in >> 15) & 0x3FU;
        char bits_str[8]{};
        for (int bi = 5; bi >= 0; --bi) {
            bits_str[5 - bi] = ((b20_15 >> bi) & 1U) ? '1' : '0';
        }
        std::printf(
            "[SELF-TEST] Native Overlapped 0x1E00 unlocked & restored%s | 0x1803 NRF_P0->IN=0x%08X | "
            "bits[20:15]=0b%s | depth=%d | rx_est=%.2fms | interval (%d/%d ok): min=%.2fms "
            "median=%.2fms max=%.2fms | rtt_med=%.2fms\n",
            batt_txt, res.last_p0_in, bits_str, res.depth, res.rx_est_ms,
            res.samples_ok, res.samples_total, res.interval_min_ms,
            res.interval_med_ms, res.interval_max_ms, res.rtt_med_ms);
        std::printf(
            "[SELF-TEST] High-res polling loop ran %d ticks in 0.5s (~%d Hz). OK.\n",
            res.poll_ticks_500ms, res.poll_ticks_500ms * 2);
        return 0;
    }

    POINT pt{};
    if (!GetCursorPos(&pt)) {
        const DWORD err = GetLastError();
        std::printf(
            "[ERROR] user32.GetCursorPos failed (error %lu: ERROR_ACCESS_DENIED).\n"
            "This shell is sandboxed from Windows user32 desktop input, so it cannot read or emit clicks.\n"
            "Please run g305_app.pyw or launch g305_native.exe from your own desktop terminal.\n",
            static_cast<unsigned long>(err));
        return 1;
    }

    SetConsoleCtrlHandler(console_ctrl_handler, TRUE);
    G305Handle* eng = g305_engine_create(&cfg);
    g_active_engine = eng;
    if (!cfg.monitor_only) {
        g305_engine_set_enabled(eng, 1);
    }
    if (!g305_engine_start(eng)) {
        std::fprintf(stderr, "Failed to start native engine.\n");
        g305_engine_destroy(eng);
        return 1;
    }

    std::printf("G305 Low-Debounce [NATIVE C++ OVERLAPPED] | depth=%d | Press Enter (or type on/off/q) | Ctrl+C to quit\n",
                cfg.pipeline_depth);

    std::thread log_printer([eng]() {
        while (!g_stop_requested.load()) {
            drain_engine_logs(eng);
            Sleep(25);
        }
    });

    std::string line;
    while (!g_stop_requested.load() && std::getline(std::cin, line)) {
        while (!line.empty() && (line.back() == '\r' || line.back() == ' ' || line.back() == '\t')) {
            line.pop_back();
        }
        if (line == "q" || line == "quit" || line == "exit") {
            std::printf("[TERMINAL] Quitting...\n");
            break;
        }
        if (cfg.monitor_only) {
            std::printf("[TERMINAL] Running in --monitor-only mode (type q to quit)\n");
            continue;
        }
        if (line.empty()) {
            g305_engine_toggle_enabled(eng);
        } else if (line == "on") {
            g305_engine_set_enabled(eng, 1);
        } else if (line == "off") {
            g305_engine_set_enabled(eng, 0);
        } else {
            std::printf("[TERMINAL] Commands: Enter (toggle), on, off, q (quit)\n");
        }
    }

    g_stop_requested.store(true);
    g305_engine_stop(eng);
    if (log_printer.joinable()) {
        log_printer.join();
    }
    drain_engine_logs(eng);
    g_active_engine = nullptr;
    g305_engine_destroy(eng);
    return 0;
}

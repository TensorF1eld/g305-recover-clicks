#pragma once

#include <stdint.h>

#ifdef _WIN32
  #ifdef G305_NATIVE_EXPORTS
    #define G305_API __declspec(dllexport)
  #else
    #define G305_API __declspec(dllimport)
  #endif
#else
  #define G305_API
#endif

#define G305_ABI_VERSION 1

#ifdef __cplusplus
extern "C" {
#endif

typedef struct G305Handle G305Handle;

typedef struct G305Config {
    uint32_t struct_size;
    int32_t button_mode;          /* 0 = both, 1 = left, 2 = right */
    double hold_ms;
    double burst_ms;
    int32_t pipeline_depth;       /* 1..5 */
    int32_t max_bounces_per_tap;  /* 0 = unlimited, >= 1 = cap */
    int32_t continuous_gpio;      /* bool */
    int32_t _pad0;
    double idle_sleep_s;          /* 0 = off */
    int32_t monitor_only;         /* bool */
    int32_t always_bounce;        /* bool */
    int32_t verbose_gpio;         /* bool */
    int32_t force_poll;           /* bool */
    int32_t dev_index;            /* 1..6 live HID++, <=0 offline test mode */
    int32_t lmb_pin;              /* -1 = default 15 */
    int32_t rmb_pin;              /* -1 = default 16 */
    int32_t _reserved;
} G305Config;

typedef struct G305Snapshot {
    uint32_t struct_size;
    int32_t enabled;
    int32_t monitor_only;
    int32_t rate_hz;              /* -1 if unknown */
    int32_t battery_pct;          /* -1 if unknown */
    int32_t phys_cps;
    int32_t eff_cps;
    int32_t bounce_count;
    int32_t lmb_pin;              /* -1 if unset */
    int32_t lmb_confirmed;
    int32_t lmb_active;
    int32_t rmb_pin;              /* -1 if unset */
    int32_t rmb_confirmed;
    int32_t rmb_active;
    double rx_est_ms;             /* -1.0 if uncalibrated */
    char conn_state[32];
    char conn_detail[128];
} G305Snapshot;

typedef struct G305SelfTestResult {
    uint32_t struct_size;
    int32_t ok;
    uint32_t last_p0_in;
    int32_t battery_pct;          /* -1 if unknown */
    int32_t rate_hz;              /* -1 if unknown */
    int32_t samples_ok;
    int32_t samples_total;
    int32_t depth;
    double rx_est_ms;
    double interval_min_ms;
    double interval_med_ms;
    double interval_max_ms;
    double rtt_med_ms;
    int32_t poll_ticks_500ms;
    int32_t _pad0;
    char error_msg[256];
} G305SelfTestResult;

static inline void g305_config_init(G305Config* cfg) {
    if (!cfg) return;
    cfg->struct_size = (uint32_t)sizeof(G305Config);
    cfg->button_mode = 0;
    cfg->hold_ms = 140.0;
    cfg->burst_ms = 45.0;
    cfg->pipeline_depth = 4;
    cfg->max_bounces_per_tap = 1;
    cfg->continuous_gpio = 1;
    cfg->_pad0 = 0;
    cfg->idle_sleep_s = 45.0;
    cfg->monitor_only = 0;
    cfg->always_bounce = 0;
    cfg->verbose_gpio = 0;
    cfg->force_poll = 0;
    cfg->dev_index = 1;
    cfg->lmb_pin = -1;
    cfg->rmb_pin = -1;
    cfg->_reserved = 0;
}

G305_API int32_t g305_abi_version(void);

G305_API G305Handle* g305_engine_create(const G305Config* cfg);
G305_API void g305_engine_destroy(G305Handle* h);

G305_API int32_t g305_engine_start(G305Handle* h);
G305_API void g305_engine_stop(G305Handle* h);

G305_API int32_t g305_engine_set_config(G305Handle* h, const G305Config* cfg, int32_t log_change);
G305_API int32_t g305_engine_set_enabled(G305Handle* h, int32_t enabled);
G305_API int32_t g305_engine_toggle_enabled(G305Handle* h);
G305_API void g305_engine_reset_counters(G305Handle* h);

G305_API int32_t g305_engine_get_snapshot(G305Handle* h, G305Snapshot* out_snap);
G305_API int32_t g305_engine_pop_log(G305Handle* h, char* out_buf, int32_t buf_len);
G305_API void g305_engine_push_log(G305Handle* h, const char* msg);

G305_API int32_t g305_run_self_test(
    int32_t dev_index,
    int32_t pipeline_depth,
    G305SelfTestResult* out_res
);

G305_API int32_t g305_run_unit_tests(char* out_report, int32_t report_len);

#ifdef __cplusplus
}
#endif

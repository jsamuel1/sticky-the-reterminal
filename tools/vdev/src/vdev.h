// vdev.h — internal contract between the harness files (never seen by firmware).
#pragma once

#include <cstdint>
#include <functional>
#include <map>
#include <string>
#include <vector>

#include "vdev_idf.h"

struct cJSON;

namespace vdev {

// Allocations made inside a HostScope belong to the harness and stay out of
// the firmware allocation telemetry (mem.cpp).
struct HostScope {
    HostScope();
    ~HostScope();
    int saved;
};
// The reverse: harness code calling back into the firmware.
struct FirmwareScope {
    FirmwareScope();
    ~FirmwareScope();
    int saved;
};

// Thrown when a command, which is not a task, would have to wait for one.
struct Busy {};

// ---- clock + scheduler (sched.cpp) ------------------------------------------
int64_t now_us();
bool in_task();
const char *task_name();
void sleep_us(int64_t us);                     // block the calling task
void at(int64_t when_us, std::function<void()> fn);  // run in ISR context
void start_app(void (*app_main)());
// Run until virtual `until_us` or until `stop` says so. Host wall time spent
// inside firmware tasks is accumulated in cpu_ns().
void run_until(int64_t until_us, const std::function<bool()> &stop);
int64_t cpu_ns();                              // host CPU in firmware code
int64_t model_ns();                            // host CPU in the virtual parts
void model_clock(bool start);                  // mem.cpp: scope boundaries
void tasks_json(cJSON *arr);
[[noreturn]] void halt_task();                 // park forever (after a reset)
bool halted();

// ---- memory telemetry (mem.cpp) ---------------------------------------------
struct MemStats {
    uint64_t live, live_blocks, peak, total_allocs, total_bytes, failed;
    uint64_t live_spiram, peak_spiram;
};
MemStats mem_stats();
void mem_reset_peak();
void mem_enter_firmware(int depth);            // 0 = firmware code is running
int mem_depth();

// ---- events to the driver (main.cpp) ----------------------------------------
cJSON *event(const char *type);                // {"event":type,"t_us":now}
void emit(cJSON *ev);                          // sends and frees
void flush();
cJSON *call(cJSON *request);                   // blocking question to the driver

// ---- scenario inputs --------------------------------------------------------
double input(const char *key);                 // aborts on an unknown key
void set_input(const std::string &key, double v);
// Fault table: skip `after` uses, then fail `count` of them (-1 = until cleared).
extern bool g_faults_armed;
bool take_fault(const char *name);
void set_fault(const std::string &name, int count, int after);  // "*", 0 = clear all

// ---- chips ------------------------------------------------------------------
struct I2cChip {
    const char *name;
    virtual ~I2cChip() = default;
    virtual bool powered() { return true; }
    // One bus transaction: write phase, then an optional read phase.
    virtual void xfer(const uint8_t *w, size_t wn, uint8_t *r, size_t rn) = 0;
};
void i2c_attach(int port, int sda, int scl, uint8_t addr, I2cChip *chip);
bool i2c_has(const std::string &chip);
void i2c_stats(cJSON *obj);
void board_chips();                            // boards.cpp: attach this board's parts
// Glass coordinates. `cut`: the finger is gone without having been lifted. One that
// lands while the driver is not done with the last waits for that (chips.cpp).
// `seen`: the picture() a landing finger was aimed at, empty for the one there now.
// A press that reaches the driver late, on another card, is dropped ("touch_dropped").
void touch(bool down, int x, int y, bool cut, const std::string &seen);
// What a touch is aimed at: "<commit>/<rotation>/<lock>/<card id>".
std::string picture();
// The same for what the glass shows. "~" in front: these pixels are not that card's.
// The firmware is still drawing another one, or gave up on it half-way, and until it
// commits, a touch would act on the card named here: one made on these does nothing.
std::string shown();
void pmu_key(bool long_press);

int pin(int gpio);                             // level the outside world sees
void drive(int gpio, int level);               // the outside world drives an input

struct Glass {
    int w = 0, h = 0;
    std::vector<uint8_t> rgb;                  // what an eye would see, unlit = dark
    uint32_t full = 0, partial = 0, gray = 0;  // e-ink refreshes, by waveform
    uint32_t transfers = 0;                    // colour-panel strips
    uint64_t bytes = 0;
    int brightness = -1;                       // 0..100, -1 = no backlight/emission
    bool on = false;
};
Glass &glass();
bool glass_between();                          // see shown()
void glass_watch(bool on);                     // emit "glass" events when pixels change
void glass_spi(int dc, const uint8_t *d, size_t n);  // SSD1677 byte stream
void glass_reset_pin(int level);
std::vector<uint8_t> glass_rgb();              // with brightness/on applied
bool glass_save(const char *path);
bool glass_load(const char *path);

void audio_json(cJSON *obj);
bool mic_load(const std::string &path, bool loop);
void mic_clear();                              // no fixture: silence
void mic_host(bool on);                        // the host microphone, opt-in
bool mic_push(const int16_t *s, size_t n);     // false while it is off
std::vector<int16_t> speaker(bool clear);      // what the amplifier has played
bool pa_on();
void pa_changed();                             // the amplifier pin may have moved

void wifi_networks(const cJSON *arr);
void wifi_set_link(bool up);
cJSON *portal(const std::string &method, const std::string &uri, const std::string &body);

extern int64_t g_slept_us;                     // time in deep sleep before this boot
double clock_now();                            // the firmware's time()
void clock_set(double epoch);
std::string unbase64(const std::string &s);
const std::string &state_dir();
void state_save();
void state_load();
void reset(const char *reason, cJSON *extra);  // emits, saves, exits the process
extern esp_reset_reason_t g_reset_reason;
extern esp_sleep_wakeup_cause_t g_wake_cause;
extern uint64_t g_ext1_status;
void nvs_load();

}  // namespace vdev

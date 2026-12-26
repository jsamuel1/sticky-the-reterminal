// main.cpp — the control protocol: one JSON object per line on stdin/stdout.
//
// The driver (tools/vdev/vdev.py) sends {"cmd":...} and reads events until the
// line that carries "ok". While a command runs, the device may ask the driver a
// question ({"event":"http",...}); the driver must answer it before anything
// else. The firmware's own stdout goes out as "console" events, so the
// protocol stream stays clean.
#include <fcntl.h>
#include <malloc.h>
#include <unistd.h>

#include <algorithm>

#include <sys/resource.h>

#include "cJSON.h"
#include "lcd_palette.h"
#include "pin_config.h"
#include "tiny/board_caps.h"
#include "tiny/tiny_display.h"
#include "tiny/tiny_lock.h"
#include "tiny/tiny_version.h"
#include "vdev.h"

using vdev::HostScope;

extern "C" void app_main(void);

namespace {
FILE *g_in = nullptr, *g_out = nullptr;
std::string g_state;
std::string g_match, g_console_in, g_console_out;
bool g_hit = false;
esp_log_level_t g_level = ESP_LOG_INFO;
std::map<std::string, esp_log_level_t> g_tag_level;
// A misspelt fault would make its test pass for nothing, so names are checked.
const char *const kFaults[] = {
    "adc", "adc_cali", "alloc", "codec_cfg", "epd_busy_stuck", "http_init", "i2c_nack",
    "i2c_timeout", "i2s_enable", "i2s_init", "i2s_new", "i2s_read_stall",
    "i2s_read_timeout", "i2s_write_stall", "i2s_write_timeout", "lcd_draw", "lcd_init",
    "lcd_io", "lcd_panel", "lcd_param", "lcd_stall", "led_init", "led_tx", "ledc",
    "nvs_init", "nvs_read", "nvs_write", "queue_create", "sd_data", "sd_io", "sd_no_fat",
    "sd_timeout", "sht40_crc", "spi_init", "spi_tx", "task_create", "timer_create",
    "touch_garbage", "wifi_init", "wifi_scan"};
struct Fault { int count, after; };
std::map<std::string, Fault> g_faults;

// Scenario inputs. None of these is a measurement: they are what the outside
// world and the parts around the chip are told to be.
std::map<std::string, double, std::less<>> g_inputs = {
    {"battery_percent", 80}, {"battery_mv", 3950}, {"battery_ma", -45},
    {"battery_present", 1}, {"battery_noise_mv", 4}, {"usb_present", 0},
    {"temperature_c", 22.5}, {"humidity_percent", 45},
    {"accel_x_g", 0}, {"accel_y_g", 0},
#if defined(CONFIG_TINY_BOARD_AMOLED18)
    {"accel_z_g", -1},   // face up on this board's mounting
#else
    {"accel_z_g", 1},
#endif
    {"gyro_x_dps", 0}, {"gyro_y_dps", 0}, {"gyro_z_dps", 0},
    // 2026-10-24 12:34:56Z: the clock chip, and the true time SNTP serves.
    {"rtc_epoch", 1792845296}, {"rtc_valid", 1}, {"world_epoch", 1792845296},
    // BUSY durations: nominal figures from the firmware's own comments, for
    // ordering and timeout behaviour. Not a refresh-time measurement.
    {"epd_full_ms", 2000}, {"epd_partial_ms", 400}, {"epd_gray_ms", 2000},
    {"heap_internal_free", 150000}, {"heap_psram_free", 6000000}, {"alloc_fault_min", 0},
    {"sd_present", 0}, {"sd_total_mb", 1000}, {"sd_free_mb", 900},
    {"wifi_join_ms", 1200}, {"sntp_ms", 300}, {"sntp_ok", 1}, {"seed", 1},
};

void apply_input_pins() {
#if defined(PIN_SD_DETECT)
    vdev::drive(PIN_SD_DETECT, g_inputs.find("sd_present")->second != 0 ? 0 : 1);
#endif
#if defined(PIN_EXTERNAL_POWER)
    vdev::drive(PIN_EXTERNAL_POWER, g_inputs.find("usb_present")->second != 0 ? 1 : 0);
#endif
}

std::string jstr(const cJSON *o, const char *k) { const cJSON *v = cJSON_GetObjectItem(o, k); return cJSON_IsString(v) ? v->valuestring : ""; }
double jnum(const cJSON *o, const char *k, double d) { const cJSON *v = cJSON_GetObjectItem(o, k); return cJSON_IsNumber(v) ? v->valuedouble : d; }
bool jbool(const cJSON *o, const char *k, bool d) { const cJSON *v = cJSON_GetObjectItem(o, k); return v ? cJSON_IsTrue(v) : d; }

void write_line(cJSON *o) {
    char *s = cJSON_PrintUnformatted(o);
    if (!g_match.empty() && strstr(s, g_match.c_str())) g_hit = true;
    fputs(s, g_out);
    fputc('\n', g_out);
    free(s);
    cJSON_Delete(o);
}
cJSON *read_line() {
    static char *line = nullptr;
    static size_t cap = 0;
    fflush(g_out);
    if (getline(&line, &cap, g_in) <= 0) _exit(0);  // the driver is gone
    return cJSON_Parse(line);
}
void console_out(const char *s, size_t n) {
    for (size_t i = 0; i < n; ++i) {
        if (s[i] != '\n') { g_console_out.push_back(s[i]); continue; }
        cJSON *e = vdev::event("console");
        cJSON_AddStringToObject(e, "text", g_console_out.c_str());
        g_console_out.clear();
        vdev::emit(e);
    }
}

cJSON *telemetry() {
    cJSON *o = cJSON_CreateObject();
    cJSON_AddStringToObject(o, "provenance",
        "host process: 64-bit build, host CPU, host heap. Not ESP32-S3 CPU, heap, PSRAM or panel timing.");
    cJSON_AddNumberToObject(o, "virtual_us", (double)vdev::now_us());
    cJSON_AddNumberToObject(o, "host_firmware_cpu_us", vdev::cpu_ns() / 1000.0);
    cJSON_AddNumberToObject(o, "host_model_cpu_us", vdev::model_ns() / 1000.0);
    rusage ru;
    getrusage(RUSAGE_SELF, &ru);
    cJSON_AddNumberToObject(o, "host_rss_peak_kb", (double)ru.ru_maxrss);
    // Harness and firmware together: host_heap below leaves the harness out.
    const struct mallinfo2 all = mallinfo2();
    cJSON_AddNumberToObject(o, "host_process_heap_bytes", (double)(all.uordblks + all.hblkhd));
    const vdev::MemStats m = vdev::mem_stats();
    cJSON *h = cJSON_AddObjectToObject(o, "host_heap");
    cJSON_AddNumberToObject(h, "live_bytes", (double)m.live);
    cJSON_AddNumberToObject(h, "live_blocks", (double)m.live_blocks);
    cJSON_AddNumberToObject(h, "peak_bytes", (double)m.peak);
    cJSON_AddNumberToObject(h, "live_spiram_requests", (double)m.live_spiram);
    cJSON_AddNumberToObject(h, "peak_spiram_requests", (double)m.peak_spiram);
    cJSON_AddNumberToObject(h, "allocations", (double)m.total_allocs);
    cJSON_AddNumberToObject(h, "allocated_bytes", (double)m.total_bytes);
    cJSON_AddNumberToObject(h, "refused_by_fault", (double)m.failed);
    vdev::tasks_json(cJSON_AddArrayToObject(o, "tasks"));
    const vdev::Glass &g = vdev::glass();
    cJSON *p = cJSON_AddObjectToObject(o, "panel");
    cJSON_AddNumberToObject(p, "full_refreshes", g.full);
    cJSON_AddNumberToObject(p, "partial_refreshes", g.partial);
    cJSON_AddNumberToObject(p, "gray_refreshes", g.gray);
    cJSON_AddNumberToObject(p, "strips", g.transfers);
    cJSON_AddNumberToObject(p, "bytes", (double)g.bytes);
    cJSON_AddNumberToObject(p, "brightness", g.brightness);
    cJSON_AddBoolToObject(p, "on", g.on);
    vdev::audio_json(cJSON_AddObjectToObject(o, "audio"));
    vdev::i2c_stats(cJSON_AddObjectToObject(o, "i2c"));
    return o;
}

std::vector<uint8_t> canvas_rgb() {
    std::vector<uint8_t> out;
    uint8_t *idx = nullptr;
    size_t n = 0;
    bool accents = false;
    if (tiny_display_snapshot_index8(&idx, &n, &accents) != ESP_OK) return out;
    const tiny_board_caps_t *c = tiny_board_caps();
    for (size_t i = 0; i < n; ++i) {
        lcd_palette::Rgb k = lcd_palette::gray((uint8_t)((idx[i] & 3) * 0x55));
        if (c->color) {
            k = lcd_palette::color(c->dark_theme ? lcd_palette::Theme::Dark : lcd_palette::Theme::Light, idx[i] >> 2, idx[i] & 3);
            // RGB565 is what the wire carries.
            k.r = (uint8_t)((k.r >> 3) * 255 / 31); k.g = (uint8_t)((k.g >> 2) * 255 / 63); k.b = (uint8_t)((k.b >> 3) * 255 / 31);
        }
        out.push_back(k.r); out.push_back(k.g); out.push_back(k.b);
    }
    free(idx);
    return out;
}

cJSON *state() {
    cJSON *o = cJSON_CreateObject();
    cJSON_AddStringToObject(o, "card_id", tiny_display_current_card_id());
    cJSON_AddNumberToObject(o, "rotation", tiny_display_rotation());
    cJSON_AddBoolToObject(o, "locked", tiny_lock_is_locked());
    cJSON *rs = cJSON_AddArrayToObject(o, "regions");
    static tiny_button_region_t regs[48];
    const int n = tiny_display_button_regions(regs, 48);
    for (int i = 0; i < n; ++i) {
        cJSON *r = cJSON_CreateObject();
        cJSON_AddStringToObject(r, "id", regs[i].id);
        cJSON_AddStringToObject(r, "label", regs[i].label);
        cJSON_AddNumberToObject(r, "x", regs[i].x);
        cJSON_AddNumberToObject(r, "y", regs[i].y);
        cJSON_AddNumberToObject(r, "w", regs[i].w);
        cJSON_AddNumberToObject(r, "h", regs[i].h);
        cJSON_AddItemToArray(rs, r);
    }
    cJSON *in = cJSON_AddObjectToObject(o, "inputs");
    for (auto &kv : g_inputs) cJSON_AddNumberToObject(in, kv.first.c_str(), kv.second);
    cJSON *f = cJSON_AddArrayToObject(o, "faults");
    for (auto &kv : g_faults) cJSON_AddItemToArray(f, cJSON_CreateString(kv.first.c_str()));
    return o;
}

void add_caps(cJSON *e) {
    const tiny_board_caps_t *c = tiny_board_caps();
    cJSON_AddStringToObject(e, "board", c->id);
    cJSON_AddStringToObject(e, "name", c->name);
    cJSON_AddStringToObject(e, "fw", TINY_FW_VERSION);
    cJSON_AddNumberToObject(e, "grammar", TINY_GRAMMAR_VERSION);
    cJSON_AddNumberToObject(e, "width", vdev::glass().w);
    cJSON_AddNumberToObject(e, "height", vdev::glass().h);
    cJSON *k = cJSON_AddObjectToObject(e, "caps");
#define C(f) cJSON_AddBoolToObject(k, #f, c->f)
    C(eink); C(panel); C(color); C(dark_theme); C(brightness); C(touch); C(mic); C(buzzer); C(speaker);
    C(battery_gauge); C(battery_voltage); C(rtc); C(imu); C(env); C(sd); C(power_latch); C(page_buttons); C(ota);
#undef C
    cJSON *b = cJSON_AddObjectToObject(e, "buttons");
    cJSON_AddNumberToObject(b, "ok", PIN_BTN_OK);
    if (PIN_BTN_UP >= 0) cJSON_AddNumberToObject(b, "up", PIN_BTN_UP);
    if (PIN_BTN_DOWN >= 0) cJSON_AddNumberToObject(b, "down", PIN_BTN_DOWN);
#if defined(HAL_PMU_AXP2101)
    cJSON_AddBoolToObject(b, "pwr", true);
#endif
}

bool write_file(const std::string &path, const void *data, size_t n) {
    FILE *f = fopen(path.c_str(), "wb");
    if (!f) return false;
    const bool ok = !n || fwrite(data, 1, n, f) == n;
    return fclose(f) == 0 && ok;
}

// Returns an error text, or empty. `r` collects extra reply fields.
std::string handle(const std::string &cmd, const cJSON *c, cJSON *r) {
    if (cmd == "run") {
        g_match = jstr(c, "until");
        g_hit = false;
        vdev::run_until(vdev::now_us() + (int64_t)(jnum(c, "ms", 0) * 1000), [] { return g_hit; });
        cJSON_AddBoolToObject(r, "hit", g_hit);
        g_match.clear();
    } else if (cmd == "set") {
        const cJSON *v;
        cJSON_ArrayForEach(v, cJSON_GetObjectItem(c, "inputs")) {
            if (!g_inputs.count(v->string) || !cJSON_IsNumber(v)) return std::string("unknown input ") + v->string;
            g_inputs[v->string] = v->valuedouble;
        }
        apply_input_pins();
    } else if (cmd == "fault") {
        const std::string n = jstr(c, "name"), kind = n.substr(0, n.find(':'));
        bool known = n == "*" && jnum(c, "count", 1) == 0;
        for (const char *k : kFaults) known |= n == k;
        if (kind != n && (kind == "i2c_nack" || kind == "i2c_timeout")) known = vdev::i2c_has(n.substr(kind.size() + 1));
        if (!known) return "unknown fault " + n;
        vdev::set_fault(n, (int)jnum(c, "count", 1), (int)jnum(c, "after", 0));
    } else if (cmd == "gpio") {
        vdev::drive((int)jnum(c, "pin", -1), (int)jnum(c, "level", 1));
    } else if (cmd == "touch") {
        if (!tiny_board_caps()->touch) return "this board has no touch";
        const int x = (int)jnum(c, "x", 0), y = (int)jnum(c, "y", 0);
        if (x < 0 || y < 0 || x >= vdev::glass().w || y >= vdev::glass().h) return "touch off the glass";
        const std::string seen = jstr(c, "picture");
        if (!seen.empty() && std::count(seen.begin(), seen.end(), '/') < 3) return "not a picture: " + seen;
        vdev::touch(jbool(c, "down", false), x, y, jbool(c, "cut", false), seen);
    } else if (cmd == "pmu_key") {
#if defined(HAL_PMU_AXP2101)
        vdev::pmu_key(jbool(c, "long", false));
#else
        return "this board has no PMU key";
#endif
    } else if (cmd == "wifi") {
        if (const cJSON *n = cJSON_GetObjectItem(c, "networks")) vdev::wifi_networks(n);
        if (cJSON_GetObjectItem(c, "link")) vdev::wifi_set_link(jbool(c, "link", true));
    } else if (cmd == "frame") {
        // lit (default): what an eye sees. panel: controller RAM, whatever the
        // backlight does. canvas: what the renderer drew, in panel colours.
        const std::string from = jstr(c, "source");
        const std::vector<uint8_t> px = from == "canvas" ? canvas_rgb()
                                        : from == "panel" ? vdev::glass().rgb : vdev::glass_rgb();
        if (px.empty()) return "nothing rendered yet";
        uint32_t h = 2166136261u;
        for (uint8_t b : px) h = (h ^ b) * 16777619u;
        char hex[9];
        snprintf(hex, sizeof hex, "%08x", h);
        cJSON_AddNumberToObject(r, "w", vdev::glass().w);
        cJSON_AddNumberToObject(r, "h", vdev::glass().h);
        cJSON_AddStringToObject(r, "fnv1a", hex);
        cJSON_AddStringToObject(r, "picture", vdev::picture().c_str());
        if (const std::string p = jstr(c, "path"); !p.empty()) {
            if (!write_file(p, px.data(), px.size())) return "cannot write " + p;
        }
    } else if (cmd == "mic") {
        const std::string p = jstr(c, "path"), live = jstr(c, "pcm_b64");
        if (cJSON_GetObjectItem(c, "host")) {
            vdev::mic_host(jbool(c, "host", false));
        } else if (!live.empty()) {
            const std::string d = vdev::unbase64(live);
            if (!vdev::mic_push((const int16_t *)d.data(), d.size() / 2)) return "the host microphone is off";
        } else if (p.empty()) {
            vdev::mic_clear();
        } else if (!vdev::mic_load(p, jbool(c, "loop", false))) {
            return "not a 16 kHz 16-bit WAV: " + p;
        }
    } else if (cmd == "speaker") {
        const std::vector<int16_t> s = vdev::speaker(jbool(c, "clear", false));
        cJSON_AddNumberToObject(r, "samples", (double)s.size());
        cJSON_AddNumberToObject(r, "rate", 16000);
        if (const std::string p = jstr(c, "path"); !p.empty()) {
            if (!write_file(p, s.data(), s.size() * sizeof s[0])) return "cannot write " + p;
        }
    } else if (cmd == "console") {
        g_console_in += jstr(c, "line") + "\n";
    } else if (cmd == "portal") {
        cJSON *a = vdev::portal(jstr(c, "method"), jstr(c, "uri"), jstr(c, "body"));
        if (!a) return "no portal route";
        cJSON_AddItemToObject(r, "response", a);
    } else if (cmd == "log") {
        g_level = (esp_log_level_t)(int)jnum(c, "level", ESP_LOG_INFO);
    } else if (cmd == "telemetry") {
        cJSON_AddItemToObject(r, "telemetry", telemetry());
        if (jbool(c, "reset_peak", false)) vdev::mem_reset_peak();
    } else if (cmd == "state") {
        cJSON_AddItemToObject(r, "state", state());
    } else if (cmd == "save") {
        vdev::state_save();
        cJSON_AddNumberToObject(r, "rtc_epoch", vdev::input("rtc_epoch"));
        cJSON_AddNumberToObject(r, "rtc_valid", vdev::input("rtc_valid"));
    } else if (cmd == "watch_glass") {
        vdev::glass_watch(jbool(c, "on", true));
    } else {
        return "unknown command " + cmd;
    }
    return "";
}
}  // namespace

namespace vdev {
bool g_faults_armed = false;
const std::string &state_dir() { return g_state; }
double input(const char *k) {
    auto i = g_inputs.find(std::string_view(k));
    if (i == g_inputs.end()) { fprintf(stderr, "vdev: unknown input %s\n", k); abort(); }
    return i->second;
}
void set_input(const std::string &k, double v) { g_inputs[k] = v; }
bool take_fault(const char *n) {
    if (!g_faults_armed) return false;
    HostScope hs;
    auto i = g_faults.find(n);
    if (i == g_faults.end()) return false;
    if (i->second.after > 0) { --i->second.after; return false; }
    if (i->second.count > 0 && --i->second.count == 0) g_faults.erase(i);
    g_faults_armed = !g_faults.empty();
    return true;
}
void set_fault(const std::string &n, int count, int after) {
    if (count) g_faults[n] = {count, after}; else if (n == "*") g_faults.clear(); else g_faults.erase(n);
    g_faults_armed = !g_faults.empty();
}
cJSON *event(const char *type) {
    cJSON *o = cJSON_CreateObject();
    cJSON_AddStringToObject(o, "event", type);
    cJSON_AddNumberToObject(o, "t_us", (double)now_us());
    return o;
}
void emit(cJSON *e) { write_line(e); if (!in_task()) fflush(g_out); }
void flush() { fflush(g_out); }
cJSON *call(cJSON *q) {
    write_line(q);
    cJSON *a = read_line();
    if (!a) { fprintf(stderr, "vdev: driver sent no JSON answer\n"); abort(); }
    return a;
}
}  // namespace vdev

extern "C" {
void vdev_log(esp_log_level_t level, const char *tag, const char *fmt, ...) {
    HostScope hs;
    if (level > g_level) return;
    auto i = g_tag_level.find(tag);
    if (i != g_tag_level.end() && level > i->second) return;
    char buf[2048];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(buf, sizeof buf, fmt, ap);
    va_end(ap);
    static const char kL[] = "-EWIDV";
    const char l[2] = {kL[level], 0};
    cJSON *e = vdev::event("log");
    cJSON_AddStringToObject(e, "level", l);
    cJSON_AddStringToObject(e, "tag", tag);
    cJSON_AddStringToObject(e, "msg", buf);
    vdev::emit(e);
}
void esp_log_level_set(const char *tag, esp_log_level_t l) { HostScope hs; g_tag_level[tag] = l; }
esp_log_level_t esp_log_level_get(const char *tag) { HostScope hs; auto i = g_tag_level.find(tag); return i == g_tag_level.end() ? g_level : i->second; }

// idf/console.h routes the firmware's stdio here.
int vdev_printf(const char *fmt, ...) {
    HostScope hs;
    char buf[4096];
    va_list ap;
    va_start(ap, fmt);
    const int n = vsnprintf(buf, sizeof buf, fmt, ap);
    va_end(ap);
    console_out(buf, (size_t)std::min<int>(n, sizeof buf - 1));
    return n;
}
int vdev_getchar(void) {
    HostScope hs;
    if (g_console_in.empty()) return EOF;
    const char c = g_console_in[0];
    g_console_in.erase(0, 1);
    return (unsigned char)c;
}
}

int main(int argc, char **argv) {
    g_in = stdin;
    g_out = fdopen(dup(1), "w");
    dup2(2, 1);  // anything that still prints goes to stderr
    std::string reset = "poweron", wake = "none";
    for (int i = 1; i + 1 < argc; i += 2) {
        const std::string k = argv[i], v = argv[i + 1];
        if (k == "--state") g_state = v;
        else if (k == "--reset") reset = v;
        else if (k == "--wake") wake = v;
        else if (k == "--ext1") vdev::g_ext1_status = strtoull(v.c_str(), nullptr, 0);
        else if (k == "--slept-us") vdev::g_slept_us = strtoll(v.c_str(), nullptr, 0);
        else { fprintf(stderr, "unknown option %s\n", k.c_str()); return 2; }
    }
    if (g_state.empty()) { fprintf(stderr, "usage: %s --state DIR [--reset R] [--wake W]\n", argv[0]); return 2; }
    vdev::g_reset_reason = reset == "sw" ? ESP_RST_SW : reset == "panic" ? ESP_RST_PANIC
                         : reset == "deepsleep" ? ESP_RST_DEEPSLEEP : ESP_RST_POWERON;
    vdev::g_wake_cause = wake == "ext1" ? ESP_SLEEP_WAKEUP_EXT1 : wake == "timer" ? ESP_SLEEP_WAKEUP_TIMER : ESP_SLEEP_WAKEUP_UNDEFINED;
    vdev::nvs_load();
    vdev::state_load();
    vdev::board_chips();
    apply_input_pins();
    cJSON *e = vdev::event("boot");
    cJSON_AddStringToObject(e, "reset", reset.c_str());
    add_caps(e);
    vdev::emit(e);
    vdev::start_app(app_main);
    for (;;) {
        cJSON *c = read_line();
        cJSON *r = cJSON_CreateObject();
        if (!c) {
            cJSON_AddBoolToObject(r, "ok", false);
            cJSON_AddStringToObject(r, "error", "not JSON");
        } else {
            const std::string cmd = jstr(c, "cmd");
            if (cmd == "quit") { vdev::state_save(); cJSON_AddBoolToObject(r, "ok", true); write_line(r); fflush(g_out); _exit(0); }
            std::string err;
            try {
                err = handle(cmd, c, r);
            } catch (const vdev::Busy &) {
                err = "busy";
            }
            cJSON_AddBoolToObject(r, "ok", err.empty());
            if (!err.empty()) cJSON_AddStringToObject(r, "error", err.c_str());
            cJSON_AddNumberToObject(r, "t_us", (double)vdev::now_us());
        }
        write_line(r);
        cJSON_Delete(c);
    }
}

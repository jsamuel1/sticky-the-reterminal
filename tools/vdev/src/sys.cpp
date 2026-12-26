// sys.cpp — resets, clock, NVS, microSD, OTA slots, RNG and small ROM helpers.
//
// Persistent state lives in the state directory the driver passes: nvs.tsv,
// rtc.bin (RTC memory), glass.bin (e-ink keeps its picture) and sd/ (the
// card). Two virtual devices never share a directory, and no real device's
// identity is ever read.
#include <dirent.h>
#include <errno.h>
#include <sys/stat.h>
#include <unistd.h>

#include <algorithm>

#include "cJSON.h"
#include "pin_config.h"
#include "vdev.h"

using vdev::HostScope;

extern "C" {
extern uint8_t __start_vdev_rtc_data[] __attribute__((weak));
extern uint8_t __stop_vdev_rtc_data[] __attribute__((weak));
extern uint8_t __start_vdev_rtc_noinit[] __attribute__((weak));
extern uint8_t __stop_vdev_rtc_noinit[] __attribute__((weak));
FILE *__real_fopen(const char *, const char *);
DIR *__real_opendir(const char *);
int __real_mkdir(const char *, mode_t);
int __real_unlink(const char *);
int __real_rename(const char *, const char *);
int __real_stat(const char *, struct stat *);
}

// ---- wall clock ---------------------------------------------------------------
namespace {
double g_epoch = 0;  // system time at virtual 0; the chip starts in 1970
uint64_t g_wake_mask = 0, g_wake_timer = 0;
bool g_mounted = false;
std::string sd_path(const char *p) { return vdev::state_dir() + "/sd" + (p + 7); }
bool on_sd(const char *p) { return !strncmp(p, "/sdcard", 7); }
bool sd_live() {
    return g_mounted && vdev::input("sd_present") != 0;
}
}  // namespace

namespace vdev {
esp_reset_reason_t g_reset_reason = ESP_RST_POWERON;
esp_sleep_wakeup_cause_t g_wake_cause = ESP_SLEEP_WAKEUP_UNDEFINED;
uint64_t g_ext1_status = 0;
int64_t g_slept_us = 0;

double clock_now() { return g_epoch + now_us() / 1e6; }
void clock_set(double epoch) { g_epoch = epoch - now_us() / 1e6; }

void state_save() {
    HostScope hs;
    FILE *f = __real_fopen((state_dir() + "/rtc.bin").c_str(), "wb");
    if (f) {
        const double now = clock_now();
        fwrite(&now, 1, sizeof now, f);
        const size_t a = (size_t)(__stop_vdev_rtc_data - __start_vdev_rtc_data);
        const size_t b = (size_t)(__stop_vdev_rtc_noinit - __start_vdev_rtc_noinit);
        if (a) fwrite(__start_vdev_rtc_data, 1, a, f);
        if (b) fwrite(__start_vdev_rtc_noinit, 1, b, f);
        fclose(f);
    }
    glass_save((state_dir() + "/glass.bin").c_str());
}
void state_load() {
    HostScope hs;
    const size_t a = (size_t)(__stop_vdev_rtc_data - __start_vdev_rtc_data);
    const size_t b = (size_t)(__stop_vdev_rtc_noinit - __start_vdev_rtc_noinit);
    FILE *f = g_reset_reason == ESP_RST_POWERON ? nullptr
              : __real_fopen((state_dir() + "/rtc.bin").c_str(), "rb");
    if (f) {
        std::vector<uint8_t> d(sizeof(double) + a + b);
        if (fread(d.data(), 1, d.size(), f) == d.size()) {
            double now;
            memcpy(&now, d.data(), sizeof now);
            clock_set(now + g_slept_us / 1e6);  // the RTC timer runs in deep sleep
            // RTC_DATA is reloaded from flash on everything but a deep-sleep wake.
            if (a && g_reset_reason == ESP_RST_DEEPSLEEP) memcpy(__start_vdev_rtc_data, &d[sizeof now], a);
            if (b) memcpy(__start_vdev_rtc_noinit, &d[sizeof now + a], b);
        }
        fclose(f);
    } else if (b) {
        memset(__start_vdev_rtc_noinit, 0xA5, b);  // power-on: undefined contents
    }
    glass();
#if defined(CONFIG_TINY_BOARD_RETERMINAL)
    glass_load((state_dir() + "/glass.bin").c_str());
#endif
}
void reset(const char *reason, cJSON *extra) {
    HostScope hs;
    state_save();
    cJSON *e = event("reset");
    cJSON_AddStringToObject(e, "reason", reason);
    if (extra) cJSON_AddItemToObject(e, "detail", extra);
    cJSON_AddNumberToObject(e, "rtc_epoch", input("rtc_epoch"));
    cJSON_AddNumberToObject(e, "rtc_valid", input("rtc_valid"));
    emit(e);
    flush();
    _exit(0);
}
std::string unbase64(const std::string &s) {
    std::string out;
    uint32_t v = 0;
    int bits = 0;
    for (const char c : s) {
        const char *k = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
        const char *p = c ? strchr(k, c) : nullptr;
        if (!p) continue;
        v = v << 6 | (uint32_t)(p - k);
        if ((bits += 6) >= 8) out.push_back((char)(v >> (bits -= 8)));
    }
    return out;
}
}  // namespace vdev

extern "C" {
time_t __wrap_time(time_t *t) { const time_t n = (time_t)vdev::clock_now(); if (t) *t = n; return n; }
int __wrap_gettimeofday(struct timeval *tv, void *) {
    const double n = vdev::clock_now();
    tv->tv_sec = (time_t)n;
    tv->tv_usec = (suseconds_t)((n - (double)tv->tv_sec) * 1e6);
    return 0;
}
int __wrap_settimeofday(const struct timeval *tv, const void *) { vdev::clock_set((double)tv->tv_sec + tv->tv_usec / 1e6); return 0; }

// ---- resets + sleep -------------------------------------------------------------
esp_reset_reason_t esp_reset_reason(void) { return vdev::g_reset_reason; }
void esp_restart(void) { vdev::reset("sw", nullptr); abort(); }
void vdev_error_check_failed(esp_err_t e, const char *file, int line, const char *expr) {
    HostScope hs;
    cJSON *d = cJSON_CreateObject();
    cJSON_AddStringToObject(d, "error", esp_err_to_name(e));
    cJSON_AddStringToObject(d, "expr", expr);
    const char *base = strrchr(file, '/');
    cJSON_AddStringToObject(d, "at", (std::string(base ? base + 1 : file) + ":" + std::to_string(line)).c_str());
    cJSON_AddStringToObject(d, "task", vdev::task_name());
    vdev::reset("panic", d);
}
esp_sleep_wakeup_cause_t esp_sleep_get_wakeup_cause(void) { return vdev::g_wake_cause; }
uint64_t esp_sleep_get_ext1_wakeup_status(void) { return vdev::g_ext1_status; }
esp_err_t esp_sleep_enable_ext1_wakeup_io(uint64_t m, esp_sleep_ext1_wakeup_mode_t) { g_wake_mask |= m; return ESP_OK; }
esp_err_t esp_sleep_enable_timer_wakeup(uint64_t us) { g_wake_timer = us; return ESP_OK; }
esp_err_t esp_sleep_enable_gpio_wakeup(void) { return ESP_OK; }
void esp_deep_sleep_start(void) {
    HostScope hs;
    cJSON *d = cJSON_CreateObject();
    cJSON *pins = cJSON_AddArrayToObject(d, "wake_pins");
    for (int i = 0; i < 64; ++i)
        if (g_wake_mask >> i & 1) cJSON_AddItemToArray(pins, cJSON_CreateNumber(i));
    cJSON_AddNumberToObject(d, "wake_timer_us", (double)g_wake_timer);
    vdev::reset("deepsleep", d);
    abort();
}

// ---- identity: locally administered, never a real unit's ------------------------
esp_err_t esp_read_mac(uint8_t *m, esp_mac_type_t t) {
#if defined(CONFIG_TINY_BOARD_RETERMINAL)
    const uint8_t board = 1;
#elif defined(CONFIG_TINY_BOARD_FNK0104S)
    const uint8_t board = 2;
#else
    const uint8_t board = 3;
#endif
    const uint8_t mac[6] = {0x02, 0x00, 0x5E, 0x00, board, (uint8_t)(0x10 + (t == ESP_MAC_WIFI_STA ? 0 : t == ESP_MAC_WIFI_SOFTAP ? 1 : 2))};
    memcpy(m, mac, 6);
    return ESP_OK;
}
static uint64_t g_rng = 0;
uint32_t esp_random(void) {
    if (!g_rng) g_rng = (uint64_t)vdev::input("seed") * 0x9E3779B97F4A7C15ull + 1;
    g_rng ^= g_rng << 13; g_rng ^= g_rng >> 7; g_rng ^= g_rng << 17;
    return (uint32_t)(g_rng >> 16);
}
void esp_fill_random(void *b, size_t n) { for (size_t i = 0; i < n; ++i) ((uint8_t *)b)[i] = (uint8_t)esp_random(); }
bool esp_psram_is_initialized(void) { return true; }
size_t esp_psram_get_size(void) { return 8u << 20; }
esp_err_t esp_flash_read_id(void *, uint32_t *id) { *id = 0; return ESP_OK; }
esp_err_t esp_flash_get_physical_size(void *, uint32_t *s) {
#if defined(CONFIG_ESPTOOLPY_FLASHSIZE_16MB)
    *s = 16u << 20;
#else
    *s = 32u << 20;
#endif
    return ESP_OK;
}

// ---- console ----------------------------------------------------------------------
esp_err_t uart_driver_install(uart_port_t, int, int, int, void *, int) { return ESP_OK; }
void uart_vfs_dev_use_driver(uart_port_t) {}
esp_err_t usb_serial_jtag_driver_install(usb_serial_jtag_driver_config_t *) { return ESP_OK; }
void usb_serial_jtag_vfs_use_driver(void) {}
}

// ---- NVS --------------------------------------------------------------------------
// A set is durable at once, as in IDF v5.4 (commit only flushes caches there).
namespace {
struct Val { char type; std::string data; };
std::map<std::string, std::map<std::string, Val>> g_nvs;
struct Open { std::string ns; bool rw; };
std::map<nvs_handle_t, Open> g_open;
nvs_handle_t g_next = 1;
bool g_nvs_up = false;

void nvs_write_file() {
    const std::string path = vdev::state_dir() + "/nvs.tsv", tmp = path + ".tmp";
    FILE *f = __real_fopen(tmp.c_str(), "w");
    if (!f) return;
    for (auto &n : g_nvs)
        for (auto &k : n.second) {
            fprintf(f, "%s\t%s\t%c\t", n.first.c_str(), k.first.c_str(), k.second.type);
            for (unsigned char c : k.second.data) fprintf(f, "%02x", c);
            fputc('\n', f);
        }
    fclose(f);
    __real_rename(tmp.c_str(), path.c_str());
}
esp_err_t put(nvs_handle_t h, const char *k, char type, const void *d, size_t n) {
    HostScope hs;
    auto o = g_open.find(h);
    if (o == g_open.end()) return ESP_ERR_NVS_INVALID_HANDLE;
    if (vdev::take_fault("nvs_write")) return ESP_ERR_NVS_NOT_ENOUGH_SPACE;
    if (strlen(k) > 15) return ESP_ERR_INVALID_ARG;  // NVS_KEY_NAME_MAX_SIZE - 1
    g_nvs[o->second.ns][k] = {type, std::string((const char *)d, n)};
    nvs_write_file();
    return ESP_OK;
}
Val *look(nvs_handle_t h, const char *k, char type) {
    auto o = g_open.find(h);
    if (o == g_open.end() || vdev::take_fault("nvs_read")) return nullptr;
    auto n = g_nvs.find(o->second.ns);
    if (n == g_nvs.end()) return nullptr;
    auto v = n->second.find(k);
    return v == n->second.end() || v->second.type != type ? nullptr : &v->second;
}
esp_err_t get(nvs_handle_t h, const char *k, char type, void *out, size_t *len) {
    HostScope hs;
    Val *v = look(h, k, type);
    if (!v) return ESP_ERR_NVS_NOT_FOUND;
    const size_t cap = *len;
    *len = v->data.size();
    if (!out) return ESP_OK;
    if (cap < v->data.size()) return ESP_ERR_NVS_INVALID_LENGTH;
    memcpy(out, v->data.data(), v->data.size());
    return ESP_OK;
}
}  // namespace
namespace vdev {
void nvs_load() {
    HostScope hs;
    FILE *f = __real_fopen((state_dir() + "/nvs.tsv").c_str(), "r");
    if (!f) return;
    char *line = nullptr;
    size_t cap = 0;
    while (getline(&line, &cap, f) > 0) {
        char *ns = strtok(line, "\t"), *k = strtok(nullptr, "\t"), *t = strtok(nullptr, "\t"), *x = strtok(nullptr, "\t\n");
        if (!ns || !k || !t) continue;
        std::string d;
        for (; x && x[0] && x[1]; x += 2) { unsigned b; sscanf(x, "%2x", &b); d.push_back((char)b); }
        g_nvs[ns][k] = {*t, d};
    }
    free(line);
    fclose(f);
}
}  // namespace vdev
extern "C" {
esp_err_t nvs_flash_init(void) { if (vdev::take_fault("nvs_init")) return ESP_ERR_NVS_NO_FREE_PAGES; g_nvs_up = true; return ESP_OK; }
esp_err_t nvs_flash_erase(void) { HostScope hs; g_nvs.clear(); nvs_write_file(); return ESP_OK; }
esp_err_t nvs_open(const char *ns, nvs_open_mode_t m, nvs_handle_t *h) {
    HostScope hs;
    if (!g_nvs_up) return ESP_ERR_NVS_BASE + 1;  // NOT_INITIALIZED
    if (m == NVS_READONLY && !g_nvs.count(ns)) return ESP_ERR_NVS_NOT_FOUND;
    g_open[*h = g_next++] = {ns, m == NVS_READWRITE};
    return ESP_OK;
}
void nvs_close(nvs_handle_t h) { HostScope hs; g_open.erase(h); }
esp_err_t nvs_commit(nvs_handle_t) { return ESP_OK; }
esp_err_t nvs_set_u8(nvs_handle_t h, const char *k, uint8_t v) { return put(h, k, 'u', &v, 1); }
esp_err_t nvs_get_u8(nvs_handle_t h, const char *k, uint8_t *v) { size_t n = 1; return get(h, k, 'u', v, &n); }
esp_err_t nvs_set_str(nvs_handle_t h, const char *k, const char *v) { return put(h, k, 's', v, strlen(v) + 1); }
esp_err_t nvs_get_str(nvs_handle_t h, const char *k, char *o, size_t *n) { return get(h, k, 's', o, n); }
esp_err_t nvs_set_blob(nvs_handle_t h, const char *k, const void *v, size_t n) { return put(h, k, 'b', v, n); }
esp_err_t nvs_get_blob(nvs_handle_t h, const char *k, void *o, size_t *n) { return get(h, k, 'b', o, n); }
esp_err_t nvs_erase_key(nvs_handle_t h, const char *k) {
    HostScope hs;
    auto o = g_open.find(h);
    if (o == g_open.end()) return ESP_ERR_NVS_INVALID_HANDLE;
    if (!g_nvs[o->second.ns].erase(k)) return ESP_ERR_NVS_NOT_FOUND;
    nvs_write_file();
    return ESP_OK;
}

// ---- microSD: a host directory behind /sdcard ---------------------------------------
esp_err_t sdmmc_host_do_transaction(int, sdmmc_command_t *c) {
    // sd_data: the card answers commands but its data lines fail.
    c->error = vdev::input("sd_present") == 0 || vdev::take_fault("sd_timeout") ? ESP_ERR_TIMEOUT
               : c->data && vdev::take_fault("sd_data")                          ? ESP_ERR_INVALID_CRC
                                                                                 : ESP_OK;
    return c->error;
}
static esp_err_t sd_mount(const sdmmc_host_t *h, sdmmc_card_t **out, bool spi) {
    HostScope hs;
    // GO_IDLE, SEND_IF_COND, SEND_CSD, then one data block: enough of the
    // probe for the driver's own command trace to classify the card.
    static uint8_t block[512];
    const struct { uint32_t op; int flags; bool data; } seq[] = {{0, 0, false}, {8, SCF_RSP_PRESENT, false}, {9, SCF_RSP_PRESENT, false}, {17, SCF_RSP_PRESENT, true}};
    for (auto &s : seq) {
        sdmmc_command_t c = {};
        c.opcode = s.op; c.flags = s.flags; c.data = s.data ? block : nullptr; c.datalen = s.data ? 512 : 0;
        const esp_err_t e = spi ? sdmmc_host_do_transaction(h->slot, &c) : h->do_transaction(h->slot, &c);
        if (e != ESP_OK && s.op) return e;
    }
    if (vdev::take_fault("sd_no_fat")) return ESP_FAIL;
    __real_mkdir((vdev::state_dir() + "/sd").c_str(), 0775);
    auto *c = new sdmmc_card_t();
    snprintf(c->cid.name, sizeof c->cid.name, "VSD");
    c->csd.sector_size = 512;
    c->csd.capacity = (int)(vdev::input("sd_total_mb") * 2048);
    c->real_freq_khz = h->max_freq_khz;
    c->host = *h;
    *out = c;
    g_mounted = true;
    return ESP_OK;
}
esp_err_t esp_vfs_fat_sdmmc_mount(const char *, const sdmmc_host_t *h, const void *, const esp_vfs_fat_sdmmc_mount_config_t *, sdmmc_card_t **o) { return sd_mount(h, o, false); }
esp_err_t esp_vfs_fat_sdspi_mount(const char *, const sdmmc_host_t *h, const sdspi_device_config_t *, const esp_vfs_fat_sdmmc_mount_config_t *, sdmmc_card_t **o) { return sd_mount(h, o, true); }
esp_err_t esp_vfs_fat_sdcard_unmount(const char *, sdmmc_card_t *c) { HostScope hs; g_mounted = false; delete c; return ESP_OK; }
esp_err_t esp_vfs_fat_sdcard_format(const char *, sdmmc_card_t *) { return ESP_ERR_NOT_SUPPORTED; }
esp_err_t esp_vfs_fat_info(const char *, uint64_t *t, uint64_t *f) {
    if (!sd_live()) return ESP_ERR_INVALID_STATE;
    *t = (uint64_t)vdev::input("sd_total_mb") << 20;
    *f = (uint64_t)vdev::input("sd_free_mb") << 20;
    return ESP_OK;
}
esp_err_t sdmmc_get_status(sdmmc_card_t *) { return sd_live() && !vdev::take_fault("sd_timeout") ? ESP_OK : ESP_ERR_TIMEOUT; }

#define SD_CALL(ret, fail, name, params, args, path)                         \
    ret __wrap_##name params {                                               \
        if (!on_sd(path)) return __real_##name args;                         \
        HostScope hs;                                                        \
        if (!sd_live() || vdev::take_fault("sd_io")) { errno = EIO; return fail; } \
        const std::string p = sd_path(path);                                 \
        return SD_##name;                                                    \
    }
#define SD_fopen __real_fopen(p.c_str(), m)
#define SD_opendir __real_opendir(p.c_str())
#define SD_mkdir __real_mkdir(p.c_str(), m)
#define SD_unlink __real_unlink(p.c_str())
#define SD_stat __real_stat(p.c_str(), st)
SD_CALL(FILE *, nullptr, fopen, (const char *a, const char *m), (a, m), a)
SD_CALL(DIR *, nullptr, opendir, (const char *a), (a), a)
SD_CALL(int, -1, mkdir, (const char *a, mode_t m), (a, m), a)
SD_CALL(int, -1, unlink, (const char *a), (a), a)
SD_CALL(int, -1, stat, (const char *a, struct stat *st), (a, st), a)
int __wrap_rename(const char *a, const char *b) {
    if (!on_sd(a)) return __real_rename(a, b);
    HostScope hs;
    if (!sd_live() || vdev::take_fault("sd_io")) { errno = EIO; return -1; }
    // FATFS refuses to rename over an existing file.
    struct stat st;
    if (__real_stat(sd_path(b).c_str(), &st) == 0) { errno = EEXIST; return -1; }
    return __real_rename(sd_path(a).c_str(), sd_path(b).c_str());
}

// ---- OTA: guards run, flashing does not ------------------------------------------------
static const esp_partition_t kRun = {"ota_0", 0x20000, 0x600000}, kNext = {"ota_1", 0x620000, 0x600000};
const esp_app_desc_t *esp_app_get_description(void) { static const esp_app_desc_t d = {"vdev", "tiny_sticky"}; return &d; }
const esp_partition_t *esp_ota_get_running_partition(void) { return &kRun; }
const esp_partition_t *esp_ota_get_next_update_partition(const esp_partition_t *) { return &kNext; }
esp_err_t esp_ota_begin(const esp_partition_t *, size_t, esp_ota_handle_t *) { return ESP_ERR_NOT_SUPPORTED; }
esp_err_t esp_ota_write(esp_ota_handle_t, const void *, size_t) { return ESP_ERR_NOT_SUPPORTED; }
esp_err_t esp_ota_end(esp_ota_handle_t) { return ESP_ERR_NOT_SUPPORTED; }
esp_err_t esp_ota_abort(esp_ota_handle_t) { return ESP_OK; }
esp_err_t esp_ota_set_boot_partition(const esp_partition_t *) { return ESP_ERR_NOT_SUPPORTED; }
esp_err_t esp_ota_get_state_partition(const esp_partition_t *, esp_ota_img_states_t *s) { *s = ESP_OTA_IMG_VALID; return ESP_OK; }
esp_err_t esp_ota_mark_app_valid_cancel_rollback(void) { return ESP_OK; }

// ---- WS2812 ----------------------------------------------------------------------------
struct VdevLed { uint8_t next[3], shown[3]; };
static VdevLed g_led = {};
static void led_show() {
    memcpy(g_led.shown, g_led.next, 3);
    HostScope hs;
    cJSON *e = vdev::event("led");
    cJSON_AddNumberToObject(e, "r", g_led.shown[0]);
    cJSON_AddNumberToObject(e, "g", g_led.shown[1]);
    cJSON_AddNumberToObject(e, "b", g_led.shown[2]);
    vdev::emit(e);
}
esp_err_t led_strip_new_rmt_device(const led_strip_config_t *, const led_strip_rmt_config_t *, led_strip_handle_t *o) {
    if (vdev::take_fault("led_init")) return ESP_ERR_NO_MEM;
    *o = &g_led;
    return ESP_OK;
}
esp_err_t led_strip_set_pixel(led_strip_handle_t s, uint32_t, uint32_t r, uint32_t g, uint32_t b) { s->next[0] = (uint8_t)r; s->next[1] = (uint8_t)g; s->next[2] = (uint8_t)b; return ESP_OK; }
esp_err_t led_strip_refresh(led_strip_handle_t) { if (vdev::take_fault("led_tx")) return ESP_ERR_TIMEOUT; led_show(); return ESP_OK; }
esp_err_t led_strip_clear(led_strip_handle_t s) { if (vdev::take_fault("led_tx")) return ESP_ERR_TIMEOUT; memset(s->next, 0, 3); led_show(); return ESP_OK; }
esp_err_t led_strip_del(led_strip_handle_t) { return ESP_OK; }

// ---- ROM + mbedTLS helpers ----------------------------------------------------------------
uint32_t esp_rom_crc32_le(uint32_t crc, const uint8_t *b, uint32_t n) {
    crc = ~crc;
    while (n--) { crc ^= *b++; for (int i = 0; i < 8; ++i) crc = crc >> 1 ^ (crc & 1 ? 0xEDB88320u : 0); }
    return ~crc;
}
// No host copy of the ROM decoder: every JPEG is refused as unsupported.
JRESULT jd_prepare(JDEC *, UINT (*)(JDEC *, BYTE *, UINT), void *, UINT, void *) { return JDR_FMT3; }
JRESULT jd_decomp(JDEC *, UINT (*)(JDEC *, void *, JRECT *), BYTE) { return JDR_FMT3; }

int mbedtls_base64_encode(unsigned char *dst, size_t cap, size_t *out, const unsigned char *s, size_t n) {
    static const char k[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    const size_t need = (n + 2) / 3 * 4;
    if (cap < need + 1) { *out = need + 1; return -0x2A; }
    size_t o = 0;
    for (size_t i = 0; i < n; i += 3) {
        const uint32_t v = (uint32_t)s[i] << 16 | (i + 1 < n ? s[i + 1] << 8 : 0) | (i + 2 < n ? s[i + 2] : 0);
        dst[o++] = (unsigned char)k[v >> 18]; dst[o++] = (unsigned char)k[v >> 12 & 63];
        dst[o++] = i + 1 < n ? (unsigned char)k[v >> 6 & 63] : '=';
        dst[o++] = i + 2 < n ? (unsigned char)k[v & 63] : '=';
    }
    dst[o] = 0;
    *out = o;
    return 0;
}
void mbedtls_sha256_init(mbedtls_sha256_context *c) { memset(c, 0, sizeof *c); }
void mbedtls_sha256_free(mbedtls_sha256_context *) {}
int mbedtls_sha256_starts(mbedtls_sha256_context *c, int) {
    static const uint32_t h[8] = {0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19};
    memcpy(c->h, h, sizeof h);
    c->len = c->fill = 0;
    return 0;
}
static void sha_block(mbedtls_sha256_context *c) {
    static const uint32_t K[64] = {
        0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
        0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
        0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
        0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2};
    const auto r = [](uint32_t x, int n) { return x >> n | x << (32 - n); };
    uint32_t w[64], s[8];
    for (int i = 0; i < 16; ++i) w[i] = (uint32_t)c->buf[4 * i] << 24 | (uint32_t)c->buf[4 * i + 1] << 16 | (uint32_t)c->buf[4 * i + 2] << 8 | c->buf[4 * i + 3];
    for (int i = 16; i < 64; ++i) w[i] = w[i - 16] + (r(w[i - 15], 7) ^ r(w[i - 15], 18) ^ w[i - 15] >> 3) + w[i - 7] + (r(w[i - 2], 17) ^ r(w[i - 2], 19) ^ w[i - 2] >> 10);
    memcpy(s, c->h, sizeof s);
    for (int i = 0; i < 64; ++i) {
        const uint32_t t1 = s[7] + (r(s[4], 6) ^ r(s[4], 11) ^ r(s[4], 25)) + ((s[4] & s[5]) ^ (~s[4] & s[6])) + K[i] + w[i];
        const uint32_t t2 = (r(s[0], 2) ^ r(s[0], 13) ^ r(s[0], 22)) + ((s[0] & s[1]) ^ (s[0] & s[2]) ^ (s[1] & s[2]));
        for (int j = 7; j > 0; --j) s[j] = s[j - 1];
        s[4] += t1;
        s[0] = t1 + t2;
    }
    for (int i = 0; i < 8; ++i) c->h[i] += s[i];
    c->fill = 0;
}
int mbedtls_sha256_update(mbedtls_sha256_context *c, const unsigned char *d, size_t n) {
    c->len += n;
    while (n--) { c->buf[c->fill++] = *d++; if (c->fill == 64) sha_block(c); }
    return 0;
}
int mbedtls_sha256_finish(mbedtls_sha256_context *c, unsigned char out[32]) {
    const uint64_t bits = c->len * 8;
    const unsigned char one = 0x80, zero = 0;
    mbedtls_sha256_update(c, &one, 1);
    while (c->fill != 56) mbedtls_sha256_update(c, &zero, 1);
    for (int i = 7; i >= 0; --i) { const unsigned char b = (unsigned char)(bits >> 8 * i); mbedtls_sha256_update(c, &b, 1); }
    for (int i = 0; i < 32; ++i) out[i] = (unsigned char)(c->h[i / 4] >> (24 - 8 * (i % 4)));
    return 0;
}

const char *esp_err_to_name(esp_err_t e) {
    switch (e) {
#define N(x) case x: return #x;
        N(ESP_OK) N(ESP_FAIL) N(ESP_ERR_NO_MEM) N(ESP_ERR_INVALID_ARG) N(ESP_ERR_INVALID_STATE)
        N(ESP_ERR_INVALID_SIZE) N(ESP_ERR_NOT_FOUND) N(ESP_ERR_NOT_SUPPORTED) N(ESP_ERR_TIMEOUT)
        N(ESP_ERR_INVALID_RESPONSE) N(ESP_ERR_INVALID_CRC) N(ESP_ERR_INVALID_VERSION)
        N(ESP_ERR_NOT_FINISHED) N(ESP_ERR_NOT_ALLOWED) N(ESP_ERR_NVS_NOT_FOUND)
        N(ESP_ERR_NVS_NOT_ENOUGH_SPACE) N(ESP_ERR_NVS_NO_FREE_PAGES) N(ESP_ERR_NVS_INVALID_LENGTH)
        N(ESP_ERR_WIFI_NOT_CONNECT) N(ESP_ERR_HTTP_CONNECT) N(ESP_ERR_HTTP_FETCH_HEADER) N(ESP_ERR_HTTP_EAGAIN)
#undef N
        default: return "UNKNOWN ERROR";
    }
}
}  // extern "C"

#if !defined(__GLIBC__) || __GLIBC__ < 2 || (__GLIBC__ == 2 && __GLIBC_MINOR__ < 38)
extern "C" size_t strlcpy(char *d, const char *s, size_t cap) {
    const size_t n = strlen(s);
    if (cap) { const size_t k = std::min(n, cap - 1); memcpy(d, s, k); d[k] = 0; }
    return n;
}
extern "C" size_t strlcat(char *d, const char *s, size_t cap) {
    const size_t n = strnlen(d, cap);
    return n == cap ? cap + strlen(s) : n + strlcpy(d + n, s, cap - n);
}
#endif

// panel.cpp — the glass. What a panel shows is what its controller was sent.
//
// reTerminal: an SSD1677 that decodes the vendored driver's SPI stream (RAM
// window, both bit planes, update control) and raises BUSY for as long as the
// scenario inputs epd_*_ms say. E-ink physics (ghosting, waveforms) is absent.
// Colour boards: RGB565 strips land in panel RAM through the esp_lcd calls;
// the ST7796 and CO5300 command sets live in registry components that are not
// compiled here.
#include <algorithm>
#include <cmath>

#include "cJSON.h"
#include "pin_config.h"
#include "tiny/tiny_display.h"
#include "vdev.h"

using vdev::HostScope;

namespace {
#if defined(CONFIG_TINY_BOARD_RETERMINAL)
constexpr int W = 800, H = 480;
#elif defined(CONFIG_TINY_BOARD_FNK0104S)
constexpr int W = 320, H = 480;
#else
constexpr int W = 368, H = 448;
#endif
vdev::Glass g_glass;
bool g_watch = false;

// The pixels one commit changed, as a "glass" event while someone is watching.
struct Changed {
    int x0 = W, y0 = H, x1 = -1, y1 = -1;
    void put(int x, int y, const uint8_t *was, uint8_t r, uint8_t g, uint8_t b) {
        if (!g_watch || (was[0] == r && was[1] == g && was[2] == b)) return;
        x0 = std::min(x0, x); x1 = std::max(x1, x);
        y0 = std::min(y0, y); y1 = std::max(y1, y);
    }
    void report() const {
        if (x1 < 0) return;
        cJSON *e = vdev::event("glass");
        cJSON_AddNumberToObject(e, "x", x0);
        cJSON_AddNumberToObject(e, "y", y0);
        cJSON_AddNumberToObject(e, "w", x1 - x0 + 1);
        cJSON_AddNumberToObject(e, "h", y1 - y0 + 1);
        vdev::emit(e);
    }
};

// A card is on the glass before it can be touched: the firmware publishes its buttons
// when the refresh is over. From the first pixel until then the glass is between two
// cards. It is not if a failed card was taken back and the old one is there again: the
// e-ink firmware draws a card in black and white, but redraws it in four grays then.
// The flash of a tapped button is part of the card that is there.
std::vector<uint8_t> g_was;  // the glass when g_was_gen was the card on it
int64_t g_was_gen = -1;
bool g_between = false;
bool same_card(const std::vector<uint8_t> &a, const std::vector<uint8_t> &b) {
#if defined(CONFIG_TINY_BOARD_RETERMINAL)
    return std::equal(a.begin(), a.end(), b.begin(), b.end(),
                      [](uint8_t x, uint8_t y) { return (x >= 0xAA) == (y >= 0xAA); });
#else
    return a == b;
#endif
}
struct Paint {
    const bool card = strcmp(vdev::task_name(), "disp_ack") != 0;
    Paint() {
        const uint32_t gen = tiny_display_card_gen();
        if (!card || gen == g_was_gen) return;
        g_was = vdev::glass().rgb;
        g_was_gen = gen;
        g_between = false;
    }
    ~Paint() {
        if (card || g_between) g_between = !same_card(vdev::glass().rgb, g_was);
    }
};
}  // namespace

namespace vdev {
bool glass_between() { return g_between && tiny_display_card_gen() == g_was_gen; }
Glass &glass() {
    if (g_glass.rgb.empty()) {
        HostScope hs;
        g_glass.w = W;
        g_glass.h = H;
#if defined(CONFIG_TINY_BOARD_RETERMINAL)
        g_glass.on = true;                       // reflective: always readable
        g_glass.rgb.assign((size_t)W * H * 3, 0xFF);
#else
        g_glass.brightness = 0;
        g_glass.rgb.assign((size_t)W * H * 3, 0);
#endif
    }
    return g_glass;
}
void glass_watch(bool on) { g_watch = on; }
std::vector<uint8_t> glass_rgb() {
    Glass &g = glass();
    std::vector<uint8_t> out = g.rgb;
    if (!g.on || g.brightness == 0) std::fill(out.begin(), out.end(), 0);
    // Perceptual scale only: a preview must stay legible at 10 %.
    else if (g.brightness > 0 && g.brightness < 100)
        for (uint8_t &v : out) v = (uint8_t)(v * std::sqrt(g.brightness / 100.0));
    return out;
}
bool glass_save(const char *path) {
    FILE *f = fopen(path, "wb");
    if (!f) return false;
    const bool ok = fwrite(glass().rgb.data(), 1, glass().rgb.size(), f) == glass().rgb.size();
    return fclose(f) == 0 && ok;
}
bool glass_load(const char *path) {
    FILE *f = fopen(path, "rb");
    if (!f) return false;
    const bool ok = fread(glass().rgb.data(), 1, glass().rgb.size(), f) == glass().rgb.size();
    fclose(f);
    return ok;
}
}  // namespace vdev

#if defined(CONFIG_TINY_BOARD_RETERMINAL)
// ---- SSD1677 ----------------------------------------------------------------
namespace {
struct Ssd1677 {
    uint8_t cmd = 0;
    std::vector<uint8_t> args;
    std::vector<uint8_t> bw = std::vector<uint8_t>(W / 8 * H, 0xFF);   // 0x24
    std::vector<uint8_t> red = std::vector<uint8_t>(W / 8 * H, 0xFF);  // 0x26
    int x0 = 0, x1 = W - 1, y0 = 0, y1 = H - 1, cx = 0, cy = 0;
    uint8_t update = 0;
    bool asleep = false;
} g_epd;

int u16(const std::vector<uint8_t> &a, size_t i) { return a[i] | a[i + 1] << 8; }

void refresh() {
    auto &g = vdev::glass();
    const Paint paint;
    // 0xF7 full, 0xFF partial (display mode 2), 0xD7 the 4-gray waveform.
    const bool gray = g_epd.update == 0xD7, partial = g_epd.update == 0xFF;
    const char *key = gray ? "epd_gray_ms" : partial ? "epd_partial_ms" : "epd_full_ms";
    ++(gray ? g.gray : partial ? g.partial : g.full);
    Changed seen;
    for (int y = 0; y < H; ++y)
        for (int x = 0; x < W; ++x) {
            const size_t i = (size_t)y * (W / 8) + x / 8;
            const int s = 7 - x % 8;
            const int a = g_epd.bw[i] >> s & 1, b = g_epd.red[i] >> s & 1;
            uint8_t v;
            if (gray) v = (uint8_t)(((!a) << 1 | (!b)) * 0x55);
            else if (partial && a == b) continue;  // DU drives only changed pixels
            else v = a ? 0xFF : 0;
            // sticky_display.cpp turns the canvas 180 degrees and the vendor
            // driver mirrors x: this module is mounted with its gates running
            // bottom to top, so RAM row 0 is the bottom of the glass.
            uint8_t *p = &g.rgb[((size_t)(H - 1 - y) * W + x) * 3];
            seen.put(x, H - 1 - y, p, v, v, v);
            p[0] = p[1] = p[2] = v;
        }
    seen.report();
    if (vdev::take_fault("epd_busy_stuck")) { vdev::drive(PIN_EPD_BUSY, 1); return; }
    const int64_t ms = (int64_t)vdev::input(key);
    if (ms <= 0) return;
    vdev::drive(PIN_EPD_BUSY, 1);
    vdev::at(vdev::now_us() + ms * 1000, [] { vdev::drive(PIN_EPD_BUSY, 0); });
}
void arg_done() {
    auto &e = g_epd;
    switch (e.cmd) {
        case 0x44: if (e.args.size() == 4) { e.x0 = u16(e.args, 0); e.x1 = u16(e.args, 2); } break;
        case 0x45: if (e.args.size() == 4) { e.y0 = u16(e.args, 0); e.y1 = u16(e.args, 2); } break;
        case 0x4E: if (e.args.size() == 2) e.cx = u16(e.args, 0); break;
        case 0x4F: if (e.args.size() == 2) e.cy = u16(e.args, 0); break;
        case 0x22: e.update = e.args[0]; break;
        case 0x10: e.asleep = e.args[0] != 0; break;
        default: break;
    }
}
}  // namespace
namespace vdev {
void glass_reset_pin(int level) {
    if (!level) { g_epd.asleep = false; drive(PIN_EPD_BUSY, 0); }
}
void glass_spi(int dc, const uint8_t *d, size_t n) {
    auto &e = g_epd;
    glass().bytes += n;
    if (!pin(PIN_EPD_EN) || (e.asleep && dc == 0)) return;  // unpowered or in deep sleep
    if (!dc) {
        for (size_t i = 0; i < n; ++i) {
            e.cmd = d[i];
            e.args.clear();
            if (e.cmd == 0x20) refresh();
        }
        return;
    }
    if (e.cmd == 0x24 || e.cmd == 0x26) {
        auto &ram = e.cmd == 0x24 ? e.bw : e.red;
        for (size_t i = 0; i < n; ++i) {
            if (e.cx / 8 < W / 8 && e.cy < H) ram[(size_t)e.cy * (W / 8) + e.cx / 8] = d[i];
            if ((e.cx += 8) > e.x1) { e.cx = e.x0; if (++e.cy > e.y1) e.cy = e.y0; }
        }
        return;
    }
    for (size_t i = 0; i < n; ++i) { e.args.push_back(d[i]); arg_done(); }
}
}  // namespace vdev
#else
// ---- colour panels behind esp_lcd --------------------------------------------
namespace vdev {
void glass_reset_pin(int) {}
void glass_spi(int, const uint8_t *, size_t) {}
}  // namespace vdev
struct VdevLcdIo { esp_lcd_panel_io_color_trans_done_cb_t done; void *ctx; };
struct VdevLcdPanel { VdevLcdIo *io; int gap_x = 0, gap_y = 0; };
extern "C" {
esp_err_t esp_lcd_new_panel_io_spi(esp_lcd_spi_bus_handle_t, const esp_lcd_panel_io_spi_config_t *c, esp_lcd_panel_io_handle_t *out) {
    HostScope hs;
    if (vdev::take_fault("lcd_io")) return ESP_ERR_NO_MEM;
    *out = new VdevLcdIo{c->on_color_trans_done, c->user_ctx};
    return ESP_OK;
}
esp_err_t esp_lcd_panel_io_del(esp_lcd_panel_io_handle_t io) { HostScope hs; delete io; return ESP_OK; }
// Every command byte crosses the same wire: tx_param here, and the panel calls
// that the real drivers build on it.
static esp_err_t param() { return vdev::take_fault("lcd_param") ? ESP_ERR_TIMEOUT : ESP_OK; }
esp_err_t esp_lcd_panel_io_tx_param(esp_lcd_panel_io_handle_t, int cmd, const void *p, size_t n) {
    if (param() != ESP_OK) return ESP_ERR_TIMEOUT;
    if ((cmd >> 8 & 0xFF) == 0x51 && n) vdev::glass().brightness = (*(const uint8_t *)p * 100 + 127) / 255;
    return ESP_OK;
}
static esp_err_t new_panel(esp_lcd_panel_io_handle_t io, esp_lcd_panel_handle_t *out) {
    HostScope hs;
    if (vdev::take_fault("lcd_panel")) return ESP_FAIL;
    *out = new VdevLcdPanel{io};
    return ESP_OK;
}
esp_err_t esp_lcd_new_panel_st7796(esp_lcd_panel_io_handle_t io, const esp_lcd_panel_dev_config_t *, esp_lcd_panel_handle_t *o) { return new_panel(io, o); }
esp_err_t esp_lcd_new_panel_co5300(esp_lcd_panel_io_handle_t io, const esp_lcd_panel_dev_config_t *, esp_lcd_panel_handle_t *o) { return new_panel(io, o); }
esp_err_t esp_lcd_panel_reset(esp_lcd_panel_handle_t) { return ESP_OK; }
esp_err_t esp_lcd_panel_init(esp_lcd_panel_handle_t) { return vdev::take_fault("lcd_init") ? ESP_FAIL : ESP_OK; }
esp_err_t esp_lcd_panel_del(esp_lcd_panel_handle_t p) { HostScope hs; delete p; return ESP_OK; }
esp_err_t esp_lcd_panel_mirror(esp_lcd_panel_handle_t, bool, bool) { return param(); }
esp_err_t esp_lcd_panel_invert_color(esp_lcd_panel_handle_t, bool) { return param(); }
esp_err_t esp_lcd_panel_set_gap(esp_lcd_panel_handle_t p, int x, int y) { p->gap_x = x; p->gap_y = y; return ESP_OK; }
esp_err_t esp_lcd_panel_disp_on_off(esp_lcd_panel_handle_t, bool on) {
    const esp_err_t e = param();
    if (e == ESP_OK) vdev::glass().on = on;
    return e;
}
esp_err_t esp_lcd_panel_disp_sleep(esp_lcd_panel_handle_t, bool sleep) {
    const esp_err_t e = param();
    if (e == ESP_OK && sleep) vdev::glass().on = false;
    return e;
}
esp_err_t esp_lcd_panel_draw_bitmap(esp_lcd_panel_handle_t p, int x0, int y0, int x1, int y1, const void *px) {
    HostScope hs;
    if (vdev::take_fault("lcd_draw")) return ESP_ERR_TIMEOUT;
    auto &g = vdev::glass();
    const Paint paint;
    int shift = 0;
#if defined(CONFIG_TINY_BOARD_AMOLED18)
    // A V2 panel needs a 16-column gap; without it the picture sits off centre.
    shift = p->gap_x - 16;
#endif
    const auto *s = (const uint8_t *)px;  // big-endian RGB565
    Changed seen;
    for (int y = y0; y < y1; ++y)
        for (int x = x0; x < x1; ++x, s += 2) {
            const int gx = x + shift;
            if (gx < 0 || gx >= W || y < 0 || y >= H) continue;
            const int v = s[0] << 8 | s[1];
            uint8_t *o = &g.rgb[((size_t)y * W + gx) * 3];
            const auto r = (uint8_t)((v >> 11) * 255 / 31), gr = (uint8_t)((v >> 5 & 63) * 255 / 63), b = (uint8_t)((v & 31) * 255 / 31);
            seen.put(gx, y, o, r, gr, b);
            o[0] = r; o[1] = gr; o[2] = b;
        }
    seen.report();
    ++g.transfers;
    g.bytes += (uint64_t)(x1 - x0) * (y1 - y0) * 2;
    // lcd_stall: the strip is sent, its completion interrupt never comes.
    if (vdev::take_fault("lcd_stall")) return ESP_OK;
    auto *io = p->io;
    vdev::at(vdev::now_us(), [io] { if (io->done) io->done(io, nullptr, io->ctx); });
    return ESP_OK;
}
}
#endif

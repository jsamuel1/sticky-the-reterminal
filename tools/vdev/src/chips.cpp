// chips.cpp — the I2C parts each board carries, at register level.
//
// Every model answers the registers the shipped driver reads, from the
// scenario inputs. Any other register is plain storage that starts at 0.
#include <algorithm>
#include <cmath>
#include <deque>

#include "cJSON.h"
#include "canvas.h"
#include "pin_config.h"
#include "sticky_display.h"
#include "tiny/tiny_display.h"
#include "tiny/tiny_lock.h"
#include "vdev.h"

using vdev::input;

namespace {

uint8_t bcd(int v) { return (uint8_t)((v / 10) << 4 | v % 10); }
int unbcd(uint8_t v) { return (v >> 4) * 10 + (v & 15); }
int16_t le(double v) {
    return (int16_t)lround(v > 32767 ? 32767 : v < -32768 ? -32768 : v);
}

// Battery-backed clock chip: rtc_epoch is what it showed at virtual time 0.
// The driver carries it across resets, as the coin cell would.
struct RtcRegs {
    time_t now() const { return (time_t)(input("rtc_epoch") + vdev::now_us() / 1e6); }
    void set(tm &t) {
        vdev::set_input("rtc_epoch", (double)timegm(&t) - vdev::now_us() / 1e6);
        vdev::set_input("rtc_valid", 1);
    }
};

struct Regs : vdev::I2cChip {
    uint8_t reg[256] = {};
    uint8_t ptr = 0;
    virtual uint8_t get(uint8_t r) { return reg[r]; }
    virtual void put(uint8_t r, uint8_t v) { reg[r] = v; }
    void xfer(const uint8_t *w, size_t wn, uint8_t *r, size_t rn) override {
        if (wn) ptr = w[0];
        for (size_t i = 1; i < wn; ++i) put(ptr++, w[i]);
        latch();
        for (size_t i = 0; i < rn; ++i) r[i] = get(ptr++);
    }
    virtual void latch() {}
};

// ---- touch ------------------------------------------------------------------
// The driver polls, and knows only what its last good read told it. Each press
// has to begin and end for the driver by itself, so a finger that lands before
// the driver is done with the one before waits. It keeps its length, and the pause
// before it: the reTerminal's driver does not look while it beeps for a tap.
struct Finger { bool down = false; int x = 0, y = 0; };
struct Edge { int64_t at; bool lands; Finger f; std::string seen; };
bool g_pressed = false;    // what the person's finger does, shown yet or not
Finger g_finger;           // on the glass now
bool g_told = false;       // the driver's last good read showed a finger
std::deque<Edge> g_later;  // still to come, in order
int64_t g_late = 0;        // by how much the press on the glass runs late
int64_t g_lifted = 0;      // when the last one ended
constexpr int64_t kPauseUs = 200000;  // longer than any driver looks away
// Reads the controller still leaves unanswered. The shipped drivers drop a
// finger that was down when the bus went quiet, and do not take it for a tap.
// The slowest of them gives up on the fourth.
int g_silent = 0;
// On a bus that is dead for longer than this the driver has given up by itself,
// and what happens on the glass meanwhile is lost, as it would be on the board.
constexpr int64_t kDeadUs = 200000;
int64_t g_heard = 0;       // when a read last got through to this model and back

// A finger that comes late was meant for what the person saw then. The driver takes
// it as put down on what is there now, so it cannot tell. The picture it was made on
// (vdev::picture) stays with it until the driver knows it is gone, and the press is
// dropped once another card, rotation or lock state is there. The same card drawn
// again may have moved its buttons: a swipe still works on it, a tap does not.
// A press on a picture that was still being drawn (vdev::shown) never gets this far.
// Its name is the card before it, and if the drawing fails that card is back.
std::string g_seen;        // of the press on the glass; empty: it is what is there
bool g_void = false;       // the rest of the last press is not for the glass
Finger g_first, g_last;    // what the driver was told of this press
constexpr int kTapPx = 40;  // more than the firmware lets a tap move

bool other_card(const std::string &seen) {
    const std::string now = vdev::picture();
    return seen.back() == '/' ? seen != now  // it has no name to know it by
                              : seen.substr(seen.find('/')) != now.substr(now.find('/'));
}
void show(const Finger &f) {
    if (g_finger.down && !f.down) g_lifted = vdev::now_us();
    g_finger = f;
#if !defined(CONFIG_TINY_BOARD_RETERMINAL)
    vdev::drive(PIN_TOUCH_INT, f.down ? 0 : 1);
#endif
}
void drop_press() {
    show({});
    if (g_told) g_silent = 4;
    g_void = true;
    g_seen.clear();
    g_late = 0;
    vdev::emit(vdev::event("touch_dropped"));
}

void touch_step() {
    if (!g_seen.empty() && (g_finger.down || g_told) && other_card(g_seen)) drop_press();
    const bool dead = vdev::now_us() - g_heard > kDeadUs;
    if (dead) { g_told = false; g_silent = 0; g_late = 0; }
    while (!g_later.empty()) {
        const Edge e = g_later.front();
        if (!e.lands && g_void) { g_later.pop_front(); continue; }
        const int64_t waited = vdev::now_us() - e.at;
        if (e.lands) {
            const int64_t pause = std::clamp<int64_t>(g_lifted + kPauseUs - e.at, 0, g_late);
            if (g_told || waited < pause) return;
            g_late = dead ? 0 : waited;
            g_void = false;
            g_seen = waited || e.seen != vdev::picture() ? e.seen : "";
        } else if (waited < g_late || (g_late && !e.f.down && !g_told)) {
            return;  // a press that was made to wait is not missed for it
        }
        g_later.pop_front();
        const bool tap = std::max(std::abs(g_last.x - g_first.x), std::abs(g_last.y - g_first.y)) <= kTapPx;
        if (!g_seen.empty() && (e.lands ? g_seen[0] == '~' || other_card(g_seen)
                                        : !e.f.down && tap && g_seen != vdev::picture())) {
            drop_press();
            continue;
        }
        show(e.f);
    }
}
bool touch_answers() {
    touch_step();
    if (g_silent == 0) return true;
    g_heard = vdev::now_us();
    --g_silent;
    return false;
}
bool tell_driver() {
    g_heard = vdev::now_us();
    if (g_finger.down) g_last = g_finger;
    if (g_finger.down && !g_told) g_first = g_finger;
    return g_told = g_finger.down;
}

#if defined(CONFIG_TINY_BOARD_RETERMINAL)
struct Gt911 : vdev::I2cChip {
    uint16_t ptr = 0;
    uint8_t addr;
    explicit Gt911(uint8_t a) : addr(a) { name = a == 0x14 ? "gt911" : "gt911@5d"; }
    // INT low at the reset edge selects 0x5D, high selects 0x14. The driver
    // asks for 0x14 first, so only that address answers here.
    bool powered() override { return vdev::pin(PIN_TOUCH_EN) && vdev::pin(PIN_TOUCH_RST) && addr == 0x14 && touch_answers(); }
    uint8_t get(uint16_t r) {
        static const uint8_t id[4] = {'9', '1', '1', 0};
        if (r >= 0x8140 && r < 0x8144) return id[r - 0x8140];
        // Portrait-native digitizer, 480 x 800.
        if (r >= 0x8146 && r < 0x814A) { const uint16_t v[2] = {480, 800}; return (uint8_t)(v[(r - 0x8146) / 2] >> 8 * (r & 1)); }
        if (r == 0x814E) { const bool was = g_told; return tell_driver() ? 0x81 : was ? 0x80 : 0; }
        if (r >= 0x8150 && r < 0x8158) {
            // Inverse of tiny_touch's transform(): glass (x,y) in 800x480 back
            // to the sensor's portrait frame.
            const int sx = 479 - g_finger.y, sy = 799 - g_finger.x;
            const uint16_t v[4] = {(uint16_t)sx, (uint16_t)sy, 40, 0};
            const int i = r - 0x8150;
            return (uint8_t)(v[i / 2] >> 8 * (i & 1));
        }
        return 0;
    }
    void xfer(const uint8_t *w, size_t wn, uint8_t *r, size_t rn) override {
        if (wn >= 2) ptr = (uint16_t)(w[0] << 8 | w[1]);
        for (size_t i = 0; i < rn; ++i) r[i] = get((uint16_t)(ptr + i));
    }
};
#endif

#if defined(CONFIG_TINY_BOARD_FNK0104S)
struct Ft6336 : Regs {
    Ft6336() { name = "ft6336"; }
    bool powered() override { return vdev::pin(PIN_TOUCH_RST) && touch_answers(); }
    uint8_t get(uint8_t r) override {
        switch (r) {
            case 0x02: return vdev::take_fault("touch_garbage") ? 0xFF : tell_driver() ? 1 : 0;
            case 0x03: return (uint8_t)((g_finger.down ? 0x80 : 0x40) | g_finger.x >> 8);
            case 0x04: return (uint8_t)g_finger.x;
            case 0x05: return (uint8_t)(g_finger.y >> 8);
            case 0x06: return (uint8_t)g_finger.y;
            case 0x07: return 40;
            case 0xA3: return 0x64;
            case 0xA8: return 0x11;
            default: return reg[r];
        }
    }
};
#endif

#if defined(CONFIG_TINY_BOARD_AMOLED18)
struct Tca9554 : Regs {
    Tca9554() { name = "tca9554"; reg[1] = 0xFF; reg[3] = 0xFF; }
    bool out(int bit) const { return !(reg[3] >> bit & 1) && (reg[1] >> bit & 1); }
} g_tca;
struct Cst820 : Regs {
    Cst820() { name = "cst820"; }
    // Rail and reset both hang off the expander.
    bool powered() override { return g_tca.out(TCA_BIT_DSI_PWR_EN) && g_tca.out(TCA_BIT_TOUCH_RST) && touch_answers(); }
    uint8_t get(uint8_t r) override {
        switch (r) {
            case 0x01: return 0;  // gesture engine: not modelled
            case 0x02: return vdev::take_fault("touch_garbage") ? 0xFF : tell_driver() ? 1 : 0;
            case 0x03: return (uint8_t)((g_finger.down ? 0x80 : 0x40) | g_finger.x >> 8);
            case 0x04: return (uint8_t)g_finger.x;
            case 0x05: return (uint8_t)(g_finger.y >> 8);
            case 0x06: return (uint8_t)g_finger.y;
            case 0xA7: return 0xB7;
            default: return reg[r];
        }
    }
};
struct Qmi8658 : Regs {
    Qmi8658() { name = "qmi8658"; }
    uint8_t get(uint8_t r) override {
        if (r == 0x00) return 0x05;
        if (r >= 0x35 && r < 0x3B) {
            if (!(reg[0x08] & 1)) return 0;  // accelerometer off
            const char *k[3] = {"accel_x_g", "accel_y_g", "accel_z_g"};
            const int16_t v = le(input(k[(r - 0x35) / 2]) * 16384);
            return (uint8_t)((uint16_t)v >> 8 * ((r - 0x35) & 1));
        }
        return reg[r];
    }
};
struct Axp2101 : Regs {
    Axp2101() { name = "axp2101"; }
    uint8_t get(uint8_t r) override {
        const bool usb = input("usb_present") != 0, bat = input("battery_present") != 0;
        const double ma = input("battery_ma");
        const int mv = (int)input("battery_mv"), vbus = usb ? 5000 : 0;
        switch (r) {
            case 0x00: return (uint8_t)((usb ? 1 << 5 : 0) | (bat ? 1 << 3 : 0));
            case 0x01: {
                const int dir = ma > 0 ? 1 : ma < 0 ? 2 : 0;
                const int chg = usb && input("battery_percent") >= 100 ? 4 : ma > 0 ? 2 : 5;
                return (uint8_t)(dir << 5 | chg);
            }
            case 0x03: return 0x4A;
            case 0x34: return (uint8_t)(bat ? mv >> 8 : 0);
            case 0x35: return (uint8_t)(bat ? mv : 0);
            case 0x38: return (uint8_t)(vbus >> 8);
            case 0x39: return (uint8_t)vbus;
            case 0x3A: return (uint8_t)((usb ? 4900 : mv) >> 8);
            case 0x3B: return (uint8_t)(usb ? 4900 : mv);
            case 0xA4: return (uint8_t)input("battery_percent");
            default: return reg[r];
        }
    }
    void put(uint8_t r, uint8_t v) override {
        if (r >= 0x48 && r <= 0x4A) reg[r] &= (uint8_t)~v;  // write 1 to clear
        else reg[r] = v;
    }
} g_axp;
struct Pcf85063 : Regs {
    RtcRegs rtc;
    Pcf85063() { name = "pcf85063"; }
    void latch() override {
        time_t n = rtc.now();
        tm t;
        gmtime_r(&n, &t);
        reg[4] = (uint8_t)(bcd(t.tm_sec) | (input("rtc_valid") != 0 ? 0 : 0x80));
        reg[5] = bcd(t.tm_min); reg[6] = bcd(t.tm_hour); reg[7] = bcd(t.tm_mday);
        reg[8] = (uint8_t)t.tm_wday; reg[9] = bcd(t.tm_mon + 1); reg[10] = bcd(t.tm_year % 100);
    }
    void put(uint8_t r, uint8_t v) override {
        reg[r] = v;
        if (r != 10) return;
        tm t = {};
        t.tm_sec = unbcd(reg[4] & 0x7F); t.tm_min = unbcd(reg[5]); t.tm_hour = unbcd(reg[6]);
        t.tm_mday = unbcd(reg[7]); t.tm_mon = unbcd(reg[9]) - 1; t.tm_year = 100 + unbcd(reg[10]);
        rtc.set(t);
    }
};
#endif

#if defined(CONFIG_TINY_BOARD_RETERMINAL)
struct Pcf8563 : Regs {
    RtcRegs rtc;
    Pcf8563() { name = "pcf8563"; }
    void latch() override {
        time_t n = rtc.now();
        tm t;
        gmtime_r(&n, &t);
        reg[2] = (uint8_t)(bcd(t.tm_sec) | (input("rtc_valid") != 0 ? 0 : 0x80));
        reg[3] = bcd(t.tm_min); reg[4] = bcd(t.tm_hour); reg[5] = bcd(t.tm_mday);
        reg[6] = (uint8_t)t.tm_wday; reg[7] = bcd(t.tm_mon + 1); reg[8] = bcd(t.tm_year % 100);
    }
    void put(uint8_t r, uint8_t v) override {
        reg[r] = v;
        if (r != 8) return;
        tm t = {};
        t.tm_sec = unbcd(reg[2] & 0x7F); t.tm_min = unbcd(reg[3]); t.tm_hour = unbcd(reg[4]);
        t.tm_mday = unbcd(reg[5]); t.tm_mon = unbcd(reg[7] & 0x1F) - 1; t.tm_year = 100 + unbcd(reg[8]);
        rtc.set(t);
    }
};
struct Bq27220 : Regs {
    Bq27220() { name = "bq27220"; }
    void latch() override {
        const auto w16 = [&](int r, int v) { reg[r] = (uint8_t)v; reg[r + 1] = (uint8_t)(v >> 8); };
        const double pct = input("battery_percent"), ma = input("battery_ma");
        const int full = 750;  // the pack's design capacity (sticky_battery.cpp)
        if ((reg[0] | reg[1] << 8) == 0x0001) w16(0x40, 0x0220);  // DEVICE_NUMBER
        w16(0x06, (int)lround((input("temperature_c") + 273.15) * 10));
        w16(0x08, (int)input("battery_mv"));
        w16(0x0A, (ma <= 0 ? 1 : 0) | (input("battery_present") != 0 ? 1 << 3 : 0) | (pct >= 100 ? 1 << 9 : 0));
        w16(0x0C, (int)ma); w16(0x14, (int)ma);
        w16(0x10, (int)(full * pct / 100)); w16(0x12, full); w16(0x3C, full);
        w16(0x2C, (int)pct); w16(0x2E, 100);
    }
};
struct Sht40 : vdev::I2cChip {
    Sht40() { name = "sht40"; }
    static uint8_t crc(const uint8_t *d) {
        uint8_t c = 0xFF;
        for (int i = 0; i < 2; ++i) {
            c ^= d[i];
            for (int b = 0; b < 8; ++b) c = (uint8_t)(c & 0x80 ? c << 1 ^ 0x31 : c << 1);
        }
        return c;
    }
    void xfer(const uint8_t *, size_t, uint8_t *r, size_t rn) override {
        if (rn != 6) return;
        const auto t = (uint16_t)lround((input("temperature_c") + 45) / 175 * 65535);
        const auto h = (uint16_t)lround((input("humidity_percent") + 6) / 125 * 65535);
        r[0] = (uint8_t)(t >> 8); r[1] = (uint8_t)t; r[2] = crc(r);
        r[3] = (uint8_t)(h >> 8); r[4] = (uint8_t)h; r[5] = crc(r + 3);
        if (vdev::take_fault("sht40_crc")) r[2] ^= 0xFF;
    }
};
struct Lsm6ds3 : Regs {
    Lsm6ds3() { name = "lsm6ds3"; }
    uint8_t get(uint8_t r) override {
        if (r == 0x0F) return 0x6A;
        const char *k[6] = {"gyro_x_dps", "gyro_y_dps", "gyro_z_dps", "accel_x_g", "accel_y_g", "accel_z_g"};
        if (r >= 0x22 && r < 0x2E) {
            const int i = (r - 0x22) / 2;
            if (!(reg[i < 3 ? 0x11 : 0x10] & 0xF0)) return 0;  // that half is powered down
            const int16_t v = le(input(k[i]) / (i < 3 ? 0.00875 : 0.000061));
            return (uint8_t)((uint16_t)v >> 8 * (r & 1));
        }
        return reg[r];
    }
};
#endif

#if !defined(CONFIG_TINY_BOARD_RETERMINAL)
// Presence only: the ES8311 register map lives in esp_codec_dev, which the
// audio model replaces (audio.cpp).
struct Es8311 : Regs { Es8311() { name = "es8311"; } };
#endif

}  // namespace

namespace vdev {
std::string picture() {
    const Canvas *c = sticky_display_canvas();
    return std::to_string(tiny_display_card_gen()) + "/" + std::to_string(c ? (int)c->rotation() : 0) +
           (tiny_lock_is_locked() ? "/locked/" : "/open/") + tiny_display_current_card_id();
}
std::string shown() { return (glass_between() ? "~" : "") + picture(); }
void touch(bool down, int x, int y, bool cut, const std::string &seen) {
    const bool was_down = g_pressed;
    g_pressed = down;
    if (cut) {
        if (!was_down) return;
        while (!g_later.empty()) {  // of this press only: an earlier one is behind its landing
            const bool landing = g_later.back().lands;
            g_later.pop_back();
            if (landing) return;  // it never got to the glass
        }
        if (g_told) g_silent = 4;
        g_seen.clear();
    }
    const bool lands = down && !was_down;
    g_later.push_back({now_us(), lands, {down, x, y}, !lands ? "" : seen.empty() ? picture() : seen});
    if (cut) g_late = 0;
    touch_step();
}
void pmu_key(bool long_press) {
    (void)long_press;
#if defined(CONFIG_TINY_BOARD_AMOLED18)
    g_axp.reg[0x49] |= long_press ? 1 << 2 : 1 << 3;
#endif
}
void board_chips() {
#if defined(CONFIG_TINY_BOARD_RETERMINAL)
    i2c_attach(0, PIN_TOUCH_SDA, PIN_TOUCH_SCL, 0x14, new Gt911(0x14));
    const int a = PIN_SENSOR_SDA, c = PIN_SENSOR_SCL;
    i2c_attach(1, a, c, BQ27220_I2C_ADDR, new Bq27220);
    i2c_attach(1, a, c, PCF8563_I2C_ADDR, new Pcf8563);
    i2c_attach(1, a, c, SHT40_I2C_ADDR, new Sht40);
    i2c_attach(1, a, c, LSM6DS3_I2C_ADDR, new Lsm6ds3);
#else
    const int a = PIN_I2C_SDA, c = PIN_I2C_SCL;
    i2c_attach(0, a, c, ES8311_I2C_ADDR, new Es8311);
#if defined(CONFIG_TINY_BOARD_FNK0104S)
    i2c_attach(0, a, c, FT6336_I2C_ADDR, new Ft6336);
#else
    i2c_attach(0, a, c, TCA9554_I2C_ADDR, &g_tca);
    i2c_attach(0, a, c, CST820_I2C_ADDR, new Cst820);
    i2c_attach(0, a, c, AXP2101_I2C_ADDR, &g_axp);
    i2c_attach(0, a, c, PCF85063_I2C_ADDR, new Pcf85063);
    i2c_attach(0, a, c, QMI8658_I2C_ADDR, new Qmi8658);
#endif
    drive(PIN_TOUCH_INT, 1);
#endif
    drive(PIN_BTN_OK, 1);
    if (PIN_BTN_UP >= 0) drive(PIN_BTN_UP, 1);
    if (PIN_BTN_DOWN >= 0) drive(PIN_BTN_DOWN, 1);
}
}  // namespace vdev

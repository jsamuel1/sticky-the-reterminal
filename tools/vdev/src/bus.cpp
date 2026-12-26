// bus.cpp — GPIO, I2C, SPI, LEDC and ADC as the drivers see them.
//
// Transfers complete in zero virtual time: bus speed is not modelled, so no
// number derived from virtual time says anything about real bus latency. An
// i2c_timeout fault does cost the timeout the driver asked for.
#include <algorithm>

#include "cJSON.h"
#include "pin_config.h"
#include "vdev.h"

using vdev::HostScope;

// ---- GPIO -------------------------------------------------------------------
namespace {
struct Pin {
    gpio_mode_t mode = GPIO_MODE_DISABLE;
    int out = 0, ext = -1;         // ext: -1 = nothing outside drives it
    bool pull_up = false, pull_down = false, held = false;
    gpio_int_type_t intr = GPIO_INTR_DISABLE;
    bool intr_on = true;
    gpio_isr_t isr = nullptr;
    void *arg = nullptr;
};
Pin g_pins[GPIO_NUM_MAX];
bool g_isr_service = false;

bool ok(gpio_num_t p) { return GPIO_IS_VALID_GPIO(p); }
int level(int p) {
    const Pin &g = g_pins[p];
    if (g.mode == GPIO_MODE_OUTPUT || g.mode == GPIO_MODE_INPUT_OUTPUT) return g.out;
    if (g.ext >= 0) return g.ext;
    return g.pull_up ? 1 : 0;
}
void edge(int p, int before) {
    const int now = level(p);
    Pin &g = g_pins[p];
    if (!g.isr || !g.intr_on) return;
    const bool fire = (g.intr == GPIO_INTR_POSEDGE && !before && now) ||
                      (g.intr == GPIO_INTR_NEGEDGE && before && !now) ||
                      (g.intr == GPIO_INTR_ANYEDGE && before != now);
    if (fire) g.isr(g.arg);
}
void output_changed(int p) {
#if defined(PIN_EPD_RST)
    if (p == PIN_EPD_RST) vdev::glass_reset_pin(level(p));
#endif
#if defined(PIN_AUDIO_EN)
    if (p == PIN_AUDIO_EN) { HostScope hs; vdev::pa_changed(); }
#endif
    (void)p;
}
}  // namespace

namespace vdev {
int pin(int p) { return ok(p) ? level(p) : 0; }
void drive(int p, int v) {
    if (!ok(p)) return;
    const int before = level(p);
    g_pins[p].ext = v;
    edge(p, before);
}
}  // namespace vdev

extern "C" {
esp_err_t gpio_config(const gpio_config_t *c) {
    for (int p = 0; p < GPIO_NUM_MAX; ++p) {
        if (!(c->pin_bit_mask >> p & 1)) continue;
        g_pins[p].mode = c->mode;
        g_pins[p].pull_up = c->pull_up_en == GPIO_PULLUP_ENABLE;
        g_pins[p].pull_down = c->pull_down_en == GPIO_PULLDOWN_ENABLE;
        g_pins[p].intr = c->intr_type;
        output_changed(p);
    }
    return ESP_OK;
}
esp_err_t gpio_reset_pin(gpio_num_t p) {
    if (!ok(p)) return ESP_ERR_INVALID_ARG;
    const int ext = g_pins[p].ext;
    g_pins[p] = Pin{};
    g_pins[p].ext = ext;
    g_pins[p].pull_up = true;
    return ESP_OK;
}
esp_err_t gpio_set_direction(gpio_num_t p, gpio_mode_t m) {
    if (!ok(p)) return ESP_ERR_INVALID_ARG;
    g_pins[p].mode = m;
    output_changed(p);
    return ESP_OK;
}
esp_err_t gpio_set_level(gpio_num_t p, uint32_t v) {
    if (!ok(p)) return ESP_ERR_INVALID_ARG;
    if (g_pins[p].held) return ESP_OK;
    g_pins[p].out = v ? 1 : 0;
    output_changed(p);
    return ESP_OK;
}
int gpio_get_level(gpio_num_t p) { return ok(p) ? level(p) : 0; }
esp_err_t gpio_pullup_en(gpio_num_t p) { g_pins[p].pull_up = true; return ESP_OK; }
esp_err_t gpio_pullup_dis(gpio_num_t p) { g_pins[p].pull_up = false; return ESP_OK; }
esp_err_t gpio_pulldown_en(gpio_num_t p) { g_pins[p].pull_down = true; return ESP_OK; }
esp_err_t gpio_pulldown_dis(gpio_num_t p) { g_pins[p].pull_down = false; return ESP_OK; }
esp_err_t gpio_hold_en(gpio_num_t p) { g_pins[p].held = true; return ESP_OK; }
esp_err_t gpio_hold_dis(gpio_num_t p) { g_pins[p].held = false; return ESP_OK; }
void gpio_deep_sleep_hold_en(void) {}
void gpio_deep_sleep_hold_dis(void) {}
esp_err_t gpio_install_isr_service(int) {
    if (g_isr_service) return ESP_ERR_INVALID_STATE;
    g_isr_service = true;
    return ESP_OK;
}
esp_err_t gpio_isr_handler_add(gpio_num_t p, gpio_isr_t fn, void *arg) {
    if (!g_isr_service) return ESP_ERR_INVALID_STATE;
    g_pins[p].isr = fn;
    g_pins[p].arg = arg;
    return ESP_OK;
}
esp_err_t gpio_isr_handler_remove(gpio_num_t p) { g_pins[p].isr = nullptr; return ESP_OK; }
esp_err_t gpio_set_intr_type(gpio_num_t p, gpio_int_type_t t) { g_pins[p].intr = t; return ESP_OK; }
esp_err_t gpio_intr_enable(gpio_num_t p) { g_pins[p].intr_on = true; return ESP_OK; }
esp_err_t gpio_intr_disable(gpio_num_t p) { g_pins[p].intr_on = false; return ESP_OK; }
esp_err_t gpio_wakeup_enable(gpio_num_t, gpio_int_type_t) { return ESP_OK; }
esp_err_t gpio_wakeup_disable(gpio_num_t) { return ESP_OK; }
}

// ---- I2C --------------------------------------------------------------------
struct VdevI2cBus { int port, sda, scl; };
struct VdevI2cDev { VdevI2cBus *bus; uint8_t addr; };
namespace {
struct Slot { int port, sda, scl; uint8_t addr; vdev::I2cChip *chip; uint64_t ok, failed; };
std::vector<Slot> g_slots;
std::map<int, VdevI2cBus *> g_buses;

Slot *find(VdevI2cBus *b, uint8_t addr) {
    for (Slot &s : g_slots)
        // The pins must match the board, as they must on real copper.
        if (s.port == b->port && s.sda == b->sda && s.scl == b->scl && s.addr == addr) return &s;
    return nullptr;
}
// The address phase, the same for a probe and a transfer: does anyone answer?
// ESP_ERR_NOT_FOUND = NACK.
esp_err_t address(Slot *s, int ms) {
    const std::string which = s ? std::string("i2c_nack:") + s->chip->name : "";
    if (vdev::take_fault("i2c_timeout") ||
        (s && vdev::take_fault((std::string("i2c_timeout:") + s->chip->name).c_str()))) {
        if (s) ++s->failed;
        if (vdev::in_task()) vdev::sleep_us((int64_t)std::max(ms, 0) * 1000);
        return ESP_ERR_TIMEOUT;
    }
    if (!s || !s->chip->powered() || vdev::take_fault("i2c_nack") || vdev::take_fault(which.c_str())) {
        if (s) ++s->failed;
        return ESP_ERR_NOT_FOUND;
    }
    return ESP_OK;
}
esp_err_t xfer(VdevI2cBus *b, uint8_t addr, const uint8_t *w, size_t wn, uint8_t *r, size_t rn, int ms) {
    HostScope hs;
    Slot *s = find(b, addr);
    const esp_err_t e = address(s, ms);
    // IDF v5.4 reports an address NACK as INVALID_STATE on a transfer.
    if (e != ESP_OK) return e == ESP_ERR_NOT_FOUND ? ESP_ERR_INVALID_STATE : e;
    s->chip->xfer(w, wn, r, rn);
    ++s->ok;
    return ESP_OK;
}
}  // namespace
namespace vdev {
void i2c_attach(int port, int sda, int scl, uint8_t addr, I2cChip *c) {
    g_slots.push_back({port, sda, scl, addr, c, 0, 0});
}
bool i2c_has(const std::string &chip) {
    for (const Slot &s : g_slots) if (chip == s.chip->name) return true;
    return false;
}
void i2c_stats(cJSON *obj) {
    for (const Slot &s : g_slots) {
        cJSON *o = cJSON_AddObjectToObject(obj, s.chip->name);
        cJSON_AddNumberToObject(o, "addr", s.addr);
        cJSON_AddNumberToObject(o, "transfers", (double)s.ok);
        cJSON_AddNumberToObject(o, "failed", (double)s.failed);
    }
}
}  // namespace vdev
extern "C" {
esp_err_t i2c_new_master_bus(const i2c_master_bus_config_t *c, i2c_master_bus_handle_t *out) {
    HostScope hs;
    if (g_buses.count(c->i2c_port)) return ESP_ERR_INVALID_STATE;
    *out = g_buses[c->i2c_port] = new VdevI2cBus{c->i2c_port, c->sda_io_num, c->scl_io_num};
    return ESP_OK;
}
esp_err_t i2c_master_bus_add_device(i2c_master_bus_handle_t b, const i2c_device_config_t *c, i2c_master_dev_handle_t *out) {
    HostScope hs;
    if (!b) return ESP_ERR_INVALID_ARG;
    *out = new VdevI2cDev{b, (uint8_t)c->device_address};
    return ESP_OK;
}
esp_err_t i2c_master_bus_rm_device(i2c_master_dev_handle_t d) { HostScope hs; delete d; return ESP_OK; }
esp_err_t i2c_master_bus_reset(i2c_master_bus_handle_t) { return ESP_OK; }
esp_err_t i2c_master_probe(i2c_master_bus_handle_t b, uint16_t addr, int ms) {
    HostScope hs;
    return address(find(b, (uint8_t)addr), ms);
}
esp_err_t i2c_master_transmit(i2c_master_dev_handle_t d, const uint8_t *w, size_t n, int ms) { return xfer(d->bus, d->addr, w, n, nullptr, 0, ms); }
esp_err_t i2c_master_receive(i2c_master_dev_handle_t d, uint8_t *r, size_t n, int ms) { return xfer(d->bus, d->addr, nullptr, 0, r, n, ms); }
esp_err_t i2c_master_transmit_receive(i2c_master_dev_handle_t d, const uint8_t *w, size_t wn, uint8_t *r, size_t rn, int ms) {
    return xfer(d->bus, d->addr, w, wn, r, rn, ms);
}
esp_err_t i2c_master_multi_buffer_transmit(i2c_master_dev_handle_t d, i2c_master_transmit_multi_buffer_info_t *b, size_t n, int ms) {
    std::vector<uint8_t> all;
    HostScope hs;
    for (size_t i = 0; i < n; ++i) all.insert(all.end(), b[i].write_buffer, b[i].write_buffer + b[i].buffer_size);
    return xfer(d->bus, d->addr, all.data(), all.size(), nullptr, 0, ms);
}
}

// ---- SPI --------------------------------------------------------------------
struct VdevSpiDev { int cs; };
namespace { bool g_spi_up[3] = {}; }
extern "C" {
esp_err_t spi_bus_initialize(spi_host_device_t h, const spi_bus_config_t *, int) {
    if (vdev::take_fault("spi_init")) return ESP_ERR_NO_MEM;
    if (g_spi_up[h]) return ESP_ERR_INVALID_STATE;
    g_spi_up[h] = true;
    return ESP_OK;
}
esp_err_t spi_bus_free(spi_host_device_t h) { g_spi_up[h] = false; return ESP_OK; }
esp_err_t spi_bus_add_device(spi_host_device_t h, const spi_device_interface_config_t *c, spi_device_handle_t *out) {
    HostScope hs;
    if (!g_spi_up[h]) return ESP_ERR_INVALID_STATE;
    *out = new VdevSpiDev{c->spics_io_num};
    return ESP_OK;
}
esp_err_t spi_device_transmit(spi_device_handle_t, spi_transaction_t *t) {
    if (vdev::take_fault("spi_tx")) return ESP_ERR_TIMEOUT;
#if defined(PIN_EPD_DC)
    HostScope hs;
    vdev::glass_spi(vdev::pin(PIN_EPD_DC), (const uint8_t *)t->tx_buffer, t->length / 8);
#else
    (void)t;
#endif
    return ESP_OK;
}
}

// ---- LEDC: buzzer tone on the reTerminal, backlight on the FNK0104S ----------
namespace {
struct { uint32_t hz; } g_timers[4];
struct { int gpio = -1, timer = 0; uint32_t pending = 0, duty = 0; } g_chan[4];
void ledc_publish(int c) {
    HostScope hs;
#if defined(PIN_LCD_BL)
    if (g_chan[c].gpio == PIN_LCD_BL) {
        // Duty is 0..1023 of the driver's 10-bit timer.
        vdev::glass().brightness = (int)((g_chan[c].duty * 100 + 511) / 1023);
        return;
    }
#endif
#if defined(PIN_BUZZER)
    if (g_chan[c].gpio == PIN_BUZZER) {
        cJSON *e = vdev::event("buzzer");
        cJSON_AddNumberToObject(e, "hz", g_chan[c].duty ? g_timers[g_chan[c].timer].hz : 0);
        cJSON_AddNumberToObject(e, "duty", g_chan[c].duty);
        cJSON_AddNumberToObject(e, "duty_max", 1024);
        vdev::emit(e);
    }
#endif
}
}  // namespace
extern "C" {
esp_err_t ledc_timer_config(const ledc_timer_config_t *c) {
    if (vdev::take_fault("ledc")) return ESP_FAIL;
    g_timers[c->timer_num].hz = c->freq_hz;
    return ESP_OK;
}
esp_err_t ledc_channel_config(const ledc_channel_config_t *c) {
    if (vdev::take_fault("ledc")) return ESP_FAIL;
    g_chan[c->channel].gpio = c->gpio_num;
    g_chan[c->channel].timer = c->timer_sel;
    g_chan[c->channel].pending = g_chan[c->channel].duty = c->duty;
    if (c->duty == 0 && c->gpio_num >= 0) {
#if defined(PIN_LCD_BL)
        if (c->gpio_num == PIN_LCD_BL) vdev::glass().brightness = 0;
#endif
    }
    return ESP_OK;
}
esp_err_t ledc_set_freq(ledc_mode_t, ledc_timer_t t, uint32_t hz) {
    if (vdev::take_fault("ledc")) return ESP_FAIL;
    g_timers[t].hz = hz;
    return ESP_OK;
}
esp_err_t ledc_set_duty(ledc_mode_t, ledc_channel_t c, uint32_t d) {
    if (vdev::take_fault("ledc")) return ESP_FAIL;
    g_chan[c].pending = d;
    return ESP_OK;
}
esp_err_t ledc_update_duty(ledc_mode_t, ledc_channel_t c) {
    g_chan[c].duty = g_chan[c].pending;
    ledc_publish(c);
    return ESP_OK;
}
}

// ---- ADC: the FNK0104S battery divider --------------------------------------
struct VdevAdc { int unit; };
struct VdevCali { int unit; };
extern "C" {
esp_err_t adc_oneshot_io_to_channel(int io, adc_unit_t *u, adc_channel_t *c) {
    if (io < 1 || io > 20) return ESP_ERR_NOT_FOUND;  // S3: ADC1 = 1..10, ADC2 = 11..20
    *u = io <= 10 ? ADC_UNIT_1 : ADC_UNIT_2;
    *c = (io - 1) % 10;
    return ESP_OK;
}
esp_err_t adc_oneshot_new_unit(const adc_oneshot_unit_init_cfg_t *c, adc_oneshot_unit_handle_t *out) {
    HostScope hs;
    if (vdev::take_fault("adc")) return ESP_ERR_NOT_FOUND;
    *out = new VdevAdc{c->unit_id};
    return ESP_OK;
}
esp_err_t adc_oneshot_del_unit(adc_oneshot_unit_handle_t u) { HostScope hs; delete u; return ESP_OK; }
esp_err_t adc_oneshot_config_channel(adc_oneshot_unit_handle_t, adc_channel_t, const adc_oneshot_chan_cfg_t *) { return ESP_OK; }
// "raw" is the pin in mV: the calibration curve belongs to the silicon and is
// not modelled. Noise alternates by +/- battery_noise_mv/2 at the pin.
esp_err_t adc_oneshot_read(adc_oneshot_unit_handle_t, adc_channel_t, int *raw) {
    static int n = 0;
    if (vdev::take_fault("adc")) return ESP_ERR_TIMEOUT;
    const double noise = vdev::input("battery_noise_mv") / 2;
    *raw = (int)(vdev::input("battery_mv") / 2 + (n++ % 2 ? noise : -noise));
    return ESP_OK;
}
esp_err_t adc_cali_create_scheme_curve_fitting(const adc_cali_curve_fitting_config_t *c, adc_cali_handle_t *out) {
    HostScope hs;
    if (vdev::take_fault("adc_cali")) return ESP_ERR_NOT_SUPPORTED;
    *out = new VdevCali{c->unit_id};
    return ESP_OK;
}
esp_err_t adc_cali_raw_to_voltage(adc_cali_handle_t, int raw, int *mv) { *mv = raw; return ESP_OK; }
}

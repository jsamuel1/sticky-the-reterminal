// audio.cpp — microphone and speaker at the I2S DMA boundary.
//
// Samples move at the configured rate in virtual time, through a DMA ring of
// the size the driver asked for. The rate and the ring arithmetic are exact;
// analogue behaviour (gain, noise, cone, room) does not exist here, so nothing
// in this file supports an acoustic claim.
//
//   RX  the ring fills while the channel is enabled. Nobody reading = the
//       oldest frames are lost and counted as overrun, as the IDF driver does.
//   TX  the ring drains in real time. What reaches the amplifier is captured
//       as it plays, not as it is queued. An empty ring plays zeros (the
//       firmware sets auto_clear), and those zeros are in the capture; they
//       count as underrun only between two writes of one sound.
//
// reTerminal: PDM microphone only; its sound is a piezo on LEDC (bus.cpp).
// Colour boards: ES8311, one stereo stream each way, microphone on the left
// slot. Writing codec registers is esp_codec_dev's job and is not modelled.
#include <algorithm>
#include <deque>

#include "cJSON.h"
#include "pin_config.h"
#include "vdev.h"

using vdev::HostScope;

struct VdevI2s {
    bool tx = false, pdm = false, on = false, ready = false;
    uint32_t rate = 16000, ring = 0, desc = 240;  // frames
    int slots = 2;
    int64_t t0 = 0;                    // enable time
    uint64_t moved = 0;                // frames consumed (RX) / played (TX)
    std::deque<int16_t> fifo;          // TX: queued and not yet played, left slot
    int64_t last_read = -1;            // when the last read returned
};

namespace {

std::vector<int16_t> g_mic;            // mono fixture, 16 kHz
size_t g_mic_pos = 0;
bool g_mic_loop = false;
bool g_host_mic = false;               // opt-in: replaces the fixture while on
std::deque<int16_t> g_live;            // what it heard and nobody has read yet
constexpr size_t kLiveMax = 10 * 16000, kLiveLead = 1600;
std::deque<int16_t> g_out;             // left channel, amplifier on, newest 60 s
constexpr size_t kOutMax = 60 * 16000;
uint64_t g_out_dropped = 0;
struct {
    uint64_t rx_frames, rx_overrun, tx_frames, tx_underrun, tx_muted, reads, read_timeouts, writes, write_timeouts;
    int channels, peak_channels;
} g_st = {};
bool g_codec = false;
VdevI2s *g_tx = nullptr;
bool g_amp = false;                    // the amplifier as the last frame met it
int64_t g_pa_since = 0, g_last_write = -1;
uint64_t g_gap = 0;                    // zeros played since the ring ran dry

int64_t frames_at(const VdevI2s *h) { return (vdev::now_us() - h->t0) * h->rate / 1000000; }

int16_t mic_sample() {
    if (g_host_mic) {
        if (g_live.empty()) return 0;
        const int16_t v = g_live.front();
        g_live.pop_front();
        return v;
    }
    if (g_mic_pos >= g_mic.size()) {
        if (!g_mic_loop || g_mic.empty()) return 0;
        g_mic_pos = 0;
    }
    return g_mic[g_mic_pos++];
}
void skip_mic(uint64_t n) { while (n--) mic_sample(); }

bool mic_wired(const VdevI2s *h) {
#if defined(CONFIG_TINY_BOARD_RETERMINAL)
    // The rail must be on and the pins taken back from USB-Serial-JTAG.
    return h->pdm && vdev::pin(PIN_MIC_EN) && !USB_SERIAL_JTAG.conf0.usb_pad_enable;
#else
    return !h->pdm && g_codec;
#endif
}

void capture(int16_t v, size_t n) {
    if (n > kOutMax) { g_out_dropped += n - kOutMax; n = kOutMax; }
    g_out.insert(g_out.end(), n, v);
    while (g_out.size() > kOutMax) { g_out.pop_front(); ++g_out_dropped; }
}

// Play everything due by now. Must run before the ring, the amplifier or the
// capture is looked at or changed.
void play() {
    VdevI2s *h = g_tx;
    if (!h || !h->on) return;
    HostScope hs;
    int64_t due = frames_at(h) - (int64_t)h->moved;
    if (due <= 0) return;
    h->moved += (uint64_t)due;
    for (; due > 0 && !h->fifo.empty(); --due) {
        if (g_amp) capture(h->fifo.front(), 1); else ++g_st.tx_muted;
        h->fifo.pop_front();
    }
    if (due > 0 && g_amp) { capture(0, (size_t)due); g_gap += (uint64_t)due; }
}

}  // namespace

volatile vdev_usj_t USB_SERIAL_JTAG = {{1}};  // the pads belong to USB after a reset

namespace vdev {
void pa_changed() {
    if (pa_on() == g_amp) return;
    play();
    g_amp = !g_amp;
    g_gap = 0;
    g_pa_since = now_us();
    cJSON *e = event("amp");
    cJSON_AddBoolToObject(e, "on", g_amp);
    emit(e);
}
bool pa_on() {
#if defined(PIN_AUDIO_EN)
    return pin(PIN_AUDIO_EN) == AUDIO_EN_ON_LEVEL;
#else
    return false;
#endif
}
// 16-bit PCM WAV, mono or first channel, 16 kHz only: no resampling here.
bool mic_load(const std::string &path, bool loop) {
    HostScope hs;
    FILE *f = fopen(path.c_str(), "rb");
    if (!f) return false;
    std::vector<uint8_t> d;
    uint8_t buf[65536];
    for (size_t n; (n = fread(buf, 1, sizeof buf, f)) > 0;) d.insert(d.end(), buf, buf + n);
    fclose(f);
    if (d.size() < 44 || memcmp(d.data(), "RIFF", 4) || memcmp(&d[8], "WAVE", 4)) return false;
    const auto u32 = [&](size_t i) { return (uint32_t)(d[i] | d[i + 1] << 8 | d[i + 2] << 16) | (uint32_t)d[i + 3] << 24; };
    int ch = 0, bits = 0;
    uint32_t rate = 0;
    for (size_t p = 12; p + 8 <= d.size();) {
        const size_t n = u32(p + 4), b = p + 8;
        if (!memcmp(&d[p], "fmt ", 4) && b + 16 <= d.size()) {
            ch = d[b + 2]; rate = u32(b + 4); bits = d[b + 14];
        } else if (!memcmp(&d[p], "data", 4)) {
            if (rate != 16000 || bits != 16 || ch < 1) return false;
            g_mic.clear();
            const size_t end = std::min(d.size(), b + n);
            for (size_t i = b; i + 2 <= end; i += 2 * (size_t)ch) g_mic.push_back((int16_t)(d[i] | d[i + 1] << 8));
            g_mic_pos = 0;
            g_mic_loop = loop;
            return true;
        }
        p = b + n + (n & 1);
    }
    return false;
}
// Both edges empty the buffer: nothing said before "on" or after "off" is heard.
void mic_host(bool on) { g_host_mic = on; g_live.clear(); }
bool mic_push(const int16_t *s, size_t n) {
    HostScope hs;
    if (!g_host_mic) return false;
    g_live.insert(g_live.end(), s, s + n);
    if (g_live.size() > kLiveMax) g_live.erase(g_live.begin(), g_live.end() - (long)kLiveMax);
    return true;
}
void mic_clear() { g_mic.clear(); g_mic_pos = 0; }
std::vector<int16_t> speaker(bool clear) {
    play();
    std::vector<int16_t> out(g_out.begin(), g_out.end());
    if (clear) g_out.clear();
    return out;
}
void audio_json(cJSON *o) {
    play();
#if defined(CONFIG_TINY_BOARD_RETERMINAL)
    cJSON_AddStringToObject(o, "output", "piezo buzzer (LEDC tone events)");
    cJSON_AddStringToObject(o, "input", "PDM microphone");
#else
    cJSON_AddStringToObject(o, "output", "speaker (ES8311 DAC + amplifier)");
    cJSON_AddStringToObject(o, "input", "analogue microphone (ES8311 ADC)");
    cJSON_AddBoolToObject(o, "amp_on", pa_on());
    cJSON_AddBoolToObject(o, "codec_ready", g_codec);
#endif
    cJSON_AddNumberToObject(o, "rx_frames", (double)g_st.rx_frames);
    cJSON_AddNumberToObject(o, "rx_overrun_frames", (double)g_st.rx_overrun);
    cJSON_AddNumberToObject(o, "rx_read_timeouts", (double)g_st.read_timeouts);
    cJSON_AddNumberToObject(o, "tx_frames", (double)g_st.tx_frames);
    cJSON_AddNumberToObject(o, "tx_underrun_frames", (double)g_st.tx_underrun);
    cJSON_AddNumberToObject(o, "tx_frames_amp_off", (double)g_st.tx_muted);
    cJSON_AddNumberToObject(o, "tx_write_timeouts", (double)g_st.write_timeouts);
    cJSON_AddNumberToObject(o, "capture_dropped_frames", (double)g_out_dropped);
    cJSON_AddNumberToObject(o, "open_channels", g_st.channels);
}
}  // namespace vdev

extern "C" {
esp_err_t i2s_new_channel(const i2s_chan_config_t *c, i2s_chan_handle_t *tx, i2s_chan_handle_t *rx) {
    HostScope hs;
    if (vdev::take_fault("i2s_new")) return ESP_ERR_NOT_FOUND;
    // One controller: a leaked channel makes the next capture fail, as on chip.
    if (g_st.channels) return ESP_ERR_NOT_FOUND;
    for (i2s_chan_handle_t *o : {tx, rx}) {
        if (!o) continue;
        *o = new VdevI2s;
        (*o)->tx = o == tx;
        (*o)->ring = c->dma_desc_num * c->dma_frame_num;
        (*o)->desc = c->dma_frame_num;
        ++g_st.channels;
        if (o == tx) g_tx = *o;
    }
    return ESP_OK;
}
esp_err_t i2s_del_channel(i2s_chan_handle_t h) {
    HostScope hs;
    if (h->on) return ESP_ERR_INVALID_STATE;
    if (h == g_tx) g_tx = nullptr;
    --g_st.channels;
    delete h;
    return ESP_OK;
}
esp_err_t i2s_channel_init_pdm_rx_mode(i2s_chan_handle_t h, const i2s_pdm_rx_config_t *c) {
    if (vdev::take_fault("i2s_init")) return ESP_ERR_INVALID_ARG;
    h->pdm = h->ready = true;
    h->rate = c->clk_cfg.sample_rate_hz;
    h->slots = c->slot_cfg.mode;
    return ESP_OK;
}
esp_err_t i2s_channel_init_std_mode(i2s_chan_handle_t h, const i2s_std_config_t *c) {
    if (vdev::take_fault("i2s_init")) return ESP_ERR_INVALID_ARG;
    h->ready = true;
    h->rate = c->clk_cfg.sample_rate_hz;
    h->slots = c->slot_cfg.mode;
    return ESP_OK;
}
esp_err_t i2s_channel_enable(i2s_chan_handle_t h) {
    if (!h->ready || h->on) return ESP_ERR_INVALID_STATE;
    if (vdev::take_fault("i2s_enable")) return ESP_FAIL;
    h->on = true;
    h->t0 = vdev::now_us();
    h->moved = 0;
    return ESP_OK;
}
esp_err_t i2s_channel_disable(i2s_chan_handle_t h) {
    if (!h->on) return ESP_ERR_INVALID_STATE;
    HostScope hs;
    if (h == g_tx) play();
    h->on = false;
    h->fifo.clear();
    return ESP_OK;
}
esp_err_t i2s_channel_read(i2s_chan_handle_t h, void *buf, size_t n, size_t *got, uint32_t ms) {
    if (got) *got = 0;
    if (!h->on) return ESP_ERR_INVALID_STATE;
    HostScope hs;
    ++g_st.reads;
    // i2s_read_timeout: the bit clock stopped. The driver waits, then gives up.
    if (vdev::take_fault("i2s_read_timeout")) {
        vdev::sleep_us((int64_t)ms * 1000);
        ++g_st.read_timeouts;
        return ESP_ERR_TIMEOUT;
    }
    const size_t want = n / (2 * (size_t)h->slots);
    auto *out = (int16_t *)buf;
    size_t done = 0;
    // A new recording starts now, not with what the room said a while ago.
    if ((h->last_read < 0 || vdev::now_us() - h->last_read >= 500000) && g_live.size() > kLiveLead)
        g_live.erase(g_live.begin(), g_live.end() - (long)kLiveLead);
    while (done < want) {
        // i2s_read_stall: something else holds the CPU for 200 ms in the
        // middle of a recording, longer than either DMA ring lasts.
        if (done && vdev::take_fault("i2s_read_stall")) vdev::sleep_us(200000);
        const int64_t have = frames_at(h) - (int64_t)h->moved;
        if (have > (int64_t)h->ring) {
            const uint64_t lost = (uint64_t)have - h->ring;
            // Mid-read, or within half a second of the last one, this is a
            // capture that fell behind. Otherwise nobody was recording: the
            // stream ran idle, and the fixture waits for the capture.
            if (done || (h->last_read >= 0 && vdev::now_us() - h->last_read < 500000)) {
                g_st.rx_overrun += lost;
                if (mic_wired(h)) skip_mic(lost);
            }
            h->moved += lost;
            continue;
        }
        if (have <= 0) {
            // Data arrives one descriptor at a time, and IDF v5.4 applies the
            // caller's timeout to each descriptor, not to the whole read.
            const uint64_t edge = (h->moved / h->desc + 1) * h->desc;
            const int64_t wait = h->t0 + (int64_t)(edge * 1000000 / h->rate) + 1 - vdev::now_us();
            if (wait > (int64_t)ms * 1000) { vdev::sleep_us((int64_t)ms * 1000); ++g_st.read_timeouts; break; }
            vdev::sleep_us(wait);
            continue;
        }
        const size_t k = std::min<size_t>((size_t)have, want - done);
        const bool live = mic_wired(h);
        for (size_t i = 0; i < k; ++i, ++done) {
            const int16_t v = live ? mic_sample() : 0;
            if (h->slots == 1) out[done] = v;
            else { out[2 * done] = v; out[2 * done + 1] = 0; }
        }
        h->moved += k;
        g_st.rx_frames += k;
    }
    h->last_read = vdev::now_us();
    if (got) *got = done * 2 * (size_t)h->slots;
    return done == want ? ESP_OK : ESP_ERR_TIMEOUT;
}
esp_err_t i2s_channel_write(i2s_chan_handle_t h, const void *buf, size_t n, size_t *put, uint32_t ms) {
    if (put) *put = 0;
    if (!h->on) return ESP_ERR_INVALID_STATE;
    HostScope hs;
    ++g_st.writes;
    if (vdev::take_fault("i2s_write_timeout")) {
        vdev::sleep_us((int64_t)ms * 1000);
        ++g_st.write_timeouts;
        return ESP_ERR_TIMEOUT;
    }
    if (vdev::take_fault("i2s_write_stall")) vdev::sleep_us(200000);
    const auto *in = (const int16_t *)buf;
    const size_t frames = n / (2 * (size_t)h->slots);
    play();
    // The gap before a sound's first write is not an underrun: the amplifier
    // came on after the ring had already run dry.
    if (g_last_write > g_pa_since) g_st.tx_underrun += g_gap;
    g_gap = 0;
    for (size_t i = 0; i < frames;) {
        play();
        const int64_t room = (int64_t)h->ring - (int64_t)h->fifo.size();
        if (room <= 0) { vdev::sleep_us((1 - room) * 1000000 / h->rate + 1); continue; }
        const size_t k = std::min<size_t>((size_t)room, frames - i);
        for (size_t j = 0; j < k; ++j) h->fifo.push_back(in[(i + j) * (size_t)h->slots]);
        g_st.tx_frames += k;
        i += k;
    }
    g_last_write = vdev::now_us();
    if (put) *put = n;
    return ESP_OK;
}

// ---- esp_codec_dev: the calls audio_es8311.cpp makes --------------------------
struct audio_codec_ctrl_if_t { i2c_master_bus_handle_t bus; uint8_t addr; };
static int cod_fs(const audio_codec_if_t *, esp_codec_dev_sample_info_t *) { return vdev::take_fault("codec_cfg") ? -1 : 0; }
static int cod_en(const audio_codec_if_t *, bool on) { g_codec = on; return 0; }
static int cod_f(const audio_codec_if_t *, float) { return 0; }
const audio_codec_ctrl_if_t *audio_codec_new_i2c_ctrl(audio_codec_i2c_cfg_t *c) {
    HostScope hs;
    return new audio_codec_ctrl_if_t{(i2c_master_bus_handle_t)c->bus_handle, (uint8_t)(c->addr >> 1)};
}
const audio_codec_if_t *es8311_codec_new(es8311_codec_cfg_t *c) {
    static const audio_codec_if_t k = {cod_fs, cod_en, cod_f, cod_f};
    // The real driver's first act is a register write; an absent codec fails it.
    i2c_device_config_t dc = {};
    dc.device_address = c->ctrl_if->addr;
    i2c_master_dev_handle_t d = nullptr;
    i2c_master_bus_add_device(c->ctrl_if->bus, &dc, &d);
    const uint8_t w[2] = {0x44, 0x08};
    const esp_err_t e = i2c_master_transmit(d, w, 2, 100);
    i2c_master_bus_rm_device(d);
    return e == ESP_OK ? &k : nullptr;
}
}

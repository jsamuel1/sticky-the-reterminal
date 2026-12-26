// net.cpp — Wi-Fi, HTTP, SNTP and the setup portal, with no sockets at all.
//
// Every HTTP request the firmware makes becomes a question to the driver
// script, which answers with a status, a body and how long it took in virtual
// time. Nothing here can reach a network, so a virtual device cannot enrol,
// upload or fetch an image from the production service.
//
// Not modelled: TLS, TCP, DNS, radio. BLE (NimBLE) is not compiled at all;
// its two modules answer ESP_ERR_NOT_SUPPORTED (bottom of this file).
#include <algorithm>

#include "cJSON.h"
#include "tiny/tiny_beacon.h"
#include "tiny/tiny_ble.h"
#include "vdev.h"

using vdev::FirmwareScope;
using vdev::HostScope;

esp_event_base_t WIFI_EVENT = "WIFI_EVENT", IP_EVENT = "IP_EVENT";

// ---- Wi-Fi ------------------------------------------------------------------
struct VdevNetif { std::string key, host; };
namespace {
struct Ap { std::string ssid, key; int rssi; bool open; };
std::vector<Ap> g_aps;
bool g_link = true;            // false: the radio hears nothing
struct Handler { esp_event_base_t base; int32_t id; esp_event_handler_t fn; void *arg; };
std::vector<Handler> g_handlers;
std::map<std::string, VdevNetif *> g_netifs;
bool g_loop = false, g_started = false;
uint64_t g_attempt = 0;
wifi_config_t g_sta = {};
int g_joined = -1;             // index into g_aps

void post(esp_event_base_t base, int32_t id, const void *data, size_t n, int64_t delay_us) {
    std::vector<uint8_t> d((const uint8_t *)data, (const uint8_t *)data + n);
    vdev::at(vdev::now_us() + delay_us, [=]() mutable {
        for (const Handler &h : g_handlers)
            if (h.base == base && (h.id == ESP_EVENT_ANY_ID || h.id == id)) {
                FirmwareScope fw;
                h.fn(h.arg, base, id, d.data());
            }
    });
}
int find_ap(const char *ssid) {
    for (size_t i = 0; g_link && i < g_aps.size(); ++i)
        if (g_aps[i].ssid == ssid) return (int)i;
    return -1;
}
void drop(int reason) {
    wifi_event_sta_disconnected_t d = {};
    memcpy(d.ssid, g_sta.sta.ssid, sizeof d.ssid);
    d.reason = (uint8_t)reason;
    g_joined = -1;
    post(WIFI_EVENT, WIFI_EVENT_STA_DISCONNECTED, &d, sizeof d, 0);
}
}  // namespace

namespace vdev {
void wifi_networks(const cJSON *arr) {
    g_aps.clear();
    const cJSON *n;
    cJSON_ArrayForEach(n, arr) {
        const cJSON *s = cJSON_GetObjectItem(n, "ssid"), *k = cJSON_GetObjectItem(n, "key"),
                    *r = cJSON_GetObjectItem(n, "rssi");
        if (!cJSON_IsString(s)) continue;
        const std::string key = cJSON_IsString(k) ? k->valuestring : "";
        g_aps.push_back({s->valuestring, key, cJSON_IsNumber(r) ? r->valueint : -60, key.empty()});
    }
    if (g_joined >= (int)g_aps.size()) drop(200);
}
void wifi_set_link(bool up) {
    g_link = up;
    if (!up && g_joined >= 0) drop(200);  // beacon timeout
}
}  // namespace vdev

extern "C" {
esp_err_t esp_event_loop_create_default(void) { if (g_loop) return ESP_ERR_INVALID_STATE; g_loop = true; return ESP_OK; }
esp_err_t esp_event_handler_register(esp_event_base_t b, int32_t id, esp_event_handler_t fn, void *arg) {
    HostScope hs;
    g_handlers.push_back({b, id, fn, arg});
    return ESP_OK;
}
esp_err_t esp_netif_init(void) { return ESP_OK; }
static esp_netif_t *mk(const char *k) { HostScope hs; auto *&n = g_netifs[k]; if (!n) n = new VdevNetif{k, ""}; return n; }
esp_netif_t *esp_netif_create_default_wifi_sta(void) { return mk("WIFI_STA_DEF"); }
esp_netif_t *esp_netif_create_default_wifi_ap(void) { return mk("WIFI_AP_DEF"); }
esp_err_t esp_netif_set_hostname(esp_netif_t *n, const char *h) { HostScope hs; n->host = h; return ESP_OK; }
esp_netif_t *esp_netif_get_handle_from_ifkey(const char *k) { HostScope hs; auto i = g_netifs.find(k); return i == g_netifs.end() ? nullptr : i->second; }
esp_err_t esp_netif_get_ip_info(esp_netif_t *, esp_netif_ip_info_t *i) {
    memset(i, 0, sizeof *i);
    if (g_joined >= 0) i->ip.addr = 192u | 0u << 8 | 2u << 16 | 10u << 24;  // 192.0.2.10, RFC 5737
    return ESP_OK;
}
esp_err_t esp_wifi_init(const wifi_init_config_t *) { return vdev::take_fault("wifi_init") ? ESP_ERR_NO_MEM : ESP_OK; }
esp_err_t esp_wifi_set_mode(wifi_mode_t) { return ESP_OK; }
esp_err_t esp_wifi_set_config(wifi_interface_t i, wifi_config_t *c) { if (i == WIFI_IF_STA) g_sta = *c; return ESP_OK; }
esp_err_t esp_wifi_start(void) {
    HostScope hs;
    if (g_started) return ESP_OK;
    g_started = true;
    post(WIFI_EVENT, WIFI_EVENT_STA_START, "", 0, 0);
    return ESP_OK;
}
esp_err_t esp_wifi_stop(void) { g_started = false; ++g_attempt; g_joined = -1; return ESP_OK; }
esp_err_t esp_wifi_connect(void) {
    HostScope hs;
    const uint64_t attempt = ++g_attempt;
    vdev::at(vdev::now_us() + (int64_t)vdev::input("wifi_join_ms") * 1000, [attempt] {
        if (attempt != g_attempt || !g_started) return;
        char ssid[33] = {}, key[65] = {};
        memcpy(ssid, g_sta.sta.ssid, 32);
        memcpy(key, g_sta.sta.password, 64);
        const int i = find_ap(ssid);
        if (i < 0) { drop(201); return; }                    // NO_AP_FOUND
        if (!g_aps[i].open && g_aps[i].key != key) { drop(15); return; }  // 4WAY_HANDSHAKE_TIMEOUT
        g_joined = i;
        ip_event_got_ip_t e = {};
        esp_netif_get_ip_info(nullptr, &e.ip_info);
        post(IP_EVENT, IP_EVENT_STA_GOT_IP, &e, sizeof e, 0);
    });
    return ESP_OK;
}
esp_err_t esp_wifi_scan_start(const wifi_scan_config_t *, bool) {
    if (vdev::take_fault("wifi_scan")) return ESP_ERR_TIMEOUT;
    vdev::sleep_us(2000000);
    return ESP_OK;
}
esp_err_t esp_wifi_scan_get_ap_num(uint16_t *n) { *n = g_link ? (uint16_t)g_aps.size() : 0; return ESP_OK; }
static void rec(int i, wifi_ap_record_t *r) {
    memset(r, 0, sizeof *r);
    snprintf((char *)r->ssid, sizeof r->ssid, "%.32s", g_aps[i].ssid.c_str());
    r->rssi = (int8_t)g_aps[i].rssi;
    r->authmode = g_aps[i].open ? WIFI_AUTH_OPEN : WIFI_AUTH_WPA2_PSK;
}
esp_err_t esp_wifi_scan_get_ap_records(uint16_t *n, wifi_ap_record_t *r) {
    *n = std::min<uint16_t>(*n, g_link ? (uint16_t)g_aps.size() : 0);
    for (int i = 0; i < *n; ++i) rec(i, &r[i]);
    return ESP_OK;
}
esp_err_t esp_wifi_sta_get_ap_info(wifi_ap_record_t *r) {
    if (g_joined < 0) return ESP_ERR_WIFI_NOT_CONNECT;
    rec(g_joined, r);
    return ESP_OK;
}

// ---- SNTP -------------------------------------------------------------------
esp_err_t esp_netif_sntp_init(const esp_sntp_config_t *) { return ESP_OK; }
esp_err_t esp_netif_sntp_sync_wait(TickType_t ticks) {
    const int64_t need = (int64_t)vdev::input("sntp_ms");
    if (g_joined < 0 || vdev::input("sntp_ok") == 0 || need > (int64_t)ticks) {
        vdev::sleep_us((int64_t)ticks * 1000);
        return ESP_ERR_TIMEOUT;
    }
    vdev::sleep_us(need * 1000);
    vdev::clock_set(vdev::input("world_epoch") + vdev::now_us() / 1e6);
    return ESP_OK;
}
esp_err_t esp_crt_bundle_attach(void *) { return ESP_OK; }
}

// ---- esp_http_client --------------------------------------------------------
struct esp_http_client {
    std::string url, body, resp;
    esp_http_client_method_t method;
    int timeout_ms, status = 0;
    http_event_handle_cb cb;
    void *user;
    cJSON *headers = nullptr, *chunks = nullptr;
    std::vector<std::pair<std::string, std::string>> resp_headers;
    size_t pos = 0;
    int next_chunk = 0;
    int64_t cut = -1;           // bytes delivered before the peer resets
    bool sent = false;
};
namespace {
std::string str(const cJSON *o, const char *k) {
    const cJSON *v = cJSON_GetObjectItem(o, k);
    return cJSON_IsString(v) ? v->valuestring : "";
}
double num(const cJSON *o, const char *k, double d) {
    const cJSON *v = cJSON_GetObjectItem(o, k);
    return cJSON_IsNumber(v) ? v->valuedouble : d;
}
void fire(esp_http_client *c, esp_http_client_event_id_t id, const char *k, const char *v, void *d, int n) {
    if (!c->cb) return;
    esp_http_client_event_t e = {};
    e.event_id = id; e.client = c; e.user_data = c->user;
    e.header_key = (char *)k; e.header_value = (char *)v; e.data = d; e.data_len = n;
    FirmwareScope fw;
    c->cb(&e);
}
esp_err_t send(esp_http_client *c) {
    static const char *kM[] = {"GET", "POST", "PUT", "PATCH", "DELETE"};
    if (g_joined < 0) return ESP_ERR_HTTP_CONNECT;
    cJSON *q = cJSON_CreateObject();
    cJSON_AddStringToObject(q, "event", "http");
    cJSON_AddNumberToObject(q, "t_us", (double)vdev::now_us());
    cJSON_AddStringToObject(q, "task", vdev::task_name());
    cJSON_AddStringToObject(q, "method", kM[c->method]);
    cJSON_AddStringToObject(q, "url", c->url.c_str());
    cJSON_AddStringToObject(q, "body", c->body.c_str());
    cJSON_AddItemToObject(q, "headers", cJSON_Duplicate(c->headers, true));
    cJSON *r = vdev::call(q);
    const std::string err = str(r, "error");
    const double latency = num(r, "latency_ms", 0);
    const bool late = latency > c->timeout_ms;
    if (err == "connect") { cJSON_Delete(r); return ESP_ERR_HTTP_CONNECT; }
    if (err == "timeout" || late) {
        cJSON_Delete(r);
        vdev::sleep_us((int64_t)c->timeout_ms * 1000);
        return ESP_ERR_HTTP_EAGAIN;
    }
    vdev::sleep_us((int64_t)(latency * 1000));
    c->status = (int)num(r, "status", 200);
    c->resp = str(r, "body");
    const std::string b64 = str(r, "body_b64");
    if (!b64.empty()) c->resp = vdev::unbase64(b64);
    c->cut = (int64_t)num(r, "cut_after", -1);
    c->chunks = cJSON_DetachItemFromObject(r, "chunks");
    const cJSON *h;
    cJSON_ArrayForEach(h, cJSON_GetObjectItem(r, "headers"))
        c->resp_headers.push_back({h->string, cJSON_IsString(h) ? h->valuestring : ""});
    cJSON_Delete(r);
    c->sent = true;
    for (auto &kv : c->resp_headers) fire(c, HTTP_EVENT_ON_HEADER, kv.first.c_str(), kv.second.c_str(), nullptr, 0);
    return ESP_OK;
}
}  // namespace
extern "C" {
esp_http_client_handle_t esp_http_client_init(const esp_http_client_config_t *c) {
    HostScope hs;
    if (vdev::take_fault("http_init")) return nullptr;
    auto *h = new esp_http_client;
    h->url = c->url; h->method = c->method; h->cb = c->event_handler; h->user = c->user_data;
    h->timeout_ms = c->timeout_ms > 0 ? c->timeout_ms : 5000;  // IDF default
    h->headers = cJSON_CreateObject();
    return h;
}
esp_err_t esp_http_client_set_header(esp_http_client_handle_t c, const char *k, const char *v) {
    HostScope hs;
    cJSON_AddStringToObject(c->headers, k, v);
    return ESP_OK;
}
esp_err_t esp_http_client_set_post_field(esp_http_client_handle_t c, const char *d, int n) { HostScope hs; c->body.assign(d, (size_t)n); return ESP_OK; }
esp_err_t esp_http_client_perform(esp_http_client_handle_t c) {
    HostScope hs;
    const esp_err_t e = send(c);
    if (e != ESP_OK) return e;
    const size_t end = c->cut >= 0 ? std::min(c->resp.size(), (size_t)c->cut) : c->resp.size();
    // The IDF client hands the body over in receive-buffer sized pieces.
    for (size_t p = 0; p < end; p += 512)
        fire(c, HTTP_EVENT_ON_DATA, nullptr, nullptr, &c->resp[p], (int)std::min<size_t>(512, end - p));
    if (c->cut >= 0 && end < c->resp.size()) return ESP_FAIL;
    fire(c, HTTP_EVENT_ON_FINISH, nullptr, nullptr, nullptr, 0);
    return ESP_OK;
}
esp_err_t esp_http_client_open(esp_http_client_handle_t c, int n) {
    HostScope hs;
    if (g_joined < 0) return ESP_ERR_HTTP_CONNECT;
    return n > 0 ? ESP_OK : send(c);
}
int esp_http_client_write(esp_http_client_handle_t c, const char *d, int n) { HostScope hs; c->body.append(d, (size_t)n); return n; }
int64_t esp_http_client_fetch_headers(esp_http_client_handle_t c) {
    HostScope hs;
    if (!c->sent && send(c) != ESP_OK) return -1;
    return c->chunks ? 0 : (int64_t)c->resp.size();
}
int esp_http_client_read(esp_http_client_handle_t c, char *d, int n) {
    HostScope hs;
    if (!c->sent) return -1;
    while (c->pos >= c->resp.size() && c->chunks) {
        const cJSON *k = cJSON_GetArrayItem(c->chunks, c->next_chunk);
        if (!k) return 0;
        const double wait = num(k, "delay_ms", 0);
        if (wait > c->timeout_ms) { vdev::sleep_us((int64_t)c->timeout_ms * 1000); return -ESP_ERR_HTTP_EAGAIN; }
        vdev::sleep_us((int64_t)(wait * 1000));
        if (cJSON_IsTrue(cJSON_GetObjectItem(k, "reset"))) return -1;
        c->resp += str(k, "data");
        ++c->next_chunk;
    }
    size_t end = c->resp.size();
    if (c->cut >= 0) end = std::min(end, (size_t)c->cut);
    if (c->pos >= end) return c->cut >= 0 ? -1 : 0;
    const size_t k = std::min<size_t>((size_t)n, end - c->pos);
    memcpy(d, &c->resp[c->pos], k);
    c->pos += k;
    return (int)k;
}
int esp_http_client_get_status_code(esp_http_client_handle_t c) { return c->status; }
esp_err_t esp_http_client_cleanup(esp_http_client_handle_t c) {
    HostScope hs;
    cJSON_Delete(c->headers);
    cJSON_Delete(c->chunks);
    delete c;
    return ESP_OK;
}
}

// ---- esp_http_server: the softAP setup portal ---------------------------------
namespace {
struct Req { std::string in, out, status = "200 OK", type = "text/html"; size_t pos = 0; bool done = false; };
// The caller and the worker both use a job, and either may finish first: the
// caller gives up after 10 s, and a handler may go on after its response. The
// second of them frees it.
struct Job {
    httpd_uri_t uri;
    std::string path;
    Req r;
    int users = 2;
    static void drop(Job *j) { if (--j->users == 0) delete j; }
};
std::vector<httpd_uri_t> g_uris;
QueueHandle_t g_httpd_q = nullptr;
void httpd_task(void *) {
    for (;;) {
        Job *j = nullptr;
        if (xQueueReceive(g_httpd_q, &j, portMAX_DELAY) != pdTRUE) continue;
        httpd_req_t rq = {};
        rq.method = j->uri.method; rq.uri = j->path.c_str(); rq.content_len = j->r.in.size(); rq.aux = &j->r;
        j->uri.handler(&rq);
        HostScope hs;
        if (!j->r.done) { j->r.status = "500 no response"; j->r.done = true; }
        Job::drop(j);
    }
}
}  // namespace
namespace vdev {
// Answers {"status","type","body"} or null when no portal route matches. The
// scheduler runs until the handler has responded.
cJSON *portal(const std::string &method, const std::string &uri, const std::string &body) {
    const std::string path = uri.substr(0, uri.find('?'));
    for (const httpd_uri_t &u : g_uris) {
        if (path != u.uri || (method == "POST") != (u.method == HTTP_POST)) continue;
        auto *j = new Job{u, uri, {}};
        j->r.in = body;
        at(now_us(), [j] {
            if (xQueueSend(g_httpd_q, &j, 0) == pdTRUE) return;
            j->r.status = "503 busy";
            j->r.done = true;
            Job::drop(j);
        });
        run_until(now_us() + 10000000, [j] { return j->r.done; });
        cJSON *o = cJSON_CreateObject();
        cJSON_AddStringToObject(o, "status", j->r.status.c_str());
        cJSON_AddStringToObject(o, "type", j->r.type.c_str());
        cJSON_AddStringToObject(o, "body", j->r.out.c_str());
        Job::drop(j);
        return o;
    }
    return nullptr;
}
}  // namespace vdev
extern "C" {
esp_err_t httpd_start(httpd_handle_t *h, const httpd_config_t *c) {
    if (g_httpd_q) return ESP_FAIL;
    g_httpd_q = xQueueCreate(4, sizeof(Job *));
    xTaskCreate(httpd_task, "httpd", c->stack_size, nullptr, 5, nullptr);
    *h = g_httpd_q;
    return ESP_OK;
}
esp_err_t httpd_register_uri_handler(httpd_handle_t, const httpd_uri_t *u) { HostScope hs; g_uris.push_back(*u); return ESP_OK; }
int httpd_req_recv(httpd_req_t *r, char *b, size_t n) {
    auto *q = (Req *)r->aux;
    const size_t k = std::min(n, q->in.size() - q->pos);
    memcpy(b, q->in.data() + q->pos, k);
    q->pos += k;
    return (int)k;
}
esp_err_t httpd_resp_set_status(httpd_req_t *r, const char *s) { HostScope hs; ((Req *)r->aux)->status = s; return ESP_OK; }
esp_err_t httpd_resp_set_type(httpd_req_t *r, const char *s) { HostScope hs; ((Req *)r->aux)->type = s; return ESP_OK; }
esp_err_t httpd_resp_send_chunk(httpd_req_t *r, const char *b, ssize_t n) {
    HostScope hs;
    auto *q = (Req *)r->aux;
    if (!b || n == 0) { q->done = true; return ESP_OK; }
    q->out.append(b, n < 0 ? strlen(b) : (size_t)n);
    return ESP_OK;
}
esp_err_t httpd_resp_send(httpd_req_t *r, const char *b, ssize_t n) {
    httpd_resp_send_chunk(r, b, n);
    ((Req *)r->aux)->done = true;
    return ESP_OK;
}
}

// ---- BLE: tiny_ble.cpp and tiny_beacon.cpp need NimBLE ------------------------
extern "C" {
esp_err_t tiny_ble_scan(tiny_ble_dev_t *, int, int *count, int) { if (count) *count = 0; return ESP_ERR_NOT_SUPPORTED; }
esp_err_t tiny_ble_start(void) { return ESP_ERR_NOT_SUPPORTED; }
esp_err_t tiny_beacon_start(const tiny_beacon_cfg_t *) { return ESP_ERR_NOT_SUPPORTED; }
esp_err_t tiny_beacon_stop(void) { return ESP_ERR_NOT_SUPPORTED; }
bool tiny_beacon_running(void) { return false; }
uint16_t tiny_beacon_session(void) { return 0; }
esp_err_t tiny_beacon_set_secret(const uint8_t *, size_t) { return ESP_ERR_NOT_SUPPORTED; }
bool tiny_beacon_has_secret(void) { return false; }
void tiny_beacon_gatt_register(void) {}
void tiny_beacon_on_sync(void) {}
}

// sched.cpp — FreeRTOS, esp_timer and the clock, on one host thread.
//
// Tasks are ucontext coroutines switched only at blocking calls, highest
// priority first, FIFO within a priority. Time is virtual: when every task is
// blocked the clock jumps to the next deadline, so a run is a pure function of
// its inputs and a minute of idle costs microseconds.
//
// Not modelled: preemption, the second core, and how long target code takes.
// A race that needs preemption cannot be found here.
#include <sys/mman.h>
#include <time.h>
#include <ucontext.h>

#include <algorithm>
#include <deque>
#include <list>

#include "cJSON.h"
#include "vdev.h"

#if defined(__SANITIZE_ADDRESS__)
#include <sanitizer/common_interface_defs.h>
#define FIBER_START(save, bottom, size) __sanitizer_start_switch_fiber(save, bottom, size)
#define FIBER_FINISH(save) __sanitizer_finish_switch_fiber(save, nullptr, nullptr)
#else
#define FIBER_START(save, bottom, size) ((void)0)
#define FIBER_FINISH(save) ((void)0)
#endif

// Host frames are wider than Xtensa ones (64-bit, no register windows), so
// tasks get a fixed roomy stack; the size the firmware asked for is reported
// next to it but never enforced.
static constexpr size_t kStack = 512 * 1024;
static constexpr uint8_t kPaint = 0xA5;

struct VdevTask {
    ucontext_t ctx;
    void *stack = nullptr;
    std::string name;
    TaskFunction_t fn = nullptr;
    void *arg = nullptr;
    unsigned prio = 0, asked_stack = 0;
    uint64_t seq = 0;              // ready order
    bool ready = true, dead = false, timed_out = false;
    int64_t deadline = -1;         // -1 = no timeout
    const void *waiting = nullptr;
    uint32_t notify = 0;
    int mem_depth = 0;
    int64_t cpu_ns = 0;
    uint64_t switches = 0;
    void *fake_stack = nullptr;
};
struct VdevQueue {
    size_t item = 0, cap = 0, count = 0;
    std::deque<std::vector<uint8_t>> items;
    bool mutex = false, recursive = false;
    VdevTask *owner = nullptr;
    int depth = 0;
};
struct VdevGroup { EventBits_t bits = 0; };
struct VdevTimer {
    esp_timer_cb_t cb;
    void *arg;
    std::string name;
    int64_t due = -1, period = 0;
    uint64_t gen = 0;
};

namespace {

struct Pending { int64_t when; uint64_t seq; std::function<void()> fn; };

ucontext_t g_main;
void *g_main_fake = nullptr;
std::list<VdevTask *> g_tasks;
std::list<Pending> g_pending;
VdevTask *g_cur = nullptr;
VdevTask *g_timer_task = nullptr;
std::deque<std::pair<VdevTimer *, uint64_t>> g_fired;
std::list<VdevTimer *> g_timers;
int64_t g_now = 0;
uint64_t g_seq = 0;
int64_t g_cpu = 0, g_model = 0, g_scope_t0 = 0;
bool g_halted = false;

int64_t wall_ns() {
    timespec t;
    clock_gettime(CLOCK_THREAD_CPUTIME_ID, &t);
    return t.tv_sec * 1000000000LL + t.tv_nsec;
}

void make_ready(VdevTask *t) {
    if (t->ready || t->dead) return;
    t->ready = true;
    t->waiting = nullptr;
    t->deadline = -1;
    t->seq = ++g_seq;
}

void trampoline() {
    FIBER_FINISH(nullptr);
    VdevTask *t = g_cur;
    vdev::mem_enter_firmware(0);
    t->fn(t->arg);
    // FreeRTOS tasks must not return; IDF aborts. app_main may (IDF deletes it).
    vTaskDelete(nullptr);
}

void switch_to_main() {
    VdevTask *t = g_cur;
    t->mem_depth = vdev::mem_depth();
    if (t->mem_depth) vdev::model_clock(false);
    FIBER_START(t->dead ? nullptr : &t->fake_stack, nullptr, 0);
    swapcontext(&t->ctx, &g_main);
    FIBER_FINISH(t->fake_stack);
    vdev::mem_enter_firmware(t->mem_depth);
    if (t->mem_depth) vdev::model_clock(true);
}

// Block the current task on `what`. Returns false when the deadline won.
bool block(const void *what, TickType_t ticks) {
    if (ticks == 0) return false;
    // A command is looking at firmware state while a task holds the lock.
    if (!g_cur) throw vdev::Busy();
    VdevTask *t = g_cur;
    t->ready = false;
    t->timed_out = false;
    t->waiting = what;
    t->deadline = ticks == portMAX_DELAY ? -1 : g_now + (int64_t)ticks * 1000;
    switch_to_main();
    return !t->timed_out;
}

void wake_one(const void *what) {
    VdevTask *best = nullptr;
    for (VdevTask *t : g_tasks)
        if (!t->dead && !t->ready && t->waiting == what &&
            (!best || t->prio > best->prio || (t->prio == best->prio && t->seq < best->seq)))
            best = t;
    if (best) make_ready(best);
}
void wake_all(const void *what) {
    for (VdevTask *t : g_tasks)
        if (!t->dead && !t->ready && t->waiting == what) make_ready(t);
}

VdevTask *pick() {
    VdevTask *best = nullptr;
    for (VdevTask *t : g_tasks)
        if (!t->dead && t->ready &&
            (!best || t->prio > best->prio || (t->prio == best->prio && t->seq < best->seq)))
            best = t;
    return best;
}

// Everything due at or before now: timeouts, modelled hardware, esp_timers.
void fire_due() {
    vdev::HostScope hs;
    for (bool again = true; again;) {
        again = false;
        auto best = g_pending.end();
        for (auto i = g_pending.begin(); i != g_pending.end(); ++i)
            if (i->when <= g_now && (best == g_pending.end() || i->when < best->when ||
                                     (i->when == best->when && i->seq < best->seq)))
                best = i;
        if (best != g_pending.end()) {
            auto fn = std::move(best->fn);
            g_pending.erase(best);
            fn();
            again = true;
        }
    }
    for (VdevTask *t : g_tasks)
        if (!t->dead && !t->ready && t->deadline >= 0 && t->deadline <= g_now) {
            t->timed_out = true;
            make_ready(t);
        }
    for (VdevTimer *t : g_timers)
        if (t->due >= 0 && t->due <= g_now) {
            g_fired.push_back({t, t->gen});
            // skip missed periods, as an overrun periodic esp_timer would
            // queue them; the button scan is the only periodic user.
            t->due = t->period ? g_now + t->period : -1;
            if (g_timer_task) make_ready(g_timer_task);
        }
}

int64_t next_deadline() {
    int64_t n = INT64_MAX;
    for (auto &p : g_pending) n = std::min(n, p.when);
    for (VdevTask *t : g_tasks)
        if (!t->dead && !t->ready && t->deadline >= 0) n = std::min(n, t->deadline);
    for (VdevTimer *t : g_timers)
        if (t->due >= 0) n = std::min(n, t->due);
    return n;
}

void timer_task(void *) {
    for (;;) {
        while (!g_fired.empty()) {
            auto [t, gen] = g_fired.front();
            { vdev::HostScope hs; g_fired.pop_front(); }
            bool alive = false;
            for (VdevTimer *x : g_timers) alive |= x == t && x->gen == gen;
            if (alive) t->cb(t->arg);
        }
        block(&g_fired, portMAX_DELAY);
    }
}

void reap() {
    for (auto i = g_tasks.begin(); i != g_tasks.end();) {
        if ((*i)->dead && *i != g_cur) {
            munmap((*i)->stack, kStack);
            delete *i;
            i = g_tasks.erase(i);
        } else {
            ++i;
        }
    }
}

VdevTask *spawn(TaskFunction_t fn, const char *name, uint32_t stack, void *arg, unsigned prio) {
    vdev::HostScope hs;
    void *mem = mmap(nullptr, kStack, PROT_READ | PROT_WRITE,
                     MAP_PRIVATE | MAP_ANONYMOUS | MAP_NORESERVE, -1, 0);
    if (mem == MAP_FAILED) return nullptr;
    mprotect(mem, 4096, PROT_NONE);
    auto *t = new VdevTask;
    t->stack = mem;
    t->fn = fn;
    t->arg = arg;
    t->name = name ? name : "?";
    t->prio = prio;
    t->asked_stack = stack;
    t->seq = ++g_seq;
    getcontext(&t->ctx);
    t->ctx.uc_stack.ss_sp = (char *)mem + 4096;
    t->ctx.uc_stack.ss_size = kStack - 4096;
    t->ctx.uc_link = nullptr;
    makecontext(&t->ctx, trampoline, 0);
    g_tasks.push_back(t);
    return t;
}

// Host stack bytes touched so far: untouched mmap pages are not resident.
size_t stack_used(VdevTask *t) {
    const size_t pages = kStack / 4096;
    unsigned char vec[pages];
    if (mincore(t->stack, kStack, vec) != 0) return 0;
    for (size_t i = 1; i < pages; ++i)
        if (vec[i] & 1) return (pages - i) * 4096;
    return 0;
}

}  // namespace

// ---- vdev API ---------------------------------------------------------------
namespace vdev {
int64_t now_us() { return g_now; }
bool in_task() { return g_cur != nullptr; }
const char *task_name() { return g_cur ? g_cur->name.c_str() : "-"; }
int64_t cpu_ns() { return g_cpu - g_model; }
int64_t model_ns() { return g_model; }
void model_clock(bool start) {
    if (!g_cur) return;
    if (start) { g_scope_t0 = wall_ns(); return; }
    const int64_t d = wall_ns() - g_scope_t0;
    g_model += d;
    g_cur->cpu_ns -= d;
}
bool halted() { return g_halted; }

void sleep_us(int64_t us) {
    if (us <= 0) return;
    VdevTask *t = g_cur;
    t->ready = false;
    t->waiting = t;
    t->deadline = g_now + us;
    switch_to_main();
}
void at(int64_t when, std::function<void()> fn) {
    HostScope hs;
    g_pending.push_back({when, ++g_seq, std::move(fn)});
}
void halt_task() {
    g_halted = true;
    for (;;) block(&g_halted, portMAX_DELAY);
}
void start_app(void (*app)()) {
    g_timer_task = spawn(timer_task, "esp_timer", 4096, nullptr, 22);
    spawn([](void *a) { reinterpret_cast<void (*)()>(a)(); }, "main",
          CONFIG_ESP_MAIN_TASK_STACK_SIZE, reinterpret_cast<void *>(app), 1);
}
void run_until(int64_t until, const std::function<bool()> &stop) {
    while (!g_halted) {
        fire_due();
        if (VdevTask *t = pick()) {
            g_cur = t;
            t->seq = ++g_seq;  // round robin among equals
            ++t->switches;
            const int64_t t0 = wall_ns();
            const int depth = mem_depth();
            FIBER_START(&g_main_fake, t->ctx.uc_stack.ss_sp, t->ctx.uc_stack.ss_size);
            swapcontext(&g_main, &t->ctx);
            FIBER_FINISH(g_main_fake);
            mem_enter_firmware(depth);
            const int64_t dt = wall_ns() - t0;
            t->cpu_ns += dt;
            g_cpu += dt;
            g_cur = nullptr;
            reap();
            if (stop && stop()) return;
            continue;
        }
        const int64_t n = next_deadline();
        if (n >= until) { g_now = std::max(g_now, until); fire_due(); if (!pick()) return; continue; }
        g_now = std::max(g_now, n);
    }
}
void tasks_json(cJSON *arr) {
    for (VdevTask *t : g_tasks) {
        cJSON *o = cJSON_CreateObject();
        cJSON_AddStringToObject(o, "name", t->name.c_str());
        cJSON_AddNumberToObject(o, "prio", t->prio);
        cJSON_AddNumberToObject(o, "stack_requested", t->asked_stack);
        cJSON_AddNumberToObject(o, "host_stack_used", (double)stack_used(t));
        cJSON_AddNumberToObject(o, "host_cpu_us", t->cpu_ns / 1000.0);
        cJSON_AddNumberToObject(o, "switches", (double)t->switches);
        cJSON_AddItemToArray(arr, o);
    }
}
}  // namespace vdev

// ---- tasks ------------------------------------------------------------------
extern "C" {
BaseType_t xTaskCreate(TaskFunction_t fn, const char *n, uint32_t s, void *a, UBaseType_t p,
                       TaskHandle_t *out) {
    if (vdev::take_fault("task_create")) return pdFAIL;
    VdevTask *t = spawn(fn, n, s, a, p);
    if (out) *out = t;
    return t ? pdPASS : pdFAIL;
}
BaseType_t xTaskCreatePinnedToCore(TaskFunction_t fn, const char *n, uint32_t s, void *a,
                                   UBaseType_t p, TaskHandle_t *out, int) {
    return xTaskCreate(fn, n, s, a, p, out);
}
BaseType_t xTaskCreateWithCaps(TaskFunction_t fn, const char *n, uint32_t s, void *a,
                               UBaseType_t p, TaskHandle_t *out, uint32_t) {
    return xTaskCreate(fn, n, s, a, p, out);
}
void vTaskDelete(TaskHandle_t t) {
    if (!t) t = g_cur;
    t->dead = true;
    if (t == g_cur) switch_to_main();
}
void vTaskDelay(TickType_t ticks) {
    if (!ticks) { vdev::sleep_us(1); return; }
    block(g_cur, ticks);
}
void vTaskDelayUntil(TickType_t *prev, TickType_t inc) {
    const TickType_t due = *prev + inc, now = xTaskGetTickCount();
    *prev = due;
    if ((int32_t)(due - now) > 0) vTaskDelay(due - now);
}
TickType_t xTaskGetTickCount(void) { return (TickType_t)(g_now / 1000); }
TaskHandle_t xTaskGetCurrentTaskHandle(void) { return g_cur; }
// The host cannot measure target stack depth: answer "nothing used".
UBaseType_t uxTaskGetStackHighWaterMark(TaskHandle_t t) { return (t ? t : g_cur)->asked_stack; }
BaseType_t xTaskNotifyGive(TaskHandle_t t) { ++t->notify; if (t->waiting == &t->notify) make_ready(t); return pdPASS; }
uint32_t ulTaskNotifyTake(BaseType_t clear, TickType_t ticks) {
    VdevTask *t = g_cur;
    if (!t->notify) block(&t->notify, ticks);
    const uint32_t v = t->notify;
    if (v) t->notify = clear ? 0 : v - 1;
    return v;
}

// ---- queues + semaphores ----------------------------------------------------
QueueHandle_t xQueueCreate(UBaseType_t len, UBaseType_t item) {
    if (vdev::take_fault("queue_create")) return nullptr;
    vdev::HostScope hs;
    auto *q = new VdevQueue;
    q->cap = len; q->item = item;
    return q;
}
QueueHandle_t xQueueCreateWithCaps(UBaseType_t len, UBaseType_t item, uint32_t) { return xQueueCreate(len, item); }
BaseType_t xQueueSend(QueueHandle_t q, const void *d, TickType_t ticks) {
    const int64_t end = ticks == portMAX_DELAY ? -1 : g_now + (int64_t)ticks * 1000;
    while (q->items.size() >= q->cap) {
        const TickType_t left = end < 0 ? portMAX_DELAY : (TickType_t)std::max<int64_t>(0, (end - g_now) / 1000);
        if (!block(&q->cap, left)) return pdFALSE;
    }
    vdev::HostScope hs;
    q->items.emplace_back((const uint8_t *)d, (const uint8_t *)d + q->item);
    wake_one(q);
    return pdTRUE;
}
BaseType_t xQueueReceive(QueueHandle_t q, void *d, TickType_t ticks) {
    const int64_t end = ticks == portMAX_DELAY ? -1 : g_now + (int64_t)ticks * 1000;
    while (q->items.empty()) {
        const TickType_t left = end < 0 ? portMAX_DELAY : (TickType_t)std::max<int64_t>(0, (end - g_now) / 1000);
        if (!block(q, left)) return pdFALSE;
    }
    vdev::HostScope hs;
    memcpy(d, q->items.front().data(), q->item);
    q->items.pop_front();
    wake_one(&q->cap);
    return pdTRUE;
}
static SemaphoreHandle_t make_sem(size_t cap, size_t count, bool mutex, bool rec) {
    vdev::HostScope hs;
    auto *q = new VdevQueue;
    q->cap = cap; q->count = count; q->mutex = mutex; q->recursive = rec;
    return q;
}
SemaphoreHandle_t xSemaphoreCreateMutex(void) { return make_sem(1, 1, true, false); }
SemaphoreHandle_t xSemaphoreCreateMutexStatic(StaticSemaphore_t *) { return make_sem(1, 1, true, false); }
SemaphoreHandle_t xSemaphoreCreateRecursiveMutex(void) { return make_sem(1, 1, true, true); }
SemaphoreHandle_t xSemaphoreCreateBinary(void) { return make_sem(1, 0, false, false); }
SemaphoreHandle_t xSemaphoreCreateCounting(UBaseType_t m, UBaseType_t i) { return make_sem(m, i, false, false); }
void vSemaphoreDelete(SemaphoreHandle_t s) { vdev::HostScope hs; delete s; }
BaseType_t xSemaphoreTake(SemaphoreHandle_t s, TickType_t ticks) {
    const int64_t end = ticks == portMAX_DELAY ? -1 : g_now + (int64_t)ticks * 1000;
    if (s->mutex && s->owner && s->owner == g_cur && ticks == portMAX_DELAY) {
        // On the target this hangs the task for good. Name it instead.
        fprintf(stderr, "vdev: task %s takes a mutex it already holds\n", vdev::task_name());
        abort();
    }
    while (!s->count) {
        const TickType_t left = end < 0 ? portMAX_DELAY : (TickType_t)std::max<int64_t>(0, (end - g_now) / 1000);
        if (!block(s, left)) return pdFALSE;
    }
    --s->count;
    if (s->mutex) s->owner = g_cur;
    return pdTRUE;
}
BaseType_t xSemaphoreGive(SemaphoreHandle_t s) {
    if (s->count >= s->cap) return pdFALSE;
    ++s->count;
    s->owner = nullptr;
    wake_one(s);
    return pdTRUE;
}
BaseType_t xSemaphoreGiveFromISR(SemaphoreHandle_t s, BaseType_t *woke) {
    if (woke) *woke = pdFALSE;
    return xSemaphoreGive(s);
}
BaseType_t xSemaphoreTakeRecursive(SemaphoreHandle_t s, TickType_t ticks) {
    if (s->owner && s->owner == g_cur) { ++s->depth; return pdTRUE; }
    if (xSemaphoreTake(s, ticks) != pdTRUE) return pdFALSE;
    s->depth = 1;
    return pdTRUE;
}
BaseType_t xSemaphoreGiveRecursive(SemaphoreHandle_t s) {
    if (s->owner != g_cur) return pdFALSE;
    if (--s->depth) return pdTRUE;
    return xSemaphoreGive(s);
}

// ---- event groups -----------------------------------------------------------
EventGroupHandle_t xEventGroupCreate(void) { vdev::HostScope hs; return new VdevGroup; }
EventBits_t xEventGroupSetBits(EventGroupHandle_t g, EventBits_t b) { g->bits |= b; wake_all(g); return g->bits; }
EventBits_t xEventGroupClearBits(EventGroupHandle_t g, EventBits_t b) { const EventBits_t o = g->bits; g->bits &= ~b; return o; }
EventBits_t xEventGroupWaitBits(EventGroupHandle_t g, EventBits_t want, BaseType_t clear, BaseType_t all, TickType_t ticks) {
    const int64_t end = ticks == portMAX_DELAY ? -1 : g_now + (int64_t)ticks * 1000;
    for (;;) {
        const EventBits_t hit = g->bits & want;
        if (all ? hit == want : hit != 0) {
            const EventBits_t r = g->bits;
            if (clear) g->bits &= ~want;
            return r;
        }
        const TickType_t left = end < 0 ? portMAX_DELAY : (TickType_t)std::max<int64_t>(0, (end - g_now) / 1000);
        if (!block(g, left)) return g->bits;
    }
}
BaseType_t xTimerPendFunctionCallFromISR(PendedFunction_t fn, void *a, uint32_t b, BaseType_t *woke) {
    if (woke) *woke = pdFALSE;
    vdev::at(g_now, [=] { fn(a, b); });
    return pdPASS;
}

// ---- esp_timer --------------------------------------------------------------
// Reading the clock costs 1 us of virtual time, so a loop that spins on
// esp_timer_get_time() still ends.
int64_t esp_timer_get_time(void) { return ++g_now; }
esp_err_t esp_timer_create(const esp_timer_create_args_t *a, esp_timer_handle_t *out) {
    if (vdev::take_fault("timer_create")) return ESP_ERR_NO_MEM;
    vdev::HostScope hs;
    auto *t = new VdevTimer{a->callback, a->arg, a->name ? a->name : "?"};
    g_timers.push_back(t);
    *out = t;
    return ESP_OK;
}
static esp_err_t arm(esp_timer_handle_t t, int64_t us, int64_t period) {
    if (t->due >= 0) return ESP_ERR_INVALID_STATE;
    t->due = g_now + us;
    t->period = period;
    return ESP_OK;
}
esp_err_t esp_timer_start_once(esp_timer_handle_t t, uint64_t us) { return arm(t, (int64_t)us, 0); }
esp_err_t esp_timer_start_periodic(esp_timer_handle_t t, uint64_t us) { return arm(t, (int64_t)us, (int64_t)us); }
esp_err_t esp_timer_stop(esp_timer_handle_t t) {
    if (t->due < 0) return ESP_ERR_INVALID_STATE;
    t->due = -1; t->period = 0; ++t->gen;
    return ESP_OK;
}
esp_err_t esp_timer_delete(esp_timer_handle_t t) {
    vdev::HostScope hs;
    g_timers.remove(t);
    delete t;
    return ESP_OK;
}
}  // extern "C"

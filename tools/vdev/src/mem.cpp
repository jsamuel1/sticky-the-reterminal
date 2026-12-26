// mem.cpp — allocation telemetry for the firmware, on the host heap.
//
// The binary links with --wrap for malloc/calloc/realloc/free, so every
// allocation the firmware, cJSON and the vendored drivers make lands here.
// Harness allocations are excluded by HostScope. These numbers describe a
// 64-bit host build (8-byte pointers, glibc): use them to compare one revision
// with another, never as ESP32 heap or PSRAM figures.
//
// heap_caps_get_free_size() and friends answer the scenario inputs
// heap_internal_free / heap_psram_free. They exist so a test can take the
// firmware's low-memory paths; nothing here measures a target heap.
#include <new>
#include <unordered_map>

#include "vdev.h"

extern "C" {
void *__real_malloc(size_t);
void *__real_calloc(size_t, size_t);
void *__real_realloc(void *, size_t);
void __real_free(void *);
}

namespace {

template <class T> struct RawAlloc {
    using value_type = T;
    RawAlloc() = default;
    template <class U> RawAlloc(const RawAlloc<U> &) {}
    T *allocate(size_t n) { return (T *)__real_malloc(n * sizeof(T)); }
    void deallocate(T *p, size_t) { __real_free(p); }
    template <class U> bool operator==(const RawAlloc<U> &) const { return true; }
    template <class U> bool operator!=(const RawAlloc<U> &) const { return false; }
};
struct Block { size_t n; bool spiram; };
using Map = std::unordered_map<void *, Block, std::hash<void *>, std::equal_to<void *>,
                               RawAlloc<std::pair<void *const, Block>>>;
Map &blocks() {
    static Map *m = new (__real_malloc(sizeof(Map))) Map;
    return *m;
}

int g_depth = 1;  // > 0: harness code is running
vdev::MemStats g_s = {};

void *track(void *p, size_t n, bool spiram) {
    if (!p || g_depth > 0) return p;
    blocks()[p] = {n, spiram};
    g_s.live += n;
    ++g_s.live_blocks;
    ++g_s.total_allocs;
    g_s.total_bytes += n;
    if (g_s.live > g_s.peak) g_s.peak = g_s.live;
    if (spiram) {
        g_s.live_spiram += n;
        if (g_s.live_spiram > g_s.peak_spiram) g_s.peak_spiram = g_s.live_spiram;
    }
    return p;
}
void untrack(void *p) {
    auto i = blocks().find(p);
    if (i == blocks().end()) return;
    g_s.live -= i->second.n;
    --g_s.live_blocks;
    if (i->second.spiram) g_s.live_spiram -= i->second.n;
    blocks().erase(i);
}
// "alloc" fails the next N firmware allocations of at least alloc_min bytes.
bool refuse(size_t n) {
    if (g_depth > 0 || !vdev::g_faults_armed) return false;
    if ((double)n < vdev::input("alloc_fault_min") || !vdev::take_fault("alloc")) return false;
    ++g_s.failed;
    return true;
}

}  // namespace

namespace vdev {
HostScope::HostScope() : saved(g_depth) { if (!saved) model_clock(true); ++g_depth; }
HostScope::~HostScope() { g_depth = saved; if (!saved) model_clock(false); }
FirmwareScope::FirmwareScope() : saved(g_depth) { g_depth = 0; if (saved) model_clock(false); }
FirmwareScope::~FirmwareScope() { if (saved) model_clock(true); g_depth = saved; }
MemStats mem_stats() { return g_s; }
void mem_reset_peak() { g_s.peak = g_s.live; g_s.peak_spiram = g_s.live_spiram; }
void mem_enter_firmware(int d) { g_depth = d; }
int mem_depth() { return g_depth; }
}  // namespace vdev

extern "C" {
void *__wrap_malloc(size_t n) { return refuse(n) ? nullptr : track(__real_malloc(n), n, false); }
void *__wrap_calloc(size_t a, size_t b) { return refuse(a * b) ? nullptr : track(__real_calloc(a, b), a * b, false); }
void *__wrap_realloc(void *p, size_t n) {
    if (refuse(n)) return nullptr;
    auto i = blocks().find(p);
    const bool sp = i != blocks().end() && i->second.spiram;
    void *q = __real_realloc(p, n);
    if (q || !n) {
        if (p) untrack(p);
        track(q, n, sp);
    }
    return q;
}
void __wrap_free(void *p) { if (p) untrack(p); __real_free(p); }

static void *caps_alloc(size_t n, uint32_t caps, bool zero) {
    if (refuse(n)) return nullptr;
    void *p = zero ? __real_calloc(1, n) : __real_malloc(n);
    return track(p, n, (caps & MALLOC_CAP_SPIRAM) != 0);
}
void *heap_caps_malloc(size_t n, uint32_t caps) { return caps_alloc(n, caps, false); }
void *heap_caps_calloc(size_t n, size_t m, uint32_t caps) { return caps_alloc(n * m, caps, true); }
void *heap_caps_realloc(void *p, size_t n, uint32_t) { return __wrap_realloc(p, n); }
void *heap_caps_malloc_prefer(size_t n, size_t num, ...) {
    va_list ap;
    va_start(ap, num);
    const uint32_t caps = num ? va_arg(ap, uint32_t) : 0;
    va_end(ap);
    return caps_alloc(n, caps, false);
}
void heap_caps_free(void *p) { __wrap_free(p); }
static size_t free_for(uint32_t caps) {
    if (caps & MALLOC_CAP_SPIRAM) return (size_t)vdev::input("heap_psram_free");
    if (caps & (MALLOC_CAP_INTERNAL | MALLOC_CAP_DMA)) return (size_t)vdev::input("heap_internal_free");
    return (size_t)(vdev::input("heap_internal_free") + vdev::input("heap_psram_free"));
}
size_t heap_caps_get_free_size(uint32_t caps) { return free_for(caps); }
size_t heap_caps_get_minimum_free_size(uint32_t caps) { return free_for(caps); }
size_t heap_caps_get_largest_free_block(uint32_t caps) { return free_for(caps); }
uint32_t esp_get_free_heap_size(void) { return (uint32_t)free_for(0); }
}

void *operator new(size_t n) { void *p = __wrap_malloc(n ? n : 1); if (!p) throw std::bad_alloc(); return p; }
void *operator new[](size_t n) { return operator new(n); }
void *operator new(size_t n, const std::nothrow_t &) noexcept { return __wrap_malloc(n ? n : 1); }
void *operator new[](size_t n, const std::nothrow_t &) noexcept { return __wrap_malloc(n ? n : 1); }
void operator delete(void *p) noexcept { __wrap_free(p); }
void operator delete[](void *p) noexcept { __wrap_free(p); }
void operator delete(void *p, size_t) noexcept { __wrap_free(p); }
void operator delete[](void *p, size_t) noexcept { __wrap_free(p); }

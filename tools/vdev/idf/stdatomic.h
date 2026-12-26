// C++23 (the firmware's dialect) gives <stdatomic.h> a C++ meaning; older host
// compilers do not, so spell it here. C sources get the real header.
#pragma once
#ifdef __cplusplus
#include <atomic>
#define _Atomic(T) std::atomic<T>
using std::atomic_bool; using std::atomic_int; using std::atomic_uint; using std::atomic_flag;
using std::atomic_load; using std::atomic_store; using std::atomic_exchange;
using std::atomic_fetch_add; using std::atomic_fetch_sub; using std::atomic_fetch_or; using std::atomic_fetch_and;
using std::atomic_compare_exchange_strong; using std::atomic_compare_exchange_weak;
using std::atomic_load_explicit; using std::atomic_store_explicit;
using std::memory_order_relaxed; using std::memory_order_acquire; using std::memory_order_release;
using std::memory_order_acq_rel; using std::memory_order_seq_cst; using std::memory_order;
#else
#include_next <stdatomic.h>
#endif

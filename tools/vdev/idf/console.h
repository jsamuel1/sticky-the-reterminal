// console.h — force-included into the firmware: its printf and getchar are the
// serial console, not this process's stdio. libstdc++ undoes such macros, so
// its headers come first.
#pragma once
#include <stdio.h>
#ifdef __cplusplus
#include <cstdio>
extern "C" {
#endif
int vdev_printf(const char *fmt, ...);
int vdev_getchar(void);
#ifdef __cplusplus
}
#endif
#define printf vdev_printf
#define getchar vdev_getchar

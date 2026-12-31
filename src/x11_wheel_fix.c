/*
 * sdl-x11-wheel-fix — LD_PRELOAD shim that clamps XInput2 XIQueryVersion
 * negotiations from 2.1+ down to 2.0 and strips XIScrollClass entries from
 * XIQueryDevice on X11/XWayland.
 *
 * Fixes SDL2/SDL3's XInput 2.1 scrollable valuator first-click swallow bug
 * (prev_value_valid reset on startup and every XI_Enter / pointer grab) and
 * prevents XWayland 26.1+ / SDL 3.4+ double-scroll on click #2+, while keeping
 * XInput 2.0 XI_RawMotion (high-polling raw mouse input) and Steam's
 * gameoverlayrenderer.so dlsym/dlopen hooks 100% intact.
 *
 * Copyright (C) 2026 aol-
 * License: GPL-3.0-or-later
 */

#define _GNU_SOURCE

#include <dlfcn.h>
#include <errno.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <X11/Xlib.h>
#include <X11/extensions/XInput2.h>

typedef Status (*xi_query_version_fn)(Display *dpy, int *major_inout, int *minor_inout);
typedef XIDeviceInfo *(*xi_query_device_fn)(Display *dpy, int deviceid, int *ndevices_return);
typedef void *(*dlopen_fn)(const char *filename, int flags);

static xi_query_version_fn g_real_xi_query_version = NULL;
static xi_query_device_fn g_real_xi_query_device = NULL;
static dlopen_fn g_real_dlopen = NULL;
static __thread int g_in_dlopen_hook = 0;

static int is_enabled(void) {
    const char *v = getenv("SDL_X11_WHEEL_FIX");
    if (!v || !*v) {
        return 1;
    }
    if (strcmp(v, "0") == 0 ||
        strcmp(v, "false") == 0 ||
        strcmp(v, "FALSE") == 0 ||
        strcmp(v, "off") == 0 ||
        strcmp(v, "OFF") == 0) {
        return 0;
    }
    return 1;
}

static int is_debug(void) {
    const char *v = getenv("SDL_X11_WHEEL_FIX_DEBUG");
    return (v && *v && strcmp(v, "0") != 0) ? 1 : 0;
}

static int max_minor_allowed(void) {
    const char *v = getenv("SDL_X11_WHEEL_FIX_MAX_MINOR");
    if (!v || !*v) {
        return 0;
    }
    errno = 0;
    char *end = NULL;
    long parsed = strtol(v, &end, 10);
    if (errno != 0 || end == v || *end != '\0' || parsed < 0 || parsed > INT_MAX) {
        return 0;
    }
    return (int)parsed;
}

static int is_libxi_soname(const char *filename) {
    if (!filename || !*filename) {
        return 0;
    }
    const char *slash = strrchr(filename, '/');
    const char *base = slash ? slash + 1 : filename;
    if (strncmp(base, "libXi.so", 8) != 0) {
        return 0;
    }
    return (base[8] == '\0' || base[8] == '.') ? 1 : 0;
}

static dlopen_fn get_real_dlopen(void) {
    dlopen_fn fn = __atomic_load_n(&g_real_dlopen, __ATOMIC_ACQUIRE);
    if (!fn) {
        fn = (dlopen_fn)dlsym(RTLD_NEXT, "dlopen");
        if (fn) {
            __atomic_store_n(&g_real_dlopen, fn, __ATOMIC_RELEASE);
        }
    }
    return fn;
}

static void *open_real_libxi_fallback(void) {
    dlopen_fn real_dlopen = get_real_dlopen();
    if (!real_dlopen) {
        return NULL;
    }
    int prev = g_in_dlopen_hook;
    g_in_dlopen_hook = 1;
    void *handle = real_dlopen("libXi.so.6", RTLD_LAZY | RTLD_LOCAL);
    g_in_dlopen_hook = prev;
    return handle;
}

static xi_query_version_fn get_real_xi_query_version(void) {
    xi_query_version_fn fn = __atomic_load_n(&g_real_xi_query_version, __ATOMIC_ACQUIRE);
    if (fn) {
        return fn;
    }

    fn = (xi_query_version_fn)dlsym(RTLD_NEXT, "XIQueryVersion");
    if (!fn) {
        void *handle = open_real_libxi_fallback();
        if (handle) {
            fn = (xi_query_version_fn)dlsym(handle, "XIQueryVersion");
        }
    }

    if (fn) {
        __atomic_store_n(&g_real_xi_query_version, fn, __ATOMIC_RELEASE);
    }
    return fn;
}

static xi_query_device_fn get_real_xi_query_device(void) {
    xi_query_device_fn fn = __atomic_load_n(&g_real_xi_query_device, __ATOMIC_ACQUIRE);
    if (fn) {
        return fn;
    }

    fn = (xi_query_device_fn)dlsym(RTLD_NEXT, "XIQueryDevice");
    if (!fn) {
        void *handle = open_real_libxi_fallback();
        if (handle) {
            fn = (xi_query_device_fn)dlsym(handle, "XIQueryDevice");
        }
    }

    if (fn) {
        __atomic_store_n(&g_real_xi_query_device, fn, __ATOMIC_RELEASE);
    }
    return fn;
}

__attribute__((visibility("default")))
Status XIQueryVersion(Display *dpy, int *major_version_inout, int *minor_version_inout) {
    xi_query_version_fn real_fn = get_real_xi_query_version();
    if (!real_fn) {
        return BadRequest;
    }

    if (!is_enabled() || !major_version_inout || !minor_version_inout) {
        return real_fn(dpy, major_version_inout, minor_version_inout);
    }

    int max_min = max_minor_allowed();
    int orig_maj = *major_version_inout;
    int orig_min = *minor_version_inout;

    if (orig_maj > 2 || (orig_maj == 2 && orig_min > max_min)) {
        int req_maj = 2;
        int req_min = max_min;
        Status rc = real_fn(dpy, &req_maj, &req_min);
        *major_version_inout = req_maj;
        *minor_version_inout = req_min;
        if (is_debug()) {
            fprintf(
                stderr,
                "[sdl-x11-wheel-fix] Clamped XIQueryVersion(%d.%d -> %d.%d) rc=%d\n",
                orig_maj, orig_min, req_maj, req_min, rc
            );
        }
        return rc;
    }

    return real_fn(dpy, major_version_inout, minor_version_inout);
}

__attribute__((visibility("default")))
XIDeviceInfo *XIQueryDevice(Display *dpy, int deviceid, int *ndevices_return) {
    xi_query_device_fn real_fn = get_real_xi_query_device();
    if (!real_fn) {
        if (ndevices_return) {
            *ndevices_return = 0;
        }
        return NULL;
    }

    int count = 0;
    XIDeviceInfo *devs = real_fn(dpy, deviceid, &count);
    if (ndevices_return) {
        *ndevices_return = count;
    }

    if (!devs || count <= 0 || !is_enabled() || max_minor_allowed() >= 1) {
        return devs;
    }

    int stripped = 0;
    for (int i = 0; i < count; i++) {
        if (!devs[i].classes || devs[i].num_classes <= 0) {
            continue;
        }
        int write_idx = 0;
        for (int j = 0; j < devs[i].num_classes; j++) {
            XIAnyClassInfo *cls = devs[i].classes[j];
            if (cls && cls->type == XIScrollClass) {
                stripped++;
                continue;
            }
            devs[i].classes[write_idx++] = cls;
        }
        devs[i].num_classes = write_idx;
    }

    if (stripped > 0 && is_debug()) {
        fprintf(
            stderr,
            "[sdl-x11-wheel-fix] Stripped %d XIScrollClass entries across %d XI2 devices\n",
            stripped, count
        );
    }

    return devs;
}

__attribute__((visibility("default")))
void *dlopen(const char *filename, int flags) {
    dlopen_fn real_fn = get_real_dlopen();
    if (!real_fn) {
        return NULL;
    }

    if (!g_in_dlopen_hook && filename && is_enabled() && is_libxi_soname(filename)) {
        g_in_dlopen_hook = 1;
        void *real_xi = real_fn(filename, flags);
        if (!real_xi) {
            g_in_dlopen_hook = 0;
            return NULL;
        }

        xi_query_version_fn qv_fn = (xi_query_version_fn)dlsym(real_xi, "XIQueryVersion");
        if (qv_fn) {
            __atomic_store_n(&g_real_xi_query_version, qv_fn, __ATOMIC_RELEASE);
        }
        xi_query_device_fn qd_fn = (xi_query_device_fn)dlsym(real_xi, "XIQueryDevice");
        if (qd_fn) {
            __atomic_store_n(&g_real_xi_query_device, qd_fn, __ATOMIC_RELEASE);
        }

        Dl_info self_info;
        if (dladdr((const void *)&XIQueryVersion, &self_info) &&
            self_info.dli_fname && *self_info.dli_fname) {
            void *proxy = real_fn(self_info.dli_fname, flags);
            if (proxy) {
                dlclose(real_xi);
                g_in_dlopen_hook = 0;
                if (is_debug()) {
                    fprintf(
                        stderr,
                        "[sdl-x11-wheel-fix] Proxied dlopen(%s) -> %s\n",
                        filename, self_info.dli_fname
                    );
                }
                return proxy;
            }
        }

        g_in_dlopen_hook = 0;
        return real_xi;
    }

    return real_fn(filename, flags);
}

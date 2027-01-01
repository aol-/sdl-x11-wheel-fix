/*
 * sdl-x11-wheel-fix — LD_PRELOAD shim that restores instant 1-click scroll-wheel
 * input in SDL2/SDL3 games on X11/XWayland while keeping XInput 2.1+ raw mouse
 * motion (XI_RawMotion) active during pointer grabs (SDL_SetWindowRelativeMouseMode).
 *
 * Why v1.1.0 does NOT clamp XIQueryVersion to 2.0:
 *   In XInput 2.0, the X server / XWayland suppresses XI_RawMotion whenever an
 *   active pointer grab (XGrabPointer) is held. XInput 2.1 changed the protocol
 *   to deliver raw events unconditionally even during grabs. Because SDL3's
 *   relative mouse mode calls XGrabPointer and relies exclusively on XI_RawMotion
 *   for look deltas, clamping XIQueryVersion to 2.0 kills mouse-look while
 *   leaving mouse buttons working.
 *
 * How v1.1.0 fixes both mouse-look and 1-click scroll wheel:
 *   1. Leaves XIQueryVersion at native 2.1+ (2.4 on XWayland) so XI_RawMotion
 *      always works during active XGrabPointer grabs.
 *   2. Strips XIScrollClass in XIQueryDevice (in-place, memory-safe with
 *      XIFreeDeviceInfo) so SDL's scrollable_device_count == 0 and the buggy
 *      stateful valuator scroll path (prev_value_valid reset on startup and
 *      every XI_Enter) never swallows click #1 or double-fires on click #2+.
 *   3. Clears XIPointerEmulated in XGetEventData strictly on XInput2
 *      XI_ButtonPress / XI_ButtonRelease events for discrete wheel buttons 4..7
 *      (leaving touch-emulated Button1..3 events untouched) so SDL processes
 *      discrete wheel clicks on the very first detent while still deduplicating
 *      master/slave and core ButtonPress events natively.
 *
 * Copyright (C) 2026 aol-
 * License: GPL-3.0-or-later
 */

#define _GNU_SOURCE

#include <dlfcn.h>
#include <errno.h>
#include <limits.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <X11/Xlib.h>
#include <X11/extensions/XInput2.h>

typedef Status (*xi_query_version_fn)(Display *dpy, int *major_inout, int *minor_inout);
typedef XIDeviceInfo *(*xi_query_device_fn)(Display *dpy, int deviceid, int *ndevices_return);
typedef Bool (*x_query_extension_fn)(Display *dpy, const char *name,
                                     int *major_opcode_return,
                                     int *first_event_return,
                                     int *first_error_return);
typedef Bool (*x_get_event_data_fn)(Display *dpy, XGenericEventCookie *cookie);
typedef void *(*dlopen_fn)(const char *filename, int flags);

static xi_query_version_fn g_real_xi_query_version = NULL;
static xi_query_device_fn g_real_xi_query_device = NULL;
static x_query_extension_fn g_real_x_query_extension = NULL;
static x_get_event_data_fn g_real_x_get_event_data = NULL;
static dlopen_fn g_real_dlopen = NULL;
static __thread int g_in_dlopen_hook = 0;

/* Small bounded cache mapping Display* -> XInputExtension major opcode.
 * Populated passively on XQueryExtension("XInputExtension") and on-miss in
 * XIQueryDevice so XGetEventData never triggers an extra X11 roundtrip. */
#define XI_OPCODE_CACHE_SIZE 32

typedef struct {
    Display *dpy;
    int opcode;
} xi_opcode_entry_t;

static pthread_mutex_t g_opcode_cache_lock = PTHREAD_MUTEX_INITIALIZER;
static xi_opcode_entry_t g_opcode_cache[XI_OPCODE_CACHE_SIZE];
static unsigned int g_opcode_cache_next = 0;

static void cache_set_xi_opcode(Display *dpy, int opcode) {
    if (!dpy || opcode <= 0) {
        return;
    }
    pthread_mutex_lock(&g_opcode_cache_lock);
    for (unsigned int i = 0; i < XI_OPCODE_CACHE_SIZE; i++) {
        if (g_opcode_cache[i].dpy == dpy) {
            g_opcode_cache[i].opcode = opcode;
            pthread_mutex_unlock(&g_opcode_cache_lock);
            return;
        }
    }
    unsigned int slot = g_opcode_cache_next % XI_OPCODE_CACHE_SIZE;
    g_opcode_cache_next++;
    g_opcode_cache[slot].dpy = dpy;
    g_opcode_cache[slot].opcode = opcode;
    pthread_mutex_unlock(&g_opcode_cache_lock);
}

static int cache_get_xi_opcode(Display *dpy, int *out_opcode) {
    if (!dpy || !out_opcode) {
        return 0;
    }
    pthread_mutex_lock(&g_opcode_cache_lock);
    for (unsigned int i = 0; i < XI_OPCODE_CACHE_SIZE; i++) {
        if (g_opcode_cache[i].dpy == dpy) {
            *out_opcode = g_opcode_cache[i].opcode;
            pthread_mutex_unlock(&g_opcode_cache_lock);
            return 1;
        }
    }
    pthread_mutex_unlock(&g_opcode_cache_lock);
    return 0;
}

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

/* Returns -1 (unclamped, default in v1.1.0+) unless SDL_X11_WHEEL_FIX_MAX_MINOR
 * is explicitly configured to a non-negative integer. */
static int configured_max_minor(void) {
    const char *v = getenv("SDL_X11_WHEEL_FIX_MAX_MINOR");
    if (!v || !*v) {
        return -1;
    }
    errno = 0;
    char *end = NULL;
    long parsed = strtol(v, &end, 10);
    if (errno != 0 || end == v || *end != '\0' || parsed < 0 || parsed > INT_MAX) {
        return -1;
    }
    return (int)parsed;
}

static int is_soname_match(const char *filename, const char *prefix, size_t prefix_len) {
    if (!filename || !*filename) {
        return 0;
    }
    const char *slash = strrchr(filename, '/');
    const char *base = slash ? slash + 1 : filename;
    if (strncmp(base, prefix, prefix_len) != 0) {
        return 0;
    }
    return (base[prefix_len] == '\0' || base[prefix_len] == '.') ? 1 : 0;
}

static int is_libxi_soname(const char *filename) {
    return is_soname_match(filename, "libXi.so", 8);
}

static int is_libx11_soname(const char *filename) {
    return is_soname_match(filename, "libX11.so", 9);
}

static dlopen_fn get_real_dlopen(void) {
    dlopen_fn fn = __atomic_load_n(&g_real_dlopen, __ATOMIC_ACQUIRE);
    if (!fn) {
        fn = (dlopen_fn)dlsym(RTLD_NEXT, "dlopen");
        if (fn && fn != &dlopen) {
            __atomic_store_n(&g_real_dlopen, fn, __ATOMIC_RELEASE);
        }
    }
    return fn;
}

static void *open_real_lib_fallback(const char *soname) {
    dlopen_fn real_dlopen = get_real_dlopen();
    if (!real_dlopen) {
        return NULL;
    }
    int prev = g_in_dlopen_hook;
    g_in_dlopen_hook = 1;
    void *handle = real_dlopen(soname, RTLD_LAZY | RTLD_LOCAL);
    g_in_dlopen_hook = prev;
    return handle;
}

static xi_query_version_fn get_real_xi_query_version(void) {
    xi_query_version_fn fn = __atomic_load_n(&g_real_xi_query_version, __ATOMIC_ACQUIRE);
    if (fn) {
        return fn;
    }

    fn = (xi_query_version_fn)dlsym(RTLD_NEXT, "XIQueryVersion");
    if (!fn || fn == &XIQueryVersion) {
        void *handle = open_real_lib_fallback("libXi.so.6");
        if (handle) {
            fn = (xi_query_version_fn)dlsym(handle, "XIQueryVersion");
        }
    }

    if (fn && fn != &XIQueryVersion) {
        __atomic_store_n(&g_real_xi_query_version, fn, __ATOMIC_RELEASE);
        return fn;
    }
    return NULL;
}

static xi_query_device_fn get_real_xi_query_device(void) {
    xi_query_device_fn fn = __atomic_load_n(&g_real_xi_query_device, __ATOMIC_ACQUIRE);
    if (fn) {
        return fn;
    }

    fn = (xi_query_device_fn)dlsym(RTLD_NEXT, "XIQueryDevice");
    if (!fn || fn == &XIQueryDevice) {
        void *handle = open_real_lib_fallback("libXi.so.6");
        if (handle) {
            fn = (xi_query_device_fn)dlsym(handle, "XIQueryDevice");
        }
    }

    if (fn && fn != &XIQueryDevice) {
        __atomic_store_n(&g_real_xi_query_device, fn, __ATOMIC_RELEASE);
        return fn;
    }
    return NULL;
}

static x_query_extension_fn get_real_x_query_extension(void) {
    x_query_extension_fn fn = __atomic_load_n(&g_real_x_query_extension, __ATOMIC_ACQUIRE);
    if (fn) {
        return fn;
    }

    fn = (x_query_extension_fn)dlsym(RTLD_NEXT, "XQueryExtension");
    if (!fn || fn == &XQueryExtension) {
        void *handle = open_real_lib_fallback("libX11.so.6");
        if (handle) {
            fn = (x_query_extension_fn)dlsym(handle, "XQueryExtension");
        }
    }

    if (fn && fn != &XQueryExtension) {
        __atomic_store_n(&g_real_x_query_extension, fn, __ATOMIC_RELEASE);
        return fn;
    }
    return NULL;
}

static x_get_event_data_fn get_real_x_get_event_data(void) {
    x_get_event_data_fn fn = __atomic_load_n(&g_real_x_get_event_data, __ATOMIC_ACQUIRE);
    if (fn) {
        return fn;
    }

    fn = (x_get_event_data_fn)dlsym(RTLD_NEXT, "XGetEventData");
    if (!fn || fn == &XGetEventData) {
        void *handle = open_real_lib_fallback("libX11.so.6");
        if (handle) {
            fn = (x_get_event_data_fn)dlsym(handle, "XGetEventData");
        }
    }

    if (fn && fn != &XGetEventData) {
        __atomic_store_n(&g_real_x_get_event_data, fn, __ATOMIC_RELEASE);
        return fn;
    }
    return NULL;
}

__attribute__((visibility("default")))
Bool XQueryExtension(Display *dpy, const char *name,
                     int *major_opcode_return,
                     int *first_event_return,
                     int *first_error_return) {
    x_query_extension_fn real_fn = get_real_x_query_extension();
    if (!real_fn) {
        return False;
    }

    Bool rc = real_fn(dpy, name, major_opcode_return, first_event_return, first_error_return);
    if (rc && dpy && name && major_opcode_return && strcmp(name, "XInputExtension") == 0) {
        cache_set_xi_opcode(dpy, *major_opcode_return);
        if (is_debug()) {
            fprintf(
                stderr,
                "[sdl-x11-wheel-fix] Cached XInputExtension opcode=%d for dpy=%p\n",
                *major_opcode_return, (void *)dpy
            );
        }
    }
    return rc;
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

    int max_min = configured_max_minor();
    if (max_min < 0) {
        /* Default in v1.1.0+: keep native XI 2.1+ (e.g. 2.4) so XI_RawMotion
         * continues delivering during active XGrabPointer grabs. */
        return real_fn(dpy, major_version_inout, minor_version_inout);
    }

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
                "[sdl-x11-wheel-fix] Clamped XIQueryVersion(%d.%d -> %d.%d) rc=%d%s\n",
                orig_maj, orig_min, req_maj, req_min, rc,
                (max_min == 0) ? " [WARNING: XI 2.0 suppresses XI_RawMotion during pointer grabs]" : ""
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

    if (!is_enabled()) {
        return devs;
    }

    /* Ensure XInputExtension opcode is cached for this Display* even if the
     * caller did not go through our XQueryExtension hook. */
    int cached_op = 0;
    if (dpy && !cache_get_xi_opcode(dpy, &cached_op)) {
        x_query_extension_fn qe_fn = get_real_x_query_extension();
        int op = 0, ev = 0, err = 0;
        if (qe_fn && qe_fn(dpy, "XInputExtension", &op, &ev, &err)) {
            cache_set_xi_opcode(dpy, op);
            if (is_debug()) {
                fprintf(
                    stderr,
                    "[sdl-x11-wheel-fix] Cached XInputExtension opcode=%d via XIQueryDevice for dpy=%p\n",
                    op, (void *)dpy
                );
            }
        }
    }

    if (!devs || count <= 0) {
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
Bool XGetEventData(Display *dpy, XGenericEventCookie *cookie) {
    x_get_event_data_fn real_fn = get_real_x_get_event_data();
    if (!real_fn) {
        return False;
    }

    Bool ok = real_fn(dpy, cookie);
    if (!ok || !cookie || !cookie->data || !is_enabled()) {
        return ok;
    }

    /* Ultra-fast reject for high-rate events (XI_RawMotion, XI_Motion, etc.) */
    if (cookie->type != GenericEvent ||
        (cookie->evtype != XI_ButtonPress && cookie->evtype != XI_ButtonRelease)) {
        return ok;
    }

    int xi_op = 0;
    if (!cache_get_xi_opcode(dpy, &xi_op) || cookie->extension != xi_op) {
        return ok;
    }

    XIDeviceEvent *xev = (XIDeviceEvent *)cookie->data;
    /* Only clear XIPointerEmulated for discrete scroll wheel buttons 4..7
     * (Up=4, Down=5, Left=6, Right=7). Never touch Button1..3 so touchscreen
     * pointer emulation stays intact. */
    if (xev->detail >= 4 && xev->detail <= 7 && (xev->flags & XIPointerEmulated)) {
        xev->flags &= ~XIPointerEmulated;
        if (is_debug()) {
            fprintf(
                stderr,
                "[sdl-x11-wheel-fix] Cleared XIPointerEmulated on %s button=%d dev=%d src=%d\n",
                (cookie->evtype == XI_ButtonPress) ? "XI_ButtonPress" : "XI_ButtonRelease",
                xev->detail, xev->deviceid, xev->sourceid
            );
        }
    }

    return ok;
}

__attribute__((visibility("default")))
void *dlopen(const char *filename, int flags) {
    dlopen_fn real_fn = get_real_dlopen();
    if (!real_fn) {
        return NULL;
    }

    if (!g_in_dlopen_hook && filename && is_enabled()) {
        int is_xi = is_libxi_soname(filename);
        int is_x11 = (!is_xi) && is_libx11_soname(filename);
        if (is_xi || is_x11) {
            g_in_dlopen_hook = 1;
            void *real_lib = real_fn(filename, flags);
            if (!real_lib) {
                g_in_dlopen_hook = 0;
                return NULL;
            }

            if (is_xi) {
                if (!__atomic_load_n(&g_real_xi_query_version, __ATOMIC_ACQUIRE)) {
                    xi_query_version_fn fn = (xi_query_version_fn)dlsym(RTLD_NEXT, "XIQueryVersion");
                    if (!fn || fn == &XIQueryVersion) {
                        fn = (xi_query_version_fn)dlsym(real_lib, "XIQueryVersion");
                    }
                    if (fn && fn != &XIQueryVersion) {
                        __atomic_store_n(&g_real_xi_query_version, fn, __ATOMIC_RELEASE);
                    }
                }
                if (!__atomic_load_n(&g_real_xi_query_device, __ATOMIC_ACQUIRE)) {
                    xi_query_device_fn fn = (xi_query_device_fn)dlsym(RTLD_NEXT, "XIQueryDevice");
                    if (!fn || fn == &XIQueryDevice) {
                        fn = (xi_query_device_fn)dlsym(real_lib, "XIQueryDevice");
                    }
                    if (fn && fn != &XIQueryDevice) {
                        __atomic_store_n(&g_real_xi_query_device, fn, __ATOMIC_RELEASE);
                    }
                }
            } else {
                if (!__atomic_load_n(&g_real_x_query_extension, __ATOMIC_ACQUIRE)) {
                    x_query_extension_fn fn = (x_query_extension_fn)dlsym(RTLD_NEXT, "XQueryExtension");
                    if (!fn || fn == &XQueryExtension) {
                        fn = (x_query_extension_fn)dlsym(real_lib, "XQueryExtension");
                    }
                    if (fn && fn != &XQueryExtension) {
                        __atomic_store_n(&g_real_x_query_extension, fn, __ATOMIC_RELEASE);
                    }
                }
                if (!__atomic_load_n(&g_real_x_get_event_data, __ATOMIC_ACQUIRE)) {
                    x_get_event_data_fn fn = (x_get_event_data_fn)dlsym(RTLD_NEXT, "XGetEventData");
                    if (!fn || fn == &XGetEventData) {
                        fn = (x_get_event_data_fn)dlsym(real_lib, "XGetEventData");
                    }
                    if (fn && fn != &XGetEventData) {
                        __atomic_store_n(&g_real_x_get_event_data, fn, __ATOMIC_RELEASE);
                    }
                }
            }

            Dl_info self_info;
            if (dladdr((const void *)&XIQueryDevice, &self_info) &&
                self_info.dli_fname && *self_info.dli_fname) {
                void *proxy = real_fn(self_info.dli_fname, flags);
                if (proxy) {
                    dlclose(real_lib);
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
            return real_lib;
        }
    }

    return real_fn(filename, flags);
}

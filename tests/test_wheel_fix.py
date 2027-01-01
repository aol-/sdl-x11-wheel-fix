#!/usr/bin/env python3
"""Unit and live X11/XWayland integration tests for sdl-x11-wheel-fix."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SHIM_PATH = REPO_ROOT / "build" / "libx11_wheel_fix.so"
WRAPPER_PATH = REPO_ROOT / "bin" / "sdl-x11-wheel-fix"


def _find_sdl3_lib() -> Path | None:
    env_path = os.environ.get("SDL3_LIB_PATH")
    if env_path and Path(env_path).is_file():
        return Path(env_path)
    candidates = [
        Path.home() / "Games" / "quakezero" / "bin" / "libSDL3.so.0",
        Path("/usr/lib/libSDL3.so.0"),
        Path("/usr/lib/x86_64-linux-gnu/libSDL3.so.0"),
        Path("/usr/lib64/libSDL3.so.0"),
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _find_steam_overlay_lib() -> Path | None:
    candidates = [
        Path.home() / ".local" / "share" / "Steam" / "steamrt64" / "gameoverlayrenderer.so",
        Path.home() / ".local" / "share" / "Steam" / "ubuntu12_64" / "gameoverlayrenderer.so",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


@contextlib.contextmanager
def _isolated_xvfb():
    """Start an isolated Xvfb display so focus/XTest tests never touch DISPLAY=:0."""
    xvfb_bin = shutil.which("Xvfb")
    if not xvfb_bin:
        raise RuntimeError("Xvfb not found")
    r_fd, w_fd = os.pipe()
    proc = subprocess.Popen(
        [xvfb_bin, "-displayfd", str(w_fd), "-screen", "0", "640x480x24", "-nolisten", "tcp"],
        pass_fds=(w_fd,),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    os.close(w_fd)
    try:
        chunks = bytearray()
        while True:
            data = os.read(r_fd, 64)
            if not data:
                break
            chunks.extend(data)
            if b"\n" in data:
                break
        os.close(r_fd)
        disp_num = chunks.decode("ascii").strip()
        if not disp_num.isdigit():
            raise RuntimeError(f"Unexpected Xvfb displayfd output: {chunks!r}")
        yield f":{disp_num}"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)


class TestSdlX11WheelFix(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not SHIM_PATH.is_file():
            subprocess.run(["make", "-C", str(REPO_ROOT), "build"], check=True)
        cls.tmpdir = Path(tempfile.mkdtemp(prefix="sdl_x11_wheel_fix_test_"))
        cls.cc = os.environ.get("CC", "cc")

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def _compile_c(self, name: str, source: str, extra_flags: list[str]) -> Path:
        src_path = self.tmpdir / f"{name}.c"
        bin_path = self.tmpdir / name
        src_path.write_text(source, encoding="utf-8")
        cmd = [self.cc, "-O2", "-Wall", "-Wextra", str(src_path), "-o", str(bin_path), *extra_flags]
        res = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"Compile {name} failed:\n{res.stderr}")
        return bin_path

    def test_01_elf_hygiene_and_exports(self) -> None:
        dyn = subprocess.check_output(["readelf", "-d", str(SHIM_PATH)], text=True)
        self.assertIn("Shared library: [libX11.so.6]", dyn)
        self.assertIn("Shared library: [libXi.so.6]", dyn)

        nm = subprocess.check_output(["nm", "-D", "--defined-only", str(SHIM_PATH)], text=True)
        exported_funcs = set()
        for line in nm.splitlines():
            parts = line.split()
            if len(parts) >= 3 and parts[1] in ("T", "W"):
                exported_funcs.add(parts[2].split("@")[0])
        self.assertEqual(
            exported_funcs,
            {"XIQueryVersion", "XIQueryDevice", "XQueryExtension", "XGetEventData", "dlopen"},
        )
        self.assertNotIn("dlsym", exported_funcs)
        self.assertNotIn("XCloseDisplay", exported_funcs)
        self.assertNotIn("XNextEvent", exported_funcs)
        self.assertNotIn("XGrabPointer", exported_funcs)

    def test_02_wrapper_cli_and_ld_preload_preservation(self) -> None:
        ver = subprocess.check_output([str(WRAPPER_PATH), "--version"], text=True).strip()
        self.assertEqual(ver, "sdl-x11-wheel-fix 1.1.0")

        status_raw = subprocess.check_output([str(WRAPPER_PATH), "status", "--json"], text=True)
        status = json.loads(status_raw)
        self.assertTrue(status["lib_exists"])
        self.assertTrue(status["dt_needed_libx11"])
        self.assertTrue(status["dt_needed_libxi"])
        self.assertEqual(Path(status["lib_path"]).resolve(), SHIM_PATH.resolve())

        dummy_a = self._compile_c("dummy_a.so", "int dummy_a(void) { return 1; }\n", ["-shared", "-fPIC"])
        dummy_b = self._compile_c("dummy_b.so", "int dummy_b(void) { return 2; }\n", ["-shared", "-fPIC"])

        env = os.environ.copy()
        env["LD_PRELOAD"] = f"{dummy_a}:{dummy_b}"
        out = subprocess.check_output(
            [str(WRAPPER_PATH), "--", "/bin/sh", "-c", 'printf "%s" "$LD_PRELOAD"'],
            env=env,
            text=True,
        )
        entries = out.split(":")
        self.assertEqual(Path(entries[0]).resolve(), SHIM_PATH.resolve())
        self.assertEqual(entries[1:], [str(dummy_a), str(dummy_b)])

        # Deduplication when invoked twice
        env["LD_PRELOAD"] = out
        out2 = subprocess.check_output(
            [str(WRAPPER_PATH), "--", "/bin/sh", "-c", 'printf "%s" "$LD_PRELOAD"'],
            env=env,
            text=True,
        )
        self.assertEqual(out2, out)

    @unittest.skipUnless(os.environ.get("DISPLAY"), "DISPLAY not set")
    def test_03_direct_libxi_preserves_xi21_and_strips_scroll_class(self) -> None:
        src = r"""
#include <stdio.h>
#include <X11/Xlib.h>
#include <X11/extensions/XInput2.h>

int main(void) {
    Display *dpy = XOpenDisplay(NULL);
    if (!dpy) {
        fprintf(stderr, "XOpenDisplay failed\n");
        return 2;
    }
    int maj = 2, min = 4;
    Status st = XIQueryVersion(dpy, &maj, &min);
    int ndevices = 0;
    int scroll_classes = 0;
    XIDeviceInfo *devs = XIQueryDevice(dpy, XIAllDevices, &ndevices);
    for (int i = 0; i < ndevices; i++) {
        for (int j = 0; j < devs[i].num_classes; j++) {
            if (devs[i].classes[j] && devs[i].classes[j]->type == XIScrollClass) {
                scroll_classes++;
            }
        }
    }
    if (devs) {
        XIFreeDeviceInfo(devs);
    }
    printf("status=%d major=%d minor=%d ndevices=%d scroll_classes=%d\n",
           st, maj, min, ndevices, scroll_classes);
    XCloseDisplay(dpy);
    return 0;
}
"""
        prog = self._compile_c("direct_xi", src, ["-lXi", "-lX11"])

        # Default (v1.1.0+): native XI >= 2.1 preserved, XIScrollClass stripped (0)
        env = os.environ.copy()
        env.pop("SDL_X11_WHEEL_FIX", None)
        env.pop("SDL_X11_WHEEL_FIX_MAX_MINOR", None)
        res = subprocess.run(
            [str(WRAPPER_PATH), "--debug", "--", str(prog)],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        fields = dict(tok.split("=", 1) for tok in res.stdout.strip().split())
        self.assertEqual(int(fields["status"]), 0)
        self.assertEqual(int(fields["major"]), 2)
        self.assertGreaterEqual(int(fields["minor"]), 1, f"Default must keep XI >= 2.1 for grabbed XI_RawMotion: {fields}")
        self.assertEqual(int(fields["scroll_classes"]), 0)

        # Disabled -> native XI >= 2.1 and native XIScrollClass preserved
        env_off = env.copy()
        env_off["SDL_X11_WHEEL_FIX"] = "0"
        res_off = subprocess.run(
            [str(WRAPPER_PATH), "--", str(prog)],
            env=env_off,
            capture_output=True,
            text=True,
            check=True,
        )
        fields_off = dict(tok.split("=", 1) for tok in res_off.stdout.strip().split())
        self.assertEqual(int(fields_off["status"]), 0)
        self.assertEqual(int(fields_off["major"]), 2)
        self.assertGreaterEqual(int(fields_off["minor"]), 1)
        self.assertGreater(int(fields_off["ndevices"]), 0)

        # Optional explicit clamp override (2.1) still strips XIScrollClass
        env_m1 = env.copy()
        env_m1["SDL_X11_WHEEL_FIX_MAX_MINOR"] = "1"
        res_m1 = subprocess.run(
            [str(WRAPPER_PATH), "--debug", "--", str(prog)],
            env=env_m1,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("status=0 major=2 minor=1 ", res_m1.stdout)
        self.assertIn("scroll_classes=0", res_m1.stdout)
        self.assertIn("Clamped XIQueryVersion(2.4 -> 2.1)", res_m1.stderr)

    @unittest.skipUnless(os.environ.get("DISPLAY"), "DISPLAY not set")
    def test_04_dlopen_proxy_x11_xi_and_steam_overlay_chaining(self) -> None:
        src = r"""
#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdio.h>
#include <string.h>
#include <X11/Xlib.h>
#include <X11/extensions/XInput2.h>

typedef Status (*xi_qv_fn)(Display *, int *, int *);
typedef XIDeviceInfo *(*xi_qd_fn)(Display *, int, int *);
typedef void (*xi_free_fn)(XIDeviceInfo *);
typedef int (*xi_sel_fn)(Display *, Window, XIEventMask *, int);
typedef Display *(*x_open_fn)(const char *);
typedef int (*x_close_fn)(Display *);

static const char *sym_origin(void *sym) {
    Dl_info info;
    if (!sym || !dladdr(sym, &info) || !info.dli_fname) {
        return "unknown";
    }
    const char *slash = strrchr(info.dli_fname, '/');
    return slash ? slash + 1 : info.dli_fname;
}

int main(void) {
    void *hx11 = dlopen("libX11.so.6", RTLD_NOW | RTLD_LOCAL);
    void *hxi = dlopen("libXi.so.6", RTLD_NOW | RTLD_LOCAL);
    void *hxcb = dlopen("libX11-xcb.so.1", RTLD_NOW | RTLD_LOCAL);
    if (!hx11 || !hxi) {
        fprintf(stderr, "dlopen failed: %s\n", dlerror());
        return 2;
    }

    void *xget = dlsym(hx11, "XGetEventData");
    void *xqext = dlsym(hx11, "XQueryExtension");
    void *xnext = dlsym(hx11, "XNextEvent");
    void *xgrab = dlsym(hx11, "XGrabPointer");
    x_open_fn xopen = (x_open_fn)dlsym(hx11, "XOpenDisplay");
    x_close_fn xclose = (x_close_fn)dlsym(hx11, "XCloseDisplay");
    xi_qv_fn qv = (xi_qv_fn)dlsym(hxi, "XIQueryVersion");
    xi_qd_fn qd = (xi_qd_fn)dlsym(hxi, "XIQueryDevice");
    xi_free_fn fr = (xi_free_fn)dlsym(hxi, "XIFreeDeviceInfo");
    xi_sel_fn sel = (xi_sel_fn)dlsym(hxi, "XISelectEvents");

    if (!xget || !xqext || !xnext || !xgrab || !xopen || !xclose || !qv || !qd || !fr || !sel) {
        fprintf(stderr, "dlsym missing\n");
        return 3;
    }

    Display *dpy = xopen(NULL);
    if (!dpy) {
        fprintf(stderr, "XOpenDisplay failed\n");
        return 4;
    }
    int maj = 2, min = 4;
    Status st = qv(dpy, &maj, &min);
    int ndevices = 0;
    int scroll_classes = 0;
    XIDeviceInfo *devs = qd(dpy, XIAllDevices, &ndevices);
    for (int i = 0; i < ndevices; i++) {
        for (int j = 0; j < devs[i].num_classes; j++) {
            if (devs[i].classes[j] && devs[i].classes[j]->type == XIScrollClass) {
                scroll_classes++;
            }
        }
    }
    if (devs) {
        fr(devs);
    }

    const char *xcb_sym_origin = "none";
    if (hxcb) {
        void *xgetxcb = dlsym(hxcb, "XGetXCBConnection");
        xcb_sym_origin = sym_origin(xgetxcb);
    }

    printf(
        "{\"status\":%d,\"major\":%d,\"minor\":%d,\"ndevices\":%d,\"scroll_classes\":%d,"
        "\"xget\":\"%s\",\"xqext\":\"%s\",\"xnext\":\"%s\",\"xgrab\":\"%s\","
        "\"qd\":\"%s\",\"xcb\":\"%s\"}\n",
        st, maj, min, ndevices, scroll_classes,
        sym_origin(xget), sym_origin(xqext), sym_origin(xnext), sym_origin(xgrab),
        sym_origin((void *)qd), xcb_sym_origin
    );
    xclose(dpy);
    if (hxcb) dlclose(hxcb);
    dlclose(hxi);
    dlclose(hx11);
    return (st == 0 && ndevices > 0) ? 0 : 5;
}
"""
        prog = self._compile_c("dlopen_xi", src, ["-ldl"])

        env = os.environ.copy()
        env.pop("SDL_X11_WHEEL_FIX", None)
        env.pop("SDL_X11_WHEEL_FIX_MAX_MINOR", None)
        res = subprocess.run(
            [str(WRAPPER_PATH), "--debug", "--", str(prog)],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        data = json.loads(res.stdout.strip())
        self.assertEqual(data["status"], 0)
        self.assertEqual(data["major"], 2)
        self.assertGreaterEqual(data["minor"], 1)
        self.assertEqual(data["scroll_classes"], 0)
        self.assertEqual(data["xget"], "libx11_wheel_fix.so")
        self.assertEqual(data["xqext"], "libx11_wheel_fix.so")
        self.assertEqual(data["qd"], "libx11_wheel_fix.so")
        if data["xcb"] != "none":
            self.assertIn("libX11-xcb", data["xcb"])
        self.assertIn("Proxied dlopen(libX11.so.6)", res.stderr)
        self.assertIn("Proxied dlopen(libXi.so.6)", res.stderr)

        # Chaining test with Steam gameoverlayrenderer.so if present:
        # Steam's XNextEvent / XGrabPointer hooks MUST remain active!
        overlay = _find_steam_overlay_lib()
        if overlay is not None:
            env_chain = env.copy()
            env_chain["LD_PRELOAD"] = str(overlay)
            res_chain = subprocess.run(
                [str(WRAPPER_PATH), "--", str(prog)],
                env=env_chain,
                capture_output=True,
                text=True,
                check=True,
            )
            cdata = json.loads(res_chain.stdout.strip())
            self.assertEqual(cdata["status"], 0)
            self.assertGreaterEqual(cdata["minor"], 1)
            self.assertEqual(cdata["scroll_classes"], 0)
            self.assertEqual(cdata["xget"], "libx11_wheel_fix.so")
            self.assertEqual(cdata["qd"], "libx11_wheel_fix.so")
            self.assertEqual(cdata["xnext"], "gameoverlayrenderer.so")
            self.assertEqual(cdata["xgrab"], "gameoverlayrenderer.so")

    def test_05_xgeteventdata_clears_emulated_only_on_wheel_buttons(self) -> None:
        mock_src = r"""
#include <string.h>
#include <X11/Xlib.h>
#include <X11/extensions/XInput2.h>

static XIDeviceEvent g_ev;

Bool XQueryExtension(Display *dpy, const char *name,
                     int *major_opcode_return,
                     int *first_event_return,
                     int *first_error_return) {
    (void)dpy;
    if (name && strcmp(name, "XInputExtension") == 0) {
        if (major_opcode_return) *major_opcode_return = 131;
        if (first_event_return) *first_event_return = 66;
        if (first_error_return) *first_error_return = 129;
        return True;
    }
    return False;
}

Bool XGetEventData(Display *dpy, XGenericEventCookie *cookie) {
    (void)dpy;
    if (!cookie) return False;
    memset(&g_ev, 0, sizeof(g_ev));
    g_ev.type = GenericEvent;
    g_ev.extension = cookie->extension;
    g_ev.evtype = cookie->evtype;
    g_ev.deviceid = 7;
    g_ev.sourceid = 7;
    /* Encode test detail in cookie->cookie */
    g_ev.detail = (int)cookie->cookie;
    g_ev.flags = XIPointerEmulated | 0x4;
    cookie->data = &g_ev;
    return True;
}
"""
        mock_so = self._compile_c("mock_x11.so", mock_src, ["-shared", "-fPIC"])

        driver_src = r"""
#include <stdio.h>
#include <X11/Xlib.h>
#include <X11/extensions/XInput2.h>

static int probe(Display *dpy, int ext, int evtype, unsigned int detail) {
    XGenericEventCookie c = {0};
    c.type = GenericEvent;
    c.display = dpy;
    c.extension = ext;
    c.evtype = evtype;
    c.cookie = detail;
    if (!XGetEventData(dpy, &c) || !c.data) return -1;
    return ((XIDeviceEvent *)c.data)->flags;
}

int main(void) {
    Display *fake_dpy = (Display *)0x12345678UL;
    int op = 0, fev = 0, ferr = 0;
    XQueryExtension(fake_dpy, "XInputExtension", &op, &fev, &ferr);
    printf(
        "{\"op\":%d,"
        "\"b4_press\":%d,\"b5_press\":%d,\"b6_press\":%d,\"b7_press\":%d,"
        "\"b4_rel\":%d,\"b5_rel\":%d,"
        "\"b1_touch\":%d,\"b2_btn\":%d,\"b8_side\":%d,"
        "\"motion\":%d,\"other_ext\":%d}\n",
        op,
        probe(fake_dpy, 131, XI_ButtonPress, 4),
        probe(fake_dpy, 131, XI_ButtonPress, 5),
        probe(fake_dpy, 131, XI_ButtonPress, 6),
        probe(fake_dpy, 131, XI_ButtonPress, 7),
        probe(fake_dpy, 131, XI_ButtonRelease, 4),
        probe(fake_dpy, 131, XI_ButtonRelease, 5),
        probe(fake_dpy, 131, XI_ButtonPress, 1),
        probe(fake_dpy, 131, XI_ButtonPress, 2),
        probe(fake_dpy, 131, XI_ButtonPress, 8),
        probe(fake_dpy, 131, XI_Motion, 4),
        probe(fake_dpy, 140, XI_ButtonPress, 4)
    );
    return 0;
}
"""
        driver = self._compile_c("test_xget_driver", driver_src, ["-lX11"])

        env = os.environ.copy()
        env.pop("SDL_X11_WHEEL_FIX", None)
        env["LD_PRELOAD"] = str(mock_so)
        res = subprocess.run(
            [str(WRAPPER_PATH), "--debug", "--", str(driver)],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        d = json.loads(res.stdout.strip())
        self.assertEqual(d["op"], 131)
        # Wheel buttons 4..7 on XI_ButtonPress / XI_ButtonRelease: XIPointerEmulated (0x10000) cleared, 0x4 kept
        for k in ("b4_press", "b5_press", "b6_press", "b7_press", "b4_rel", "b5_rel"):
            self.assertEqual(d[k], 0x4, f"{k} expected XIPointerEmulated cleared: {d}")
        # Non-wheel buttons (touch Button1, Button2, side Button8), XI_Motion, and non-XI2 extensions untouched
        for k in ("b1_touch", "b2_btn", "b8_side", "motion", "other_ext"):
            self.assertEqual(d[k], 0x10004, f"{k} must preserve XIPointerEmulated: {d}")

        # Passthrough disabled mode must leave button 4 untouched too
        env_off = env.copy()
        env_off["SDL_X11_WHEEL_FIX"] = "0"
        res_off = subprocess.run(
            [str(WRAPPER_PATH), "--", str(driver)],
            env=env_off,
            capture_output=True,
            text=True,
            check=True,
        )
        d_off = json.loads(res_off.stdout.strip())
        self.assertEqual(d_off["b4_press"], 0x10004)

    @unittest.skipUnless(os.environ.get("DISPLAY"), "DISPLAY not set")
    def test_06_live_sdl3_relative_mouse_look_and_first_click_wheel(self) -> None:
        sdl3_lib = _find_sdl3_lib()
        if sdl3_lib is None:
            self.skipTest("No libSDL3.so.0 found on system")

        # Part A: Read-only hidden SDL3 window on live DISPLAY (never steals focus or injects input)
        src_masks = r"""
#include <dlfcn.h>
#include <stdint.h>
#include <stdbool.h>
#include <stdio.h>
#include <X11/Xlib.h>
#include <X11/extensions/XInput2.h>

#define SDL_INIT_VIDEO 0x00000020u
#define SDL_WINDOW_HIDDEN 0x0000000000000008ULL

typedef bool (*sdl_init_fn)(uint32_t);
typedef void (*sdl_quit_fn)(void);
typedef void *(*sdl_create_win_fn)(const char *, int, int, uint64_t);
typedef void (*sdl_destroy_win_fn)(void *);
typedef uint32_t (*sdl_get_props_fn)(void *);
typedef void *(*sdl_get_ptr_prop_fn)(uint32_t, const char *, void *);
typedef int64_t (*sdl_get_num_prop_fn)(uint32_t, const char *, int64_t);
typedef const char *(*sdl_get_error_fn)(void);

static int has_xi_event_for_device(Display *dpy, Window win, int deviceid, int evtype) {
    int nmasks = 0;
    XIEventMask *masks = XIGetSelectedEvents(dpy, win, &nmasks);
    if (!masks) {
        return 0;
    }
    int found = 0;
    for (int i = 0; i < nmasks; i++) {
        if (masks[i].deviceid == deviceid &&
            masks[i].mask && masks[i].mask_len * 8 > evtype &&
            XIMaskIsSet(masks[i].mask, evtype)) {
            found = 1;
            break;
        }
    }
    XFree(masks);
    return found;
}

int main(int argc, char **argv) {
    if (argc < 2) return 2;
    void *sdl = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
    if (!sdl) return 3;
    sdl_init_fn SDL_Init = (sdl_init_fn)dlsym(sdl, "SDL_Init");
    sdl_quit_fn SDL_Quit = (sdl_quit_fn)dlsym(sdl, "SDL_Quit");
    sdl_create_win_fn SDL_CreateWindow = (sdl_create_win_fn)dlsym(sdl, "SDL_CreateWindow");
    sdl_destroy_win_fn SDL_DestroyWindow = (sdl_destroy_win_fn)dlsym(sdl, "SDL_DestroyWindow");
    sdl_get_props_fn SDL_GetWindowProperties = (sdl_get_props_fn)dlsym(sdl, "SDL_GetWindowProperties");
    sdl_get_ptr_prop_fn SDL_GetPointerProperty = (sdl_get_ptr_prop_fn)dlsym(sdl, "SDL_GetPointerProperty");
    sdl_get_num_prop_fn SDL_GetNumberProperty = (sdl_get_num_prop_fn)dlsym(sdl, "SDL_GetNumberProperty");

    if (!SDL_Init(SDL_INIT_VIDEO)) return 4;
    void *win = SDL_CreateWindow("sdl-x11-wheel-fix-mask-test", 128, 128, SDL_WINDOW_HIDDEN);
    if (!win) { SDL_Quit(); return 5; }

    uint32_t props = SDL_GetWindowProperties(win);
    Display *dpy = (Display *)SDL_GetPointerProperty(props, "SDL.window.x11.display", NULL);
    Window root = DefaultRootWindow(dpy);

    int raw_motion = has_xi_event_for_device(dpy, root, XIAllMasterDevices, XI_RawMotion);
    int raw_press = has_xi_event_for_device(dpy, root, XIAllMasterDevices, XI_RawButtonPress);
    int raw_rel = has_xi_event_for_device(dpy, root, XIAllMasterDevices, XI_RawButtonRelease);

    printf("{\"raw_motion\":%d,\"raw_press\":%d,\"raw_rel\":%d}\n", raw_motion, raw_press, raw_rel);
    SDL_DestroyWindow(win);
    SDL_Quit();
    dlclose(sdl);
    return 0;
}
"""
        mask_prog = self._compile_c("sdl3_mask_probe", src_masks, ["-ldl", "-lXi", "-lX11"])
        base_env = os.environ.copy()
        base_env["SDL_VIDEO_DRIVER"] = "x11"
        base_env.pop("SDL_X11_WHEEL_FIX", None)
        base_env.pop("SDL_X11_WHEEL_FIX_MAX_MINOR", None)

        fix_res = subprocess.run(
            [str(WRAPPER_PATH), "--debug", "--", str(mask_prog), str(sdl3_lib)],
            env=base_env,
            capture_output=True,
            text=True,
            check=True,
        )
        fix = json.loads(fix_res.stdout.strip())
        self.assertEqual(fix["raw_motion"], 1)
        self.assertEqual(fix["raw_press"], 1)
        self.assertEqual(fix["raw_rel"], 1)
        self.assertIn("Proxied dlopen(libX11.so.6)", fix_res.stderr)
        self.assertIn("Proxied dlopen(libXi.so.6)", fix_res.stderr)

        if shutil.which("Xvfb") is None:
            return

        # Part B & C: Isolated Xvfb end-to-end test with real bundled libSDL3.so.0:
        # Tests BOTH ungrabbed AND grabbed relative mouse mode (SDL_SetWindowRelativeMouseMode(true))
        # for: (1) relative mouse look (XI_RawMotion -> SDL_EVENT_MOUSE_MOTION xrel/yrel),
        #      (2) mouse buttons (Button1 down/up),
        #      (3) Click #1 scroll wheel up & down — INCLUDING simulated XWayland XIPointerEmulated!
        emulate_flag_src = r"""
#define _GNU_SOURCE
#include <dlfcn.h>
#include <string.h>
#include <X11/Xlib.h>
#include <X11/extensions/XInput2.h>

typedef Bool (*xget_fn)(Display *, XGenericEventCookie *);
typedef void *(*dlopen_fn)(const char *, int);
static __thread int in_hook = 0;

/* Simulates XWayland 26.1+ setting XIPointerEmulated on XI_ButtonPress/Release for wheel 4..7 */
Bool XGetEventData(Display *dpy, XGenericEventCookie *cookie) {
    static xget_fn real_fn = NULL;
    if (!real_fn) {
        real_fn = (xget_fn)dlsym(RTLD_NEXT, "XGetEventData");
    }
    if (!real_fn) return False;
    Bool ok = real_fn(dpy, cookie);
    if (ok && cookie && cookie->data && cookie->type == GenericEvent &&
        (cookie->evtype == XI_ButtonPress || cookie->evtype == XI_ButtonRelease)) {
        XIDeviceEvent *xev = (XIDeviceEvent *)cookie->data;
        if (xev->detail >= 4 && xev->detail <= 7) {
            xev->flags |= XIPointerEmulated;
        }
    }
    return ok;
}

void *dlopen(const char *filename, int flags) {
    static dlopen_fn real_dlopen = NULL;
    if (!real_dlopen) real_dlopen = (dlopen_fn)dlsym(RTLD_NEXT, "dlopen");
    if (!real_dlopen) return NULL;
    if (!in_hook && filename) {
        const char *slash = strrchr(filename, '/');
        const char *base = slash ? slash + 1 : filename;
        if (strncmp(base, "libX11.so", 9) == 0 && (base[9] == '\0' || base[9] == '.')) {
            in_hook = 1;
            Dl_info self_info;
            if (dladdr((const void *)&XGetEventData, &self_info) && self_info.dli_fname) {
                void *proxy = real_dlopen(self_info.dli_fname, flags);
                in_hook = 0;
                if (proxy) return proxy;
            }
            in_hook = 0;
        }
    }
    return real_dlopen(filename, flags);
}
"""
        emulate_so = self._compile_c(
            "sim_xwayland_emulated.so",
            emulate_flag_src,
            ["-shared", "-fPIC", "-ldl", "-Wl,--no-as-needed", "-lX11"],
        )

        src_e2e = r"""
#include <dlfcn.h>
#include <stdint.h>
#include <stdbool.h>
#include <stdio.h>
#include <unistd.h>
#include <X11/Xlib.h>
#include <X11/extensions/XTest.h>

#define SDL_INIT_VIDEO              0x00000020u
#define SDL_EVENT_MOUSE_MOTION      0x400u
#define SDL_EVENT_MOUSE_BUTTON_DOWN 0x401u
#define SDL_EVENT_MOUSE_BUTTON_UP   0x402u
#define SDL_EVENT_MOUSE_WHEEL       0x403u

typedef struct {
    uint32_t type; uint32_t reserved; uint64_t timestamp;
    uint32_t windowID; uint32_t which; uint32_t state;
    float x, y, xrel, yrel;
} SDL3_MouseMotionEvent;

typedef struct {
    uint32_t type; uint32_t reserved; uint64_t timestamp;
    uint32_t windowID; uint32_t which; uint8_t button;
    bool down; uint8_t clicks; uint8_t padding;
    float x, y;
} SDL3_MouseButtonEvent;

typedef struct {
    uint32_t type; uint32_t reserved; uint64_t timestamp;
    uint32_t windowID; uint32_t which;
    float x, y; uint32_t direction;
    float mouse_x, mouse_y; int32_t integer_x, integer_y;
} SDL3_MouseWheelEvent;

typedef union {
    uint32_t type;
    SDL3_MouseMotionEvent motion;
    SDL3_MouseButtonEvent button;
    SDL3_MouseWheelEvent wheel;
    uint8_t padding[128];
} SDL3_Event;

typedef bool (*sdl_init_fn)(uint32_t);
typedef void (*sdl_quit_fn)(void);
typedef void *(*sdl_create_win_fn)(const char *, int, int, uint64_t);
typedef void (*sdl_destroy_win_fn)(void *);
typedef void (*sdl_raise_win_fn)(void *);
typedef bool (*sdl_set_rel_fn)(void *, bool);
typedef bool (*sdl_get_rel_fn)(void *);
typedef uint32_t (*sdl_get_props_fn)(void *);
typedef void *(*sdl_get_ptr_prop_fn)(uint32_t, const char *, void *);
typedef int64_t (*sdl_get_num_prop_fn)(uint32_t, const char *, int64_t);
typedef bool (*sdl_poll_event_fn)(SDL3_Event *);
typedef void *(*sdl_get_focus_fn)(void);

static int collect_wheel(sdl_poll_event_fn poll_ev, float *out_ys, int max_out) {
    int count = 0;
    for (int attempt = 0; attempt < 20; attempt++) {
        SDL3_Event e;
        while (poll_ev(&e)) {
            if (e.type == SDL_EVENT_MOUSE_WHEEL && count < max_out) {
                out_ys[count++] = e.wheel.y;
            }
        }
        if (count > 0) {
            usleep(15000);
            while (poll_ev(&e)) {
                if (e.type == SDL_EVENT_MOUSE_WHEEL && count < max_out) {
                    out_ys[count++] = e.wheel.y;
                }
            }
            break;
        }
        usleep(10000);
    }
    return count;
}

int main(int argc, char **argv) {
    if (argc < 2) return 2;
    void *sdl = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
    if (!sdl) return 3;

    sdl_init_fn SDL_Init = (sdl_init_fn)dlsym(sdl, "SDL_Init");
    sdl_quit_fn SDL_Quit = (sdl_quit_fn)dlsym(sdl, "SDL_Quit");
    sdl_create_win_fn SDL_CreateWindow = (sdl_create_win_fn)dlsym(sdl, "SDL_CreateWindow");
    sdl_destroy_win_fn SDL_DestroyWindow = (sdl_destroy_win_fn)dlsym(sdl, "SDL_DestroyWindow");
    sdl_raise_win_fn SDL_RaiseWindow = (sdl_raise_win_fn)dlsym(sdl, "SDL_RaiseWindow");
    sdl_set_rel_fn SDL_SetWindowRelativeMouseMode = (sdl_set_rel_fn)dlsym(sdl, "SDL_SetWindowRelativeMouseMode");
    sdl_get_rel_fn SDL_GetWindowRelativeMouseMode = (sdl_get_rel_fn)dlsym(sdl, "SDL_GetWindowRelativeMouseMode");
    sdl_get_props_fn SDL_GetWindowProperties = (sdl_get_props_fn)dlsym(sdl, "SDL_GetWindowProperties");
    sdl_get_ptr_prop_fn SDL_GetPointerProperty = (sdl_get_ptr_prop_fn)dlsym(sdl, "SDL_GetPointerProperty");
    sdl_get_num_prop_fn SDL_GetNumberProperty = (sdl_get_num_prop_fn)dlsym(sdl, "SDL_GetNumberProperty");
    sdl_poll_event_fn SDL_PollEvent = (sdl_poll_event_fn)dlsym(sdl, "SDL_PollEvent");
    sdl_get_focus_fn SDL_GetMouseFocus = (sdl_get_focus_fn)dlsym(sdl, "SDL_GetMouseFocus");
    sdl_get_focus_fn SDL_GetKeyboardFocus = (sdl_get_focus_fn)dlsym(sdl, "SDL_GetKeyboardFocus");

    if (!SDL_Init(SDL_INIT_VIDEO)) return 4;
    void *win = SDL_CreateWindow("sdl-x11-wheel-fix-e2e", 256, 256, 0);
    if (!win) { SDL_Quit(); return 5; }
    SDL_RaiseWindow(win);

    uint32_t props = SDL_GetWindowProperties(win);
    Display *dpy = (Display *)SDL_GetPointerProperty(props, "SDL.window.x11.display", NULL);
    Window xwin = (Window)SDL_GetNumberProperty(props, "SDL.window.x11.window", 0);

    XMapRaised(dpy, xwin);
    XWarpPointer(dpy, None, xwin, 0, 0, 0, 0, 128, 128);
    XSetInputFocus(dpy, xwin, RevertToParent, CurrentTime);
    XSync(dpy, False);

    int focused = 0;
    for (int i = 0; i < 40; i++) {
        SDL3_Event ev;
        while (SDL_PollEvent(&ev)) {}
        if (SDL_GetMouseFocus() == win && SDL_GetKeyboardFocus() == win) {
            focused = 1;
            break;
        }
        XWarpPointer(dpy, None, xwin, 0, 0, 0, 0, 128, 128);
        XSetInputFocus(dpy, xwin, RevertToParent, CurrentTime);
        XSync(dpy, False);
        usleep(10000);
    }

    /* Phase 1: Ungrabbed wheel click #1 */
    float u_up[4] = {0}, u_dn[4] = {0};
    XTestFakeButtonEvent(dpy, 4, True, 0);
    XTestFakeButtonEvent(dpy, 4, False, 0);
    XSync(dpy, False);
    int u_up_cnt = collect_wheel(SDL_PollEvent, u_up, 4);

    XTestFakeButtonEvent(dpy, 5, True, 0);
    XTestFakeButtonEvent(dpy, 5, False, 0);
    XSync(dpy, False);
    int u_dn_cnt = collect_wheel(SDL_PollEvent, u_dn, 4);

    /* Phase 2: Grabbed relative mouse mode (in-game FPS look + buttons + wheel) */
    bool rel_ok = SDL_SetWindowRelativeMouseMode(win, true);
    bool rel_on = SDL_GetWindowRelativeMouseMode(win);
    XSync(dpy, False);
    usleep(30000);
    SDL3_Event ev;
    while (SDL_PollEvent(&ev)) {}

    XTestFakeRelativeMotionEvent(dpy, 20, -10, 0);
    XTestFakeRelativeMotionEvent(dpy, 15, 5, 0);
    XTestFakeButtonEvent(dpy, 1, True, 0);
    XTestFakeButtonEvent(dpy, 1, False, 0);
    XSync(dpy, False);

    int mot_cnt = 0, btn_dn = 0, btn_up = 0;
    float dx = 0.0f, dy = 0.0f;
    for (int a = 0; a < 20; a++) {
        while (SDL_PollEvent(&ev)) {
            if (ev.type == SDL_EVENT_MOUSE_MOTION) {
                mot_cnt++;
                dx += ev.motion.xrel;
                dy += ev.motion.yrel;
            } else if (ev.type == SDL_EVENT_MOUSE_BUTTON_DOWN) {
                btn_dn++;
            } else if (ev.type == SDL_EVENT_MOUSE_BUTTON_UP) {
                btn_up++;
            }
        }
        if (mot_cnt >= 2 && btn_dn >= 1 && btn_up >= 1) break;
        usleep(10000);
    }

    float g_up[4] = {0}, g_dn[4] = {0};
    XTestFakeButtonEvent(dpy, 4, True, 0);
    XTestFakeButtonEvent(dpy, 4, False, 0);
    XSync(dpy, False);
    int g_up_cnt = collect_wheel(SDL_PollEvent, g_up, 4);

    XTestFakeButtonEvent(dpy, 5, True, 0);
    XTestFakeButtonEvent(dpy, 5, False, 0);
    XSync(dpy, False);
    int g_dn_cnt = collect_wheel(SDL_PollEvent, g_dn, 4);

    printf(
        "{\"focused\":%d,\"rel_ok\":%d,\"rel_on\":%d,"
        "\"u_up_cnt\":%d,\"u_up_y\":%.1f,\"u_dn_cnt\":%d,\"u_dn_y\":%.1f,"
        "\"mot_cnt\":%d,\"dx\":%.1f,\"dy\":%.1f,\"btn_dn\":%d,\"btn_up\":%d,"
        "\"g_up_cnt\":%d,\"g_up_y\":%.1f,\"g_dn_cnt\":%d,\"g_dn_y\":%.1f}\n",
        focused, rel_ok ? 1 : 0, rel_on ? 1 : 0,
        u_up_cnt, u_up_cnt > 0 ? u_up[0] : 0.0f,
        u_dn_cnt, u_dn_cnt > 0 ? u_dn[0] : 0.0f,
        mot_cnt, dx, dy, btn_dn, btn_up,
        g_up_cnt, g_up_cnt > 0 ? g_up[0] : 0.0f,
        g_dn_cnt, g_dn_cnt > 0 ? g_dn[0] : 0.0f
    );

    SDL_SetWindowRelativeMouseMode(win, false);
    SDL_DestroyWindow(win);
    SDL_Quit();
    dlclose(sdl);
    return 0;
}
"""
        e2e_prog = self._compile_c("sdl3_xvfb_e2e", src_e2e, ["-ldl", "-lXtst", "-lX11"])

        with _isolated_xvfb() as xvfb_display:
            xvfb_env = base_env.copy()
            xvfb_env["DISPLAY"] = xvfb_display
            xvfb_env.pop("WAYLAND_DISPLAY", None)

            # Part B: Native Xvfb with shim enabled (relative mouse look + buttons + wheel)
            res_b = subprocess.run(
                [str(WRAPPER_PATH), "--", str(e2e_prog), str(sdl3_lib)],
                env=xvfb_env,
                capture_output=True,
                text=True,
                check=True,
            )
            b = json.loads(res_b.stdout.strip())
            self.assertEqual(b["focused"], 1, b)
            self.assertEqual(b["rel_ok"], 1, b)
            self.assertEqual(b["rel_on"], 1, b)
            self.assertGreaterEqual(b["mot_cnt"], 2, f"Relative mouse look failed: {b}")
            self.assertAlmostEqual(b["dx"], 35.0, places=2)
            self.assertAlmostEqual(b["dy"], -5.0, places=2)
            self.assertEqual(b["btn_dn"], 1, b)
            self.assertEqual(b["btn_up"], 1, b)
            self.assertEqual(b["u_up_cnt"], 1, b)
            self.assertAlmostEqual(b["u_up_y"], 1.0, places=2)
            self.assertEqual(b["u_dn_cnt"], 1, b)
            self.assertAlmostEqual(b["u_dn_y"], -1.0, places=2)
            self.assertEqual(b["g_up_cnt"], 1, b)
            self.assertAlmostEqual(b["g_up_y"], 1.0, places=2)
            self.assertEqual(b["g_dn_cnt"], 1, b)
            self.assertAlmostEqual(b["g_dn_y"], -1.0, places=2)

            # Part C: Simulated XWayland XIPointerEmulated on wheel buttons 4/5:
            # Control (shim OFF): SDL3 drops emulated wheel clicks in BOTH ungrabbed and grabbed modes!
            ctrl_emu_env = xvfb_env.copy()
            ctrl_emu_env["SDL_X11_WHEEL_FIX"] = "0"
            ctrl_emu_env["LD_PRELOAD"] = str(emulate_so)
            res_c_off = subprocess.run(
                [str(WRAPPER_PATH), "--", str(e2e_prog), str(sdl3_lib)],
                env=ctrl_emu_env,
                capture_output=True,
                text=True,
                check=True,
            )
            c_off = json.loads(res_c_off.stdout.strip())
            self.assertEqual(c_off["u_up_cnt"], 0, f"Control expected SDL3 to drop emulated ungrabbed wheel: {c_off}")
            self.assertEqual(c_off["g_up_cnt"], 0, f"Control expected SDL3 to drop emulated grabbed wheel: {c_off}")

            # Fixed (shim ON): libx11_wheel_fix.so sits before emulate_so, clears XIPointerEmulated,
            # restores Click #1 wheel in BOTH ungrabbed & grabbed modes AND preserves full mouse-look!
            fix_emu_env = xvfb_env.copy()
            fix_emu_env.pop("SDL_X11_WHEEL_FIX", None)
            fix_emu_env["LD_PRELOAD"] = str(emulate_so)
            res_c_on = subprocess.run(
                [str(WRAPPER_PATH), "--debug", "--", str(e2e_prog), str(sdl3_lib)],
                env=fix_emu_env,
                capture_output=True,
                text=True,
                check=True,
            )
            c_on = json.loads(res_c_on.stdout.strip())
            self.assertGreaterEqual(c_on["mot_cnt"], 2, f"Relative mouse look failed under emulated wheel: {c_on}")
            self.assertAlmostEqual(c_on["dx"], 35.0, places=2)
            self.assertAlmostEqual(c_on["dy"], -5.0, places=2)
            self.assertEqual(c_on["btn_dn"], 1, c_on)
            self.assertEqual(c_on["btn_up"], 1, c_on)
            self.assertEqual(c_on["u_up_cnt"], 1, f"Ungrabbed Click #1 up failed: {c_on}")
            self.assertAlmostEqual(c_on["u_up_y"], 1.0, places=2)
            self.assertEqual(c_on["u_dn_cnt"], 1, f"Ungrabbed Click #1 down failed: {c_on}")
            self.assertAlmostEqual(c_on["u_dn_y"], -1.0, places=2)
            self.assertEqual(c_on["g_up_cnt"], 1, f"Grabbed Click #1 up failed: {c_on}")
            self.assertAlmostEqual(c_on["g_up_y"], 1.0, places=2)
            self.assertEqual(c_on["g_dn_cnt"], 1, f"Grabbed Click #1 down failed: {c_on}")
            self.assertAlmostEqual(c_on["g_dn_y"], -1.0, places=2)
            self.assertIn("Cleared XIPointerEmulated on XI_ButtonPress button=4", res_c_on.stderr)


if __name__ == "__main__":
    unittest.main()

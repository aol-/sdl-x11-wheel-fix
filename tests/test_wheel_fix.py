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
        self.assertIn("Shared library: [libXi.so.6]", dyn)

        nm = subprocess.check_output(["nm", "-D", "--defined-only", str(SHIM_PATH)], text=True)
        exported_funcs = set()
        for line in nm.splitlines():
            parts = line.split()
            if len(parts) >= 3 and parts[1] in ("T", "W"):
                exported_funcs.add(parts[2].split("@")[0])
        self.assertEqual(exported_funcs, {"XIQueryVersion", "XIQueryDevice", "dlopen"})
        self.assertNotIn("dlsym", exported_funcs)

    def test_02_wrapper_cli_and_ld_preload_preservation(self) -> None:
        ver = subprocess.check_output([str(WRAPPER_PATH), "--version"], text=True).strip()
        self.assertEqual(ver, "sdl-x11-wheel-fix 1.0.0")

        status_raw = subprocess.check_output([str(WRAPPER_PATH), "status", "--json"], text=True)
        status = json.loads(status_raw)
        self.assertTrue(status["lib_exists"])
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
    def test_03_direct_libxi_link_clamping_and_env_controls(self) -> None:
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

        # Default clamped -> 2.0 and 0 XIScrollClass entries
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
        self.assertIn("status=0 major=2 minor=0 ", res.stdout)
        self.assertIn("scroll_classes=0", res.stdout)
        self.assertIn("Clamped XIQueryVersion(2.4 -> 2.0)", res.stderr)

        # Disabled -> un-clamped (>= 2.1) and native XIScrollClass preserved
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

        # Custom max minor -> 2.1 (does not strip XIScrollClass)
        env_m1 = env.copy()
        env_m1["SDL_X11_WHEEL_FIX_MAX_MINOR"] = "1"
        res_m1 = subprocess.run(
            [str(WRAPPER_PATH), "--", str(prog)],
            env=env_m1,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("status=0 major=2 minor=1 ", res_m1.stdout)

    @unittest.skipUnless(os.environ.get("DISPLAY"), "DISPLAY not set")
    def test_04_dlopen_libxi_proxy_and_steam_overlay_chaining(self) -> None:
        src = r"""
#include <dlfcn.h>
#include <stdio.h>
#include <X11/Xlib.h>
#include <X11/extensions/XInput2.h>

typedef Status (*xi_qv_fn)(Display *, int *, int *);
typedef XIDeviceInfo *(*xi_qd_fn)(Display *, int, int *);
typedef void (*xi_free_fn)(XIDeviceInfo *);
typedef int (*xi_sel_fn)(Display *, Window, XIEventMask *, int);

int main(void) {
    void *h = dlopen("libXi.so.6", RTLD_NOW | RTLD_LOCAL);
    if (!h) {
        fprintf(stderr, "dlopen failed: %s\n", dlerror());
        return 2;
    }
    xi_qv_fn qv = (xi_qv_fn)dlsym(h, "XIQueryVersion");
    xi_qd_fn qd = (xi_qd_fn)dlsym(h, "XIQueryDevice");
    xi_free_fn fr = (xi_free_fn)dlsym(h, "XIFreeDeviceInfo");
    xi_sel_fn sel = (xi_sel_fn)dlsym(h, "XISelectEvents");
    if (!qv || !qd || !fr || !sel) {
        fprintf(stderr, "dlsym missing: qv=%p qd=%p fr=%p sel=%p\n",
                (void *)qv, (void *)qd, (void *)fr, (void *)sel);
        return 3;
    }
    Display *dpy = XOpenDisplay(NULL);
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
    printf("status=%d major=%d minor=%d ndevices=%d scroll_classes=%d\n",
           st, maj, min, ndevices, scroll_classes);
    XCloseDisplay(dpy);
    dlclose(h);
    return (st == 0 && ndevices > 0) ? 0 : 5;
}
"""
        prog = self._compile_c("dlopen_xi", src, ["-ldl", "-lX11"])

        env = os.environ.copy()
        env.pop("SDL_X11_WHEEL_FIX", None)
        res = subprocess.run(
            [str(WRAPPER_PATH), "--debug", "--", str(prog)],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("status=0 major=2 minor=0 ", res.stdout)
        self.assertIn("scroll_classes=0", res.stdout)
        self.assertIn("Proxied dlopen(libXi.so.6)", res.stderr)
        self.assertIn("Clamped XIQueryVersion(2.4 -> 2.0)", res.stderr)

        # Chaining test with Steam gameoverlayrenderer.so if present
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
            self.assertIn("status=0 major=2 minor=0 ", res_chain.stdout)
            self.assertIn("scroll_classes=0", res_chain.stdout)

    @unittest.skipUnless(os.environ.get("DISPLAY"), "DISPLAY not set")
    def test_05_live_sdl3_x11_masks_and_first_click_wheel(self) -> None:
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
    if (argc < 2) {
        return 2;
    }
    void *sdl = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
    if (!sdl) {
        fprintf(stderr, "dlopen(%s) failed: %s\n", argv[1], dlerror());
        return 3;
    }
    sdl_init_fn SDL_Init = (sdl_init_fn)dlsym(sdl, "SDL_Init");
    sdl_quit_fn SDL_Quit = (sdl_quit_fn)dlsym(sdl, "SDL_Quit");
    sdl_create_win_fn SDL_CreateWindow = (sdl_create_win_fn)dlsym(sdl, "SDL_CreateWindow");
    sdl_destroy_win_fn SDL_DestroyWindow = (sdl_destroy_win_fn)dlsym(sdl, "SDL_DestroyWindow");
    sdl_get_props_fn SDL_GetWindowProperties = (sdl_get_props_fn)dlsym(sdl, "SDL_GetWindowProperties");
    sdl_get_ptr_prop_fn SDL_GetPointerProperty = (sdl_get_ptr_prop_fn)dlsym(sdl, "SDL_GetPointerProperty");
    sdl_get_num_prop_fn SDL_GetNumberProperty = (sdl_get_num_prop_fn)dlsym(sdl, "SDL_GetNumberProperty");
    sdl_get_error_fn SDL_GetError = (sdl_get_error_fn)dlsym(sdl, "SDL_GetError");

    if (!SDL_Init(SDL_INIT_VIDEO)) {
        fprintf(stderr, "SDL_Init failed: %s\n", SDL_GetError());
        return 4;
    }
    void *win = SDL_CreateWindow("sdl-x11-wheel-fix-mask-test", 128, 128, SDL_WINDOW_HIDDEN);
    if (!win) {
        fprintf(stderr, "SDL_CreateWindow failed: %s\n", SDL_GetError());
        SDL_Quit();
        return 5;
    }

    uint32_t props = SDL_GetWindowProperties(win);
    Display *dpy = (Display *)SDL_GetPointerProperty(props, "SDL.window.x11.display", NULL);
    Window xwin = (Window)SDL_GetNumberProperty(props, "SDL.window.x11.window", 0);
    Window root = DefaultRootWindow(dpy);

    int master_win_enter = has_xi_event_for_device(dpy, xwin, XIAllMasterDevices, XI_Enter);
    int master_root_motion = has_xi_event_for_device(dpy, root, XIAllMasterDevices, XI_Motion);
    int master_root_raw_motion = has_xi_event_for_device(dpy, root, XIAllMasterDevices, XI_RawMotion);
    int master_root_raw_press = has_xi_event_for_device(dpy, root, XIAllMasterDevices, XI_RawButtonPress);
    int master_root_raw_rel = has_xi_event_for_device(dpy, root, XIAllMasterDevices, XI_RawButtonRelease);

    printf(
        "{\"master_win_enter\":%d,\"master_root_motion\":%d,"
        "\"master_root_raw_motion\":%d,\"master_root_raw_press\":%d,\"master_root_raw_rel\":%d}\n",
        master_win_enter, master_root_motion,
        master_root_raw_motion, master_root_raw_press, master_root_raw_rel
    );

    SDL_DestroyWindow(win);
    SDL_Quit();
    dlclose(sdl);
    return 0;
}
"""
        mask_prog = self._compile_c("sdl3_mask_probe", src_masks, ["-ldl", "-lXi", "-lX11"])

        base_env = os.environ.copy()
        base_env["SDL_VIDEO_DRIVER"] = "x11"

        # Control (shim disabled): X11_Xinput2Select selects XI_Enter on win & XI_Motion on root for XIAllMasterDevices
        ctrl_env = base_env.copy()
        ctrl_env["SDL_X11_WHEEL_FIX"] = "0"
        ctrl_res = subprocess.run(
            [str(WRAPPER_PATH), "--", str(mask_prog), str(sdl3_lib)],
            env=ctrl_env,
            capture_output=True,
            text=True,
            check=True,
        )
        ctrl = json.loads(ctrl_res.stdout.strip())
        self.assertEqual(ctrl["master_win_enter"], 1, f"Control expected XI_Enter on master: {ctrl}")
        self.assertEqual(ctrl["master_root_motion"], 1, f"Control expected XI_Motion on root master: {ctrl}")
        self.assertEqual(ctrl["master_root_raw_motion"], 1, f"Control expected XI_RawMotion: {ctrl}")

        # Fixed (shim enabled): XI_Enter & root XI_Motion cleared, XI_RawMotion/RawButton preserved
        fix_env = base_env.copy()
        fix_env.pop("SDL_X11_WHEEL_FIX", None)
        fix_res = subprocess.run(
            [str(WRAPPER_PATH), "--debug", "--", str(mask_prog), str(sdl3_lib)],
            env=fix_env,
            capture_output=True,
            text=True,
            check=True,
        )
        fix = json.loads(fix_res.stdout.strip())
        self.assertEqual(fix["master_win_enter"], 0, f"Fixed expected master XI_Enter disabled: {fix}")
        self.assertEqual(fix["master_root_motion"], 0, f"Fixed expected root master XI_Motion disabled: {fix}")
        self.assertEqual(fix["master_root_raw_motion"], 1, f"Fixed must keep XI_RawMotion: {fix}")
        self.assertEqual(fix["master_root_raw_press"], 1, f"Fixed must keep XI_RawButtonPress: {fix}")
        self.assertEqual(fix["master_root_raw_rel"], 1, f"Fixed must keep XI_RawButtonRelease: {fix}")
        self.assertIn("Clamped XIQueryVersion(2.4 -> 2.0)", fix_res.stderr)

        # Part B: End-to-end 1st-click wheel delivery inside isolated Xvfb (zero contact with :0)
        if shutil.which("Xvfb") is None:
            return

        src_wheel = r"""
#include <dlfcn.h>
#include <stdint.h>
#include <stdbool.h>
#include <stdio.h>
#include <unistd.h>
#include <X11/Xlib.h>
#include <X11/extensions/XTest.h>

#define SDL_INIT_VIDEO 0x00000020u
#define SDL_EVENT_MOUSE_WHEEL 0x403u

typedef struct {
    uint32_t type;
    uint32_t reserved;
    uint64_t timestamp;
    uint32_t windowID;
    uint32_t which;
    float x;
    float y;
    uint32_t direction;
    float mouse_x;
    float mouse_y;
    int32_t integer_x;
    int32_t integer_y;
} SDL3_MouseWheelEvent;

typedef union {
    uint32_t type;
    SDL3_MouseWheelEvent wheel;
    uint8_t padding[128];
} SDL3_Event;

typedef bool (*sdl_init_fn)(uint32_t);
typedef void (*sdl_quit_fn)(void);
typedef void *(*sdl_create_win_fn)(const char *, int, int, uint64_t);
typedef void (*sdl_destroy_win_fn)(void *);
typedef void (*sdl_raise_win_fn)(void *);
typedef uint32_t (*sdl_get_props_fn)(void *);
typedef void *(*sdl_get_ptr_prop_fn)(uint32_t, const char *, void *);
typedef int64_t (*sdl_get_num_prop_fn)(uint32_t, const char *, int64_t);
typedef bool (*sdl_poll_event_fn)(SDL3_Event *);
typedef void *(*sdl_get_focus_fn)(void);
typedef const char *(*sdl_get_error_fn)(void);

static int collect_wheel_events(sdl_poll_event_fn poll_ev, float *out_ys, int max_out) {
    int count = 0;
    for (int attempt = 0; attempt < 30; attempt++) {
        SDL3_Event e;
        while (poll_ev(&e)) {
            if (e.type == SDL_EVENT_MOUSE_WHEEL && count < max_out) {
                out_ys[count++] = e.wheel.y;
            }
        }
        if (count > 0) {
            /* Pump once more to verify no duplicate second event arrives */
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
    if (argc < 2) {
        return 2;
    }
    void *sdl = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
    if (!sdl) {
        fprintf(stderr, "dlopen(%s) failed: %s\n", argv[1], dlerror());
        return 3;
    }
    sdl_init_fn SDL_Init = (sdl_init_fn)dlsym(sdl, "SDL_Init");
    sdl_quit_fn SDL_Quit = (sdl_quit_fn)dlsym(sdl, "SDL_Quit");
    sdl_create_win_fn SDL_CreateWindow = (sdl_create_win_fn)dlsym(sdl, "SDL_CreateWindow");
    sdl_destroy_win_fn SDL_DestroyWindow = (sdl_destroy_win_fn)dlsym(sdl, "SDL_DestroyWindow");
    sdl_raise_win_fn SDL_RaiseWindow = (sdl_raise_win_fn)dlsym(sdl, "SDL_RaiseWindow");
    sdl_get_props_fn SDL_GetWindowProperties = (sdl_get_props_fn)dlsym(sdl, "SDL_GetWindowProperties");
    sdl_get_ptr_prop_fn SDL_GetPointerProperty = (sdl_get_ptr_prop_fn)dlsym(sdl, "SDL_GetPointerProperty");
    sdl_get_num_prop_fn SDL_GetNumberProperty = (sdl_get_num_prop_fn)dlsym(sdl, "SDL_GetNumberProperty");
    sdl_poll_event_fn SDL_PollEvent = (sdl_poll_event_fn)dlsym(sdl, "SDL_PollEvent");
    sdl_get_focus_fn SDL_GetMouseFocus = (sdl_get_focus_fn)dlsym(sdl, "SDL_GetMouseFocus");
    sdl_get_focus_fn SDL_GetKeyboardFocus = (sdl_get_focus_fn)dlsym(sdl, "SDL_GetKeyboardFocus");
    sdl_get_error_fn SDL_GetError = (sdl_get_error_fn)dlsym(sdl, "SDL_GetError");

    if (!SDL_Init(SDL_INIT_VIDEO)) {
        fprintf(stderr, "SDL_Init failed: %s\n", SDL_GetError());
        return 4;
    }
    void *win = SDL_CreateWindow("sdl-x11-wheel-fix-xvfb", 128, 128, 0);
    if (!win) {
        fprintf(stderr, "SDL_CreateWindow failed: %s\n", SDL_GetError());
        SDL_Quit();
        return 5;
    }
    SDL_RaiseWindow(win);

    uint32_t props = SDL_GetWindowProperties(win);
    Display *dpy = (Display *)SDL_GetPointerProperty(props, "SDL.window.x11.display", NULL);
    Window xwin = (Window)SDL_GetNumberProperty(props, "SDL.window.x11.window", 0);

    XMapRaised(dpy, xwin);
    XWarpPointer(dpy, None, xwin, 0, 0, 0, 0, 64, 64);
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
        XWarpPointer(dpy, None, xwin, 0, 0, 0, 0, 64, 64);
        XSetInputFocus(dpy, xwin, RevertToParent, CurrentTime);
        XSync(dpy, False);
        usleep(10000);
    }

    float up_ys[4] = {0};
    XTestFakeButtonEvent(dpy, 4, True, 0);
    XTestFakeButtonEvent(dpy, 4, False, 0);
    XSync(dpy, False);
    int up_count = collect_wheel_events(SDL_PollEvent, up_ys, 4);

    float down_ys[4] = {0};
    XTestFakeButtonEvent(dpy, 5, True, 0);
    XTestFakeButtonEvent(dpy, 5, False, 0);
    XSync(dpy, False);
    int down_count = collect_wheel_events(SDL_PollEvent, down_ys, 4);

    printf(
        "{\"focused\":%d,\"up_count\":%d,\"up_y\":%.1f,\"down_count\":%d,\"down_y\":%.1f}\n",
        focused, up_count, up_count > 0 ? up_ys[0] : 0.0f,
        down_count, down_count > 0 ? down_ys[0] : 0.0f
    );

    SDL_DestroyWindow(win);
    SDL_Quit();
    dlclose(sdl);
    return 0;
}
"""
        wheel_prog = self._compile_c("sdl3_xvfb_wheel", src_wheel, ["-ldl", "-lXtst", "-lX11"])
        with _isolated_xvfb() as xvfb_display:
            xvfb_env = base_env.copy()
            xvfb_env["DISPLAY"] = xvfb_display
            xvfb_env.pop("WAYLAND_DISPLAY", None)
            xvfb_env.pop("SDL_X11_WHEEL_FIX", None)
            xvfb_res = subprocess.run(
                [str(WRAPPER_PATH), "--debug", "--", str(wheel_prog), str(sdl3_lib)],
                env=xvfb_env,
                capture_output=True,
                text=True,
                check=True,
            )
            wheel = json.loads(xvfb_res.stdout.strip())
            self.assertEqual(wheel["focused"], 1, f"Xvfb SDL3 window did not gain focus: {wheel}")
            self.assertEqual(wheel["up_count"], 1, f"Click #1 up must emit exactly 1 wheel event: {wheel}")
            self.assertAlmostEqual(wheel["up_y"], 1.0, places=3)
            self.assertEqual(wheel["down_count"], 1, f"Click #1 down must emit exactly 1 wheel event: {wheel}")
            self.assertAlmostEqual(wheel["down_y"], -1.0, places=3)


if __name__ == "__main__":
    unittest.main()

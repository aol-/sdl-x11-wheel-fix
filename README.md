# sdl-x11-wheel-fix

Tiny `LD_PRELOAD` shim and CLI wrapper that restores instant **1-click scroll-wheel weapon switching** in **SDL2 / SDL3 games running on X11 / XWayland** (such as Quake Zero under `SDL_VIDEO_DRIVER=x11`), while keeping **XInput 2.1+ raw mouse motion (`XI_RawMotion`) during active pointer grabs (`SDL_SetWindowRelativeMouseMode`)**, **Steam Overlay / Background Game Recording (`gameoverlayrenderer.so`)**, and **GameMode (`gamemoderun`)** 100% intact.

## Root Cause

When an SDL3 (or SDL2) application runs with `SDL_VIDEO_DRIVER=x11` on XWayland:

1. `X11_InitXinput2()` dynamically loads `libX11.so.6` and `libXi.so.6` via `dlopen` + `dlsym` and negotiates XInput `2.4` via `XIQueryVersion`.
2. Because the client negotiated `XI >= 2.1`, XWayland marks discrete `Button4` / `Button5` (and `Button6` / `Button7`) emulated wheel presses with `XIPointerEmulated` (`0x10000`), so SDL drops them in `X11_HandleXinput2Event` (while still recording `xinput2_last_button_serial`, which also deduplicates the matching core `ButtonPress` during `XGrabPointer`) and relies on stateful XInput 2.1 cumulative scroll valuators (`scrollable_devices`).
3. SDL initializes `prev_value_valid = false` instead of seeding from `XIValuatorClassInfo->value` and resets `prev_value_valid = false` on every `XI_Enter` event (including pointer grab/ungrab transitions and XWayland pointer/relative-pointer focus handoffs). Whenever `prev_value_valid == false`, SDL **swallows the first scroll wheel click** to establish a baseline and only emits `SDL_EVENT_MOUSE_WHEEL` on the **second click**.
4. **Why clamping `XIQueryVersion` to `2.0` breaks mouse-look:** Under the XInput `2.0` protocol, the X server / XWayland suppresses `XI_RawMotion` whenever an active pointer grab (`XGrabPointer`) is held — unconditional raw-event delivery during grabs was introduced in **XInput `2.1`**. Because SDL3's `SDL_SetWindowRelativeMouseMode(true)` acquires `XGrabPointer` and ignores core `MotionNotify`, negotiating `XI 2.0` kills mouse-look while mouse buttons continue working.

## How `sdl-x11-wheel-fix` Fixes Both

`libx11_wheel_fix.so` links against `libX11.so.6` and `libXi.so.6` (`DT_NEEDED`) and exports **only five symbols** (`XIQueryVersion`, `XIQueryDevice`, `XQueryExtension`, `XGetEventData`, and `dlopen` — **never** hooking `dlsym` or any X11 window/event symbol hooked by Steam's `gameoverlayrenderer.so`):

- **Preserves native XInput `2.1+` (`2.4`) by default:** Does **not** downgrade `XIQueryVersion` to `2.0`, so XWayland/Xorg delivers `XI_RawMotion` unconditionally even while `XGrabPointer` / `SDL_SetWindowRelativeMouseMode(true)` is active — keeping 360° raw mouse-look (`in_mouse 2`), multitouch, and gestures 100% intact.
- **`dlopen` proxy for `libX11.so*` & `libXi.so*`:** Intercepts `dlopen("libX11.so.6", ...)` and `dlopen("libXi.so.6", ...)` (explicitly excluding `libX11-xcb.so*`) and returns a handle to `libx11_wheel_fix.so` whose `DT_NEEDED` entries let glibc resolve all other `X*` / `XI*` symbols natively while routing our hooks to the shim.
- **Strips `XIScrollClass` in `XIQueryDevice`:** Compacts `XIDeviceInfo.classes` in-place (memory-safe with `XIFreeDeviceInfo`) to remove `XIScrollClass` entries, ensuring `scrollable_device_count == 0` so SDL never runs the buggy stateful valuator scroll path (zero click-#1 swallow, zero click-#2+ double-scroll).
- **Clears `XIPointerEmulated` on wheel `XI_ButtonPress`/`XI_ButtonRelease` in `XGetEventData`:** Passively caches the `XInputExtension` major opcode via `XQueryExtension` (zero extra X11 roundtrips) and clears `XIPointerEmulated` strictly for discrete wheel buttons `4..7` (`Up`/`Down`/`Left`/`Right`) on `XI_ButtonPress`/`XI_ButtonRelease`, leaving touch-emulated `Button1..3` events and high-polling `XI_RawMotion` completely untouched.
- **Steam Overlay safe:** Because `dlsym` is not hooked, none of Steam's hooked Xlib symbols (`XNextEvent`, `XGrabPointer`, `XCloseDisplay`, etc.) are shadowed, and `dlopen` chains cleanly via `dlsym(RTLD_NEXT, "dlopen")`, Steam's `gameoverlayrenderer.so` continues working with zero interference.
- **Update-proof:** No game binaries or bundled `libSDL3.so.0` files are patched, so game auto-updates cannot wipe the fix.

## Build & Install

Requires a C compiler (`gcc` or `clang`), `libX11` + `libXi` development headers (`libx11`/`libxi` or `libx11-dev`/`libxi-dev`), and `make`.

```bash
./install.sh
```

By default this installs:
- `~/.local/lib/sdl-x11-wheel-fix/libx11_wheel_fix.so`
- `~/.local/bin/sdl-x11-wheel-fix`

Override the prefix with `PREFIX=/usr/local ./install.sh`.

## Usage

### Steam Launch Options

Prepend `sdl-x11-wheel-fix` before `gamemoderun %command%` (or `%command%`). The wrapper safely prepends to existing `LD_PRELOAD` without clobbering Steam's overlay library:

```sh
SDL_VIDEO_DRIVER=x11 ~/.local/bin/sdl-x11-wheel-fix gamemoderun %command%
```

### Desktop Entry (`.desktop`)

```ini
Exec=env SDL_VIDEO_DRIVER=x11 /path/to/sdl-x11-wheel-fix /path/to/game
```

### CLI & Diagnostics

```bash
sdl-x11-wheel-fix --version
sdl-x11-wheel-fix status --json
sdl-x11-wheel-fix --debug -- /path/to/game
```

### Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `SDL_X11_WHEEL_FIX` | `1` | Set to `0`, `false`, or `off` to disable all hooks (pure passthrough mode). |
| `SDL_X11_WHEEL_FIX_MAX_MINOR` | *(unset / native)* | Optional override to clamp XInput2 minor version to `2.N`. Leave unset (`>= 2.1`) so `XI_RawMotion` works during active pointer grabs. |
| `SDL_X11_WHEEL_FIX_DEBUG` | `0` | Set to `1` to log `dlopen` proxy, `XQueryExtension` opcode cache, `XIScrollClass` strip, and wheel `XIPointerEmulated` clear events to `stderr`. |
| `SDL_X11_WHEEL_FIX_LIB` | *(auto)* | Explicit path override for `libx11_wheel_fix.so`. |

## Testing

```bash
make test
```

The test suite verifies ELF `DT_NEEDED` (`libX11.so.6` + `libXi.so.6`) and symbol-export hygiene, native `XIQueryVersion >= 2.1` preservation + `XIScrollClass` stripping, `dlopen("libX11.so.6")` + `dlopen("libXi.so.6")` proxying (excluding `libX11-xcb.so.1`) with Steam `gameoverlayrenderer.so` chaining, `XGetEventData` clearing `XIPointerEmulated` strictly on wheel buttons `4..7` while preserving touch-emulated `Button1`, and isolated `Xvfb` end-to-end tests with live `libSDL3.so.0` verifying **both** relative mouse-look (`SDL_SetWindowRelativeMouseMode(true)` -> `SDL_EVENT_MOUSE_MOTION` with non-zero `xrel`/`yrel` + mouse buttons) **and** instant 1st-click wheel delivery (`SDL_EVENT_MOUSE_WHEEL` `±1.0f`) in both ungrabbed and grabbed relative-mouse modes.

## License

GNU General Public License v3.0 or later (`GPL-3.0-or-later`). See [LICENSE](LICENSE).

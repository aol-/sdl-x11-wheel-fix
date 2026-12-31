# sdl-x11-wheel-fix

Tiny `LD_PRELOAD` shim and CLI wrapper that restores instant **1-click scroll-wheel weapon switching** in **SDL2 / SDL3 games running on X11 / XWayland** (such as Quake Zero under `SDL_VIDEO_DRIVER=x11`), while keeping **XInput 2.0 raw mouse motion (`XI_RawMotion`)**, **Steam Overlay / Background Game Recording (`gameoverlayrenderer.so`)**, and **GameMode (`gamemoderun`)** 100% intact.

## Root Cause

When an SDL3 (or SDL2) application runs with `SDL_VIDEO_DRIVER=x11` on XWayland:

1. `X11_InitXinput2()` dynamically loads `libXi.so.6` via `dlopen` + `dlsym` and negotiates XInput `2.4` via `XIQueryVersion`.
2. Because the client negotiated `XI >= 2.1`, XWayland marks discrete `Button4` / `Button5` mouse wheel presses with `XIPointerEmulated`, so SDL ignores them and relies on stateful XInput 2.1 cumulative scroll valuators (`scrollable_devices`).
3. SDL initializes `prev_value_valid = false` instead of seeding from `XIValuatorClassInfo->value` and resets `prev_value_valid = false` on every `XI_Enter` event (including pointer grab/ungrab transitions and XWayland pointer/relative-pointer focus handoffs). Whenever `prev_value_valid == false`, SDL **swallows the first scroll wheel click** to establish a baseline and only emits `SDL_EVENT_MOUSE_WHEEL` on the **second click**.
4. Additionally, XWayland 26.1+ continues exposing `XIScrollClass` (`type == 3`) in `XIQueryDevice` even to `XI 2.0` clients, and SDL 3.4+ unconditionally populates `scrollable_devices` whenever `XIScrollClass` is present — which would cause a double-scroll on click #2+ if only `XIQueryVersion` were clamped.

## How `sdl-x11-wheel-fix` Fixes It

`libx11_wheel_fix.so` links against `libXi.so.6` (`DT_NEEDED`) and exports **only three symbols** (`XIQueryVersion`, `XIQueryDevice`, and `dlopen` — **never** hooking `dlsym`):

- **`dlopen` proxy for `libXi.so*`:** Intercepts `dlopen("libXi.so.6", ...)` (the pattern used by SDL2/SDL3) and returns a handle to `libx11_wheel_fix.so` whose `DT_NEEDED` dependency on `libXi.so.6` lets glibc resolve all other `XI*` symbols natively (`XISelectEvents`, `XIFreeDeviceInfo`, etc.) while routing `XIQueryVersion` and `XIQueryDevice` to the shim.
- **Clamps `XIQueryVersion` to `2.0`:** XWayland records the client as XInput `2.0` and delivers stateless discrete `Button4`/`Button5` `XI_ButtonPress` wheel events without `XIPointerEmulated`, firing `SDL_EVENT_MOUSE_WHEEL` (`±1.0f`) on the **very first click**.
- **Strips `XIScrollClass` in `XIQueryDevice`:** Compacts `XIDeviceInfo.classes` in-place (memory-safe with `XIFreeDeviceInfo`) to remove `XIScrollClass` entries when clamped to `2.0`, ensuring `scrollable_device_count == 0` so SDL3 never swallows click #1 or double-fires on click #2+.
- **Preserves `XI_RawMotion`:** XInput `2.0` remains initialized (`xinput2_initialized = 1`), keeping `XI_RawMotion`, `XI_RawButtonPress`, and `XI_RawButtonRelease` (high-polling raw mouse input / `in_mouse 2`) fully active.
- **Steam Overlay safe:** Because `dlsym` is not hooked and `dlopen` chains cleanly via `dlsym(RTLD_NEXT, "dlopen")`, Steam's `gameoverlayrenderer.so` (which exports unversioned `Base` `dlsym`/`dlopen`) continues working with zero interference.
- **Update-proof:** No game binaries or bundled `libSDL3.so.0` files are patched, so game auto-updates cannot wipe the fix.

## Build & Install

Requires a C compiler (`gcc` or `clang`), `libXi` development headers (`libxi` / `libxi-dev`), and `make`.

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
| `SDL_X11_WHEEL_FIX` | `1` | Set to `0`, `false`, or `off` to disable clamping and `XIScrollClass` stripping (passthrough mode). |
| `SDL_X11_WHEEL_FIX_MAX_MINOR` | `0` | Maximum XInput2 minor version negotiated with the X server (`2.N`). Values `>= 1` also preserve `XIScrollClass`. |
| `SDL_X11_WHEEL_FIX_DEBUG` | `0` | Set to `1` to log `dlopen` proxy, `XIQueryVersion` clamp, and `XIScrollClass` strip events to `stderr`. |
| `SDL_X11_WHEEL_FIX_LIB` | *(auto)* | Explicit path override for `libx11_wheel_fix.so`. |

## Testing

```bash
make test
```

The test suite verifies ELF `DT_NEEDED` and symbol-export hygiene, direct `-lXi` clamping + `XIScrollClass` stripping, `dlopen("libXi.so.6")` + `dlsym` proxying, `LD_PRELOAD` preservation and Steam `gameoverlayrenderer.so` chaining, live SDL3 `XIAllMasterDevices` mask checks (`XI_Enter`/`XI_Motion` cleared, `XI_RawMotion` preserved), and an isolated `Xvfb` end-to-end test confirming Click #1 emits exactly one `SDL_EVENT_MOUSE_WHEEL` (`±1.0f`).

## License

GNU General Public License v3.0 or later (`GPL-3.0-or-later`). See [LICENSE](LICENSE).

#!/bin/sh
# Build and install sdl-x11-wheel-fix into PREFIX (default: ~/.local).
# License: GPL-3.0-or-later

set -eu

SCRIPT_DIR="$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)"
PREFIX="${PREFIX:-$HOME/.local}"

make -C "$SCRIPT_DIR" build
make -C "$SCRIPT_DIR" PREFIX="$PREFIX" install

printf 'Installed sdl-x11-wheel-fix into %s\n' "$PREFIX"
"$PREFIX/bin/sdl-x11-wheel-fix" status

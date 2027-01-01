CC ?= cc
PREFIX ?= $(HOME)/.local
LIBDIR ?= $(PREFIX)/lib/sdl-x11-wheel-fix
BINDIR ?= $(PREFIX)/bin

CFLAGS ?= -O2 -Wall -Wextra
SHIM_CFLAGS := -shared -fPIC -fvisibility=hidden -pthread $(CFLAGS)
SHIM_LDFLAGS := -ldl -Wl,--no-as-needed -lX11 -lXi

BUILD_DIR := build
TARGET := $(BUILD_DIR)/libx11_wheel_fix.so

.PHONY: all build test install uninstall clean

all: $(TARGET)

build: $(TARGET)

$(TARGET): src/x11_wheel_fix.c
	@mkdir -p $(BUILD_DIR)
	$(CC) $(SHIM_CFLAGS) src/x11_wheel_fix.c -o $(TARGET) $(SHIM_LDFLAGS)

test: $(TARGET)
	python3 -m unittest discover -s tests -v

install: $(TARGET)
	install -d "$(DESTDIR)$(LIBDIR)" "$(DESTDIR)$(BINDIR)"
	install -m 0755 "$(TARGET)" "$(DESTDIR)$(LIBDIR)/libx11_wheel_fix.so"
	install -m 0755 bin/sdl-x11-wheel-fix "$(DESTDIR)$(BINDIR)/sdl-x11-wheel-fix"

uninstall:
	rm -f "$(DESTDIR)$(LIBDIR)/libx11_wheel_fix.so" "$(DESTDIR)$(BINDIR)/sdl-x11-wheel-fix"
	rmdir "$(DESTDIR)$(LIBDIR)" 2>/dev/null || true

clean:
	rm -rf $(BUILD_DIR)

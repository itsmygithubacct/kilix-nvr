PROJECT := kilix-nvr
BUILD_DIR ?= build
PREFIX ?= /usr/local
DESTDIR ?=

CC ?= cc
AR ?= ar
INSTALL ?= install

# Required by the sources, so kept when a packager passes its own CPPFLAGS.
override CPPFLAGS += -D_POSIX_C_SOURCE=200809L -D_DEFAULT_SOURCE -Iinclude -Isrc
# Header dependencies, generated as a side effect of compiling.  Without
# them a changed header leaves stale objects linked against the values it
# used to have, and the result is a test that fails for a reason nothing
# in the source explains.  That has cost real time here more than once.
DEPFLAGS := -MMD -MP
WARNINGS := \
	-Wall -Wextra -Wpedantic -Wconversion -Wshadow \
	-Wstrict-prototypes -Wmissing-prototypes -Wformat=2
CFLAGS ?= -O2 -g
override CFLAGS += -std=c11 -fPIC $(WARNINGS)
LDLIBS += -lsqlite3 -lssl -lcrypto -lpthread -lm -lpng

# Vendored and pinned.  The terminal stack is reached through kilix-rtsp's
# own closure rather than pinned again here: both it and kilix-mask already
# use the same session, framebuffer, input and soft-raster commits, and a
# second pin of the same module is a second thing to keep in step.
RTSP := third_party/kilix-rtsp
MOTION := third_party/kilix-motion-detect
MASK := third_party/kilix-mask
KSD := third_party/kilix-sound-detect
KOD := third_party/kilix-object-detect
KTS := $(RTSP)/third_party/kitty-terminal-session
KFB := $(KTS)/third_party/kitty-framebuffer
KIN := $(KTS)/third_party/kitty-input
KKB := $(KIN)/third_party/kitty_keyboard
SR := $(RTSP)/third_party/soft-raster

MODULE_CPPFLAGS := \
	-I$(RTSP)/include -I$(MOTION)/include -I$(MASK)/include \
	-I$(KSD)/include -I$(KOD)/include \
	-I$(KTS)/include -I$(KFB)/include -I$(KIN)/include -I$(KKB)/include \
	-I$(SR)/include

# Pinned upstream code, built with the conversion warnings off so their
# output cannot bury ours.
VENDOR_SOURCES := \
	$(RTSP)/src/krtsp_args.c \
	$(RTSP)/src/krtsp_frame.c \
	$(RTSP)/src/krtsp_source.c \
	$(RTSP)/src/krtsp_paths.c \
	$(RTSP)/src/krtsp_config.c \
	$(RTSP)/src/krtsp_exec.c \
	$(RTSP)/src/krtsp_tls.c \
	$(RTSP)/src/krtsp_record.c \
	$(MOTION)/src/kilix_motion_detect.c \
	$(MASK)/src/kilix_mask.c \
	$(KSD)/src/kilix_sound_detect.c \
	$(KOD)/src/kilix_object_detect.c \
	$(KTS)/src/kitty_terminal_session.c \
	$(KFB)/src/kitty_framebuffer.c \
	$(KIN)/src/kitty_input.c \
	$(KIN)/src/kitty_input_posix.c \
	$(KKB)/src/kitty_keyboard.c \
	$(KKB)/src/kitty_keyboard_posix.c \
	$(SR)/src/soft_raster.c
# An archive or a plain clone leaves the submodule directories empty. Say
# how to fetch them before the first compile fails on a missing header.
ifneq ($(filter-out clean,$(or $(MAKECMDGOALS),all)),)
ifneq ($(wildcard $(VENDOR_SOURCES) $(MASK)/Makefile),$(VENDOR_SOURCES) $(MASK)/Makefile)
$(error submodules missing; run: git submodule update --init --recursive)
endif
endif
VENDOR_OBJECTS :=$(patsubst %.c,$(BUILD_DIR)/vendor/%.o,$(notdir $(VENDOR_SOURCES)))
# The wall's terminal bridge uses only the terminal session stack.
TERMINAL_OBJECTS := $(addprefix $(BUILD_DIR)/vendor/,kitty_terminal_session.o \
	kitty_framebuffer.o kitty_input.o kitty_input_posix.o \
	kitty_keyboard.o kitty_keyboard_posix.o)
VENDOR_CFLAGS := $(CFLAGS) -Wno-conversion -Wno-sign-conversion
VENDOR_LDLIBS := -lz

OBJECTS := \
	$(BUILD_DIR)/knvr_paths.o \
	$(BUILD_DIR)/knvr_png.o \
	$(BUILD_DIR)/knvr_clip.o \
	$(BUILD_DIR)/knvr_config.o \
	$(BUILD_DIR)/knvr_custom.o \
	$(BUILD_DIR)/knvr_object_mask.o \
	$(BUILD_DIR)/knvr_relay.o \
	$(BUILD_DIR)/knvr_review.o \
	$(BUILD_DIR)/knvr_run.o \
	$(BUILD_DIR)/knvr_service.o \
	$(BUILD_DIR)/knvr_sqlite.o \
	$(BUILD_DIR)/knvr_store.o \
	$(BUILD_DIR)/knvr_strip.o \
	$(BUILD_DIR)/knvr_track.o \
	$(BUILD_DIR)/knvr_view.o \
	$(BUILD_DIR)/knvr_watch.o \
	$(BUILD_DIR)/knvr_zone.o

STATIC_LIB := $(BUILD_DIR)/lib$(PROJECT).a
COMMAND := $(BUILD_DIR)/$(PROJECT)

TESTS := $(BUILD_DIR)/test-view_archive $(BUILD_DIR)/test-clip $(BUILD_DIR)/test-config \
	$(BUILD_DIR)/test-custom $(BUILD_DIR)/test-segment_contract \
	$(BUILD_DIR)/test-store \
	$(BUILD_DIR)/test-run $(BUILD_DIR)/test-run_pulses $(BUILD_DIR)/test-track \
	$(BUILD_DIR)/test-watch \
	$(BUILD_DIR)/test-zone

.DEFAULT_GOAL := all
.PHONY: all test test-relay test-relay-slow test-install sanitize install clean

DISPLAY_DIR := $(BUILD_DIR)/display
DISPLAY_FILES := display.py archive.py manage.py manage_ui.py camera_config.py export_media.py fast_export.py save_picker.py \
	relay.py training.py train_ui.py timelapse.py backup.py screensaver.py web.py web_archive.py web_live.py web.html web.js web.css \
	mqtt.py notify.py notify_mqtt.py event_json.py web_api.py
TRAIN_TOOLS := kilix-yolox-detect kilix-train-yolox
DISPLAY_OUTPUT := $(addprefix $(DISPLAY_DIR)/,$(DISPLAY_FILES)) $(DISPLAY_DIR)/terminal.so \
	$(DISPLAY_DIR)/frames.so
TRAIN_OUTPUT := $(addprefix $(DISPLAY_DIR)/,$(TRAIN_TOOLS))
MASK_EDITOR := $(DISPLAY_DIR)/kilix-mask
all: $(COMMAND) $(DISPLAY_OUTPUT) $(TRAIN_OUTPUT) $(MASK_EDITOR)

.PHONY: check-mask-editor
$(MASK_EDITOR): check-mask-editor
	$(MAKE) -C $(MASK) KTS="$(abspath $(KTS))" SR="$(abspath $(SR))" BUILD_DIR=$(abspath $(BUILD_DIR)/mask-editor-canonical) $(abspath $(BUILD_DIR)/mask-editor-canonical/kilix-mask)
	@set -eu; target="$@"; built=$(BUILD_DIR)/mask-editor-canonical/kilix-mask; \
	if test ! -f "$$target" || test "$$built" -nt "$$target"; then \
		$(INSTALL) -d $(@D); tmp=$$(mktemp "$$target.XXXXXX"); \
		trap 'rm -f "$$tmp"' EXIT; $(INSTALL) -m 755 "$$built" "$$tmp"; mv -f "$$tmp" "$$target"; \
	fi

$(DISPLAY_DIR)/%: display/%
	mkdir -p $(@D)
	cp $< $@

$(DISPLAY_DIR)/kilix-%: tools/kilix-%
	mkdir -p $(@D)
	cp $< $@

$(DISPLAY_DIR)/terminal.so: display/terminal.c $(TERMINAL_OBJECTS)
	mkdir -p $(@D)
	$(CC) $(CPPFLAGS) $(MODULE_CPPFLAGS) $(CFLAGS) $(LDFLAGS) -shared $^ $(LDLIBS) $(VENDOR_LDLIBS) -o $@


# The recorder's ring and the name it publishes under, for local tiles.
$(DISPLAY_DIR)/frames.so: display/frames.c $(STATIC_LIB) $(VENDOR_OBJECTS)
	mkdir -p $(@D)
	$(CC) $(CPPFLAGS) $(MODULE_CPPFLAGS) $(CFLAGS) $(LDFLAGS) -shared $^ $(LDLIBS) $(VENDOR_LDLIBS) -o $@

$(BUILD_DIR) $(BUILD_DIR)/vendor:
	mkdir -p $@

$(BUILD_DIR)/%.o: src/%.c | $(BUILD_DIR)
	$(CC) $(CPPFLAGS) $(MODULE_CPPFLAGS) $(DEPFLAGS) $(CFLAGS) -c $< -o $@

$(STATIC_LIB): $(OBJECTS) Makefile
	rm -f $@
	$(AR) rcs $@ $(OBJECTS)

# vpath lets one rule cover vendored sources from several trees.
vpath %.c $(sort $(dir $(VENDOR_SOURCES)))

$(BUILD_DIR)/vendor/%.o: %.c | $(BUILD_DIR)/vendor
	$(CC) $(CPPFLAGS) $(MODULE_CPPFLAGS) $(DEPFLAGS) $(VENDOR_CFLAGS) -c $< -o $@

$(COMMAND): src/main.c $(STATIC_LIB) $(VENDOR_OBJECTS) | $(BUILD_DIR)
	$(CC) $(CPPFLAGS) $(MODULE_CPPFLAGS) $(CFLAGS) $(LDFLAGS) \
		src/main.c $(STATIC_LIB) $(VENDOR_OBJECTS) \
		$(LDLIBS) $(VENDOR_LDLIBS) -o $@

$(BUILD_DIR)/test-%: tests/test_%.c $(STATIC_LIB) $(VENDOR_OBJECTS) | $(BUILD_DIR)
	$(CC) $(CPPFLAGS) $(MODULE_CPPFLAGS) $(CFLAGS) $(LDFLAGS) $< \
		$(STATIC_LIB) $(VENDOR_OBJECTS) $(LDLIBS) $(VENDOR_LDLIBS) -o $@

test-relay: $(COMMAND) $(DISPLAY_OUTPUT)
	python3 tests/test_relay.py "$(COMMAND)"

test-relay-slow: $(COMMAND) $(DISPLAY_OUTPUT)
	python3 tests/test_relay_archive.py "$(COMMAND)"

# The command's own --selftest runs here too: it is the only check available
# on a machine that has the program installed but not this source tree.
CLIP_FIXTURE_WRAPS := kod_detect_regions clock_gettime knvr_watch_start_with_error knvr_watch_stop ksd_open ksd_close ksd_step ksd_error ksd_level ksd_threshold ksd_set_thresholds time nanosleep knvr_watch_step knvr_clip_ready knvr_clip_record_start knvr_clip_finish knvr_relay_alive pthread_join
$(BUILD_DIR)/clip-queue-fixture: src/main.c tests/clip_queue_fixture.c $(STATIC_LIB) $(VENDOR_OBJECTS)
	$(CC) $(CPPFLAGS) $(MODULE_CPPFLAGS) $(CFLAGS) $(LDFLAGS) $^ \
		$(foreach f,$(CLIP_FIXTURE_WRAPS),-Xlinker --wrap=$(f)) $(LDLIBS) $(VENDOR_LDLIBS) -o $@

$(BUILD_DIR)/ring-producer: tests/ring_producer_fixture.c $(STATIC_LIB) $(VENDOR_OBJECTS)
	$(CC) $(CPPFLAGS) $(MODULE_CPPFLAGS) $(CFLAGS) $(LDFLAGS) $^ \
		$(LDLIBS) $(VENDOR_LDLIBS) -o $@

#
# The C tests keep their fixtures under a relative build/, so they run from
# a fresh directory inside the selected BUILD_DIR rather than the source
# tree, and never see another build's fixtures.
TEST_WORK := $(abspath $(BUILD_DIR))/test-work
test: $(BUILD_DIR)/clip-queue-fixture $(BUILD_DIR)/ring-producer $(TESTS) $(COMMAND) $(DISPLAY_OUTPUT) $(BUILD_DIR)/test-consumer $(BUILD_DIR)/test-view_consumer $(BUILD_DIR)/test-provider_path $(BUILD_DIR)/test-cpp-api
	@set -e; rm -rf "$(TEST_WORK)"; mkdir -p "$(TEST_WORK)/build"; \
	ln -s "$(CURDIR)/tests" "$(TEST_WORK)/tests"; \
	ln -s "$(CURDIR)/tools" "$(TEST_WORK)/tools"; \
	for binary in $(abspath $(TESTS) $(BUILD_DIR)/test-cpp-api); do \
		printf '\n== %s ==\n' "$$binary"; \
		(cd "$(TEST_WORK)" && KNVR_TEST_COMMAND="$(abspath $(COMMAND))" "$$binary"); \
	done; \
	printf '\n== %s --selftest ==\n' "$(COMMAND)"; \
	$(COMMAND) --selftest; \
	printf '\n== command-line boundaries ==\n'; \
	tests/test_cli.sh "$(COMMAND)"; \
	if command -v mediamtx >/dev/null; then $(MAKE) --no-print-directory test-relay; fi; \
	python3 tests/test_recorder.py "$(COMMAND)"; \
	python3 tests/test_open_errors.py "$(COMMAND)"; \
	python3 tests/test_check.py "$(COMMAND)"; \
	python3 tests/test_camera_tls.py "$(COMMAND)"; \
	python3 tests/test_startup.py "$(COMMAND)"; \
	python3 tests/test_detector_launcher.py; \
	python3 tests/test_provider_path.py $(BUILD_DIR)/test-provider_path; \
	python3 tests/test_consumer.py "$(abspath $(BUILD_DIR))/test-consumer" "$(TEST_WORK)"; \
	(cd "$(TEST_WORK)" && "$(abspath $(BUILD_DIR))/test-view_consumer"); \
	python3 tests/test_view_resize.py "$(COMMAND)"; \
	python3 tests/test_view_terminal.py headless "$(COMMAND)"; \
	python3 tests/test_view_terminal.py drag "$(COMMAND)"; \
	python3 tests/test_view_terminal.py soundlogs "$(COMMAND)"; \
	python3 tests/test_view_terminal.py slowsound "$(COMMAND)"; \
	python3 tests/test_view_terminal.py retired "$(COMMAND)"; \
	python3 tests/test_view_terminal.py picture "$(COMMAND)"; \
	python3 tests/test_view_terminal.py paused "$(COMMAND)"; \
	python3 tests/test_view_terminal.py unmute "$(COMMAND)"; \
	python3 tests/test_view_terminal.py resize "$(COMMAND)"; \
	python3 tests/test_view_terminal.py hangup "$(COMMAND)"; \
	python3 tests/test_view_terminal.py keys "$(COMMAND)"; \
	python3 tests/test_view_terminal.py reviewmark "$(COMMAND)"; \
	python3 tests/test_lifecycle.py "$(COMMAND)"; \
	python3 tests/test_manage.py "$(COMMAND)"; \
	$(WALL_TEST_ENV) python3 tests/test_display.py "$(COMMAND)"; \
	sh tests/test_wall_module_objects.sh "$(DISPLAY_DIR)/terminal.so"; \
	python3 tests/test_archive.py; \
	$(WALL_TEST_ENV) python3 tests/test_web.py "$(COMMAND)"; \
	python3 tests/test_mqtt.py; \
	python3 tests/test_notify.py "$(COMMAND)"; \
	python3 tests/test_security.py; \
	python3 tests/test_sweep.py "$(COMMAND)"; \
	python3 tests/test_yolox_trainer.py; \
	python3 tests/test_coral.py; \
	python3 tests/test_training_regressions.py "$(COMMAND)"; \
	python3 tests/test_training.py "$(COMMAND)"; \
	python3 tests/test_retention.py "$(COMMAND)"; \
	python3 tests/test_timelapse.py "$(COMMAND)"; \
	$(WALL_TEST_ENV) python3 tests/test_no_frigate.py "$(COMMAND)"; \
	python3 tests/test_backup.py "$(COMMAND)"; \
	python3 tests/test_fast_export.py "$(COMMAND)"; \
	$(MAKE) --no-print-directory test-install; \
	if [ -e .git ]; then python3 tests/check_vendor_pins.py; fi; \
	printf '\nall test suites passed\n'

test-install: $(COMMAND)
	@set -eu; stage=$$(mktemp -d "$${TMPDIR:-/tmp}/kilix-nvr stage.XXXXXX"); trap 'rm -rf "$$stage"' EXIT; \
	$(MAKE) --no-print-directory install DESTDIR="$$stage"; \
	actual=$$(find -L "$$stage$(PREFIX)/bin" -mindepth 1 -maxdepth 1 -type f \
		-printf '%f\n' | LC_ALL=C sort); \
	expected=$$(printf '%s\n' kilix-coral-install \
		kilix-nvr kilix-sound-fetch-model | LC_ALL=C sort); \
	test "$$actual" = "$$expected" || { \
		printf 'installed command manifest mismatch\nexpected:\n%s\nactual:\n%s\n' \
			"$$expected" "$$actual" >&2; exit 1; }; \
	env -u KILIX_OBJECT_DETECTOR KILIX_NVR_HOME="$$stage/state" \
		"$$stage$(PREFIX)/bin/kilix-nvr" --selftest >/dev/null; \
	test -f "$$stage$(PREFIX)/libexec/kilix-nvr/kilix-coral-detect"; \
	test -f "$$stage$(PREFIX)/libexec/kilix-nvr/kilix-coral-serve"; \
	test -x "$$stage$(PREFIX)/libexec/kilix-nvr/kilix-coral-export"; \
	test -x "$$stage$(PREFIX)/libexec/kilix-nvr/kilix-yolox-detect"; \
	test -f "$$stage$(PREFIX)/libexec/kilix-nvr/train_ui.py"; \
		"$$stage$(PREFIX)/bin/kilix-sound-fetch-model" --help >/dev/null; \
		if KILIX_HOME="$$stage/missing" "$$stage$(PREFIX)/bin/kilix-sound-fetch-model" >"$$stage/result" 2>&1; then exit 1; fi; \
		grep -q "Content verification could not run" "$$stage/result"; \
	"$$stage$(PREFIX)/bin/kilix-coral-install" --print-pins | grep -q edgetpu_model

sanitize: CFLAGS += -fsanitize=address,undefined -fno-omit-frame-pointer
sanitize: LDFLAGS += -fsanitize=address,undefined
sanitize:
	@set -eu; mkdir -p "$(BUILD_DIR)"; \
	work=$$(mktemp -d "$(abspath $(BUILD_DIR))/sanitize.XXXXXX"); \
	trap 'rm -rf "$$work"' EXIT; \
	for path in $(filter-out tests $(firstword $(subst /, ,$(BUILD_DIR))),$(wildcard *)); do \
		ln -s "$(CURDIR)/$$path" "$$work/$$path"; \
	done; \
	cp -R tests "$$work/tests"; \
	$(MAKE) --no-print-directory -C "$$work" BUILD_DIR=build \
		CFLAGS="$(CFLAGS)" LDFLAGS="$(LDFLAGS)" \
		WALL_TEST_ENV="env LD_PRELOAD=$$($(CC) -print-file-name=libasan.so) ASAN_OPTIONS=detect_leaks=0" \
		KILIX_TEST_TIME_SCALE=3 test

# The object helper enters the installed YOLOX runtime through Kilix's model
# and runtime checks. It never invokes the legacy model-fetching backend.
PRIVATE_PROVIDERS := tools/kilix-listen-classify tools/kilix-look-detect
INSTALL_TOOLS := tools/kilix-coral-install

install: all
	$(INSTALL) -d "$(DESTDIR)$(PREFIX)/libexec/kilix-nvr"
	@set -eu; target="$(DESTDIR)$(PREFIX)/libexec/kilix-nvr/kilix-mask"; tmp=$$(mktemp "$$target.XXXXXX"); \
		trap 'rm -f "$$tmp"' EXIT; $(INSTALL) -m 755 $(MASK_EDITOR) "$$tmp"; mv -f "$$tmp" "$$target"
	$(INSTALL) -m 644 $(DISPLAY_OUTPUT) "$(DESTDIR)$(PREFIX)/libexec/kilix-nvr/"
	$(INSTALL) -m 644 tools/kilix-coral-detect tools/kilix-coral-serve "$(DESTDIR)$(PREFIX)/libexec/kilix-nvr/"
	$(INSTALL) -m 755 tools/kilix-coral-export "$(DESTDIR)$(PREFIX)/libexec/kilix-nvr/"
	$(INSTALL) -m 755 $(TRAIN_OUTPUT) "$(DESTDIR)$(PREFIX)/libexec/kilix-nvr/"
	$(INSTALL) -d "$(DESTDIR)$(PREFIX)/bin"
	$(INSTALL) -m 755 $(COMMAND) $(PRIVATE_PROVIDERS) "$(DESTDIR)$(PREFIX)/libexec/kilix-nvr/"
	ln -sfn ../libexec/kilix-nvr/kilix-nvr "$(DESTDIR)$(PREFIX)/bin/kilix-nvr"
	$(INSTALL) -m 644 $(KSD)/tools/kilix_sound_runtime.py "$(DESTDIR)$(PREFIX)/libexec/kilix-nvr/"
	$(INSTALL) -m 755 $(KSD)/tools/kilix-sound-fetch-model "$(DESTDIR)$(PREFIX)/libexec/kilix-nvr/"
	ln -sf ../libexec/kilix-nvr/kilix-sound-fetch-model "$(DESTDIR)$(PREFIX)/bin/kilix-sound-fetch-model"
	$(INSTALL) -m 755 $(INSTALL_TOOLS) "$(DESTDIR)$(PREFIX)/bin/"

clean:
	rm -rf $(BUILD_DIR)

-include $(OBJECTS:.o=.d) $(VENDOR_OBJECTS:.o=.d)

$(BUILD_DIR)/test-cpp-api: tests/test_cpp_api.cc $(STATIC_LIB) $(VENDOR_OBJECTS)
	$(CXX) $(CPPFLAGS) $(MODULE_CPPFLAGS) $(LDFLAGS) -Wl,--wrap=krtsp_source_start $^ $(LDLIBS) $(VENDOR_LDLIBS) -o $@

# One suite per canonical library, including the keyboard bundled in input.
COMPONENTS := $(RTSP) $(MOTION) $(MASK) $(KSD) $(KOD) $(KTS) $(KFB) $(KIN) $(KKB) $(SR) $(RTSP)/third_party/kitty-pty-broker
.PHONY: test-components test-integration test-build
test-components:
	@set -e; for component in $(COMPONENTS); do $(MAKE) -C "$$component" test; done

test-integration: test test-components test-build

# Build, packaging and isolation checks. Each builds or installs on its
# own, several from scratch, so they run here rather than in make test.
BUILD_TESTS := test_component_suites test_build_inputs test_editor_rebuild \
	test_provider_install test_isolated_runs test_sanitize_install
test-build:
	@set -e; for check in $(BUILD_TESTS); do \
		printf '\n== tests/%s.sh ==\n' "$$check"; \
		BUILD_DIR="$(BUILD_DIR)" sh "tests/$$check.sh"; \
	done

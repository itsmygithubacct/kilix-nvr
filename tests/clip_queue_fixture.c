/* Advance one recorder second per loop, keeping rotation pending throughout. */
#include "knvr_watch.h"
#include "knvr_clip.h"
#include <time.h>
#include <stdio.h>
#include <signal.h>
#include <sys/wait.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "kilix_sound_detect.h"

static _Thread_local time_t tick;
static int fixture_rate(void)
{
    const char *rate = getenv("FIXTURE_POLL_RATE");
    return rate != NULL ? atoi(rate) : 1;
}

int __real_clock_gettime(clockid_t clock, struct timespec *value);
int __wrap_clock_gettime(clockid_t clock, struct timespec *value);
int __wrap_clock_gettime(clockid_t clock, struct timespec *value)
{
    if (clock == CLOCK_MONOTONIC && getenv("FIXTURE_POLL_RATE") != NULL) {
        int rate = fixture_rate();
        value->tv_sec = 100 + tick / rate;
        value->tv_nsec = (tick % rate) * (1000000000L / rate);
        return 0;
    }
    return __real_clock_gettime(clock, value);
}
time_t __wrap_time(time_t *out);
int __real_nanosleep(const struct timespec *, struct timespec *);
int __wrap_nanosleep(const struct timespec *, struct timespec *);
bool __wrap_knvr_watch_step(knvr_watch *, const uint8_t **, knvr_box *, size_t, size_t *);
bool __wrap_knvr_clip_ready(const knvr_event *, int64_t, int);
pid_t __wrap_knvr_clip_start(const knvr_event *, char *, size_t);
bool __wrap_knvr_clip_finish(knvr_store *, pid_t, int64_t, const char *, bool *);

time_t __wrap_time(time_t *out)
{
    const time_t now = 1700000000 + tick / fixture_rate();
    if (out != NULL) *out = now;
    return now;
}
int __wrap_nanosleep(const struct timespec *req, struct timespec *remaining)
{
    if (req->tv_sec == 0 && req->tv_nsec == 20000000) {
        tick++;
        return 0;
    }
    return __real_nanosleep(req, remaining);
}
bool __wrap_knvr_watch_step(knvr_watch *watch, const uint8_t **frame,
                            knvr_box *boxes, size_t capacity, size_t *count)
{
    static const uint8_t pixels[640 * 360 * 4];
    (void)watch;
    if (getenv("FIXTURE_STALLED_VIDEO") != NULL) return false;
    *frame = pixels;
    *count = (tick % 7 == 0 && capacity > 0) ? 1u : 0u;
    if (getenv("FIXTURE_POLL_RATE") != NULL) *count = tick == 0 ? 1u : 0u;
    if (*count) boxes[0] = (knvr_box){100, 100, 40, 40};
    return true;
}
bool __wrap_knvr_clip_ready(const knvr_event *event, int64_t now, int patience)
{
    if (getenv("FIXTURE_POLL_RATE") != NULL) {
        bool __real_knvr_clip_ready(const knvr_event *, int64_t, int);
        (void)__real_knvr_clip_ready(event, now, patience);
        fputs("clip readiness scan\n", stderr);
    }
    return false;
}
pid_t __wrap_knvr_clip_start(const knvr_event *event, char *path, size_t size)
{
    (void)path; (void)size;
    return (pid_t)event->id;
}
bool __wrap_knvr_clip_finish(knvr_store *store, pid_t child, int64_t id,
                             const char *path, bool *ok)
{
    (void)path;
    *ok = child == id && knvr_store_add_media(store, id, "clip", "fixture.mkv");
    return true;
}

bool __wrap_ksd_open(ksd_listener **listener, const char *source, const ksd_options *options);
void __wrap_ksd_close(ksd_listener *listener);
bool __wrap_ksd_step(ksd_listener *listener, ksd_event *events, size_t capacity, size_t *count);
const char *__wrap_ksd_error(const ksd_listener *listener);
float __wrap_ksd_level(const ksd_listener *listener);

bool __wrap_ksd_open(ksd_listener **listener, const char *source, const ksd_options *options)
{
    static char handle;
    (void)source; (void)options;
    *listener = (ksd_listener *)&handle;
    return true;
}
void __wrap_ksd_close(ksd_listener *listener) { (void)listener; }
bool __wrap_ksd_step(ksd_listener *listener, ksd_event *events, size_t capacity, size_t *count)
{
    (void)listener; (void)events; (void)capacity;
    *count = 0;
    if (getenv("FIXTURE_STALLED_VIDEO") != NULL) {
        if (tick == 1 && capacity > 0) {
            events[0] = (ksd_event){.class_id = 0, .score = 0.9f};
            *count = 1;
        }
        return true;
    }
    return tick != 3 && tick != 14;
}
const char *__wrap_ksd_error(const ksd_listener *listener)
{
    (void)listener;
    return "synthetic audio outage";
}
float __wrap_ksd_level(const ksd_listener *listener)
{
    (void)listener;
    return tick == 1 ? 0.875f : 0.0f;
}

bool __real_knvr_watch_start_with_error(knvr_watch **watch, const char *url, const knvr_watch_options *options, char *error, size_t size);
bool __wrap_knvr_watch_start_with_error(knvr_watch **watch, const char *url, const knvr_watch_options *options, char *error, size_t size);
void __real_knvr_watch_stop(knvr_watch *watch);
void __wrap_knvr_watch_stop(knvr_watch *watch);

bool __wrap_knvr_watch_start_with_error(knvr_watch **watch, const char *url, const knvr_watch_options *options, char *error, size_t size)
{
    const char *phase = getenv("FIXTURE_SIGNAL_PHASE");
    if (phase && strcmp(phase, "init") == 0) {
        fputs("signal during init\n", stderr);
        raise(SIGTERM);
    }
    return __real_knvr_watch_start_with_error(watch, url, options, error, size);
}

void __wrap_knvr_watch_stop(knvr_watch *watch)
{
    const char *phase = getenv("FIXTURE_SIGNAL_PHASE");
    if (phase && strcmp(phase, "teardown") == 0) raise(SIGINT);
    __real_knvr_watch_stop(watch);
    if (phase != NULL && waitpid(-1, NULL, WNOHANG) == -1 && errno == ECHILD)
        fputs("writers reaped\n", stderr);
}

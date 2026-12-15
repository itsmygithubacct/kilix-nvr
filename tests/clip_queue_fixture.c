/* Advance one recorder second per loop, keeping rotation pending throughout. */
#include "knvr_watch.h"
#include "knvr_relay.h"
#include <pthread.h>
#include <stdatomic.h>
#include "kilix_object_detect.h"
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

/* The two loops share one simulated clock. At the relay check in each
 * recorder pass, wait for every camera to have produced that tick. The
 * capture worker waits at the end of its pass for the next tick or join. */
static _Atomic time_t tick;
static pthread_mutex_t gate = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t changed = PTHREAD_COND_INITIALIZER;
static pthread_t producer;
static _Thread_local bool capturing, recording;
static time_t completed = -1;
static bool stopping;

bool __real_knvr_relay_alive(knvr_relay *relay);
bool __wrap_knvr_relay_alive(knvr_relay *relay);
bool __wrap_knvr_relay_alive(knvr_relay *relay)
{
    pthread_mutex_lock(&gate);
    while (completed != tick && !stopping) pthread_cond_wait(&changed, &gate);
    pthread_mutex_unlock(&gate);
    return __real_knvr_relay_alive(relay);
}

int __real_pthread_join(pthread_t thread, void **result);
int __wrap_pthread_join(pthread_t thread, void **result);
int __wrap_pthread_join(pthread_t thread, void **result)
{
    pthread_mutex_lock(&gate);
    if (!stopping && completed >= 0 && pthread_equal(thread, producer)) {
        stopping = true;
        pthread_cond_broadcast(&changed);
    }
    pthread_mutex_unlock(&gate);
    return __real_pthread_join(thread, result);
}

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
pid_t __wrap_knvr_clip_record_start(const knvr_event *, char *, size_t);
bool __wrap_knvr_clip_finish(knvr_store *, pid_t, int64_t, const char *, bool *);

time_t __wrap_time(time_t *out)
{
    const time_t now = 1700000000 + tick / fixture_rate() +
                       (getenv("FIXTURE_RECOVERY") ? 3600 : 0);
    if (out != NULL) *out = now;
    return now;
}
int __wrap_nanosleep(const struct timespec *req, struct timespec *remaining)
{
    if (capturing) {
        pthread_mutex_lock(&gate);
        producer = pthread_self();
        completed = tick;
        pthread_cond_broadcast(&changed);
        while (tick == completed && !stopping) pthread_cond_wait(&changed, &gate);
        pthread_mutex_unlock(&gate);
        return 0;
    }
    if (recording && req->tv_sec == 0 && req->tv_nsec == 20000000) {
        if (getenv("FIXTURE_FAIRNESS") != NULL)
            (void)__real_nanosleep(&(struct timespec){0, 5000000}, NULL);
        if (tick == 0 && getenv("FIXTURE_EARLY_CUT")) _Exit(72);
        /* The test releases us after it sees the final completed second
         * on disk. Leave one clip queued and a second event open. */
        if (tick == 9 && getenv("FIXTURE_POWER_CUT")) {
            if (getchar() == EOF) _Exit(73);
            _Exit(72);
        }
        pthread_mutex_lock(&gate);
        tick++;
        pthread_cond_broadcast(&changed);
        pthread_mutex_unlock(&gate);
        return 0;
    }
    return __real_nanosleep(req, remaining);
}
bool __wrap_knvr_watch_step(knvr_watch *watch, const uint8_t **frame,
                            knvr_box *boxes, size_t capacity, size_t *count)
{
    static const uint8_t pixels[640 * 360 * 4];
    capturing = true;
    (void)watch;
    if (getenv("FIXTURE_STALLED_VIDEO") != NULL) return false;
    if (getenv("FIXTURE_FAIRNESS") != NULL) {
        static const knvr_watch *known[3];
        static uint8_t pictures[3][640 * 360 * 4];
        static time_t visited[3] = {-1, -1, -1};
        size_t i = 0;
        while (i < 3 && known[i] && known[i] != watch) i++;
        if (i == 3 || !capacity) return false;
        known[i] = watch;
        if (visited[i] == tick) fputs("duplicate camera visit\n", stderr);
        visited[i] = tick;
        pictures[i][0] = (uint8_t)i;
        *frame = pictures[i];
        *count = 1;
        boxes[0] = (knvr_box){100,100,40,40};
        return true;
    }
    *frame = pixels;
    *count = (tick % 7 == 0 && capacity > 0) ? 1u : 0u;
    if (getenv("FIXTURE_POLL_RATE") != NULL) *count = tick == 0 ? 1u : 0u;
    if (*count) boxes[0] = (knvr_box){100, 100, 40, 40};
    return true;
}
bool __wrap_knvr_clip_ready(const knvr_event *event, int64_t now, int patience)
{
    if (getenv("FIXTURE_RECOVERY")) return true;
    if (getenv("FIXTURE_POLL_RATE") != NULL) {
        bool __real_knvr_clip_ready(const knvr_event *, int64_t, int);
        (void)__real_knvr_clip_ready(event, now, patience);
        fputs("clip readiness scan\n", stderr);
    }
    return false;
}
pid_t __wrap_knvr_clip_record_start(const knvr_event *event, char *path, size_t size)
{
    (void)path; (void)size;
    if (getenv("FIXTURE_RECOVERY"))
        (void)fprintf(stderr, "recovered cut %lld\n", (long long)event->id);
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
float __wrap_ksd_threshold(const ksd_listener *listener, int class_id);
bool __wrap_ksd_set_thresholds(ksd_listener *listener, const float values[KSD_CLASS_COUNT]);

float __wrap_ksd_threshold(const ksd_listener *listener, int class_id)
{
    (void)listener;
    return class_id >= 0 && class_id < KSD_CLASS_COUNT ? 0.5f : -1.0f;
}
bool __wrap_ksd_set_thresholds(ksd_listener *listener, const float values[KSD_CLASS_COUNT])
{
    (void)listener;
    for (int c = 0; c < KSD_CLASS_COUNT; c++) {
        fprintf(stderr, "threshold %s %.2f\n", ksd_label(c), (double)values[c]);
    }
    return true;
}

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
    if (getenv("FIXTURE_SOUNDS") != NULL) {
        /* Speech and a dog in the same window. */
        if (tick == 1 && capacity > 1) {
            events[0] = (ksd_event){.class_id = KSD_SPEECH, .score = 0.9f};
            events[1] = (ksd_event){.class_id = KSD_DOG, .score = 0.7f};
            *count = 2;
        }
        return true;
    }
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
    recording = true;
    const char *phase = getenv("FIXTURE_SIGNAL_PHASE");
    if (phase && strcmp(phase, "init") == 0) {
        stopping = true;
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

bool __wrap_kod_detect_regions(kod_detector *detector, const uint8_t *frame,
    int width, int height, const kod_rect *regions, size_t region_count,
    kod_box *out, size_t capacity, size_t *count);
bool __wrap_kod_detect_regions(kod_detector *detector, const uint8_t *frame,
    int width, int height, const kod_rect *regions, size_t region_count,
    kod_box *out, size_t capacity, size_t *count)
{
    (void)detector; (void)width; (void)height; (void)regions; (void)region_count;
    (void)out; (void)capacity;
    fprintf(stderr, "offered %u\n", (unsigned)frame[0]);
    *count = 0;
    return true;
}

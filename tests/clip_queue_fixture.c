/* Advance one recorder second per loop, keeping rotation pending throughout. */
#include "knvr_watch.h"
#include "knvr_clip.h"
#include <time.h>

static _Thread_local time_t tick;
time_t __wrap_time(time_t *out);
int __real_nanosleep(const struct timespec *, struct timespec *);
int __wrap_nanosleep(const struct timespec *, struct timespec *);
bool __wrap_knvr_watch_step(knvr_watch *, const uint8_t **, knvr_box *, size_t, size_t *);
bool __wrap_knvr_clip_ready(const knvr_event *, int64_t, int);
pid_t __wrap_knvr_clip_start(const knvr_event *, char *, size_t);
bool __wrap_knvr_clip_finish(knvr_store *, pid_t, int64_t, const char *, bool *);

time_t __wrap_time(time_t *out)
{
    const time_t now = 1700000000 + tick;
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
    *frame = pixels;
    *count = (tick % 7 == 0 && capacity > 0) ? 1u : 0u;
    if (*count) boxes[0] = (knvr_box){100, 100, 40, 40};
    return true;
}
bool __wrap_knvr_clip_ready(const knvr_event *event, int64_t now, int patience)
{
    (void)event; (void)now; (void)patience;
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

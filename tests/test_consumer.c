/* The real NVR runner with only clock and decoded-motion input replayed.
 * Both provider subprocesses, C wire readers, event store, tracker and zones
 * are production code. No camera, alarm, service or persistent configuration. */
#include "knvr_watch.h"
#include "knvr_clip.h"
#include <png.h>
#include <stdatomic.h>
#include <stdio.h>
#include <time.h>
#include <string.h>
static time_t clock_value = 100;
static size_t motion_count;
static uint8_t pixels[320 * 320 * 4];
static bool replay_step(knvr_watch *watch, const uint8_t **frame,
                        knvr_box *boxes, size_t capacity, size_t *count)
{
    (void)watch;
    *frame = pixels;
    *count = motion_count < capacity ? motion_count : capacity;
    if (*count) boxes[0] = (knvr_box){20, 20, 100, 100};
    return true;
}
static int replay_size(const knvr_watch *watch) { (void)watch; return 320; }
static void replay_stats(const knvr_watch *watch, knvr_watch_stats *stats)
{ (void)watch; (void)memset(stats, 0, sizeof(*stats)); }
static time_t replay_time(time_t *out)
{ if (out != NULL) *out = clock_value; return clock_value; }
/* Pause two filesystem operations while another camera takes a turn.
 * Limit the wait so a synchronous implementation can still fail the test. */
static atomic_bool hold_io;
static atomic_int waiting_io;
static void wait_for_disk(void)
{
    const struct timespec interval = {0, 10000000};

    atomic_fetch_add(&waiting_io, 1);
    for (int i = 0; i < 500 && atomic_load(&hold_io); i++)
        (void)nanosleep(&interval, NULL);
    atomic_fetch_sub(&waiting_io, 1);
}
static FILE *fixture_open(const char *path, const char *mode)
{
    if (strstr(path, ".ppm") && mode[0] == 'w') wait_for_disk();
    return fopen(path, mode);
}
static bool fixture_ready(const knvr_event *event, int64_t now, int patience)
{
    (void)event; (void)now; (void)patience;
    wait_for_disk();
    return false;
}
#define knvr_clip_ready fixture_ready
#define fopen fixture_open
#define knvr_watch_step replay_step
#define knvr_watch_width replay_size
#define knvr_watch_height replay_size
#define knvr_watch_get_stats replay_stats
#define time replay_time
#include "../src/knvr_run.c"
#undef time
#undef fopen
#undef knvr_clip_ready
#include "kilix_mask.h"
#include <math.h>

#define CHECK(c) do { if (!(c)) { fprintf(stderr, "%s:%d: %s\n", __FILE__, __LINE__, #c); return false; } } while (0)
static void pause_step(void) { const struct timespec t = {0, 10000000}; nanosleep(&t, NULL); }
static bool open_sound(camera_run *run, const char *mode, float fallback)
{
    char command[128];
    snprintf(command, sizeof(command), "python3 tests/fixture_providers.py %s", mode);
    CHECK(setenv("KILIX_SOUND_CLASSIFIER", command, 1) == 0);
    ksd_options opts;
    ksd_options_init(&opts);
    opts.min_score = fallback;
    opts.timeout_seconds = 1;
    opts.log_path = "build/integration-audio.log";
    return ksd_open(&run->sound, "build/integration.wav", &opts);
}
static bool one_window(camera_run *run, knvr_store *store)
{
    uint64_t before = ksd_windows(run->sound);
    for (int i = 0; i < 300; ++i) {
        listen(run, store, false);
        if (run->sound == NULL) return false;
        if (ksd_windows(run->sound) > before) return true;
        pause_step();
    }
    return false;
}
static void init_run(camera_run *run)
{
    memset(run, 0, sizeof(*run));
    strcpy(run->name, "synthetic-consumer");
    strcpy(run->policy.name, run->name);
    strcpy(run->policy.alert_labels, "person,car");
    run->policy.record = KNVR_RECORD_OFF;
    run->watch = (knvr_watch *)pixels; /* opaque token, used only by replay */
    run->offered = pixels;
    run->detects = true;
    clock_value = 100;
    motion_count = 0;
}
static bool shared_consumers(void)
{
    camera_run run;
    knvr_store *store = NULL;
    kod_detector *detector = NULL;
    kod_options opts;
    detector_job job = {0};
    knvr_run_options runopts;
    knvr_detection rows[32];
    knvr_object objects[4];
    size_t count = 0;
    bool offered = false;
    CHECK(setenv("KILIX_OBJECT_DETECTOR", "python3 tests/fixture_providers.py object", 1) == 0);
    kmask *mask = NULL;
    init_run(&run);
    CHECK(knvr_store_open(&store, ":memory:"));
    CHECK(knvr_tracker_create(&run.tracker, NULL));
    kod_options_init(&opts); opts.timeout_seconds = 2;
    CHECK(kod_open(&detector, &opts));
    knvr_run_options_init(&runopts);
    camera_step(&run, detector, &job, NULL, store, &runopts, &offered);
    CHECK(!offered && run.event_id == 0 && !kod_busy(detector));
    CHECK(kmask_create(&mask, 320, 320, 4));
    kmask_fill_rect(mask, 0, 0, 320, 320, 1);
    CHECK(kmask_region_set_attr(mask, 1, "preclusive", "yes"));
    CHECK(kmask_save(mask, "build/integration-zones.png"));
    kmask_free(mask);
    CHECK(knvr_zones_load(&run.zones, "build/integration-zones.png", 320, 320));
    motion_count = 1;
    camera_step(&run, detector, &job, NULL, store, &runopts, &offered);
    CHECK(!offered && run.event_id == 0 && run.suppressed == 1);
    knvr_zones_free(run.zones); run.zones = NULL;
    for (int pass = 0; pass < 2; ++pass) {
        offered = false;
        camera_step(&run, detector, &job, NULL, store, &runopts, &offered);
        CHECK(offered && run.event_id != 0);
        CHECK(pthread_join(job.thread, NULL) == 0 && job.ok);
        count = job.count;
        const kod_box *seen = job.boxes;
        CHECK(count == 1 && seen[0].class_id == 16 && seen[0].score == .75f);
        apply_detections(&run, store, seen, count, clock_value, false);
    }
    CHECK(knvr_store_objects(store, run.event_id, objects, 4, &count));
    CHECK(count == 1 && strcmp(objects[0].label, "dog") == 0);
    /* Same class/box from two overlapping crops is still one detection. */
    {
        kod_rect crops[] = {{0, 0, 320, 320}, {0, 0, 320, 320}};
        kod_box seen[KOD_BOX_MAX];
        CHECK(kod_detect_regions(detector, pixels, 320, 320, crops, 2, seen, KOD_BOX_MAX, &count));
        CHECK(count == 1);
    }
    printf("ok motion gate, preclusive zone, object allowlist, crop and track deduplication\n");
    CHECK(open_sound(&run, "sound", .5f));
    CHECK(one_window(&run, store));
    CHECK(knvr_store_detections(store, run.event_id, rows, 32, &count));
    printf("shared event: %zu detections (two object samples plus nine sounds)\n", count);
    CHECK(count == 11);
    for (int id = 0; id < KSD_CLASS_COUNT; ++id) {
        bool found = false;
        for (size_t j = 0; j < count; ++j)
            if (!strcmp(rows[j].label, ksd_label(id)) && rows[j].w == 0) found = true;
        CHECK(found);
    }
    ksd_close(run.sound); kod_close(detector);
    knvr_tracker_free(run.tracker); knvr_store_close(store);
    return true;
}
static bool quiet_interval(void)
{
    camera_run run;
    knvr_store *store = NULL;
    knvr_run_options opts;
    bool offered = false;
    int64_t event;
    init_run(&run);
    CHECK(knvr_store_open(&store, ":memory:"));
    CHECK(open_sound(&run, "sound", .5f));
    CHECK(one_window(&run, store));
    event = run.event_id;
    CHECK(event > 0 && run.last_motion == 100);
    clock_value = 104;
    CHECK(one_window(&run, store));
    CHECK(run.event_id == event);
    CHECK(run.last_motion == 104);
    ksd_close(run.sound); run.sound = NULL;
    knvr_run_options_init(&opts);
    clock_value = 108;
    camera_step(&run, NULL, NULL, NULL, store, &opts, &offered);
    CHECK(run.event_id == event);
    clock_value = 109;
    camera_step(&run, NULL, NULL, NULL, store, &opts, &offered);
    CHECK(run.event_id == 0);
    knvr_store_close(store);
    return true;
}
static bool sound_policy(void)
{
    camera_run run;
    ksd_event events[KSD_CLASS_COUNT];
    size_t count = 0;
    bool ready = false;
    init_run(&run);
    CHECK(setenv("KILIX_SOUND_THRESHOLDS", "build/thresholds.txt", 1) == 0);
    CHECK(open_sound(&run, "policy", .6f));
    for (int i = 0; i < 300 && !ready; ++i) {
        ready = ksd_step(run.sound, events, KSD_CLASS_COUNT, &count);
        if (!ready) pause_step();
    }
    CHECK(ready && count == 1 && events[0].class_id == KSD_KNOCK);
    for (int i = 0; i < KSD_CLASS_COUNT; ++i) {
        CHECK(ksd_scores(run.sound)[i] == .5f);
        printf("policy %s %.9g %.9g\n", ksd_label(i), (double)ksd_scores(run.sound)[i], (double)ksd_threshold(run.sound, i));
    }
    ksd_close(run.sound);
    unsetenv("KILIX_SOUND_THRESHOLDS");
    return true;
}
static bool provider_failure(void)
{
    camera_run run;
    knvr_store *store = NULL;
    init_run(&run);
    CHECK(knvr_store_open(&store, ":memory:"));
    CHECK(open_sound(&run, "sound-fail", .5f));
    CHECK(!one_window(&run, store));
    CHECK(run.sound == NULL && run.sound_restarts == 1 && run.event_id == 0);
    CHECK(run.sound_retry_at == clock_value + SOUND_RETRY_MIN);
    {
        kod_detector *detector = NULL;
        kod_options opts;
        kod_box seen[KOD_BOX_MAX];
        size_t count = 99;
        const char *args[] = {"python3", "tests/fixture_providers.py", "object-fail", NULL};
        kod_options_init(&opts); opts.argv = args; opts.timeout_seconds = 1;
        CHECK(kod_open(&detector, &opts));
        CHECK(!kod_detect(detector, pixels, 320, 320, seen, KOD_BOX_MAX, &count));
        CHECK(kod_error(detector) != NULL && count == 0);
        kod_close(detector);
    }
    knvr_store_close(store);
    return true;
}
static bool image_writes(void)
{
    char directory[] = "build/test-images-XXXXXX";
    char cwd[KNVR_PATH_MAX], home[KNVR_PATH_MAX];
    knvr_run_options options;
    knvr_store *store = NULL;
    knvr_media files[2];
    knvr_snapshot shots[2];
    size_t count = 0;
    image_writer images = {0};
    camera_run slow, other, pending = {0};
    bool offered = false;
    kod_box seen = {.class_id = 0, .score = .6f, .at = {5, 4, 12, 10}};

    CHECK(getcwd(cwd, sizeof(cwd)) != NULL && mkdtemp(directory) != NULL);
    CHECK(snprintf(home, sizeof(home), "%s/%s", cwd, directory) < (int)sizeof(home));
    CHECK(setenv("KILIX_NVR_HOME", home, 1) == 0);
    CHECK(knvr_store_open(&store, ":memory:"));
    init_run(&slow);
    init_run(&other);
    strcpy(other.name, "second");
    strcpy(other.policy.name, other.name);
    slow.policy.record = KNVR_RECORD_STILLS;
    slow.images = other.images = &images;
    knvr_run_options_init(&options);

    memset(pixels, 17, sizeof(pixels));
    atomic_store(&hold_io, true);
    pending.clip_queued = 1;
    pending.clip_queue[0].id = 7;
    clips_step(&pending, store, false, false);
    motion_count = 1;
    camera_step(&slow, NULL, NULL, NULL, store, &options, &offered);
    int64_t event = slow.event_id;
    for (int i = 0; i < 200 && atomic_load(&waiting_io) < 2; i++) pause_step();
    clock_value++;
    camera_step(&other, NULL, NULL, NULL, store, &options, &offered);
    camera_step(&slow, NULL, NULL, NULL, store, &options, &offered);
    images_step(&images, store, false);
    clips_step(&pending, store, false, false);

    /* Newer frames reuse the buffer. Only the best queued snapshot
     * should survive, along with the untouched original still. */
    memset(pixels, 27, sizeof(pixels));
    save_images(store, &slow, event, pixels, &seen, 1, 101);
    memset(pixels, 37, sizeof(pixels));
    seen.score = .9f;
    save_images(store, &slow, event, pixels, &seen, 1, 102);
    memset(pixels, 47, sizeof(pixels));
    seen.score = .8f;
    save_images(store, &slow, event, pixels, &seen, 1, 103);
    const bool live = atomic_load(&waiting_io) == 2 && other.event_id > 0 &&
                      other.event_id != event && other.last_motion == 101;
    const bool queued = images.count == 2 && !slow.still_saved && slow.snapshot_score == 0;
    /* The detection may belong to an event that has just closed. */
    slow.offered_event = event;
    slow.event_id = 0;
    atomic_store(&hold_io, false);
    while (pending.check.active) {
        clips_step(&pending, store, false, false);
        if (pending.check.active) pause_step();
    }
    while (images.count) images_step(&images, store, true);
    CHECK(live && queued && event > 0 && !images.running);
    CHECK(pending.clip_queued == 1 && pending.clipper == 0);
    CHECK(!slow.still_saved && slow.snapshot_score == 0);
    CHECK(slow.offered_still_saved && slow.offered_snapshot_score == (double).9f);
    CHECK(knvr_store_media(store, event, files, 2, &count) && count == 1);
    CHECK(files[0].bytes == 320 * 320 * 3 + 15);
    FILE *still = fopen(files[0].path, "rb");
    CHECK(still != NULL && fseek(still, 15, SEEK_SET) == 0);
    CHECK(fgetc(still) == 17 && fclose(still) == 0);
    CHECK(knvr_store_snapshots(store, "", event, shots, 2, &count) && count == 1);
    CHECK(shots[0].at == 102 && shots[0].score == (double).9f);
    CHECK(pixels[0] == 47);
    png_image image = {.version = PNG_IMAGE_VERSION};
    CHECK(png_image_begin_read_from_file(&image, shots[0].path));
    CHECK(image.width == 320 && image.height == 320);
    image.format = PNG_FORMAT_RGB;
    CHECK(png_image_finish_read(&image, NULL, pixels, 0, NULL));
    png_image_free(&image);
    CHECK(pixels[0] == 37 && pixels[(4 * 320 + 5) * 3] != 37);
    knvr_store_close(store);
    CHECK(unlink(files[0].path) == 0 && unlink(shots[0].path) == 0);
    *strrchr(files[0].path, '/') = '\0';
    *strrchr(shots[0].path, '/') = '\0';
    CHECK(rmdir(files[0].path) == 0 && rmdir(shots[0].path) == 0);
    CHECK(rmdir(home) == 0);
    return true;
}

/* Drive the producer and consumer separately so every possible turnover
 * here is deterministic, including audio arriving before the next frame. */
static bool capture_turns(void)
{
    camera_run run;
    camera_input input = {0};
    capture_group group = {.inputs = &input, .capacity = 1u};
    motion_frame first = {0}, second = {0}, empty = {0};
    knvr_store *store = NULL;
    knvr_pulse peaks[3];

    init_run(&run);
    CHECK(knvr_store_open(&store, ":memory:"));
    pulse_writer writer = {.store = store};
    atomic_init(&group.count, 0u);
    CHECK(attach_input(&group, &run));
    CHECK(!attach_input(&group, &run));
    CHECK(run.input == &input && atomic_load(&group.count) == 1u);
    motion_count = 1;
    pixels[0] = 41;
    capture_input(&input);
    take_input(&input, &first, .6f);
    CHECK(first.pixels && first.pixels[0] == 41 && first.count == 1);
    CHECK(first.pixels != pixels && first.first == 100 && first.at == 100);
    CHECK(first.boxes[0].x == 20);
    take_input(&input, &empty, .2f);
    CHECK(!empty.pixels);

    pixels[0] = 42;
    capture_input(&input);
    clock_value++;
    pixels[0] = 43;
    capture_input(&input);
    flush_pulses(&run, 1, &writer);
    motion_count = 0;
    pixels[0] = 44;
    capture_input(&input);
    CHECK(first.pixels[0] == 41);
    take_input(&input, &second, .3f);
    CHECK(second.pixels && second.pixels[0] == 43 && second.count == 1);
    CHECK(second.first == 100 && second.at == 101 && second.boxes[0].x == 20);
    capture_input(&input);
    CHECK(second.pixels[0] == 43);
    clock_value++;
    take_input(&input, &first, .8f);
    CHECK(first.pixels[0] == 44 && first.count == 0);
    detach_input(&input);
    CHECK(!run.input);
    stage_pulse(&run, store);
    flush_pulses(&run, 1, &writer);
    CHECK(knvr_store_pulse_series(store, run.name, 100, 103, peaks, 3));
    CHECK(peaks[0].audio == .6f && peaks[1].audio == .3f && peaks[2].audio == .8f);
    knvr_store_close(store);
    return true;
}

int main(void)
{
    int failed = 0;
    const struct { const char *name; bool (*fn)(void); } tests[] = {
        {"shared consumer and event capacity", shared_consumers},
        {"sound refreshes event quiet interval", quiet_interval},
        {"raw scores and per-event policy", sound_policy},
        {"provider failure is distinct from negative detection", provider_failure},
        {"slow image writes and clip scans leave another camera live", image_writes},
        {"frame ownership, brief motion and audio across capture turns", capture_turns}
    };
    for (size_t i = 0; i < sizeof(tests)/sizeof(tests[0]); ++i) {
        bool ok = tests[i].fn();
        printf("%s %s\n", ok ? "ok" : "FAIL", tests[i].name);
        if (!ok) ++failed;
    }
    return failed ? 1 : 0;
}

/*
 * Segment retention, which is the part that deletes footage.
 *
 * Worth its own test for one reason: until now nothing pruned segments at
 * all.  They are written by a separate ffmpeg without telling the store,
 * so no media row referred to them and no rule reached them - a camera on
 * `continuous` filled the disk while `prune` reported success.  A rule
 * that deletes video needs to be shown deleting the right video and, more
 * importantly, not the wrong one.
 *
 * The cut fixtures exercise the recorder's choice of packets and its
 * handling of gaps, restarts and partial files.
 */

#include "knvr_clip.h"
#include "knvr_clip_worker.h"
#include "knvr_paths.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <fcntl.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#include <utime.h>

#define CHECK(condition)                                                      \
    do {                                                                      \
        if (!(condition)) {                                                   \
            (void)fprintf(stderr, "%s:%d: check failed: %s\n",                \
                          __FILE__, __LINE__, #condition);                    \
            return false;                                                     \
        }                                                                     \
    } while (false)

#define HOUR 3600
#define DAY (24 * HOUR)

static const int64_t NOW = 1760000000;
static const char *CONFIG = "build/test-clip-cameras.db";

/*
 * The tests below speak of segments by label ("old", "recent"); on disk
 * each is an old-style recording named for the minute that ends at `at`,
 * since only names the recorder writes are segments at all.
 */
static struct {
    char camera[32];
    char label[32];
    char name[64];
} labels[32];

static const char *named(const char *camera, const char *label, int64_t at,
                         bool create)
{
    size_t free_slot = sizeof(labels) / sizeof(labels[0]);

    if (label[0] >= '0' && label[0] <= '9') {
        return label;
    }
    for (size_t i = 0u; i < sizeof(labels) / sizeof(labels[0]); i++) {
        if (labels[i].camera[0] == '\0') {
            if (free_slot == sizeof(labels) / sizeof(labels[0])) free_slot = i;
            continue;
        }
        if (strcmp(labels[i].camera, camera) == 0 && strcmp(labels[i].label, label) == 0) {
            if (!create) return labels[i].name;
            free_slot = i;
            break;
        }
    }
    if (!create || free_slot == sizeof(labels) / sizeof(labels[0])) {
        return label;
    }
    time_t start = (time_t)(at - 60);
    struct tm local;

    (void)localtime_r(&start, &local);
    (void)snprintf(labels[free_slot].camera, sizeof(labels[free_slot].camera), "%s", camera);
    (void)snprintf(labels[free_slot].label, sizeof(labels[free_slot].label), "%s", label);
    (void)strftime(labels[free_slot].name, sizeof(labels[free_slot].name),
                   "%Y-%m-%d_%H.%M.%S.mkv", &local);
    return labels[free_slot].name;
}

/* A segment on disk, with the mtime the sweep reads as its end. */
static bool segment(const char *camera, const char *label, int64_t at)
{
    const char *name = named(camera, label, at, true);
    char segments[KNVR_PATH_MAX];
    char directory[KNVR_PATH_MAX];
    char path[KNVR_PATH_MAX];
    struct utimbuf when;
    FILE *file;

    if (!knvr_paths_subdir(segments, sizeof(segments), "segments")) {
        return false;
    }
    if (snprintf(directory, sizeof(directory), "%s/%s", segments, camera) < 0) {
        return false;
    }
    (void)mkdir(directory, 0700);
    if (snprintf(path, sizeof(path), "%s/%s", directory, name) < 0) {
        return false;
    }
    file = fopen(path, "wb");
    if (file == NULL) {
        return false;
    }
    (void)fputs("xxxxxxxxxx", file);
    if (fclose(file) != 0) {
        return false;
    }
    when.actime = (time_t)at;
    when.modtime = (time_t)at;
    return utime(path, &when) == 0;
}

static bool exists(const char *camera, const char *label)
{
    const char *name = named(camera, label, 0, false);
    char segments[KNVR_PATH_MAX];
    char path[KNVR_PATH_MAX];
    struct stat info;

    if (!knvr_paths_subdir(segments, sizeof(segments), "segments")) {
        return false;
    }
    if (snprintf(path, sizeof(path), "%s/%s/%s", segments, camera, name) < 0) {
        return false;
    }
    return stat(path, &info) == 0;
}

static bool camera(knvr_config *config, const char *name,
                   knvr_record_mode record, int retain_days)
{
    knvr_camera policy;

    if (!knvr_config_add(config, name) ||
        !knvr_config_get(config, name, &policy)) {
        return false;
    }
    policy.record = record;
    policy.retain_days = retain_days;
    return knvr_config_put(config, &policy);
}

/*
 * A `clips` camera keeps segments for hours, not days: the clips are its
 * archive, and holding both is paying for continuous twice.
 */
static bool test_clips_keeps_segments_only_long_enough_to_cut(void)
{
    knvr_config *config = NULL;
    knvr_prune_result result;

    (void)remove(CONFIG);
    CHECK(knvr_config_open(&config, CONFIG));
    CHECK(camera(config, "clipcam", KNVR_RECORD_CLIPS, 30));

    CHECK(segment("clipcam", "now.mkv", NOW - 60));
    CHECK(segment("clipcam", "recent.mkv", NOW - HOUR));
    CHECK(segment("clipcam", "old.mkv", NOW - 6 * HOUR));

    (void)memset(&result, 0, sizeof(result));
    CHECK(knvr_clip_prune_segments(config, NOW, false, &result));
    CHECK(exists("clipcam", "now.mkv"));
    /* Inside the window, because a cut that failed gets another chance. */
    CHECK(exists("clipcam", "recent.mkv"));
    CHECK(!exists("clipcam", "old.mkv"));
    CHECK(result.media_removed == 1u);
    CHECK(result.bytes_freed == 10u);

    /* retain_days is 30 and must NOT hold the segments: it is the clips'
     * retention, and confusing the two is how this mode becomes
     * continuous with extra steps. */
    knvr_config_close(config);
    return true;
}

/* A `continuous` camera's segments ARE the archive, so its days apply. */
static bool test_continuous_keeps_segments_for_its_days(void)
{
    knvr_config *config = NULL;
    knvr_prune_result result;

    (void)remove(CONFIG);
    CHECK(knvr_config_open(&config, CONFIG));
    CHECK(camera(config, "allcam", KNVR_RECORD_CONTINUOUS, 7));

    CHECK(segment("allcam", "yesterday.mkv", NOW - DAY));
    CHECK(segment("allcam", "lastweek.mkv", NOW - 9 * DAY));

    (void)memset(&result, 0, sizeof(result));
    CHECK(knvr_clip_prune_segments(config, NOW, false, &result));
    CHECK(exists("allcam", "yesterday.mkv"));
    CHECK(!exists("allcam", "lastweek.mkv"));
    CHECK(result.media_removed == 1u);
    knvr_config_close(config);
    return true;
}

/* video_days keeps a clips camera's full video for that long, while
 * its clips keep retain_days. */
static bool test_clips_with_video_days_keeps_the_full_video(void)
{
    knvr_config *config = NULL;
    knvr_prune_result result;
    knvr_camera policy;

    (void)remove(CONFIG);
    CHECK(knvr_config_open(&config, CONFIG));
    CHECK(camera(config, "bothcam", KNVR_RECORD_CLIPS, 90));
    CHECK(knvr_config_get(config, "bothcam", &policy));
    policy.video_days = 4;
    CHECK(knvr_config_put(config, &policy));

    CHECK(segment("bothcam", "threedays.mkv", NOW - 3 * DAY));
    CHECK(segment("bothcam", "fivedays.mkv", NOW - 5 * DAY));

    (void)memset(&result, 0, sizeof(result));
    CHECK(knvr_clip_prune_segments(config, NOW, false, &result));
    CHECK(exists("bothcam", "threedays.mkv"));
    CHECK(!exists("bothcam", "fivedays.mkv"));
    CHECK(result.media_removed == 1u);
    knvr_config_close(config);
    return true;
}

/*
 * Two ways to be left alone, and both matter.
 *
 * A camera with no age rule is one whose retention nobody set, and
 * deleting its footage on a default it never chose is the one mistake a
 * recorder must not make.  A camera not recording video has segments only
 * from a mode it used to be in, and removing them because a setting
 * changed is not this function's decision either.
 */
static bool test_what_is_left_alone(void)
{
    knvr_config *config = NULL;
    knvr_prune_result result;

    (void)remove(CONFIG);
    CHECK(knvr_config_open(&config, CONFIG));
    CHECK(camera(config, "nodays", KNVR_RECORD_CONTINUOUS, 0));
    CHECK(camera(config, "stillscam", KNVR_RECORD_STILLS, 1));

    CHECK(segment("nodays", "ancient.mkv", NOW - 400 * DAY));
    CHECK(segment("stillscam", "leftover.mkv", NOW - 400 * DAY));

    (void)memset(&result, 0, sizeof(result));
    CHECK(knvr_clip_prune_segments(config, NOW, false, &result));
    CHECK(exists("nodays", "ancient.mkv"));
    CHECK(exists("stillscam", "leftover.mkv"));
    CHECK(result.media_removed == 0u);
    knvr_config_close(config);
    return true;
}

/* The first question about a delete is always "what exactly". */
static bool test_a_dry_run_removes_nothing(void)
{
    knvr_config *config = NULL;
    knvr_prune_result result;

    (void)remove(CONFIG);
    CHECK(knvr_config_open(&config, CONFIG));
    CHECK(camera(config, "drycam", KNVR_RECORD_CONTINUOUS, 1));
    CHECK(segment("drycam", "old.mkv", NOW - 30 * DAY));

    (void)memset(&result, 0, sizeof(result));
    CHECK(knvr_clip_prune_segments(config, NOW, true, &result));
    CHECK(exists("drycam", "old.mkv"));
    CHECK(result.media_removed == 1u);
    CHECK(result.bytes_freed == 10u);
    knvr_config_close(config);
    return true;
}

static bool test_activity_retention(void)
{
    knvr_config *config = NULL;
    knvr_store *store = NULL;
    knvr_camera policy;
    knvr_detection object = {.label = "dog", .active = true};
    knvr_prune_result result = {0};
    int64_t start = NOW - HOUR;
    char names[6][32];

    CHECK(knvr_config_open(&config, ":memory:"));
    CHECK(knvr_store_open(&store, ":memory:"));
    CHECK(camera(config, "front", KNVR_RECORD_MOTION, 0));
    for (int i = 0; i < 6; i++) {
        time_t at = (time_t)(start + i * 60);
        CHECK(strftime(names[i], sizeof(names[i]), "%Y-%m-%d_%H.%M.%S.mkv", localtime(&at)));
        CHECK(segment("front", names[i], at + 59));
    }
    CHECK(knvr_store_event_open(store, "front", KNVR_TRIGGER_SOUND, start + 65, &object.event));
    CHECK(knvr_store_event_close(store, object.event, start + 116));
    object.at = start + 66;
    CHECK(knvr_store_add_detection(store, &object));
    CHECK(knvr_store_motion_sample(store, "front", start + 215, 0.1f, 0, true));
    CHECK(knvr_store_motion_sample(store, "front", start + 275, 0.1f, 0, false));
    CHECK(knvr_store_motion_sample(store, "yard", start + 335, 0.1f, 0, true));
    CHECK(knvr_clip_prune_segments_with_store(config, store, NOW, true, &result));
    CHECK(result.media_removed == 2 && exists("front", names[4]));
    CHECK(knvr_clip_prune_segments_with_store(config, store, NOW, false, NULL));
    CHECK(exists("front", names[0]) && exists("front", names[1]) && exists("front", names[2]));
    CHECK(exists("front", names[3]) && !exists("front", names[4]) && !exists("front", names[5]));

    CHECK(knvr_config_get(config, "front", &policy));
    CHECK(knvr_camera_set(&policy, "retain_mode=active_objects", NULL));
    CHECK(knvr_config_put(config, &policy));
    object.at = start + 155;
    object.active = false;
    CHECK(knvr_store_add_detection(store, &object));
    CHECK(knvr_clip_prune_segments_with_store(config, store, NOW, false, NULL));
    CHECK(exists("front", names[0]) && exists("front", names[1]) && !exists("front", names[2]));
    knvr_config_close(config);
    knvr_store_close(store);
    return true;
}

static bool test_motion_requires_evidence(void)
{
    knvr_config *config = NULL;
    knvr_store *store = NULL;
    knvr_prune_result preview = {0}, removed = {0};
    const int64_t start = NOW - HOUR;
    int64_t event;
    char names[4][32];

    CHECK(knvr_config_open(&config, ":memory:"));
    CHECK(knvr_store_open(&store, ":memory:"));
    CHECK(camera(config, "porch", KNVR_RECORD_MOTION, 1));
    for (int i = 0; i < 4; i++) {
        time_t at = (time_t)(start + i * 60);
        CHECK(strftime(names[i], sizeof(names[i]), "%Y-%m-%d_%H.%M.%S.mkv", localtime(&at)));
        CHECK(segment("porch", names[i], at + 59));
    }
    /* Missing readings between quiet seconds, or a full minute without
     * readings, do not qualify. Keep the motion and the event between them. */
    for (int i = 0; i <= 245; i++) {
        if (i == 30 || (i >= 180 && i < 240)) continue;
        CHECK(knvr_store_motion_sample(store, "porch", start + i, 0.1f, 0, i == 90));
    }
    CHECK(knvr_store_event_open(store, "porch", KNVR_TRIGGER_MOTION, start + 145, &event));
    CHECK(knvr_store_event_close(store, event, start + 150));
    CHECK(knvr_clip_prune_segments_with_store(config, store, NOW, true, &preview));
    CHECK(preview.media_removed == 2 && preview.bytes_freed == 20);
    for (int i = 0; i < 4; i++) CHECK(exists("porch", names[i]));
    CHECK(knvr_clip_prune_segments_with_store(config, store, NOW, false, &removed));
    CHECK(removed.media_removed == 2 && removed.bytes_freed == 20);
    CHECK(!exists("porch", names[0]) && !exists("porch", names[3]));
    CHECK(exists("porch", names[1]) && exists("porch", names[2]));
    knvr_config_close(config);
    knvr_store_close(store);
    return true;
}

static bool test_segment_names(void)
{
    char path[KNVR_PATH_MAX];
    const char *dir = "build/test-clip-home/segments/cam1/2020-01-01_00.00.30.mkv";
    knvr_event event = {.camera = "cam1", .ended = 1577836802};
    CHECK(setenv("TZ", "UTC0", 1) == 0);
    tzset();
    CHECK(segment("cam1", "2020-01-01_00.00.00.mkv", NOW));
    /* The coverage lookup verifies packet times in its chosen candidate. */
    CHECK(system("ffmpeg -nostdin -loglevel error -y -f lavfi "
                 "-i color=size=16x16:rate=1:duration=30 -c:v ffv1 "
                 "build/test-clip-home/segments/cam1/2020-01-01_00.00.00.mkv") == 0);
    CHECK(segment("cam1", "2020-01-01_00.00.15.notes", NOW));
    (void)rmdir(dir);
    CHECK(mkdir(dir, 0700) == 0);
    CHECK(knvr_clip_segment_covering("cam1", event.ended + 20, path, sizeof(path)));
    CHECK(strcmp(strrchr(path, '/'), "/2020-01-01_00.00.00.mkv") == 0);
    CHECK(!knvr_clip_ready(&event, event.ended + 20, 90));
    CHECK(rmdir(dir) == 0);
    return true;
}

/* An index file, as the recorder writes one. */
static bool index_file(const char *camera, const char *session, const char *records)
{
    char segments[KNVR_PATH_MAX];
    char path[KNVR_PATH_MAX];
    FILE *file;

    if (!knvr_paths_subdir(segments, sizeof(segments), "segments") ||
        snprintf(path, sizeof(path), "%s/%s/.%s.kseg", segments, camera, session) < 0) {
        return false;
    }
    file = fopen(path, "w");
    if (file == NULL) {
        return false;
    }
    (void)fprintf(file, "kilix-segments 1 %s\n%s", session, records);
    return fclose(file) == 0;
}

/*
 * Numbered segments: three that rotated inside one second, and a restart
 * at the same clock reading.  None of the names says when; the index does.
 * Footage from before sessions is found beside them by its name.
 */
static bool test_segment_identities(void)
{
    const int64_t t = 1577836800;   /* 2020-01-01 00:00:00 UTC */
    const char *a = "20200101T000100Z-0000000a";
    const char *b = "20200101T000100Z-0000000b";
    char records[512], path[KNVR_PATH_MAX], directory[KNVR_PATH_MAX];
    char name[96];
    int64_t start = 0;
    size_t count = 0u;
    krtsp_segment *all;

    CHECK(setenv("TZ", "UTC0", 1) == 0);
    tzset();
    CHECK(segment("idcam", "2020-01-01_00.00.00.mkv", t + 30));
    CHECK(system("ffmpeg -nostdin -loglevel error -y -f lavfi "
                 "-i color=size=16x16:rate=1:duration=30 -c:v ffv1 "
                 "build/test-clip-home/segments/idcam/2020-01-01_00.00.00.mkv") == 0);
    struct utimbuf written = {(time_t)t + 30, (time_t)t + 30};
    CHECK(utime("build/test-clip-home/segments/idcam/2020-01-01_00.00.00.mkv",
                &written) == 0);
    for (int n = 0; n < 3; n++) {
        (void)snprintf(name, sizeof(name), "%s-%06d.mkv", a, n);
        CHECK(segment("idcam", name, t + 61));
    }
    (void)snprintf(name, sizeof(name), "%s-000000.mkv", b);
    CHECK(segment("idcam", name, t + 130));
    CHECK(system("ffmpeg -nostdin -loglevel error -y -f lavfi "
                 "-i color=size=16x16:rate=1:duration=30 -c:v ffv1 "
                 "build/test-clip-home/segments/idcam/20200101T000100Z-0000000a-000002.mkv") == 0);
    (void)snprintf(records, sizeof(records),
                   "done 0 %lld %lld\ndone 1 %lld %lld\ndone 2 %lld %lld\n",
                   (long long)(t + 60) * 1000000000LL,
                   (long long)(t + 60) * 1000000000LL + 300000000LL,
                   (long long)(t + 60) * 1000000000LL + 300000000LL,
                   (long long)(t + 60) * 1000000000LL + 600000000LL,
                   (long long)(t + 60) * 1000000000LL + 600000000LL,
                   (long long)(t + 90) * 1000000000LL);
    CHECK(index_file("idcam", a, records));
    (void)snprintf(records, sizeof(records), "done 0 %lld %lld\n",
                   (long long)(t + 100) * 1000000000LL,
                   (long long)(t + 130) * 1000000000LL);
    CHECK(index_file("idcam", b, records));

    all = knvr_clip_segments("idcam", directory, sizeof(directory), &count);
    CHECK(all != NULL && count == 5u);
    CHECK(strcmp(all[0].name, "2020-01-01_00.00.00.mkv") == 0 && all[0].start == t);
    for (int n = 0; n < 3; n++) {
        (void)snprintf(name, sizeof(name), "%s-%06d.mkv", a, n);
        CHECK(strcmp(all[1 + n].name, name) == 0 && all[1 + n].start == t + 60);
    }
    CHECK(strncmp(all[4].name, b, strlen(b)) == 0 && all[4].start == t + 100);
    for (size_t i = 0u; i < count; i++) {
        CHECK(all[i].finalized);
    }
    free(all);

    CHECK(knvr_clip_segment_at("idcam", t + 75, path, sizeof(path), &start));
    CHECK(strcmp(strrchr(path, '/') + 1, "20200101T000100Z-0000000a-000002.mkv") == 0);
    CHECK(start == t + 60);
    CHECK(knvr_clip_segment_at("idcam", t + 10, path, sizeof(path), &start));
    CHECK(strcmp(strrchr(path, '/'), "/2020-01-01_00.00.00.mkv") == 0 && start == t);
    knvr_event event = {.camera = "idcam", .started = t + 70, .ended = t + 75};
    CHECK(knvr_clip_ready(&event, t + 76, 90));
    return true;
}

static bool hold_index(const char *camera, const char *session, int *fd)
{
    char segments[KNVR_PATH_MAX];
    char path[KNVR_PATH_MAX];

    if (!knvr_paths_subdir(segments, sizeof(segments), "segments") ||
        snprintf(path, sizeof(path), "%s/%s/.%s.kseg", segments, camera, session) < 0) {
        return false;
    }
    *fd = open(path, O_RDWR | O_CLOEXEC);
    return *fd >= 0 && flock(*fd, LOCK_EX | LOCK_NB) == 0;
}

/*
 * Retention takes only what a recorder has finished.  Two recorders write
 * into one camera's directory with the clock stepped back far past the
 * horizon, so by every time they carry their footage is ancient; still,
 * the segment each is writing survives the age rule and is never offered
 * to the size cap.  Once they stop, everything goes.
 */
static bool test_retention_spares_live_segments(void)
{
    const int64_t t = NOW - 400 * DAY;
    const char *first = "20200101T000100Z-00000011";
    const char *second = "20200101T000100Z-00000012";
    const char *ended = "20191231T000000Z-0000000d";
    knvr_config *config = NULL;
    knvr_camera policy;
    knvr_prune_result result;
    knvr_size_files files;
    knvr_size_file *listed = NULL;
    size_t listed_count = 0u;
    char records[256], name[96];
    int lease[2] = {-1, -1};

    (void)remove(CONFIG);
    CHECK(knvr_config_open(&config, CONFIG));
    CHECK(camera(config, "livecam", KNVR_RECORD_CONTINUOUS, 0));
    for (int n = 0; n < 2; n++) {
        (void)snprintf(name, sizeof(name), "%s-%06d.mkv", first, n);
        CHECK(segment("livecam", name, t + 90));
    }
    (void)snprintf(records, sizeof(records), "done 0 %lld %lld\nopen 1 %lld\n",
                   (long long)t * 1000000000LL, (long long)(t + 60) * 1000000000LL,
                   (long long)(t + 60) * 1000000000LL);
    CHECK(index_file("livecam", first, records));
    (void)snprintf(name, sizeof(name), "%s-000000.mkv", second);
    CHECK(segment("livecam", name, t + 90));
    (void)snprintf(records, sizeof(records), "open 0 %lld\n",
                   (long long)(t + 30) * 1000000000LL);
    CHECK(index_file("livecam", second, records));
    (void)snprintf(name, sizeof(name), "%s-000000.mkv", ended);
    CHECK(segment("livecam", name, t - 40));
    (void)snprintf(records, sizeof(records), "done 0 %lld %lld\n",
                   (long long)(t - 100) * 1000000000LL, (long long)(t - 40) * 1000000000LL);
    CHECK(index_file("livecam", ended, records));
    CHECK(hold_index("livecam", first, &lease[0]));
    CHECK(hold_index("livecam", second, &lease[1]));

    /* The cap's candidates: the finished two, oldest first; neither live one. */
    CHECK(knvr_clip_segment_files(config, NOW, &files));
    CHECK(files.list(files.context, &listed, &listed_count));
    CHECK(listed_count == 2u);
    CHECK(strstr(listed[0].path, ended) != NULL && listed[0].at == t - 100);
    CHECK(strstr(listed[1].path, first) != NULL && strstr(listed[1].path, "-000000.mkv"));
    free(listed);
    knvr_clip_segment_files_free(&files);

    /* The age rule, a day of history: the same two and nothing else. */
    CHECK(knvr_config_get(config, "livecam", &policy));
    policy.retain_days = 1;
    CHECK(knvr_config_put(config, &policy));
    (void)memset(&result, 0, sizeof(result));
    CHECK(knvr_clip_prune_segments(config, NOW, false, &result));
    CHECK(result.media_removed == 2u);
    (void)snprintf(name, sizeof(name), "%s-000001.mkv", first);
    CHECK(exists("livecam", name));
    (void)snprintf(name, sizeof(name), "%s-000000.mkv", second);
    CHECK(exists("livecam", name));
    (void)snprintf(name, sizeof(name), "%s-000000.mkv", first);
    CHECK(!exists("livecam", name));
    (void)snprintf(name, sizeof(name), ".%s.kseg", ended);
    CHECK(!exists("livecam", name));

    /* The recorders stop: now their last segments are finished too. */
    close(lease[0]);
    close(lease[1]);
    (void)memset(&result, 0, sizeof(result));
    CHECK(knvr_clip_prune_segments(config, NOW, false, &result));
    CHECK(result.media_removed == 2u);
    size_t left = 0u;
    char directory[KNVR_PATH_MAX];
    krtsp_segment *all = knvr_clip_segments("livecam", directory, sizeof(directory), &left);
    CHECK(all != NULL && left == 0u);
    free(all);
    knvr_config_close(config);
    return true;
}

/*
 * Segments shaped like the camera whose cuts failed ~10 times an hour:
 * H.264 at 15 fps with a keyframe every 40 frames (2.67 s), cut by the
 * recorder's segment muxer at the first keyframe past each minute, so the
 * files hold 61.33 s and 58.67 s of media.  Their index starts are wall-clock
 * nanoseconds, a fraction past the second, and the wall interval runs a
 * couple of milliseconds longer than the media - the camera's clock is
 * not the recorder's.  Segments of one session are contiguous however
 * their times round, so an event across a boundary must be cut.
 */
static const int64_t SHAPE_BASE = 1577840400;   /* 2020-01-01 01:00:00 UTC */

static bool shaped_segments(const char *camera, const char *session)
{
    char segments[KNVR_PATH_MAX], command[4 * KNVR_PATH_MAX + 512], records[512];
    const int64_t s0 = SHAPE_BASE * 1000000000LL + 500000000LL;
    const int64_t s1 = s0 + 61333333333LL + 2000000LL;
    const int64_t s2 = s1 + 58666666667LL + 2000000LL;

    if (!knvr_paths_subdir(segments, sizeof(segments), "segments")) return false;
    int length = snprintf(command, sizeof(command),
                   "rm -rf '%s/%s' && mkdir -p '%s/%s' && "
                   "ffmpeg -nostdin -loglevel error -y -f lavfi "
                   "-i testsrc2=size=160x90:rate=15:duration=150 -c:v libx264 "
                   "-profile:v high -preset ultrafast -g 40 -keyint_min 40 -sc_threshold 0 "
                   "-f segment -segment_time 60 -avoid_negative_ts make_zero "
                   "-reset_timestamps 1 '%s/%s/%s-%%06d.mkv'",
                   segments, camera, segments, camera, segments, camera, session);
    if (length < 0 || (size_t)length >= sizeof(command) || system(command) != 0) return false;
    (void)snprintf(records, sizeof(records),
                   "done 0 %lld %lld\ndone 1 %lld %lld\ndone 2 %lld %lld\n",
                   (long long)s0, (long long)s1, (long long)s1, (long long)s2,
                   (long long)s2, (long long)(s2 + 30000000000LL));
    return index_file(camera, session, records);
}

static bool cut(const knvr_event *event, char *path, size_t size)
{
    int status = 0;
    pid_t child = knvr_clip_start(event, path, size);
    struct stat info;

    if (child <= 0 || waitpid(child, &status, 0) != child) return false;
    return WIFEXITED(status) && WEXITSTATUS(status) == 0 && stat(path, &info) == 0 &&
           info.st_size > 0;
}

static bool test_cut_across_segments_of_one_session(void)
{
    const char *session = "20200101T010000Z-00000021";
    char path[KNVR_PATH_MAX];
    /* Across the second boundary (s2 = base+120.50), with pre-roll from
     * base+90: floor(s1) + 58.67 = base+119.67 < floor(s2) = base+120,
     * which read as a gap. */
    knvr_event event = {.id = 41, .camera = "shapecam", .started = SHAPE_BASE + 100,
                        .ended = SHAPE_BASE + 130};

    CHECK(setenv("TZ", "UTC0", 1) == 0);
    tzset();
    CHECK(shaped_segments("shapecam", session));
    CHECK(cut(&event, path, sizeof(path)));
    (void)unlink(path);
    /* And across the first (s1 = base+61.84). */
    event.id = 42;
    event.started = SHAPE_BASE + 55;
    event.ended = SHAPE_BASE + 70;
    CHECK(cut(&event, path, sizeof(path)));
    (void)unlink(path);

    /* A restart is a real hole: the next session begins eight seconds
     * after the last one's footage ends, and that is still refused. */
    char segments[KNVR_PATH_MAX], command[4 * KNVR_PATH_MAX + 256], records[256];
    const char *later = "20200101T010109Z-00000022";
    const int64_t s0 = SHAPE_BASE * 1000000000LL + 500000000LL;
    const int64_t restart = s0 + 61333333333LL + 8000000000LL;
    CHECK(knvr_paths_subdir(segments, sizeof(segments), "segments"));
    int length = snprintf(command, sizeof(command),
                          "rm -rf '%s/gapcam' && mkdir '%s/gapcam' && "
                          "cp '%s/shapecam/%s-000000.mkv' '%s/gapcam/' && "
                          "cp '%s/shapecam/%s-000001.mkv' '%s/gapcam/%s-000000.mkv'",
                          segments, segments, segments, session, segments, segments,
                          session, segments, later);
    CHECK(length > 0 && (size_t)length < sizeof(command) && system(command) == 0);
    (void)snprintf(records, sizeof(records), "done 0 %lld %lld\n", (long long)s0,
                   (long long)(s0 + 61335333333LL));
    CHECK(index_file("gapcam", session, records));
    (void)snprintf(records, sizeof(records), "done 0 %lld %lld\n", (long long)restart,
                   (long long)(restart + 58668666667LL));
    CHECK(index_file("gapcam", later, records));
    knvr_event across = {.id = 43, .camera = "gapcam", .started = SHAPE_BASE + 55,
                         .ended = SHAPE_BASE + 75};
    CHECK(!cut(&across, path, sizeof(path)));
    /* The log says why: where the hole is and how long. */
    pid_t child = knvr_clip_start(&across, path, sizeof(path));
    bool ok = true;
    CHECK(child > 0);
    while (!knvr_clip_finish(NULL, child, across.id, path, &ok)) (void)usleep(20000);
    CHECK(!ok);
    CHECK(strcmp(knvr_clip_error(), "footage is missing from 2020-01-01 01:01:01 to "
                                    "2020-01-01 01:01:09 (8.0 s), inside the event") == 0);
    /* Footage that stops before the event does. */
    across.started = SHAPE_BASE + 20;
    across.ended = SHAPE_BASE + 66;
    (void)snprintf(command, sizeof(command), "rm '%s/gapcam/%s-000000.mkv' '%s/gapcam/.%s.kseg'",
                   segments, later, segments, later);
    CHECK(system(command) == 0);
    child = knvr_clip_start(&across, path, sizeof(path));
    CHECK(child > 0);
    while (!knvr_clip_finish(NULL, child, across.id, path, &ok)) (void)usleep(20000);
    CHECK(!ok && strcmp(knvr_clip_error(), "footage ends at 2020-01-01 01:01:01, "
                                           "4.2 s before the event does") == 0);
    /* Only automatic recording can preserve the usable prefix. */
    knvr_store *store = NULL;
    knvr_media media[2];
    size_t count = 0;
    CHECK(knvr_store_open(&store, ":memory:"));
    CHECK(knvr_store_event_open(store, across.camera, KNVR_TRIGGER_SOUND,
                                across.started, &across.id));
    CHECK(knvr_store_event_close(store, across.id, across.ended));
    /* A hung child must be reaped before the next automatic cut. */
    CHECK(system("printf '#!/bin/sh\nexec sleep 60\n' > build/hung-worker && "
                 "chmod +x build/hung-worker") == 0);
    knvr_clip_worker_setup("build/hung-worker", 1);
    child = knvr_clip_record_start(&across, path, sizeof(path));
    CHECK(child > 0);
    int polls = 0;
    while (!knvr_clip_finish(store, child, across.id, path, &ok)) {
        CHECK(++polls < 250);
        usleep(20000);
    }
    CHECK(!ok && strstr(knvr_clip_error(), "timed out"));
    knvr_clip_worker_setup(getenv("KNVR_TEST_COMMAND"), 60);
    child = knvr_clip_record_start(&across, path, sizeof(path));
    CHECK(child > 0);
    while (!knvr_clip_finish(store, child, across.id, path, &ok)) (void)usleep(20000);
    CHECK(ok && knvr_store_media(store, across.id, media, 2, &count));
    CHECK(count == 1 && strcmp(media[0].kind, "partial") == 0);
    CHECK(strstr(media[0].path, ".partial.mkv") && access(media[0].path, R_OK) == 0);
    CHECK(unlink(media[0].path) == 0);
    across.started = SHAPE_BASE + 63;
    child = knvr_clip_record_start(&across, path, sizeof(path));
    CHECK(child > 0);
    while (!knvr_clip_finish(store, child, across.id, path, &ok)) (void)usleep(20000);
    CHECK(!ok && strstr(knvr_clip_error(), "footage ends at"));
    knvr_store_close(store);
    /* FFmpeg's own first complaint, with its status. */
    const char *real_path = getenv("PATH");
    char fake_path[KNVR_PATH_MAX + 4096];
    CHECK(system("mkdir -p build/fake-ffmpeg && printf '#!/bin/sh\\necho \"[matroska @ 0x1] "
                 "No space left on device\" >&2\\necho \"Conversion failed!\" >&2\\nexit 187\\n' "
                 "> build/fake-ffmpeg/ffmpeg && chmod +x build/fake-ffmpeg/ffmpeg") == 0);
    (void)snprintf(fake_path, sizeof(fake_path), "build/fake-ffmpeg:%s", real_path);
    char *saved = strdup(real_path);
    CHECK(saved != NULL && setenv("PATH", fake_path, 1) == 0);
    across.started = SHAPE_BASE + 20;
    across.ended = SHAPE_BASE + 40;
    child = knvr_clip_start(&across, path, sizeof(path));
    while (child > 0 && !knvr_clip_finish(NULL, child, across.id, path, &ok)) (void)usleep(20000);
    CHECK(setenv("PATH", saved, 1) == 0);
    free(saved);
    CHECK(child > 0 && !ok);
    CHECK(strcmp(knvr_clip_error(), "ffmpeg exited with status 187: [matroska @ 0x1] "
                                    "No space left on device") == 0);
    /* Nothing at all for the event's start. */
    across.started = SHAPE_BASE - 600;
    across.ended = SHAPE_BASE - 590;
    CHECK(knvr_clip_start(&across, path, sizeof(path)) < 0);
    CHECK(strcmp(knvr_clip_error(), "no retained segment holds the event's start") == 0);
    return true;
}

/* A camera can resume in the same file. Pictures after the cut and an
 * uninterrupted audio track must not make a short video look complete. */
static bool test_cut_during_video_gap(void)
{
    const char *session = "20200101T010000Z-00000025";
    char dir[KNVR_PATH_MAX], cmd[3 * KNVR_PATH_MAX + 512], records[160];
    char path[KNVR_PATH_MAX];
    const int64_t base = SHAPE_BASE * 1000000000LL;
    CHECK(knvr_paths_subdir(dir, sizeof(dir), "segments"));
    int length = snprintf(cmd, sizeof(cmd),
        "mkdir -p '%s/pausecam' && ffmpeg -nostdin -v error -y "
        "-f lavfi -i testsrc2=s=160x90:r=10:d=21 -f lavfi -i anullsrc=d=21 "
        "-vf 'select=lt(n\\,30)+gte(n\\,150)' -vsync 0 -c:v libx264 "
        "-preset ultrafast -g 10 -c:a pcm_s16le '%s/pausecam/%s-000000.mkv'",
        dir, dir, session);
    CHECK(length > 0 && (size_t)length < sizeof(cmd) && system(cmd) == 0);
    (void)snprintf(records, sizeof(records), "done 0 %lld %lld\n",
                   (long long)base, (long long)(base + 21000000000LL));
    CHECK(index_file("pausecam", session, records));
    CHECK(knvr_clip_segment_covering("pausecam", SHAPE_BASE + 2, path, sizeof(path)));
    CHECK(!knvr_clip_segment_covering("pausecam", SHAPE_BASE + 14, path, sizeof(path)));
    CHECK(knvr_clip_segment_covering("pausecam", SHAPE_BASE + 15, path, sizeof(path)));
    knvr_event event = {.id = 85, .camera = "pausecam", .started = SHAPE_BASE + 1,
                        .ended = SHAPE_BASE + 8};
    bool ok = false;
    pid_t child = knvr_clip_start(&event, path, sizeof(path));
    CHECK(child > 0);
    while (!knvr_clip_finish(NULL, child, event.id, path, &ok)) usleep(20000);
    CHECK(!ok && strstr(knvr_clip_error(), "5.0 s before the event does"));
    knvr_store *store = NULL;
    knvr_media media[2];
    size_t count = 0;
    CHECK(knvr_store_open(&store, ":memory:"));
    CHECK(knvr_store_event_open(store, event.camera, KNVR_TRIGGER_SOUND,
                                event.started, &event.id));
    CHECK(knvr_store_event_close(store, event.id, event.ended));
    child = knvr_clip_record_start(&event, path, sizeof(path));
    CHECK(child > 0);
    while (!knvr_clip_finish(store, child, event.id, path, &ok)) usleep(20000);
    CHECK(ok && knvr_store_media(store, event.id, media, 2, &count));
    CHECK(count == 1 && !strcmp(media[0].kind, "partial"));
    CHECK(strstr(media[0].path, ".partial.mkv") && access(path, F_OK) < 0);
    CHECK(unlink(media[0].path) == 0);

    /* The packet exactly at the exclusive end cannot rescue pre-roll. */
    event.started = SHAPE_BASE + 5;
    event.ended = SHAPE_BASE + 15;
    child = knvr_clip_record_start(&event, path, sizeof(path));
    CHECK(child > 0);
    while (!knvr_clip_finish(store, child, event.id, path, &ok)) usleep(20000);
    CHECK(!ok && strstr(knvr_clip_error(), "footage ends at"));
    knvr_store_close(store);
    /* A gap confined to the pre-roll leaves the event intact. */
    event.started = SHAPE_BASE + 16;
    event.ended = SHAPE_BASE + 20;
    CHECK(cut(&event, path, sizeof(path)));
    CHECK(unlink(path) == 0);

    /* The one-second join tolerance cannot turn pre-roll into an event. */
    event.started = SHAPE_BASE + 3;
    event.ended = SHAPE_BASE + 4;
    CHECK(!cut(&event, path, sizeof(path)));

    /* The last picture starts 28 microseconds before the requested end.
     * Rounding the outpoint to milliseconds used to drop that packet. */
    (void)snprintf(records, sizeof(records), "done 0 %lld %lld\n",
                   (long long)(base + 999972000), (long long)(base + 21999972000LL));
    CHECK(index_file("pausecam", session, records));
    event.started = SHAPE_BASE + 1;
    event.ended = SHAPE_BASE + 3;
    CHECK(cut(&event, path, sizeof(path)));
    length = snprintf(cmd, sizeof(cmd),
        "ffprobe -v error -count_packets -select_streams v:0 -show_entries "
        "stream=nb_read_packets -of csv=p=0 '%s'", path);
    CHECK(length > 0 && (size_t)length < sizeof(cmd));
    FILE *probe = popen(cmd, "r");
    CHECK(probe != NULL);
    int packets = 0;
    int parsed = fscanf(probe, "%d", &packets);
    CHECK(pclose(probe) == 0 && parsed == 1 && packets == 21);
    CHECK(unlink(path) == 0);
    return true;
}

/* The clip's anchor tag gives the wall time of a reference video packet. */
static bool anchor_of(const char *path, char *out, size_t size)
{
    char command[KNVR_PATH_MAX + 128];
    FILE *probe;
    size_t got;

    if (snprintf(command, sizeof(command), "ffprobe -v error -show_entries "
                 "format_tags=kilix_anchor -of csv=p=0 '%s'", path) <= 0) return false;
    probe = popen(command, "r");
    if (probe == NULL) return false;
    got = fread(out, 1, size - 1u, probe);
    out[got] = '\0';
    return pclose(probe) == 0 && got > 0u;
}

/*
 * Seen right after a recorder restart: an event opened before the new
 * session's first segment existed, in the gap a restart leaves, and its
 * cut failed "footage is missing from 1969-12-31 ... (1796351346.3 s)".
 * The start was set; nothing before the gap reached the clip, and the
 * hole was reported from the zero it began counting at.  The footage the
 * event has is everything from the new session on, so that is the clip.
 */
static bool test_cut_after_a_restart(void)
{
    const char *session = "20200101T010000Z-00000021";
    const char *later = "20200101T010130Z-00000024";
    char segments[KNVR_PATH_MAX], command[4 * KNVR_PATH_MAX + 256], records[256];
    char path[KNVR_PATH_MAX], anchor[128];
    const int64_t s0 = SHAPE_BASE * 1000000000LL + 500000000LL;
    /* The old session's video ends at base+61.83. */
    const struct {
        int64_t restart_ms, started, ended, prior_duration_ns;
        const char *anchor;
    } cases[] = {
        /* Down for longer than the pre-roll: nothing of the old session
         * is within ten seconds of the event. */
        {90250, SHAPE_BASE + 88, SHAPE_BASE + 100, 61335333333LL, "1577840490.250000|SHA256:"},
        /* Back sooner: the old session's tail is in the pre-roll, but the
         * event itself began in the hole. */
        {70250, SHAPE_BASE + 66, SHAPE_BASE + 80, 61335333333LL, "1577840470.250000|SHA256:"},
        /* The old writer buffered more media time than its wall-clock
         * lifetime. Its final write still predates the trigger. */
        {60250, SHAPE_BASE + 59, SHAPE_BASE + 70, 54000000000LL, "1577840460.250000|SHA256:"},
    };

    CHECK(setenv("TZ", "UTC0", 1) == 0);
    tzset();
    CHECK(knvr_paths_subdir(segments, sizeof(segments), "segments"));
    for (size_t i = 0u; i < sizeof(cases) / sizeof(cases[0]); i++) {
        const int64_t restart = s0 - 500000000LL + cases[i].restart_ms * 1000000LL;
        int length = snprintf(command, sizeof(command),
                              "rm -rf '%s/restartcam' && mkdir '%s/restartcam' && "
                              "cp '%s/shapecam/%s-000000.mkv' '%s/restartcam/' && "
                              "cp '%s/shapecam/%s-000001.mkv' '%s/restartcam/%s-000000.mkv'",
                              segments, segments, segments, session, segments, segments,
                              session, segments, later);
        CHECK(length > 0 && (size_t)length < sizeof(command) && system(command) == 0);
        (void)snprintf(records, sizeof(records), "done 0 %lld %lld\n", (long long)s0,
                       (long long)(s0 + cases[i].prior_duration_ns));
        CHECK(index_file("restartcam", session, records));
        (void)snprintf(records, sizeof(records), "done 0 %lld %lld\n", (long long)restart,
                       (long long)(restart + 58668666667LL));
        CHECK(index_file("restartcam", later, records));
        knvr_event event = {.id = 50 + (int64_t)i, .camera = "restartcam",
                            .started = cases[i].started, .ended = cases[i].ended};
        if (!cut(&event, path, sizeof(path))) {
            /* Again, collected, for the reason it gives. */
            pid_t child = knvr_clip_start(&event, path, sizeof(path));
            bool ok = false;
            while (child > 0 && !knvr_clip_finish(NULL, child, event.id, path, &ok))
                (void)usleep(20000);
            (void)fprintf(stderr, "restart case %zu: %s\n", i, knvr_clip_error());
            return false;
        }
        /* It begins with the new session, and says so. */
        CHECK(anchor_of(path, anchor, sizeof(anchor)));
        CHECK(strncmp(anchor, cases[i].anchor, strlen(cases[i].anchor)) == 0);
        (void)unlink(path);
    }
    return true;
}

/* Two interruptions during a single motion event. A regular rotation
 * stays in the first file. Each restart gets its own playback clock. */
static bool test_cut_interrupted_event(void)
{
    const char *sessions[] = {"20200101T010000Z-00000027", "20200101T010008Z-00000028",
                              "20200101T010014Z-00000029"};
    const int starts[] = {0, 8, 14};
    const int packets[] = {60, 30, 20};
    const int64_t base = SHAPE_BASE * 1000000000LL;
    char dir[KNVR_PATH_MAX], cmd[2 * KNVR_PATH_MAX + 320], path[KNVR_PATH_MAX];
    char anchor[128], records[256];
    CHECK(knvr_paths_subdir(dir, sizeof(dir), "segments"));
    int n = snprintf(cmd, sizeof(cmd),
                     "mkdir '%s/parts' && ffmpeg -nostdin -loglevel error -y -f lavfi "
                     "-i testsrc2=size=32x32:rate=10:duration=3 -threads 1 -c:v ffv1 "
                     "-g 1 build/three.mkv", dir);
    CHECK(n > 0 && (size_t)n < sizeof(cmd) && system(cmd) == 0);
    for (int i = 0; i < 3; i++) {
        size_t used = 0;
        for (int j = 0; j < (i == 0 ? 2 : 1); j++) {
            n = snprintf(path, sizeof(path), "%s/parts/%s-%06d.mkv", dir, sessions[i], j);
            CHECK(n > 0 && (size_t)n < sizeof(path) && link("build/three.mkv", path) == 0);
            long long at = base + (starts[i] + j * 3) * 1000000000LL;
            n = snprintf(records + used, sizeof(records) - used,
                         "done %d %lld %lld\n", j, at, at + 3000000000LL);
            CHECK(n > 0 && (size_t)n < sizeof(records) - used);
            used += (size_t)n;
        }
        CHECK(index_file("parts", sessions[i], records));
    }
    knvr_store *store = NULL;
    knvr_event event = {.camera = "parts", .started = SHAPE_BASE + 2,
                        .ended = SHAPE_BASE + 16};
    CHECK(knvr_store_open(&store, ":memory:"));
    CHECK(knvr_store_event_open(store, event.camera, KNVR_TRIGGER_MOTION,
                                event.started, &event.id));
    CHECK(knvr_store_event_close(store, event.id, event.ended));
    CHECK(!cut(&event, path, sizeof(path)));
    pid_t child = knvr_clip_record_start(&event, path, sizeof(path));
    bool ok = false;
    CHECK(child > 0);
    while (!knvr_clip_finish(store, child, event.id, path, &ok)) usleep(20000);
    knvr_media files[3];
    size_t count = 0;
    CHECK(ok && access(path, F_OK) < 0);
    CHECK(knvr_store_media(store, event.id, files, 3, &count) && count == 3);
    for (int i = 0; i < 3; i++) {
        CHECK(!strcmp(files[i].kind, "partial") && files[i].bytes > 0);
        CHECK(anchor_of(files[i].path, anchor, sizeof(anchor)));
        CHECK(strstr(anchor, "|SHA256:") && strtoll(anchor, NULL, 10) ==
              SHAPE_BASE + (i == 0 ? 2 : starts[i]));
        n = snprintf(cmd, sizeof(cmd),
                     "ffprobe -v error -count_packets -select_streams v:0 -show_entries "
                     "stream=nb_read_packets -of csv=p=0 '%s'", files[i].path);
        CHECK(n > 0 && (size_t)n < sizeof(cmd));
        FILE *probe = popen(cmd, "r");
        CHECK(probe != NULL);
        int actual = 0, parsed = fscanf(probe, "%d", &actual);
        CHECK(pclose(probe) == 0 && parsed == 1 && actual == packets[i]);
        CHECK(unlink(files[i].path) == 0);
    }
    knvr_store_close(store);
    return true;
}

/* An event with no start time is refused before anything is cut, rather
 * than read as footage missing since 1970. */
static bool test_an_event_without_a_start_is_refused(void)
{
    char path[KNVR_PATH_MAX];
    knvr_event event = {.id = 60, .camera = "shapecam", .started = 0,
                        .ended = SHAPE_BASE + 70};

    CHECK(knvr_clip_start(&event, path, sizeof(path)) < 0);
    CHECK(strcmp(knvr_clip_error(), "event 60 has no start time") == 0);
    event.started = -5;
    CHECK(knvr_clip_start(&event, path, sizeof(path)) < 0);
    CHECK(strcmp(knvr_clip_error(), "event 60 has no start time") == 0);
    return true;
}

static bool test_rejections(void)
{
    CHECK(!knvr_clip_prune_segments(NULL, NOW, false, NULL));
    CHECK(!knvr_clip_segment_covering(NULL, NOW, NULL, 0u));
    CHECK(!knvr_clip_cut(NULL, NULL, NULL, 0u));
    CHECK(knvr_clip_start(NULL, NULL, 0u) < 0);
    /* Collecting a child that was never started is done, not pending. */
    CHECK(knvr_clip_finish(NULL, -1, 0, NULL, NULL));
    return true;
}

int main(void)
{
    /*
     * Its own data root, set before anything asks where things live.
     *
     * This test deletes video files.  Run against the real directory it
     * would sweep a camera that happened to share a name with one of
     * these, and a retention test that can delete a person's footage is
     * not a test anybody should have to be careful around.
     */
    char root[KNVR_PATH_MAX];
    char cwd[KNVR_PATH_MAX];

    /* Absolute, because that is the only form knvr_paths_home() honours -
     * a relative one is silently ignored and everything below lands in
     * the real directory, which is how this test first ran. */
    if (getcwd(cwd, sizeof(cwd)) == NULL ||
        snprintf(root, sizeof(root), "%s/build/test-clip-home", cwd) < 0 ||
        setenv("KILIX_NVR_HOME", root, 1) != 0) {
        (void)fprintf(stderr, "cannot isolate the data root\n");
        return 1;
    }
    const struct {
        const char *name;
        bool (*function)(void);
    } tests[] = {
        {"clips keeps segments only long enough to cut",
         test_clips_keeps_segments_only_long_enough_to_cut},
        {"continuous keeps segments for its days",
         test_continuous_keeps_segments_for_its_days},
        {"clips with video_days keeps the full video",
         test_clips_with_video_days_keeps_the_full_video},
        {"what is left alone", test_what_is_left_alone},
        {"segment identities", test_segment_identities},
        {"retention spares live segments", test_retention_spares_live_segments},
        {"a dry run removes nothing", test_a_dry_run_removes_nothing},
        {"activity and padding", test_activity_retention},
        {"motion requires evidence", test_motion_requires_evidence},
        {"segment candidates", test_segment_names},
        {"cut across segments of one session", test_cut_across_segments_of_one_session},
        {"cut during a video gap", test_cut_during_video_gap},
        {"cut after a restart", test_cut_after_a_restart},
        {"save both sides of each interruption", test_cut_interrupted_event},
        {"an event without a start is refused", test_an_event_without_a_start_is_refused},
        {"rejections", test_rejections}
    };
    size_t passed = 0u;

    for (size_t index = 0u; index < sizeof(tests) / sizeof(tests[0]); ++index) {
        const bool ok = tests[index].function();

        (void)printf("%s %s\n", ok ? "ok" : "not ok", tests[index].name);
        if (!ok) {
            return 1;
        }
        ++passed;
    }
    (void)printf("%zu tests passed\n", passed);
    return 0;
}

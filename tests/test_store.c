#include "knvr_store.h"
#include "knvr_config.h"

#include <stdio.h>
#include <pthread.h>
#include <time.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#include <sqlite3.h>

#define CHECK(condition)                                                      \
    do {                                                                      \
        if (!(condition)) {                                                   \
            (void)fprintf(stderr, "%s:%d: check failed: %s\n",                \
                          __FILE__, __LINE__, #condition);                    \
            return false;                                                     \
        }                                                                     \
    } while (false)

static const char *STORE = "build/test-store.db";
static const int64_t DAY = 86400;
static const int64_t NOW = 1760000000;

static bool fresh(knvr_store **store)
{
    (void)remove(STORE);
    return knvr_store_open(store, STORE);
}

static bool write_file(const char *path, size_t bytes)
{
    FILE *file = fopen(path, "wb");

    if (file == NULL) {
        return false;
    }
    for (size_t i = 0u; i < bytes; i++) {
        (void)fputc('x', file);
    }
    return fclose(file) == 0;
}

/*
 * The property the caller's loop depends on: saying "something moved" on
 * every frame must not produce an event per frame.
 */
static bool
test_an_event_opens_once(void)
{
    knvr_store *store = NULL;
    int64_t first = 0;
    int64_t again = 0;
    knvr_event events[4];
    size_t count = 0u;

    CHECK(fresh(&store));
    CHECK(knvr_store_event_open(store, "yard", KNVR_TRIGGER_MOTION, NOW,
                                &first));
    for (int i = 0; i < 20; i++) {
        CHECK(knvr_store_event_open(store, "yard", KNVR_TRIGGER_MOTION,
                                    NOW + i, &again));
        CHECK(again == first);
        CHECK(knvr_store_event_touch(store, first));
    }
    CHECK(knvr_store_events(store, NULL, events, 4u, &count));
    CHECK(count == 1u);
    CHECK(events[0].motion_frames == 21);   /* the open plus 20 touches */
    CHECK(events[0].ended == 0);            /* still open */

    /* A different camera gets its own event. */
    CHECK(knvr_store_event_open(store, "drive", KNVR_TRIGGER_MOTION, NOW,
                                &again));
    CHECK(again != first);

    CHECK(knvr_store_event_close(store, first, NOW + 30));
    /* Closing twice is not an error, and must not rewrite the end time:
     * the quiet timer and a shutdown can both reach for it. */
    CHECK(knvr_store_event_close(store, first, NOW + 999));
    CHECK(knvr_store_events(store, NULL, events, 4u, &count));
    for (size_t i = 0u; i < count; i++) {
        if (events[i].id == first) {
            CHECK(events[i].ended == NOW + 30);
        }
    }

    /* And after the close, movement starts a new one. */
    CHECK(knvr_store_event_open(store, "yard", KNVR_TRIGGER_MOTION,
                                NOW + 40, &again));
    CHECK(again != first);

    knvr_store_close(store);
    return true;
}

/* A restart must not leave an event open forever: one with no end time
 * never appears in a query bounded by when it finished. */
static bool
test_stale_events_are_closed(void)
{
    knvr_store *store = NULL;
    int64_t id = 0;
    knvr_event events[8];
    size_t count = 0u;

    CHECK(fresh(&store));
    CHECK(knvr_store_event_open(store, "a", KNVR_TRIGGER_MOTION, NOW, &id));
    CHECK(knvr_store_event_open(store, "b", KNVR_TRIGGER_MOTION, NOW, &id));
    /* No pulse survived for either event. Only one has later evidence. */
    knvr_detection detection = {.label = "car", .event = id, .at = NOW + 4};
    CHECK(knvr_store_add_detection(store, &detection));
    CHECK(knvr_store_close_stale(store, "", NOW + DAY));
    CHECK(knvr_store_events(store, NULL, events, 8u, &count));
    CHECK(count == 2u);
    for (size_t i = 0u; i < count; i++) {
        CHECK(events[i].ended == (events[i].id == id ? NOW + 4 : NOW + 1));
    }
    knvr_store_close(store);
    return true;
}

static bool test_interrupted_clips(void)
{
    knvr_store *store = NULL;
    knvr_camera a = {.name = "a", .record = KNVR_RECORD_CLIPS};
    knvr_camera b = {.name = "b", .record = KNVR_RECORD_CONTINUOUS};
    knvr_event item[2];
    knvr_detection detection = {.label = "car", .at = NOW + 24};
    int64_t first, second, other;
    size_t count;

    CHECK(fresh(&store));
    CHECK(knvr_store_event_open_policy(store, &a, KNVR_TRIGGER_MOTION, NOW, &first));
    CHECK(knvr_store_event_close(store, first, NOW + 8));
    CHECK(knvr_store_add_media(store, first, "still", "frame.ppm"));
    CHECK(knvr_store_event_open_policy(store, &a, KNVR_TRIGGER_MOTION, NOW + 20, &second));
    CHECK(knvr_store_event_open_policy(store, &b, KNVR_TRIGGER_MOTION, NOW, &other));
    CHECK(knvr_store_pulse(store, "a", NOW + 21, 0, 0));
    CHECK(knvr_store_pulse(store, "b", NOW + 300, 0, 0));
    detection.event = second;
    CHECK(knvr_store_add_detection(store, &detection));
    knvr_store_close(store);
    CHECK(knvr_store_open(&store, STORE));
    CHECK(knvr_store_pending_clips(store, "a", 0, item, 2, &count));
    CHECK(count == 1 && item[0].id == first);
    CHECK(knvr_store_close_stale(store, "a", NOW + DAY));
    CHECK(knvr_store_get_event(store, other, item) && !item[0].ended);
    CHECK(knvr_store_close_stale(store, "b", NOW + DAY));
    CHECK(knvr_store_pending_clips(store, "b", 0, item, 2, &count) && !count);
    CHECK(knvr_store_pending_clips(store, "a", 0, item, 1, &count));
    CHECK(count == 1 && item[0].id == first && item[0].ended == NOW + 8);
    CHECK(knvr_store_pending_clips(store, "a", first, item, 2, &count));
    CHECK(count == 1 && item[0].id == second && item[0].ended == detection.at);
    /* The insert of the first part clears pending_clip. A failure on
     * the next must restore that request and remove the first row. */
    const char *parts[] = {"event.partial.mkv", NULL};
    CHECK(!knvr_store_add_media_group(store, second, "partial", parts, 2));
    CHECK(knvr_store_media(store, second, NULL, 0, &count) && !count);
    CHECK(knvr_store_pending_clips(store, "a", first, item, 2, &count));
    CHECK(count == 1 && item[0].id == second);
    parts[1] = "event.2.partial.mkv";
    CHECK(knvr_store_add_media_group(store, second, "partial", parts, 2));
    CHECK(knvr_store_add_media_group(store, second, "partial", parts, 2));
    CHECK(knvr_store_media(store, second, NULL, 0, &count) && count == 2);
    CHECK(knvr_store_abandon_clip(store, first));
    CHECK(knvr_store_pending_clips(store, "a", 0, item, 2, &count) && !count);
    knvr_store_close(store);
    return true;
}

/* The best score rides on the event so the common question - "what was
 * probably a person" - reads one table.  It only ever goes up. */
static bool
test_best_detection_rides_on_the_event(void)
{
    knvr_store *store = NULL;
    knvr_detection detection;
    knvr_event events[2];
    knvr_detection found[8];
    int64_t id = 0;
    size_t count = 0u;

    CHECK(fresh(&store));
    CHECK(knvr_store_event_open(store, "yard", KNVR_TRIGGER_MOTION, NOW,
                                &id));

    (void)memset(&detection, 0, sizeof(detection));
    detection.event = id;
    detection.at = NOW;
    detection.score = 0.31;
    (void)snprintf(detection.label, sizeof(detection.label), "%s", "cat");
    detection.w = 20;
    detection.h = 30;
    CHECK(knvr_store_add_detection(store, &detection));

    detection.score = 0.88;
    (void)snprintf(detection.label, sizeof(detection.label), "%s", "person");
    CHECK(knvr_store_add_detection(store, &detection));

    /* A worse one afterwards must not lower it. */
    detection.score = 0.12;
    (void)snprintf(detection.label, sizeof(detection.label), "%s", "bird");
    CHECK(knvr_store_add_detection(store, &detection));

    CHECK(knvr_store_events(store, NULL, events, 2u, &count));
    CHECK(count == 1u);
    CHECK(events[0].best_score > 0.87 && events[0].best_score < 0.89);
    CHECK(strcmp(events[0].best_label, "person") == 0);

    CHECK(knvr_store_detections(store, id, found, 8u, &count));
    CHECK(count == 3u);
    knvr_store_close(store);
    return true;
}

static bool
test_queries_filter(void)
{
    knvr_store *store = NULL;
    knvr_query query;
    knvr_event events[16];
    knvr_detection detection;
    int64_t id = 0;
    size_t count = 0u;

    CHECK(fresh(&store));
    for (int i = 0; i < 5; i++) {
        CHECK(knvr_store_event_open(store, i % 2 == 0 ? "yard" : "drive",
                                    KNVR_TRIGGER_MOTION,
                                    NOW + (int64_t)i * DAY, &id));
        CHECK(knvr_store_event_close(store, id, NOW + (int64_t)i * DAY + 10));
        if (i == 4) {
            (void)memset(&detection, 0, sizeof(detection));
            detection.event = id;
            detection.at = NOW;
            detection.score = 0.9;
            (void)snprintf(detection.label, sizeof(detection.label), "%s",
                           "person");
            CHECK(knvr_store_add_detection(store, &detection));
        }
    }

    knvr_query_init(&query);
    CHECK(knvr_store_events(store, &query, events, 16u, &count));
    CHECK(count == 5u);
    /* Newest first, which is the order a person reviewing wants. */
    CHECK(events[0].started > events[1].started);

    knvr_query_init(&query);
    (void)snprintf(query.camera, sizeof(query.camera), "%s", "yard");
    CHECK(knvr_store_events(store, &query, events, 16u, &count));
    CHECK(count == 3u);

    knvr_query_init(&query);
    query.since = NOW + 3 * DAY;
    CHECK(knvr_store_events(store, &query, events, 16u, &count));
    CHECK(count == 2u);

    knvr_query_init(&query);
    query.min_score = 0.5;
    CHECK(knvr_store_events(store, &query, events, 16u, &count));
    CHECK(count == 1u);
    CHECK(strcmp(events[0].best_label, "person") == 0);

    /* Reports what exists, not what fitted. */
    knvr_query_init(&query);
    size_t matches;
    CHECK(knvr_store_events_counted(store, &query, events, 2u, &count, &matches));
    CHECK(count == 2u && matches == 5u);
    knvr_store_close(store);
    return true;
}

/*
 * Retention that leaves the footage on disk is not retention.  This is
 * the check that would have caught it.
 */
static bool
test_age_retention_deletes_the_files(void)
{
    knvr_store *store = NULL;
    knvr_retention rule;
    knvr_prune_result result;
    int64_t old_event = 0;
    int64_t new_event = 0;
    knvr_event events[8];
    size_t count = 0u;
    const char *old_media = "build/test-store-old.bin";
    const char *new_media = "build/test-store-new.bin";

    CHECK(fresh(&store));
    CHECK(write_file(old_media, 1000u));
    CHECK(write_file(new_media, 500u));

    CHECK(knvr_store_event_open(store, "yard", KNVR_TRIGGER_MOTION,
                                NOW - 30 * DAY, &old_event));
    CHECK(knvr_store_add_media(store, old_event, "still", old_media));
    CHECK(knvr_store_event_close(store, old_event, NOW - 30 * DAY + 5));

    CHECK(knvr_store_event_open(store, "yard", KNVR_TRIGGER_MOTION,
                                NOW - DAY, &new_event));
    CHECK(knvr_store_add_media(store, new_event, "still", new_media));
    CHECK(knvr_store_event_close(store, new_event, NOW - DAY + 5));

    (void)memset(&rule, 0, sizeof(rule));
    rule.days = 7;
    (void)snprintf(rule.camera, sizeof(rule.camera), "%s", "yard");

    /* A dry run says what would go and touches nothing. */
    CHECK(knvr_store_prune_age(store, &rule, NOW, true, &result));
    CHECK(result.events_removed == 1u);
    CHECK(result.bytes_freed == 1000u);
    CHECK(access(old_media, F_OK) == 0);

    CHECK(knvr_store_prune_age(store, &rule, NOW, false, &result));
    CHECK(result.events_removed == 1u);
    CHECK(result.media_removed == 1u);
    CHECK(result.bytes_freed == 1000u);
    /* The file is gone, not merely forgotten. */
    CHECK(access(old_media, F_OK) != 0);
    CHECK(access(new_media, F_OK) == 0);

    CHECK(knvr_store_events(store, NULL, events, 8u, &count));
    CHECK(count == 1u);
    CHECK(events[0].id == new_event);

    /* days = 0 is "no age rule", not "delete everything". */
    rule.days = 0;
    CHECK(knvr_store_prune_age(store, &rule, NOW, false, &result));
    CHECK(result.events_removed == 0u);
    CHECK(knvr_store_events(store, NULL, events, 8u, &count));
    CHECK(count == 1u);

    (void)remove(new_media);
    knvr_store_close(store);
    return true;
}

/* The backstop stops the moment it is under the cap: everything removed
 * past that point is footage nobody asked to lose. */
static bool
check_size_cap(bool report)
{
    knvr_store *store = NULL;
    knvr_prune_result result;
    knvr_event events[16];
    size_t count = 0u;
    char path[64];

    CHECK(fresh(&store));
    for (int i = 0; i < 5; i++) {
        int64_t id = 0;

        (void)snprintf(path, sizeof(path), "build/test-store-%d.bin", i);
        CHECK(write_file(path, 1000u));
        CHECK(knvr_store_event_open(store, "yard", KNVR_TRIGGER_MOTION,
                                    NOW + (int64_t)i * DAY, &id));
        CHECK(knvr_store_add_media(store, id, "still", path));
        CHECK(knvr_store_event_close(store, id, NOW + (int64_t)i * DAY + 1));
    }

    /* 5000 bytes stored, capped at 2500: three must go, not five. */
    CHECK(knvr_store_prune_size(store, 2500u, false, report ? &result : NULL));
    if (report) {
        CHECK(result.events_removed == 3u);
        CHECK(result.bytes_freed == 3000u);
    }

    CHECK(knvr_store_events(store, NULL, events, 16u, &count));
    CHECK(count == 2u);
    /* Oldest first, so what survives is the newest. */
    CHECK(events[0].started == NOW + 4 * DAY);

    /* Already under the cap: nothing happens. */
    CHECK(knvr_store_prune_size(store, 1000000u, false, &result));
    CHECK(result.events_removed == 0u);

    for (int i = 0; i < 5; i++) {
        (void)snprintf(path, sizeof(path), "build/test-store-%d.bin", i);
        (void)remove(path);
    }
    knvr_store_close(store);
    return true;
}

static bool
test_rejections(void)
{
    knvr_store *store = NULL;
    knvr_prune_result result;
    int64_t id = 0;

    CHECK(!knvr_store_open(NULL, STORE));
    CHECK(!knvr_store_open(&store, "/definitely/not/here/events.db"));

    CHECK(fresh(&store));
    CHECK(!knvr_store_event_open(store, NULL, KNVR_TRIGGER_MOTION, NOW, &id));
    CHECK(!knvr_store_event_open(store, "", KNVR_TRIGGER_MOTION, NOW, &id));
    CHECK(!knvr_store_add_detection(store, NULL));
    CHECK(!knvr_store_add_media(store, 1, NULL, "x"));
    CHECK(!knvr_store_events(NULL, NULL, NULL, 0u, NULL));
    CHECK(!knvr_store_prune_age(store, NULL, NOW, true, &result));
    CHECK(!knvr_store_prune_size(NULL, 0u, true, &result));
    CHECK(knvr_store_error(NULL) == NULL);
    knvr_store_close(store);
    knvr_store_close(NULL);
    return true;
}


/* -------------------------- objects and zones ---------------------------- */

static bool test_objects_are_one_row_per_thing(void)
{
    knvr_store *store = NULL;
    knvr_object object;
    knvr_object read[4];
    size_t count = 0u;
    int64_t event = 0;

    CHECK(fresh(&store));
    CHECK(knvr_store_event_open(store, "drive", KNVR_TRIGGER_MOTION, NOW,
                                &event));
    (void)memset(&object, 0, sizeof(object));
    object.event = event;
    object.track = 4;
    (void)snprintf(object.camera, sizeof(object.camera), "drive");
    (void)snprintf(object.label, sizeof(object.label), "person");
    object.score = 0.60;
    object.first_seen = NOW;
    object.last_seen = NOW;
    object.travelled = 10;
    CHECK(knvr_store_put_object(store, &object));

    /* Seen again: the same row, a better score, further travelled. */
    object.score = 0.90;
    object.last_seen = NOW + 6;
    object.travelled = 130;
    object.stationary = true;
    CHECK(knvr_store_put_object(store, &object));

    /* A lower score afterwards must not undo the best one. */
    object.score = 0.30;
    CHECK(knvr_store_put_object(store, &object));

    CHECK(knvr_store_objects(store, event, read, 4u, &count));
    CHECK(count == 1u);
    CHECK(read[0].track == 4);
    CHECK(read[0].score > 0.89 && read[0].score < 0.91);
    CHECK(read[0].last_seen == NOW + 6);
    CHECK(read[0].travelled == 130);
    CHECK(read[0].stationary);
    knvr_store_close(store);
    return true;
}

/*
 * An object that crosses two zones has been in both, and "what came up
 * the drive" has to find it after it has walked on to the porch.
 */
static bool test_zones_accumulate(void)
{
    knvr_store *store = NULL;
    knvr_object object;
    knvr_object read[2];
    knvr_query query;
    knvr_event events[4];
    size_t count = 0u;
    int64_t event = 0;

    CHECK(fresh(&store));
    CHECK(knvr_store_event_open(store, "drive", KNVR_TRIGGER_MOTION, NOW,
                                &event));
    (void)memset(&object, 0, sizeof(object));
    object.event = event;
    object.track = 1;
    (void)snprintf(object.camera, sizeof(object.camera), "drive");
    (void)snprintf(object.label, sizeof(object.label), "person");
    object.first_seen = NOW;
    object.last_seen = NOW;
    (void)snprintf(object.zone, sizeof(object.zone), "driveway");
    CHECK(knvr_store_put_object(store, &object));
    /* The same zone again must not be listed twice. */
    CHECK(knvr_store_put_object(store, &object));
    (void)snprintf(object.zone, sizeof(object.zone), "porch");
    CHECK(knvr_store_put_object(store, &object));
    /* And leaving every zone must not erase where it has been. */
    object.zone[0] = '\0';
    CHECK(knvr_store_put_object(store, &object));

    CHECK(knvr_store_objects(store, event, read, 2u, &count));
    CHECK(count == 1u);
    CHECK(strcmp(read[0].zone, "driveway,porch") == 0);

    knvr_query_init(&query);
    (void)snprintf(query.zone, sizeof(query.zone), "porch");
    CHECK(knvr_store_events(store, &query, events, 4u, &count));
    CHECK(count == 1u);
    (void)snprintf(query.zone, sizeof(query.zone), "driveway");
    CHECK(knvr_store_events(store, &query, events, 4u, &count));
    CHECK(count == 1u);
    /* A name that is only a substring of one it has been in is not a
     * match. */
    (void)snprintf(query.zone, sizeof(query.zone), "drive");
    CHECK(knvr_store_events(store, &query, events, 4u, &count));
    CHECK(count == 0u);
    (void)snprintf(query.zone, sizeof(query.zone), "lawn");
    CHECK(knvr_store_events(store, &query, events, 4u, &count));
    CHECK(count == 0u);
    knvr_store_close(store);
    return true;
}

static bool test_detections_carry_their_track(void)
{
    knvr_store *store = NULL;
    knvr_detection detection;
    knvr_detection read[4];
    size_t count = 0u;
    int64_t event = 0;

    CHECK(fresh(&store));
    CHECK(knvr_store_event_open(store, "drive", KNVR_TRIGGER_MOTION, NOW,
                                &event));
    (void)memset(&detection, 0, sizeof(detection));
    detection.event = event;
    detection.at = NOW;
    (void)snprintf(detection.label, sizeof(detection.label), "person");
    detection.score = 0.8;
    detection.track = 12;
    (void)snprintf(detection.zone, sizeof(detection.zone), "driveway");
    CHECK(knvr_store_add_detection(store, &detection));
    CHECK(knvr_store_detections(store, event, read, 4u, &count));
    CHECK(count == 1u);
    CHECK(read[0].track == 12);
    CHECK(strcmp(read[0].zone, "driveway") == 0);
    knvr_store_close(store);
    return true;
}

/*
 * A store written before tracking existed has to keep working, with its
 * events intact.  That case cannot be reached by creating a fresh store,
 * so the old schema is written out by hand here.
 */
static bool test_an_older_store_is_migrated(void)
{
    sqlite3 *db = NULL;
    knvr_store *store = NULL;
    knvr_detection read[4];
    knvr_event events[4];
    size_t count = 0u;

    (void)remove(STORE);
    CHECK(sqlite3_open(STORE, &db) == SQLITE_OK);
    CHECK(sqlite3_exec(db,
                       "CREATE TABLE event ("
                       "  id INTEGER PRIMARY KEY, camera TEXT NOT NULL,"
                       "  started INTEGER NOT NULL,"
                       "  ended INTEGER NOT NULL DEFAULT 0,"
                       "  trigger INTEGER NOT NULL DEFAULT 0,"
                       "  motion_frames INTEGER NOT NULL DEFAULT 0,"
                       "  best_score REAL NOT NULL DEFAULT 0,"
                       "  best_label TEXT NOT NULL DEFAULT '');"
                       "CREATE TABLE detection ("
                       "  event INTEGER NOT NULL, at INTEGER NOT NULL,"
                       "  label TEXT NOT NULL, score REAL NOT NULL,"
                       "  x INTEGER NOT NULL, y INTEGER NOT NULL,"
                       "  w INTEGER NOT NULL, h INTEGER NOT NULL);"
                       "CREATE TABLE media ("
                       "  event INTEGER NOT NULL, kind TEXT NOT NULL,"
                       "  path TEXT NOT NULL,"
                       "  bytes INTEGER NOT NULL DEFAULT 0);"
                       "INSERT INTO event (id, camera, started, ended) "
                       "VALUES (7, 'sample-camera', 1759000000, 1759000030);"
                       "INSERT INTO detection VALUES "
                       "(7, 1759000010, 'person', 0.75, 1, 2, 3, 4);"
                       "CREATE TRIGGER review_detection AFTER INSERT ON detection "
                       "BEGIN SELECT RAISE(ABORT,'old review trigger'); END;",
                       NULL, NULL, NULL) == SQLITE_OK);
    CHECK(sqlite3_close(db) == SQLITE_OK);

    CHECK(knvr_store_open(&store, STORE));
    CHECK(knvr_store_events(store, NULL, events, 4u, &count));
    CHECK(count == 1u);
    CHECK(events[0].id == 7);
    CHECK(strcmp(events[0].severity, "alert") == 0);
    CHECK(knvr_store_detections(store, 7, read, 4u, &count));
    CHECK(count == 1u);
    CHECK(strcmp(read[0].label, "person") == 0);
    /* The columns that did not exist read as their defaults. */
    CHECK(read[0].track == 0);
    CHECK(read[0].zone[0] == '\0');
    /* Migration replaces the old trigger, even for an existing event. */
    CHECK(knvr_store_add_detection(store, &read[0]));
    /* And the new table is there to be written to. */
    {
        knvr_object object;

        (void)memset(&object, 0, sizeof(object));
        object.event = 7;
        object.track = 1;
        (void)snprintf(object.camera, sizeof(object.camera), "sample-camera");
        (void)snprintf(object.label, sizeof(object.label), "person");
        object.first_seen = 1759000010;
        object.last_seen = 1759000012;
        CHECK(knvr_store_put_object(store, &object));
    }
    knvr_store_close(store);
    return true;
}

static bool test_review_severity(void)
{
    knvr_store *store = NULL;
    knvr_camera camera = {.name = "front", .alert_labels = "person,car",
                          .alert_zones = "door,gate", .detection_labels = "dog"};
    knvr_detection row = {.label = "person", .score = 0.8, .zone = "gateway"};
    knvr_event event;
    knvr_query query;
    size_t count;

    CHECK(fresh(&store));
    CHECK(knvr_store_event_open_policy(store, &camera, KNVR_TRIGGER_MOTION, NOW, &row.event));
    knvr_query_init(&query);
    query.review_only = true;
    CHECK(knvr_store_add_detection(store, &row));
    CHECK(knvr_store_events(store, &query, &event, 1, &count) && count == 0);
    strcpy(row.zone, "gate");
    strcpy(row.label, "dog");
    CHECK(knvr_store_add_detection(store, &row));
    strcpy(query.severity, "detection");
    CHECK(knvr_store_events(store, &query, &event, 1, &count) && count == 1);
    strcpy(row.label, "car");
    row.score = 0.6;
    CHECK(knvr_store_add_detection(store, &row));
    strcpy(row.label, "dog");
    CHECK(knvr_store_add_detection(store, &row));
    CHECK(knvr_store_events(store, &query, &event, 1, &count) && count == 0);
    strcpy(query.severity, "alert");
    CHECK(knvr_store_events(store, &query, &event, 1, &count) && count == 1);
    CHECK(strcmp(event.severity, "alert") == 0);
    CHECK(strcmp(event.best_label, "person") == 0);
    knvr_store_close(store);
    return true;
}

static bool check_severity(knvr_store *store, int64_t id, const char *value)
{
    knvr_event event;
    CHECK(knvr_store_get_event(store, id, &event));
    CHECK(strcmp(event.severity, value) == 0);
    return true;
}

static bool test_car_repeat_interval(void)
{
    knvr_store *store = NULL;
    knvr_camera policy = {.name = "front", .alert_labels = "person,car",
                          .car_repeat_seconds = 300};
    knvr_detection car = {.label = "car", .x = 40, .y = 60, .w = 180, .h = 120,
                          .zone = "gate", .track = 7, .score = 0.81, .at = NOW};
    knvr_detection found[3];
    knvr_query query;
    knvr_event events[4];
    size_t count;

    CHECK(fresh(&store));
    CHECK(knvr_store_event_open_policy(store, &policy, KNVR_TRIGGER_MOTION, car.at, &car.event));
    CHECK(knvr_store_add_detection(store, &car));
    CHECK(check_severity(store, car.event, "alert"));
    int64_t first = car.event;
    CHECK(knvr_store_event_close(store, first, NOW + 5));
    CHECK(knvr_store_set_reviewed(store, first, true, NOW + 6));
    knvr_store_close(store);

    /* A recent alert survives a restart and its review mark. A new track
     * across events can be the same car in the same parking space. */
    CHECK(knvr_store_open(&store, STORE));
    car.at = NOW + 20;
    car.track++;
    car.x += 8;
    CHECK(knvr_store_event_open_policy(store, &policy, KNVR_TRIGGER_MOTION, car.at, &car.event));
    policy.car_repeat_seconds = 0;
    CHECK(knvr_store_add_detection(store, &car));
    car.at++;
    CHECK(knvr_store_add_detection(store, &car));
    CHECK(knvr_store_event_close(store, car.event, car.at + 5));
    CHECK(check_severity(store, car.event, "detection"));
    CHECK(knvr_store_detections(store, car.event, found, 3, &count) && count == 2);
    knvr_query_init(&query);
    query.review_only = true;
    strcpy(query.severity, "detection");
    CHECK(knvr_store_events(store, &query, events, 4, &count) && count == 1);
    CHECK(events[0].id == car.event && events[0].reviewed == 0);
    CHECK(strcmp(events[0].best_label, "car") == 0);

    /* Opting out applies on the next event and does not seed a cooldown. */
    car.at = NOW + 200;
    CHECK(knvr_store_event_open_policy(store, &policy, KNVR_TRIGGER_MOTION, car.at, &car.event));
    CHECK(knvr_store_add_detection(store, &car));
    CHECK(check_severity(store, car.event, "alert"));
    CHECK(knvr_store_event_close(store, car.event, car.at + 1));
    policy.car_repeat_seconds = 300;
    car.at = NOW + 299;
    CHECK(knvr_store_event_open_policy(store, &policy, KNVR_TRIGGER_MOTION, car.at, &car.event));
    CHECK(knvr_store_add_detection(store, &car));
    CHECK(check_severity(store, car.event, "detection"));
    car.at++;
    CHECK(knvr_store_add_detection(store, &car));
    CHECK(check_severity(store, car.event, "alert"));
    CHECK(check_severity(store, first, "alert"));

    /* Retiring events also removes their reference boxes. */
    knvr_retention rule = {.camera = "front", .days = 1};
    knvr_prune_result result;
    CHECK(knvr_store_event_close(store, car.event, car.at + 1));
    CHECK(knvr_store_prune_age(store, &rule, NOW + 2 * DAY, false, &result));
    CHECK(result.events_removed == 4u);
    knvr_store_close(store);
    sqlite3 *db = NULL;
    sqlite3_stmt *rows = NULL;
    CHECK(sqlite3_open(STORE, &db) == SQLITE_OK);
    CHECK(sqlite3_prepare_v2(db, "SELECT 1 FROM car_alert", -1, &rows, NULL) == SQLITE_OK);
    CHECK(sqlite3_step(rows) == SQLITE_DONE);
    CHECK(sqlite3_finalize(rows) == SQLITE_OK);
    CHECK(sqlite3_close(db) == SQLITE_OK);
    return true;
}

static bool test_car_repeat_exceptions(void)
{
    /* Every case starts with the same recently alerted car. */
    for (int i = 0; i < 11; i++) {
        knvr_store *store = NULL;
        knvr_camera policy = {.name = "porch", .alert_labels = "car,person",
                              .alert_zones = "drive,entry", .car_repeat_seconds = 300};
        knvr_detection car = {.label = "car", .zone = "drive", .at = NOW,
                              .x = 50, .y = 50, .w = 200, .h = 100, .score = 0.9, .track = 5};
        CHECK(fresh(&store));
        CHECK(knvr_store_event_open_policy(store, &policy, KNVR_TRIGGER_MOTION, car.at, &car.event));
        CHECK(knvr_store_add_detection(store, &car));
        CHECK(knvr_store_event_close(store, car.event, NOW + 3));
        if (i == 0) strcpy(policy.name, "side");
        car.at += 10;
        CHECK(knvr_store_event_open_policy(store, &policy, KNVR_TRIGGER_MOTION, car.at, &car.event));
        CHECK(knvr_store_add_detection(store, &car));
        if (i == 0) {
            CHECK(check_severity(store, car.event, "alert"));
            knvr_store_close(store);
            continue;
        }
        CHECK(check_severity(store, car.event, "detection"));
        car.at++;
        switch (i) {
        case 1: strcpy(car.label, "person"); break;
        case 2: strcpy(car.zone, "entry"); break;
        case 3: car.x += 17; break;
        case 4: car.y += 16; car.x += 1; break;
        case 5: car.track++; break;
        case 6: car.track = 0; break;
        case 7: car.w = 0; break;
        case 8: car.w = 130; car.x += 35; break;
        case 9: strcpy(car.zone, "road"); car.x += 50; break;
        case 10: car.w = 140; car.x += 30; break;
        }
        CHECK(knvr_store_add_detection(store, &car));
        CHECK(check_severity(store, car.event, i >= 9 ? "detection" : "alert"));
        knvr_store_close(store);
    }
    return true;
}

static bool test_moving_between_recent_car_alerts(void)
{
    knvr_store *store = NULL;
    knvr_camera camera = {.name = "front", .alert_labels = "car", .car_repeat_seconds = 300};
    knvr_detection car = {.label = "car", .x = 0, .y = 12, .w = 220, .h = 100,
                          .score = 0.85, .track = 4};
    CHECK(fresh(&store));
    for (int i = 0; i < 3; i++) {
        car.at = NOW + 10 * i;
        car.x = i == 1 ? 25 : 0;
        CHECK(knvr_store_event_open_policy(store, &camera, KNVR_TRIGGER_MOTION, car.at, &car.event));
        CHECK(knvr_store_add_detection(store, &car));
        CHECK(check_severity(store, car.event, i == 2 ? "detection" : "alert"));
        if (i < 2) CHECK(knvr_store_event_close(store, car.event, car.at + 3));
    }
    /* The new box matches a prior alert but the track moved 19 pixels. */
    car.at++;
    car.x = 19;
    CHECK(knvr_store_add_detection(store, &car));
    CHECK(check_severity(store, car.event, "alert"));
    knvr_store_close(store);
    return true;
}

static bool test_review_state(void)
{
    knvr_store *store = NULL;
    knvr_camera camera = {.name = "front", .alert_labels = "person",
                          .alert_zones = "", .detection_labels = ""};
    knvr_detection row = {.label = "person", .score = 0.8};
    knvr_event events[4];
    knvr_event one;
    knvr_query query;
    int64_t first = 0, second = 0, third = 0;
    size_t count = 0u, changed = 0u;

    CHECK(fresh(&store));
    CHECK(knvr_store_event_open_policy(store, &camera, KNVR_TRIGGER_MOTION, NOW, &first));
    row.event = first;
    CHECK(knvr_store_add_detection(store, &row));
    CHECK(knvr_store_event_close(store, first, NOW + 5));
    CHECK(knvr_store_event_open_policy(store, &camera, KNVR_TRIGGER_MOTION, NOW + 10, &second));
    CHECK(knvr_store_event_close(store, second, NOW + 15));
    (void)snprintf(camera.name, sizeof(camera.name), "back");
    CHECK(knvr_store_event_open_policy(store, &camera, KNVR_TRIGGER_MOTION, NOW + 20, &third));
    CHECK(knvr_store_event_close(store, third, NOW + 25));

    /* Everything starts unreviewed. */
    knvr_query_init(&query);
    query.reviewed = KNVR_REVIEWED_NO;
    CHECK(knvr_store_events(store, &query, events, 4u, &count) && count == 3u);
    CHECK(events[0].reviewed == 0 && events[2].reviewed == 0);

    CHECK(knvr_store_set_reviewed(store, first, true, NOW + 100));
    CHECK(knvr_store_get_event(store, first, &one));
    CHECK(one.reviewed == NOW + 100);
    CHECK(strcmp(one.severity, "alert") == 0);
    CHECK(knvr_store_events(store, &query, events, 4u, &count) && count == 2u);
    query.reviewed = KNVR_REVIEWED_YES;
    CHECK(knvr_store_events(store, &query, events, 4u, &count) && count == 1u);
    CHECK(events[0].id == first);

    /* Marking again keeps the first time; clearing makes it new. */
    CHECK(knvr_store_set_reviewed(store, first, true, NOW + 200));
    CHECK(knvr_store_get_event(store, first, &one) && one.reviewed == NOW + 100);
    CHECK(knvr_store_set_reviewed(store, first, false, NOW + 300));
    CHECK(knvr_store_get_event(store, first, &one) && one.reviewed == 0);
    CHECK(!knvr_store_set_reviewed(store, 999999, true, NOW));

    /* Mark all of one camera's detections, leaving its alert and the
     * other camera alone. */
    knvr_query_init(&query);
    (void)snprintf(query.camera, sizeof(query.camera), "front");
    (void)snprintf(query.severity, sizeof(query.severity), "detection");
    CHECK(knvr_store_mark_reviewed(store, &query, NOW + 400, &changed));
    CHECK(changed == 1u);
    CHECK(knvr_store_get_event(store, second, &one) && one.reviewed == NOW + 400);
    CHECK(knvr_store_get_event(store, first, &one) && one.reviewed == 0);
    CHECK(knvr_store_get_event(store, third, &one) && one.reviewed == 0);
    knvr_query_init(&query);
    CHECK(knvr_store_mark_reviewed(store, &query, NOW + 500, &changed));
    CHECK(changed == 2u);
    CHECK(knvr_store_get_event(store, second, &one) && one.reviewed == NOW + 400);
    knvr_store_close(store);
    return true;
}

typedef bool (*test_function)(void);

static bool
test_snapshots_expire_on_their_own_clock(void)
{
    knvr_store *store = NULL;
    knvr_snapshot shot;
    knvr_snapshot found[4];
    knvr_prune_result result;
    char cameras[4][64];
    size_t count = 0u;
    FILE *file;

    CHECK(fresh(&store));
    (void)memset(&shot, 0, sizeof(shot));
    shot.event = 7;
    shot.at = 1000;
    shot.score = 0.8;
    (void)snprintf(shot.camera, sizeof(shot.camera), "gone");
    (void)snprintf(shot.label, sizeof(shot.label), "person");
    (void)snprintf(shot.path, sizeof(shot.path), "build/test-snapshot.png");
    file = fopen(shot.path, "wb");
    CHECK(file != NULL);
    (void)fputs("png", file);
    (void)fclose(file);
    CHECK(knvr_store_put_snapshot(store, &shot));
    shot.score = 0.9;   /* a better look replaces the first */
    CHECK(knvr_store_put_snapshot(store, &shot));
    CHECK(knvr_store_snapshots(store, "", 0, found, 4u, &count));
    CHECK(count == 1u && found[0].score > 0.85);
    CHECK(knvr_store_snapshot_cameras(store, cameras, 4u, &count));
    CHECK(count == 1u && strcmp(cameras[0], "gone") == 0);

    CHECK(knvr_store_prune_snapshots(store, "gone", 30, 1000 + 29 * 86400,
                                     false, &result));
    CHECK(result.media_removed == 0u);
    CHECK(knvr_store_prune_snapshots(store, "gone", 30, 1001 + 30 * 86400,
                                     true, &result));
    CHECK(result.media_removed == 1u);
    CHECK(access("build/test-snapshot.png", F_OK) == 0);   /* dry run */
    CHECK(knvr_store_prune_snapshots(store, "gone", 30, 1001 + 30 * 86400,
                                     false, &result));
    CHECK(access("build/test-snapshot.png", F_OK) != 0);
    CHECK(knvr_store_snapshots(store, "", 0, found, 4u, &count));
    CHECK(count == 0u);
    knvr_store_close(store);
    return true;
}

typedef struct test_case {
    const char *name;
    test_function function;
} test_case;

static bool test_size_cap_stops_at_the_limit(void)
{
    return check_size_cap(true) && check_size_cap(false);
}

static knvr_store *second_pruner;
static pthread_t prune_worker;
static bool prune_started;
static bool second_ok;

static void *run_second_prune(void *unused)
{
    (void)unused;
    second_ok = knvr_store_prune_size(second_pruner, 10, false, NULL);
    return NULL;
}

/* Set just before the prune under test, so migrations that happen to
 * mention the same query cannot start the overlap early. */
static bool prune_armed;

static int start_overlapping_prune(unsigned type, void *context, void *stmt,
                                   void *sql)
{
    (void)type;
    (void)context;
    (void)stmt;
    if (prune_armed && !prune_started && strstr(sql, "SELECT id FROM event") != NULL) {
        prune_started = pthread_create(&prune_worker, NULL, run_second_prune, NULL) == 0;
        struct timespec pause = {0, 200000000};
        nanosleep(&pause, NULL);
    }
    return 0;
}

static int trace_prune(sqlite3 *db, char **message, const sqlite3_api_routines *api)
{
    (void)message;
    (void)api;
    return sqlite3_trace_v2(db, SQLITE_TRACE_STMT, start_overlapping_prune, NULL);
}

static bool test_pulse_expiry(void)
{
    knvr_store *store = NULL;
    knvr_pulse pulse[2];
    CHECK(knvr_store_open(&store, ":memory:"));
    for (int i = 0; i <= 1100; i++)
        CHECK(knvr_store_pulse(store, "cam1", i, 1, 0));
    CHECK(knvr_store_pulse(store, "cam2", 1, 1, 0));
    CHECK(knvr_store_prune_pulse(store, "cam1", 1100));
    CHECK(knvr_store_pulse_series(store, "cam1", 0, 1100, pulse, 1));
    CHECK(pulse[0].motion == 0);
    CHECK(knvr_store_pulse_series(store, "cam1", 1100, 1101, pulse, 1));
    CHECK(pulse[0].motion == 1);
    CHECK(knvr_store_pulse_series(store, "cam2", 0, 1100, pulse, 1));
    CHECK(pulse[0].motion == 1);
    knvr_store_close(store);
    return true;
}

static bool test_concurrent_cap(void)
{
    knvr_store *first = NULL;
    CHECK(fresh(&second_pruner));
    CHECK(sqlite3_auto_extension((void (*)(void))trace_prune) == SQLITE_OK);
    CHECK(knvr_store_open(&first, STORE));
    sqlite3_cancel_auto_extension((void (*)(void))trace_prune);
    const char *paths[] = {"build/cap-old.mkv", "build/cap-recent.mkv"};
    for (int i = 0; i < 2; i++) {
        int64_t id;
        CHECK(write_file(paths[i], 10));
        CHECK(knvr_store_event_open(second_pruner, "cam1", KNVR_TRIGGER_MOTION, NOW+i, &id));
        CHECK(knvr_store_event_close(second_pruner, id, NOW+i+1));
        CHECK(knvr_store_add_media(second_pruner, id, "clip", paths[i]));
    }
    prune_armed = true;
    CHECK(knvr_store_prune_size(first, 10, false, NULL));
    prune_armed = false;
    CHECK(prune_started && pthread_join(prune_worker, NULL) == 0 && second_ok);
    CHECK(access(paths[0], F_OK) != 0 && access(paths[1], F_OK) == 0);
    remove(paths[1]);
    knvr_store_close(first);
    knvr_store_close(second_pruner);
    return true;
}

static bool test_retained_identity(void)
{
    knvr_store *store = NULL;
    sqlite3 *db = NULL;
    CHECK(fresh(&store));
    knvr_store_close(store);
    CHECK(sqlite3_open(STORE, &db) == SQLITE_OK);
    /* Simulate an upgrade from a store whose last event already expired. */
    CHECK(sqlite3_exec(db, "DROP TABLE IF EXISTS event_serial;"
        "INSERT INTO snapshot(event,camera,at,path) VALUES(41,'cam1',1,'original.png')",
        NULL, NULL, NULL) == SQLITE_OK);
    sqlite3_close(db);
    CHECK(knvr_store_open(&store, STORE));
    int64_t next;
    CHECK(knvr_store_event_open(store, "cam2", KNVR_TRIGGER_MOTION, NOW, &next));
    CHECK(next > 41);
    knvr_store_close(store);
    return true;
}

static bool stop_listing;

static int interrupt_listing(unsigned kind, void *ctx, void *statement, void *unused)
{
    (void)kind;
    (void)unused;
    if (stop_listing && strstr(sqlite3_sql(statement), "SELECT id, camera, started")) {
        stop_listing = false;
        sqlite3_interrupt(ctx);
    }
    return 0;
}

static int install_interrupt(sqlite3 *db, char **message, const sqlite3_api_routines *api)
{
    (void)message;
    (void)api;
    return sqlite3_trace_v2(db, SQLITE_TRACE_ROW, interrupt_listing, db);
}

static bool test_read_status(void)
{
    knvr_store *store;
    CHECK(sqlite3_auto_extension((void (*)(void))install_interrupt) == SQLITE_OK);
    CHECK(fresh(&store));
    sqlite3_cancel_auto_extension((void (*)(void))install_interrupt);
    for (int i = 0; i < 3; i++) {
        int64_t id;
        CHECK(knvr_store_event_open(store, "cam1", KNVR_TRIGGER_MOTION, NOW+i, &id));
        CHECK(knvr_store_event_close(store, id, NOW+i+1));
    }
    size_t count;
    knvr_event event;
    stop_listing = true;
    CHECK(!knvr_store_events(store, NULL, &event, 1, &count));
    CHECK(count == 0);
    CHECK(knvr_store_events(store, NULL, &event, 1, &count));
    CHECK(count == 1);
    knvr_store_close(store);
    return true;
}

static knvr_store *other_opener;
static pthread_t open_worker;
static bool open_started, other_open_ok;
static int64_t other_event;

static void *open_in_parallel(void *unused)
{
    (void)unused;
    other_open_ok = knvr_store_event_open(other_opener, "cam1", KNVR_TRIGGER_MOTION,
                                          NOW, &other_event);
    return NULL;
}

static int overlap_event(unsigned kind, void *ctx, void *stmt, void *sql)
{
    (void)kind;
    (void)ctx;
    (void)stmt;
    if (!open_started && strstr(sql, "INSERT INTO event (") != NULL) {
        open_started = pthread_create(&open_worker, NULL, open_in_parallel, NULL) == 0;
        struct timespec pause = {0, 200000000};
        nanosleep(&pause, NULL);
    }
    return 0;
}

static int trace_open(sqlite3 *db, char **message, const sqlite3_api_routines *api)
{
    (void)message;
    (void)api;
    return sqlite3_trace_v2(db, SQLITE_TRACE_STMT, overlap_event, NULL);
}

static bool test_atomic_recording(void)
{
    knvr_store *first;
    CHECK(fresh(&other_opener));
    CHECK(sqlite3_auto_extension((void (*)(void))trace_open) == SQLITE_OK);
    CHECK(knvr_store_open(&first, STORE));
    sqlite3_cancel_auto_extension((void (*)(void))trace_open);
    int64_t id;
    CHECK(knvr_store_event_open(first, "cam1", KNVR_TRIGGER_MOTION, NOW, &id));
    CHECK(open_started && pthread_join(open_worker, NULL) == 0 && other_open_ok);
    CHECK(id == other_event);
    sqlite3 *db;
    CHECK(sqlite3_open(STORE, &db) == SQLITE_OK);
    CHECK(sqlite3_exec(db, "CREATE TRIGGER refuse_score BEFORE UPDATE OF best_score ON event "
                           "BEGIN SELECT RAISE(ABORT,'refused score'); END", NULL, NULL, NULL) == SQLITE_OK);
    knvr_detection detection = {.event=id, .score=0.8, .at=NOW, .label="dog"};
    CHECK(!knvr_store_add_detection(first, &detection));
    size_t count;
    CHECK(knvr_store_detections(first, id, NULL, 0, &count) && count == 0);
    CHECK(sqlite3_exec(db, "DROP TRIGGER refuse_score", NULL, NULL, NULL) == SQLITE_OK);
    CHECK(knvr_store_add_detection(first, &detection));
    CHECK(knvr_store_detections(first, id, NULL, 0, &count) && count == 1);
    sqlite3_close(db);
    knvr_store_close(first);
    knvr_store_close(other_opener);
    return true;
}

int
main(void)
{
    static const test_case tests[] = {
        {"pulse expiry across batches", test_pulse_expiry},
        {"test_concurrent_cap", test_concurrent_cap},
        {"test_retained_identity", test_retained_identity},
        {"test_read_status", test_read_status},
        {"test_atomic_recording", test_atomic_recording},
        {"an event opens once", test_an_event_opens_once},
        {"stale events are closed", test_stale_events_are_closed},
        {"interrupted clips resume by camera", test_interrupted_clips},
        {"the best detection rides on the event",
         test_best_detection_rides_on_the_event},
        {"queries filter", test_queries_filter},
        {"age retention deletes the files",
         test_age_retention_deletes_the_files},
        {"the size cap stops at the limit",
         test_size_cap_stops_at_the_limit},
        {"rejections", test_rejections},
        {"objects are one row per thing",
         test_objects_are_one_row_per_thing},
        {"zones accumulate", test_zones_accumulate},
        {"detections carry their track",
         test_detections_carry_their_track},
        {"review severity and zone membership", test_review_severity},
        {"car alert repeat interval", test_car_repeat_interval},
        {"car alert exceptions", test_car_repeat_exceptions},
        {"movement between car alerts", test_moving_between_recent_car_alerts},
        {"review state", test_review_state},
        {"an older store is migrated", test_an_older_store_is_migrated},
        {"snapshots expire on their own clock",
         test_snapshots_expire_on_their_own_clock}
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
    (void)remove(STORE);
    (void)printf("%zu tests passed\n", passed);
    return 0;
}

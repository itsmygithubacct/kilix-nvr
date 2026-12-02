/*
 * The event store.
 *
 * One open event per camera at a time, which is what lets the caller say
 * "something moved" on every frame without tracking whether it has said so
 * already.  Retention unlinks the media as well as the rows, because a
 * retention policy that leaves the footage on disk is not one.
 */

#include "knvr_store.h"
#include "knvr_config.h"
#include "knvr_paths.h"
#include "knvr_sqlite.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#include <sqlite3.h>

#define ERROR_MAX 200
#define DEFAULT_LIMIT 200

struct knvr_store {
    sqlite3 *db;
    char error[ERROR_MAX];
};

static bool fail_sqlite(knvr_store *store, const char *what)
{
    if (store != NULL) {
        (void)snprintf(store->error, sizeof(store->error), "%s: %s", what,
                       sqlite3_errmsg(store->db));
    }
    return false;
}

const char *knvr_store_error(const knvr_store *store)
{
    if (store == NULL || store->error[0] == '\0') {
        return NULL;
    }
    return store->error;
}

/*
 * `ended = 0` marks an open event, and the partial index makes "is this
 * camera already recording an event" a lookup rather than a scan - the
 * question every frame asks.
 */
static const char SCHEMA[] =
    "PRAGMA journal_mode=WAL;"
    "PRAGMA foreign_keys=ON;"
    "CREATE TABLE IF NOT EXISTS event ("
    "  id INTEGER PRIMARY KEY,"
    "  camera TEXT NOT NULL,"
    "  started INTEGER NOT NULL,"
    "  ended INTEGER NOT NULL DEFAULT 0,"
    "  trigger INTEGER NOT NULL DEFAULT 0,"
    "  motion_frames INTEGER NOT NULL DEFAULT 0,"
    "  best_score REAL NOT NULL DEFAULT 0,"
    "  best_label TEXT NOT NULL DEFAULT ''"
    ");"
    "CREATE INDEX IF NOT EXISTS event_by_time ON event(started DESC);"
    "CREATE INDEX IF NOT EXISTS event_open ON event(camera) WHERE ended = 0;"
    "CREATE TABLE IF NOT EXISTS detection ("
    "  event INTEGER NOT NULL REFERENCES event(id) ON DELETE CASCADE,"
    "  at INTEGER NOT NULL,"
    "  label TEXT NOT NULL,"
    "  score REAL NOT NULL,"
    "  x INTEGER NOT NULL, y INTEGER NOT NULL,"
    "  w INTEGER NOT NULL, h INTEGER NOT NULL,"
    "  track INTEGER NOT NULL DEFAULT 0,"
    "  zone TEXT NOT NULL DEFAULT ''"
    ");"
    "CREATE INDEX IF NOT EXISTS detection_by_event ON detection(event);"
    "CREATE TABLE IF NOT EXISTS media ("
    "  event INTEGER NOT NULL REFERENCES event(id) ON DELETE CASCADE,"
    "  kind TEXT NOT NULL,"
    "  path TEXT NOT NULL,"
    "  bytes INTEGER NOT NULL DEFAULT 0"
    ");"
    "CREATE INDEX IF NOT EXISTS media_by_event ON media(event);"
    /*
     * One row per tracked object, not per detection.  This is what makes
     * "three people and a car" a different answer from "four hundred
     * detections", and it is the only table a person reviewing actually
     * wants to read.
     */
    "CREATE TABLE IF NOT EXISTS object ("
    "  id INTEGER PRIMARY KEY,"
    "  event INTEGER NOT NULL REFERENCES event(id) ON DELETE CASCADE,"
    "  track INTEGER NOT NULL,"
    "  camera TEXT NOT NULL,"
    "  label TEXT NOT NULL,"
    "  score REAL NOT NULL DEFAULT 0,"
    "  first_seen INTEGER NOT NULL,"
    "  last_seen INTEGER NOT NULL,"
    "  travelled INTEGER NOT NULL DEFAULT 0,"
    "  stationary INTEGER NOT NULL DEFAULT 0,"
    "  zone TEXT NOT NULL DEFAULT ''"
    ");"
    /* The tracker's id is unique only within a run, so identity is the
     * pair: the same object seen again updates its row rather than
     * adding one. */
    "CREATE UNIQUE INDEX IF NOT EXISTS object_identity "
    "ON object(event, track);"
    "CREATE INDEX IF NOT EXISTS object_by_zone ON object(zone) "
    "WHERE zone <> '';"
    /*
     * One row per camera-second: what moved and how loud it was.  Small
     * enough to outlive the footage - 86,400 rows a day per camera is
     * under a megabyte - and it is what makes an empty night skimmable.
     */
    "CREATE TABLE IF NOT EXISTS pulse ("
    "  camera TEXT NOT NULL,"
    "  at INTEGER NOT NULL,"
    "  motion REAL NOT NULL DEFAULT 0,"
    "  audio REAL NOT NULL DEFAULT 0,"
    "  PRIMARY KEY (camera, at)"
    ") WITHOUT ROWID;"
    /*
     * The best picture of each event's subject, boxed and labelled.
     * Not a child of event on purpose: it is kept for its own number of
     * days, so it has to survive the clip it was taken from.
     */
    "CREATE TABLE IF NOT EXISTS snapshot ("
    "  event INTEGER PRIMARY KEY,"
    "  camera TEXT NOT NULL,"
    "  at INTEGER NOT NULL,"
    "  label TEXT NOT NULL DEFAULT '',"
    "  score REAL NOT NULL DEFAULT 0,"
    "  zone TEXT NOT NULL DEFAULT '',"
    "  path TEXT NOT NULL,"
    "  bytes INTEGER NOT NULL DEFAULT 0"
    ");"
    "CREATE INDEX IF NOT EXISTS snapshot_by_time ON snapshot(camera, at);"
    "CREATE TABLE IF NOT EXISTS finding ("
    "  id INTEGER PRIMARY KEY,"
    "  camera TEXT NOT NULL,"
    "  detector TEXT NOT NULL,"
    "  at INTEGER NOT NULL,"
    "  label TEXT NOT NULL,"
    "  score REAL NOT NULL DEFAULT 0,"
    "  x INTEGER NOT NULL DEFAULT 0,"
    "  y INTEGER NOT NULL DEFAULT 0,"
    "  w INTEGER NOT NULL DEFAULT 0,"
    "  h INTEGER NOT NULL DEFAULT 0,"
    "  mode TEXT NOT NULL DEFAULT '',"
    "  event INTEGER NOT NULL DEFAULT 0"
    ");"
    "CREATE INDEX IF NOT EXISTS finding_by_time ON finding(camera, detector, at);"
    /* A person's word on a finding; read by the training GUI. */
    "CREATE TABLE IF NOT EXISTS verdict ("
    "  finding INTEGER PRIMARY KEY,"
    "  verdict TEXT NOT NULL,"
    "  label TEXT NOT NULL DEFAULT '',"
    "  at INTEGER NOT NULL"
    ");"
    /* A person asked for a detector to be retrained now; the training
     * machine reads it and clears nothing (it keeps its own last-seen). */
    "CREATE TABLE IF NOT EXISTS retrain ("
    "  detector TEXT PRIMARY KEY,"
    "  at INTEGER NOT NULL"
    ");"
    "CREATE TABLE IF NOT EXISTS swept ("
    "  camera TEXT NOT NULL,"
    "  detector TEXT NOT NULL,"
    "  segment TEXT NOT NULL,"
    "  PRIMARY KEY (camera, detector, segment)"
    ");";

/*
 * Columns added after the first release.
 *
 * A store already holding a fortnight of events is the normal case, so
 * every addition has to be applied to what is there rather than assumed
 * from the CREATE above.
 */
/* Snapshot the review lists on each event. Reanalysis, live detections and
 * findings then classify against the same rules, in the inserting transaction. */
#define REVIEW_TRIGGER(table, zone_test) \
    "CREATE TRIGGER IF NOT EXISTS review_" table " AFTER INSERT ON " table \
    " WHEN NEW.event <> 0 BEGIN " \
    "UPDATE event SET severity='alert' WHERE id=NEW.event AND " \
    "instr(','||alert_labels||',', ','||NEW.label||',')>0 AND " zone_test ";" \
    "UPDATE event SET review_visible=1 WHERE id=NEW.event AND review_visible=0 AND " \
    "(severity='alert' OR instr(','||detection_labels||',', ','||NEW.label||',')>0); END;"

static bool migrate_review(sqlite3 *db)
{
    return knvr_sqlite_add_column(db, "event", "severity", "TEXT") &&
           knvr_sqlite_add_column(db, "event", "review_visible", "INTEGER NOT NULL DEFAULT 1") &&
           knvr_sqlite_add_column(db, "event", "alert_labels", "TEXT NOT NULL DEFAULT 'person,car'") &&
           knvr_sqlite_add_column(db, "event", "alert_zones", "TEXT NOT NULL DEFAULT ''") &&
           knvr_sqlite_add_column(db, "event", "detection_labels", "TEXT NOT NULL DEFAULT ''") &&
           knvr_sqlite_add_column(db, "detection", "active", "INTEGER NOT NULL DEFAULT 0") &&
           knvr_sqlite_add_column(db, "pulse", "has_regions", "INTEGER") &&
           sqlite3_exec(db,
               "CREATE INDEX IF NOT EXISTS event_by_camera_time ON event(camera,started);"
               "CREATE INDEX IF NOT EXISTS event_unclassified ON event(id) WHERE severity IS NULL;"
               "CREATE INDEX IF NOT EXISTS finding_by_event ON finding(event) WHERE event<>0;"
               "CREATE INDEX IF NOT EXISTS detection_active ON detection(at,event) WHERE active=1;"
               "UPDATE detection SET active=1 WHERE track>0 AND event IN "
               "(SELECT id FROM event WHERE severity IS NULL);"
               "UPDATE event SET severity=CASE WHEN best_label IN ('person','car') OR "
               "EXISTS(SELECT 1 FROM detection d WHERE d.event=event.id AND label IN ('person','car')) OR "
               "EXISTS(SELECT 1 FROM finding f WHERE f.event=event.id AND f.event<>0 "
               "AND label IN ('person','car')) THEN 'alert' ELSE 'detection' END "
               "WHERE severity IS NULL;"
               REVIEW_TRIGGER("detection", "(alert_zones='' OR (NEW.zone<>'' AND "
                              "instr(','||alert_zones||',', ','||NEW.zone||',')>0))")
               REVIEW_TRIGGER("finding", "alert_zones=''"),
               NULL, NULL, NULL) == SQLITE_OK;
}

static bool migrate(sqlite3 *db)
{
    return knvr_sqlite_add_column(db, "detection", "track",
                                  "INTEGER NOT NULL DEFAULT 0") &&
           knvr_sqlite_add_column(db, "detection", "zone",
                                  "TEXT NOT NULL DEFAULT ''") &&
           knvr_sqlite_add_column(db, "finding", "event",
                                  "INTEGER NOT NULL DEFAULT 0") &&
           knvr_sqlite_add_column(db, "finding", "frame_w",
                                  "INTEGER NOT NULL DEFAULT 0") &&
           knvr_sqlite_add_column(db, "finding", "frame_h",
                                  "INTEGER NOT NULL DEFAULT 0") && migrate_review(db);
}

bool knvr_store_open(knvr_store **out, const char *path)
{
    knvr_store *store;
    char resolved[KNVR_PATH_MAX];
    char *message = NULL;

    if (out == NULL) {
        return false;
    }
    *out = NULL;
    store = calloc(1u, sizeof(*store));
    if (store == NULL) {
        return false;
    }
    if (path == NULL) {
        if (!knvr_paths_state_file(resolved, sizeof(resolved), "events.db")) {
            free(store);
            return false;
        }
        path = resolved;
    }
    if (sqlite3_open(path, &store->db) != SQLITE_OK) {
        (void)fail_sqlite(store, "cannot open the event store");
        sqlite3_close(store->db);
        free(store);
        return false;
    }
    /* The recorder and the command line (verdicts, prune) share the store:
     * wait for the other's write instead of failing on SQLITE_BUSY.  Both
     * hold the lock for milliseconds, so the wait is short in practice. */
    (void)sqlite3_busy_timeout(store->db, 5000);
    if (sqlite3_exec(store->db, SCHEMA, NULL, NULL, &message) != SQLITE_OK) {
        (void)snprintf(store->error, sizeof(store->error),
                       "cannot prepare the event store: %s",
                       message != NULL ? message : "unknown");
        sqlite3_free(message);
        sqlite3_close(store->db);
        free(store);
        return false;
    }
    if (sqlite3_exec(store->db, "BEGIN IMMEDIATE", NULL, NULL, NULL) != SQLITE_OK ||
        !migrate(store->db) ||
        sqlite3_exec(store->db, "COMMIT", NULL, NULL, NULL) != SQLITE_OK) {
        (void)snprintf(store->error, sizeof(store->error),
                       "cannot bring the event store up to date");
        sqlite3_close(store->db);
        free(store);
        return false;
    }
    *out = store;
    return true;
}

void knvr_store_close(knvr_store *store)
{
    if (store == NULL) {
        return;
    }
    sqlite3_close(store->db);
    free(store);
}

/* -------------------------------- events -------------------------------- */

static bool find_open(knvr_store *store, const char *camera, int64_t *id)
{
    sqlite3_stmt *statement = NULL;
    bool found = false;

    if (sqlite3_prepare_v2(
            store->db,
            "SELECT id FROM event WHERE camera = ?1 AND ended = 0 "
            "ORDER BY started DESC LIMIT 1;",
            -1, &statement, NULL) != SQLITE_OK) {
        return false;
    }
    (void)sqlite3_bind_text(statement, 1, camera, -1, SQLITE_TRANSIENT);
    if (sqlite3_step(statement) == SQLITE_ROW) {
        *id = sqlite3_column_int64(statement, 0);
        found = true;
    }
    sqlite3_finalize(statement);
    return found;
}

static bool open_event(
    knvr_store *store, const char *camera, knvr_trigger trigger,
    int64_t at, int64_t *event_id, const knvr_camera *policy)
{
    sqlite3_stmt *statement = NULL;
    int64_t existing = 0;

    if (store == NULL || camera == NULL || camera[0] == '\0') {
        return false;
    }
    /* Already open: hand back the same event rather than starting a
     * second one, so a caller can report movement every frame. */
    if (find_open(store, camera, &existing)) {
        if (event_id != NULL) {
            *event_id = existing;
        }
        return true;
    }
    if (sqlite3_prepare_v2(
            store->db,
            "INSERT INTO event (camera, started, trigger, motion_frames, severity, "
            "alert_labels, alert_zones, detection_labels, review_visible) "
            "VALUES (?1, ?2, ?3, 1, 'detection', ?4, ?5, ?6, ?6='');",
            -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot open an event");
    }
    (void)sqlite3_bind_text(statement, 1, camera, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_int64(statement, 2, at);
    (void)sqlite3_bind_int(statement, 3, (int)trigger);
    sqlite3_bind_text(statement, 4, policy ? policy->alert_labels : "person,car", -1, SQLITE_TRANSIENT);
    sqlite3_bind_text(statement, 5, policy ? policy->alert_zones : "", -1, SQLITE_TRANSIENT);
    sqlite3_bind_text(statement, 6, policy ? policy->detection_labels : "", -1, SQLITE_TRANSIENT);
    if (sqlite3_step(statement) != SQLITE_DONE) {
        sqlite3_finalize(statement);
        return fail_sqlite(store, "cannot open an event");
    }
    sqlite3_finalize(statement);
    if (event_id != NULL) {
        *event_id = sqlite3_last_insert_rowid(store->db);
    }
    return true;
}

bool knvr_store_event_open(knvr_store *store, const char *camera, knvr_trigger trigger,
                           int64_t at, int64_t *event_id)
{
    return open_event(store, camera, trigger, at, event_id, NULL);
}

bool knvr_store_event_open_policy(knvr_store *store, const knvr_camera *policy,
                                  knvr_trigger trigger, int64_t at, int64_t *event_id)
{
    return policy && open_event(store, policy->name, trigger, at, event_id, policy);
}

bool knvr_store_event_touch(knvr_store *store, int64_t event_id)
{
    sqlite3_stmt *statement = NULL;
    bool ok;

    if (store == NULL) {
        return false;
    }
    if (sqlite3_prepare_v2(
            store->db,
            "UPDATE event SET motion_frames = motion_frames + 1 "
            "WHERE id = ?1 AND ended = 0;",
            -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot update an event");
    }
    (void)sqlite3_bind_int64(statement, 1, event_id);
    ok = sqlite3_step(statement) == SQLITE_DONE;
    sqlite3_finalize(statement);
    return ok;
}

bool knvr_store_event_close(knvr_store *store, int64_t event_id, int64_t at)
{
    sqlite3_stmt *statement = NULL;
    bool ok;

    if (store == NULL) {
        return false;
    }
    /* Only an open event is closed, so a second close is a no-op rather
     * than a rewrite of the end time: the quiet timer and a shutdown can
     * both reach for the same event. */
    if (sqlite3_prepare_v2(
            store->db, "UPDATE event SET ended = ?2 WHERE id = ?1 AND ended = 0;",
            -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot close an event");
    }
    (void)sqlite3_bind_int64(statement, 1, event_id);
    (void)sqlite3_bind_int64(statement, 2, at);
    ok = sqlite3_step(statement) == SQLITE_DONE;
    sqlite3_finalize(statement);
    return ok;
}

bool knvr_store_close_stale(knvr_store *store, const char *camera, int64_t at)
{
    sqlite3_stmt *statement = NULL;
    bool ok;

    if (store == NULL) {
        return false;
    }
    if (sqlite3_prepare_v2(
            store->db,
            "UPDATE event SET ended = ?2 WHERE ended = 0 AND "
            "(?1 = '' OR camera = ?1);",
            -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot close stale events");
    }
    (void)sqlite3_bind_text(statement, 1, camera != NULL ? camera : "", -1,
                            SQLITE_TRANSIENT);
    (void)sqlite3_bind_int64(statement, 2, at);
    ok = sqlite3_step(statement) == SQLITE_DONE;
    sqlite3_finalize(statement);
    return ok;
}

bool knvr_store_add_detection(
    knvr_store *store, const knvr_detection *detection)
{
    sqlite3_stmt *statement = NULL;
    bool ok;

    if (store == NULL || detection == NULL) {
        return false;
    }
    if (sqlite3_prepare_v2(
            store->db,
            "INSERT INTO detection "
            "(event, at, label, score, x, y, w, h, track, zone, active) "
            "VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11);",
            -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot record a detection");
    }
    (void)sqlite3_bind_int64(statement, 1, detection->event);
    (void)sqlite3_bind_int64(statement, 2, detection->at);
    (void)sqlite3_bind_text(statement, 3, detection->label, -1,
                            SQLITE_TRANSIENT);
    (void)sqlite3_bind_double(statement, 4, detection->score);
    (void)sqlite3_bind_int(statement, 5, detection->x);
    (void)sqlite3_bind_int(statement, 6, detection->y);
    (void)sqlite3_bind_int(statement, 7, detection->w);
    (void)sqlite3_bind_int(statement, 8, detection->h);
    (void)sqlite3_bind_int64(statement, 9, detection->track);
    sqlite3_bind_int(statement, 11, detection->active);
    (void)sqlite3_bind_text(statement, 10, detection->zone, -1,
                            SQLITE_TRANSIENT);
    ok = sqlite3_step(statement) == SQLITE_DONE;
    sqlite3_finalize(statement);
    if (!ok) {
        return fail_sqlite(store, "cannot record a detection");
    }

    /* Carried on the event so the common query - "what was probably a
     * person" - reads one table.  Only ever raised. */
    if (sqlite3_prepare_v2(
            store->db,
            "UPDATE event SET best_score = ?2, best_label = ?3 "
            "WHERE id = ?1 AND best_score < ?2;",
            -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot record a detection");
    }
    (void)sqlite3_bind_int64(statement, 1, detection->event);
    (void)sqlite3_bind_double(statement, 2, detection->score);
    (void)sqlite3_bind_text(statement, 3, detection->label, -1,
                            SQLITE_TRANSIENT);
    ok = sqlite3_step(statement) == SQLITE_DONE;
    sqlite3_finalize(statement);
    return ok;
}

bool knvr_store_add_media(
    knvr_store *store, int64_t event_id, const char *kind, const char *path)
{
    sqlite3_stmt *statement = NULL;
    struct stat info;
    int64_t bytes = 0;
    bool ok;

    if (store == NULL || kind == NULL || path == NULL) {
        return false;
    }
    /* Size recorded now, while the file is certainly there: the size cap
     * has to know what it is freeing, and stat-ing at prune time would
     * miss anything already deleted from underneath us. */
    if (stat(path, &info) == 0) {
        bytes = (int64_t)info.st_size;
    }
    if (sqlite3_prepare_v2(
            store->db,
            "INSERT INTO media (event, kind, path, bytes) "
            "VALUES (?1, ?2, ?3, ?4);",
            -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot record media");
    }
    (void)sqlite3_bind_int64(statement, 1, event_id);
    (void)sqlite3_bind_text(statement, 2, kind, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_text(statement, 3, path, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_int64(statement, 4, bytes);
    ok = sqlite3_step(statement) == SQLITE_DONE;
    sqlite3_finalize(statement);
    return ok;
}

/* -------------------------------- objects ------------------------------- */

/* Is `zone` already in a comma-separated list? */
static bool zone_listed(const char *list, const char *zone)
{
    const size_t length = strlen(zone);
    const char *at = list;

    if (length == 0u) {
        return true;
    }
    while ((at = strstr(at, zone)) != NULL) {
        const bool starts = at == list || at[-1] == ',';
        const bool ends = at[length] == '\0' || at[length] == ',';

        if (starts && ends) {
            return true;
        }
        at += length;
    }
    return false;
}

static void read_zones(const knvr_store *store, int64_t event, int64_t track,
                       char *out, size_t size)
{
    sqlite3_stmt *statement = NULL;

    out[0] = '\0';
    if (sqlite3_prepare_v2(store->db,
                           "SELECT zone FROM object WHERE event = ?1 AND "
                           "track = ?2;",
                           -1, &statement, NULL) != SQLITE_OK) {
        return;
    }
    (void)sqlite3_bind_int64(statement, 1, event);
    (void)sqlite3_bind_int64(statement, 2, track);
    if (sqlite3_step(statement) == SQLITE_ROW) {
        const unsigned char *zone = sqlite3_column_text(statement, 0);

        (void)snprintf(out, size, "%s", zone != NULL ? (const char *)zone : "");
    }
    sqlite3_finalize(statement);
}

bool knvr_store_put_object(knvr_store *store, const knvr_object *object)
{
    sqlite3_stmt *statement = NULL;
    char zones[KNVR_STORE_ZONES_MAX];
    bool ok;

    if (store == NULL || object == NULL) {
        return false;
    }
    /*
     * Zones accumulate rather than replace.  An object that crosses the
     * pavement into the drive has been in both, and "show me what came up
     * the drive" must find it after it has walked on to the porch.
     */
    read_zones(store, object->event, object->track, zones, sizeof(zones));
    if (object->zone[0] != '\0' && !zone_listed(zones, object->zone)) {
        const size_t used = strlen(zones);

        if (used + strlen(object->zone) + 2u < sizeof(zones)) {
            (void)snprintf(zones + used, sizeof(zones) - used, "%s%s",
                           used > 0u ? "," : "", object->zone);
        }
    }
    if (sqlite3_prepare_v2(
            store->db,
            "INSERT INTO object (event, track, camera, label, score, "
            "first_seen, last_seen, travelled, stationary, zone) "
            "VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10) "
            "ON CONFLICT(event, track) DO UPDATE SET "
            "label = excluded.label, "
            "score = MAX(object.score, excluded.score), "
            "last_seen = excluded.last_seen, "
            "travelled = excluded.travelled, "
            "stationary = excluded.stationary, "
            "zone = excluded.zone;",
            -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot record an object");
    }
    (void)sqlite3_bind_int64(statement, 1, object->event);
    (void)sqlite3_bind_int64(statement, 2, object->track);
    (void)sqlite3_bind_text(statement, 3, object->camera, -1,
                            SQLITE_TRANSIENT);
    (void)sqlite3_bind_text(statement, 4, object->label, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_double(statement, 5, object->score);
    (void)sqlite3_bind_int64(statement, 6, object->first_seen);
    (void)sqlite3_bind_int64(statement, 7, object->last_seen);
    (void)sqlite3_bind_int(statement, 8, object->travelled);
    (void)sqlite3_bind_int(statement, 9, object->stationary ? 1 : 0);
    (void)sqlite3_bind_text(statement, 10, zones, -1, SQLITE_TRANSIENT);
    ok = sqlite3_step(statement) == SQLITE_DONE;
    sqlite3_finalize(statement);
    if (!ok) {
        return fail_sqlite(store, "cannot record an object");
    }
    return true;
}

bool knvr_store_objects(
    const knvr_store *store, int64_t event_id, knvr_object *out,
    size_t capacity, size_t *count)
{
    knvr_store *mutable_store = (knvr_store *)store;
    sqlite3_stmt *statement = NULL;
    size_t total = 0u;

    if (count != NULL) {
        *count = 0u;
    }
    if (store == NULL) {
        return false;
    }
    if (sqlite3_prepare_v2(
            store->db,
            "SELECT id, event, track, camera, label, score, first_seen, "
            "last_seen, travelled, stationary, zone FROM object "
            "WHERE event = ?1 ORDER BY first_seen;",
            -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(mutable_store, "cannot query objects");
    }
    (void)sqlite3_bind_int64(statement, 1, event_id);
    while (sqlite3_step(statement) == SQLITE_ROW) {
        if (out != NULL && total < capacity) {
            knvr_object *object = &out[total];
            const unsigned char *camera = sqlite3_column_text(statement, 3);
            const unsigned char *label = sqlite3_column_text(statement, 4);
            const unsigned char *zone = sqlite3_column_text(statement, 10);

            (void)memset(object, 0, sizeof(*object));
            object->id = sqlite3_column_int64(statement, 0);
            object->event = sqlite3_column_int64(statement, 1);
            object->track = sqlite3_column_int64(statement, 2);
            (void)snprintf(object->camera, sizeof(object->camera), "%s",
                           camera != NULL ? (const char *)camera : "");
            (void)snprintf(object->label, sizeof(object->label), "%s",
                           label != NULL ? (const char *)label : "");
            object->score = sqlite3_column_double(statement, 5);
            object->first_seen = sqlite3_column_int64(statement, 6);
            object->last_seen = sqlite3_column_int64(statement, 7);
            object->travelled = sqlite3_column_int(statement, 8);
            object->stationary = sqlite3_column_int(statement, 9) != 0;
            (void)snprintf(object->zone, sizeof(object->zone), "%s",
                           zone != NULL ? (const char *)zone : "");
        }
        total++;
    }
    sqlite3_finalize(statement);
    if (count != NULL) {
        *count = total;
    }
    return true;
}

/* -------------------------------- the pulse ------------------------------ */

bool knvr_store_motion_sample(knvr_store *store, const char *camera, int64_t at,
                              float motion, float audio, bool has_regions)
{
    sqlite3_stmt *statement = NULL;
    bool ok;

    if (store == NULL || camera == NULL || camera[0] == '\0') {
        return false;
    }
    /* The larger of what is there and what just arrived, so the caller
     * can offer every frame without knowing which second it is in. */
    if (sqlite3_prepare_v2(
            store->db,
            "INSERT INTO pulse (camera, at, motion, audio, has_regions) "
            "VALUES (?1, ?2, ?3, ?4, ?5) "
            "ON CONFLICT(camera, at) DO UPDATE SET "
            "motion = MAX(pulse.motion, excluded.motion), "
            "has_regions = MAX(COALESCE(pulse.has_regions,pulse.motion>0), excluded.has_regions), "
            "audio = MAX(pulse.audio, excluded.audio);",
            -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot record the pulse");
    }
    (void)sqlite3_bind_text(statement, 1, camera, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_int64(statement, 2, at);
    (void)sqlite3_bind_double(statement, 3, (double)motion);
    sqlite3_bind_int(statement, 5, has_regions);
    (void)sqlite3_bind_double(statement, 4, (double)audio);
    ok = sqlite3_step(statement) == SQLITE_DONE;
    sqlite3_finalize(statement);
    return ok;
}

bool knvr_store_pulse(knvr_store *store, const char *camera, int64_t at, float motion, float audio)
{
    return knvr_store_motion_sample(store, camera, at, motion, audio, motion > 0.0f);
}

bool knvr_store_pulse_series(
    const knvr_store *store, const char *camera, int64_t from, int64_t to,
    knvr_pulse *out, size_t count)
{
    knvr_store *mutable_store = (knvr_store *)store;
    sqlite3_stmt *statement = NULL;
    int64_t span;

    if (store == NULL || out == NULL || count == 0u || to <= from) {
        return false;
    }
    span = to - from;
    for (size_t i = 0u; i < count; i++) {
        out[i].at = from + (int64_t)i * span / (int64_t)count;
        out[i].motion = 0.0f;
        out[i].audio = 0.0f;
    }
    if (sqlite3_prepare_v2(
            store->db,
            "SELECT at, motion, audio FROM pulse WHERE camera = ?1 AND "
            "at >= ?2 AND at < ?3;",
            -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(mutable_store, "cannot read the pulse");
    }
    (void)sqlite3_bind_text(statement, 1, camera, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_int64(statement, 2, from);
    (void)sqlite3_bind_int64(statement, 3, to);
    while (sqlite3_step(statement) == SQLITE_ROW) {
        const int64_t at = sqlite3_column_int64(statement, 0);
        const float motion = (float)sqlite3_column_double(statement, 1);
        const float audio = (float)sqlite3_column_double(statement, 2);
        /* Which bucket this second lands in.  Peak again on the way in:
         * a strip that means the loudest thing in each column is
         * readable, and one that means the average of an hour is a flat
         * line. */
        const size_t bucket =
            (size_t)(((at - from) * (int64_t)count) / span);

        if (bucket >= count) {
            continue;
        }
        if (motion > out[bucket].motion) { out[bucket].motion = motion; }
        if (audio > out[bucket].audio) { out[bucket].audio = audio; }
    }
    sqlite3_finalize(statement);
    return true;
}

/* -------------------------------- queries ------------------------------- */

void knvr_query_init(knvr_query *query)
{
    if (query != NULL) {
        (void)memset(query, 0, sizeof(*query));
        query->limit = DEFAULT_LIMIT;
    }
}

static void read_event(sqlite3_stmt *statement, knvr_event *out)
{
    const unsigned char *camera = sqlite3_column_text(statement, 1);
    const unsigned char *label = sqlite3_column_text(statement, 7);

    (void)memset(out, 0, sizeof(*out));
    out->id = sqlite3_column_int64(statement, 0);
    (void)snprintf(out->camera, sizeof(out->camera), "%s",
                   camera != NULL ? (const char *)camera : "");
    out->started = sqlite3_column_int64(statement, 2);
    out->ended = sqlite3_column_int64(statement, 3);
    out->trigger = (knvr_trigger)sqlite3_column_int(statement, 4);
    out->motion_frames = sqlite3_column_int64(statement, 5);
    (void)snprintf(out->severity, sizeof(out->severity), "%s", sqlite3_column_text(statement, 8));
    out->best_score = sqlite3_column_double(statement, 6);
    (void)snprintf(out->best_label, sizeof(out->best_label), "%s",
                   label != NULL ? (const char *)label : "");
}

bool knvr_store_events(
    const knvr_store *store, const knvr_query *query, knvr_event *out,
    size_t capacity, size_t *count)
{
    knvr_store *mutable_store = (knvr_store *)store;
    knvr_query defaults;
    sqlite3_stmt *statement = NULL;
    size_t total = 0u;

    if (count != NULL) {
        *count = 0u;
    }
    if (store == NULL) {
        return false;
    }
    if (query == NULL) {
        knvr_query_init(&defaults);
        query = &defaults;
    }
    if (sqlite3_prepare_v2(
            store->db,
            "SELECT id, camera, started, ended, trigger, motion_frames, "
            "best_score, best_label, severity FROM event WHERE "
            "(?7='' OR severity=?7) AND (?8=0 OR review_visible) AND "
            "(?1 = 0 OR started >= ?1) AND (?2 = 0 OR started <= ?2) AND "
            "(?3 = '' OR camera = ?3) AND best_score >= ?4 AND "
            /* An object's zone column is a list, so membership is a
             * bounded LIKE rather than equality. */
            "(?6 = '' OR EXISTS (SELECT 1 FROM object WHERE "
            "object.event = event.id AND "
            "(',' || object.zone || ',') LIKE ('%,' || ?6 || ',%'))) "
            "ORDER BY started DESC LIMIT ?5;",
            -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(mutable_store, "cannot query events");
    }
    (void)sqlite3_bind_int64(statement, 1, query->since);
    (void)sqlite3_bind_int64(statement, 2, query->until);
    (void)sqlite3_bind_text(statement, 3, query->camera, -1,
                            SQLITE_TRANSIENT);
    (void)sqlite3_bind_double(statement, 4, query->min_score);
    (void)sqlite3_bind_int(statement, 5,
                           query->limit > 0 ? query->limit : DEFAULT_LIMIT);
    (void)sqlite3_bind_text(statement, 6, query->zone, -1, SQLITE_TRANSIENT);
    sqlite3_bind_text(statement, 7, query->severity, -1, SQLITE_TRANSIENT);
    sqlite3_bind_int(statement, 8, query->review_only);
    while (sqlite3_step(statement) == SQLITE_ROW) {
        if (out != NULL && total < capacity) {
            read_event(statement, &out[total]);
        }
        total++;
    }
    sqlite3_finalize(statement);
    if (count != NULL) {
        *count = total;
    }
    return true;
}

bool knvr_store_recent_detections(
    const knvr_store *store, const char *camera, int64_t since,
    knvr_detection *out, size_t capacity, size_t *count)
{
    knvr_store *mutable_store = (knvr_store *)store;
    sqlite3_stmt *statement = NULL;
    size_t total = 0u;

    if (count != NULL) {
        *count = 0u;
    }
    if (store == NULL || camera == NULL || out == NULL || capacity == 0u) {
        return false;
    }
    /* By camera and time rather than by event, because the caller is a
     * viewer looking at a live picture: it knows which camera is on
     * screen and does not know, or want to know, which event is open. */
    if (sqlite3_prepare_v2(
            store->db,
            "SELECT d.event, d.at, d.label, d.score, d.x, d.y, d.w, d.h, "
            "d.track, d.zone, d.active FROM detection d JOIN event e ON d.event = e.id "
            "WHERE e.camera = ?1 AND d.at >= ?2 AND d.w > 0 "
            "ORDER BY d.at DESC LIMIT ?3;",
            -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(mutable_store, "cannot query recent detections");
    }
    (void)sqlite3_bind_text(statement, 1, camera, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_int64(statement, 2, since);
    (void)sqlite3_bind_int(statement, 3, (int)capacity);
    while (sqlite3_step(statement) == SQLITE_ROW && total < capacity) {
        const unsigned char *label = sqlite3_column_text(statement, 2);
        const unsigned char *zone = sqlite3_column_text(statement, 9);

        (void)memset(&out[total], 0, sizeof(out[total]));
        out[total].event = sqlite3_column_int64(statement, 0);
        out[total].at = sqlite3_column_int64(statement, 1);
        (void)snprintf(out[total].label, sizeof(out[total].label), "%s",
                       label != NULL ? (const char *)label : "");
        out[total].score = sqlite3_column_double(statement, 3);
        out[total].x = sqlite3_column_int(statement, 4);
        out[total].y = sqlite3_column_int(statement, 5);
        out[total].w = sqlite3_column_int(statement, 6);
        out[total].h = sqlite3_column_int(statement, 7);
        out[total].track = sqlite3_column_int64(statement, 8);
        out[total].active = sqlite3_column_int(statement, 10) != 0;
        (void)snprintf(out[total].zone, sizeof(out[total].zone), "%s",
                       zone != NULL ? (const char *)zone : "");
        total++;
    }
    sqlite3_finalize(statement);
    if (count != NULL) {
        *count = total;
    }
    return true;
}

bool knvr_store_detections(
    const knvr_store *store, int64_t event_id, knvr_detection *out,
    size_t capacity, size_t *count)
{
    knvr_store *mutable_store = (knvr_store *)store;
    sqlite3_stmt *statement = NULL;
    size_t total = 0u;

    if (count != NULL) {
        *count = 0u;
    }
    if (store == NULL) {
        return false;
    }
    if (sqlite3_prepare_v2(
            store->db,
            "SELECT event, at, label, score, x, y, w, h, track, zone, active "
            "FROM detection WHERE event = ?1 ORDER BY at;",
            -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(mutable_store, "cannot query detections");
    }
    (void)sqlite3_bind_int64(statement, 1, event_id);
    while (sqlite3_step(statement) == SQLITE_ROW) {
        if (out != NULL && total < capacity) {
            const unsigned char *label = sqlite3_column_text(statement, 2);
            const unsigned char *zone = sqlite3_column_text(statement, 9);

            (void)memset(&out[total], 0, sizeof(out[total]));
            out[total].event = sqlite3_column_int64(statement, 0);
            out[total].at = sqlite3_column_int64(statement, 1);
            (void)snprintf(out[total].label, sizeof(out[total].label), "%s",
                           label != NULL ? (const char *)label : "");
            out[total].score = sqlite3_column_double(statement, 3);
            out[total].x = sqlite3_column_int(statement, 4);
            out[total].y = sqlite3_column_int(statement, 5);
            out[total].w = sqlite3_column_int(statement, 6);
            out[total].h = sqlite3_column_int(statement, 7);
            out[total].track = sqlite3_column_int64(statement, 8);
            out[total].active = sqlite3_column_int(statement, 10) != 0;
            (void)snprintf(out[total].zone, sizeof(out[total].zone), "%s",
                           zone != NULL ? (const char *)zone : "");
        }
        total++;
    }
    sqlite3_finalize(statement);
    if (count != NULL) {
        *count = total;
    }
    return true;
}

bool knvr_store_media(
    const knvr_store *store, int64_t event_id, knvr_media *out,
    size_t capacity, size_t *count)
{
    knvr_store *mutable_store = (knvr_store *)store;
    sqlite3_stmt *statement = NULL;
    size_t total = 0u;

    if (count != NULL) {
        *count = 0u;
    }
    if (store == NULL) {
        return false;
    }
    if (sqlite3_prepare_v2(
            store->db,
            "SELECT kind, path, bytes FROM media WHERE event = ?1;",
            -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(mutable_store, "cannot read media");
    }
    (void)sqlite3_bind_int64(statement, 1, event_id);
    while (sqlite3_step(statement) == SQLITE_ROW) {
        if (out != NULL && total < capacity) {
            const unsigned char *kind = sqlite3_column_text(statement, 0);
            const unsigned char *path = sqlite3_column_text(statement, 1);

            (void)memset(&out[total], 0, sizeof(out[total]));
            (void)snprintf(out[total].kind, sizeof(out[total].kind), "%s",
                           kind != NULL ? (const char *)kind : "");
            (void)snprintf(out[total].path, sizeof(out[total].path), "%s",
                           path != NULL ? (const char *)path : "");
            out[total].bytes = sqlite3_column_int64(statement, 2);
        }
        total++;
    }
    sqlite3_finalize(statement);
    if (count != NULL) {
        *count = total;
    }
    return true;
}

/* ------------------------------- retention ------------------------------ */

/*
 * Unlink one event's media and drop the row.  The files go first: a row
 * removed before its files leaves footage nothing points at, which no
 * later prune will ever find.
 */
static bool remove_event(
    knvr_store *store, int64_t event_id, bool dry_run,
    knvr_prune_result *result)
{
    sqlite3_stmt *statement = NULL;

    if (sqlite3_prepare_v2(store->db,
                           "SELECT path, bytes FROM media WHERE event = ?1;",
                           -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot read media");
    }
    (void)sqlite3_bind_int64(statement, 1, event_id);
    while (sqlite3_step(statement) == SQLITE_ROW) {
        const unsigned char *path = sqlite3_column_text(statement, 0);
        const int64_t bytes = sqlite3_column_int64(statement, 1);

        if (path != NULL && !dry_run) {
            (void)unlink((const char *)path);
        }
        if (result != NULL) {
            result->media_removed++;
            result->bytes_freed += (uint64_t)(bytes > 0 ? bytes : 0);
        }
    }
    sqlite3_finalize(statement);

    if (!dry_run) {
        /* detection and media cascade from the foreign key. */
        if (sqlite3_prepare_v2(store->db, "DELETE FROM event WHERE id = ?1;",
                               -1, &statement, NULL) != SQLITE_OK) {
            return fail_sqlite(store, "cannot remove an event");
        }
        (void)sqlite3_bind_int64(statement, 1, event_id);
        if (sqlite3_step(statement) != SQLITE_DONE) {
            sqlite3_finalize(statement);
            return fail_sqlite(store, "cannot remove an event");
        }
        sqlite3_finalize(statement);
    }
    if (result != NULL) {
        result->events_removed++;
    }
    return true;
}

bool knvr_store_segment_activity(knvr_store *store, const char *camera, int64_t from,
                                 int64_t to, bool active_objects, bool *keep)
{
    sqlite3_stmt *statement = NULL;
    const char *sql = active_objects ?
        "SELECT EXISTS(SELECT 1 FROM detection d JOIN event e ON e.id=d.event "
        "WHERE d.active=1 AND d.at BETWEEN ?2 AND ?3 AND e.camera=?1)" :
        "SELECT EXISTS(SELECT 1 FROM pulse WHERE camera=?1 AND at BETWEEN ?2 AND ?3 "
        "AND COALESCE(has_regions,motion>0)) OR EXISTS(SELECT 1 FROM event WHERE camera=?1 AND started<=?3 "
        "AND (ended=0 OR ended>=?2))";
    if (!store || !camera || !keep ||
        sqlite3_prepare_v2(store->db, sql, -1, &statement, NULL) != SQLITE_OK) {
        return false;
    }
    sqlite3_bind_text(statement, 1, camera, -1, SQLITE_TRANSIENT);
    sqlite3_bind_int64(statement, 2, from);
    sqlite3_bind_int64(statement, 3, to);
    bool ok = sqlite3_step(statement) == SQLITE_ROW;
    if (ok) { *keep = sqlite3_column_int(statement, 0) != 0; }
    sqlite3_finalize(statement);
    return ok;
}

bool knvr_store_prune_age(
    knvr_store *store, const knvr_retention *rule, int64_t now,
    bool dry_run, knvr_prune_result *result)
{
    sqlite3_stmt *statement = NULL;
    int64_t cutoff;
    int64_t doomed[512];
    size_t count = 0u;

    if (result != NULL) {
        (void)memset(result, 0, sizeof(*result));
    }
    if (store == NULL || rule == NULL) {
        return false;
    }
    if (rule->days <= 0) {
        return true;   /* no age rule for this camera; not an error */
    }
    cutoff = now - (int64_t)rule->days * 86400;

    /* Collected before deleting: stepping a SELECT while DELETEing rows it
     * is walking is the kind of thing that works until it does not. */
    if (sqlite3_prepare_v2(
            store->db,
            "SELECT id FROM event WHERE ended > 0 AND ended < ?1 AND "
            "(?2 = '' OR camera = ?2) ORDER BY started LIMIT ?3;",
            -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot select expired events");
    }
    (void)sqlite3_bind_int64(statement, 1, cutoff);
    (void)sqlite3_bind_text(statement, 2, rule->camera, -1,
                            SQLITE_TRANSIENT);
    (void)sqlite3_bind_int(statement, 3,
                           (int)(sizeof(doomed) / sizeof(doomed[0])));
    while (sqlite3_step(statement) == SQLITE_ROW &&
           count < sizeof(doomed) / sizeof(doomed[0])) {
        doomed[count++] = sqlite3_column_int64(statement, 0);
    }
    sqlite3_finalize(statement);

    for (size_t i = 0u; i < count; i++) {
        if (!remove_event(store, doomed[i], dry_run, result)) {
            return false;
        }
    }
    return true;
}

bool knvr_store_prune_size(
    knvr_store *store, uint64_t limit_bytes, bool dry_run,
    knvr_prune_result *result)
{
    sqlite3_stmt *statement = NULL;
    uint64_t total = 0u;

    if (result != NULL) {
        (void)memset(result, 0, sizeof(*result));
    }
    if (store == NULL) {
        return false;
    }
    if (sqlite3_prepare_v2(store->db, "SELECT COALESCE(SUM(bytes), 0) FROM media;",
                           -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot measure the store");
    }
    if (sqlite3_step(statement) == SQLITE_ROW) {
        total = (uint64_t)sqlite3_column_int64(statement, 0);
    }
    sqlite3_finalize(statement);
    if (total <= limit_bytes) {
        return true;
    }

    /* Oldest first, one event at a time, stopping the moment the store is
     * under the cap.  Deleting a batch and re-measuring would overshoot,
     * and the footage removed past the cap is not recoverable. */
    while (total > limit_bytes) {
        int64_t oldest = 0;
        uint64_t before;

        if (sqlite3_prepare_v2(
                store->db, "SELECT id FROM event ORDER BY started LIMIT 1;",
                -1, &statement, NULL) != SQLITE_OK) {
            return fail_sqlite(store, "cannot select the oldest event");
        }
        if (sqlite3_step(statement) != SQLITE_ROW) {
            sqlite3_finalize(statement);
            break;   /* nothing left to remove */
        }
        oldest = sqlite3_column_int64(statement, 0);
        sqlite3_finalize(statement);

        before = result != NULL ? result->bytes_freed : 0u;
        if (!remove_event(store, oldest, dry_run, result)) {
            return false;
        }
        if (result != NULL) {
            const uint64_t freed = result->bytes_freed - before;

            total = freed >= total ? 0u : total - freed;
        }
        if (dry_run) {
            /* A dry run cannot shrink anything, so without this it would
             * walk the whole store reporting every event as doomed. */
            if (result == NULL || result->bytes_freed == before) {
                break;
            }
        }
    }
    return true;
}

/* ------------------------------- snapshots ------------------------------ */

bool knvr_store_put_snapshot(knvr_store *store, const knvr_snapshot *shot)
{
    sqlite3_stmt *statement = NULL;
    struct stat info;
    int64_t bytes = 0;
    bool ok;

    if (store == NULL || shot == NULL || shot->event <= 0) {
        return false;
    }
    if (stat(shot->path, &info) == 0) {
        bytes = (int64_t)info.st_size;
    }
    if (sqlite3_prepare_v2(
            store->db,
            "INSERT OR REPLACE INTO snapshot "
            "(event, camera, at, label, score, zone, path, bytes) "
            "VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8);",
            -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot record a snapshot");
    }
    (void)sqlite3_bind_int64(statement, 1, shot->event);
    (void)sqlite3_bind_text(statement, 2, shot->camera, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_int64(statement, 3, shot->at);
    (void)sqlite3_bind_text(statement, 4, shot->label, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_double(statement, 5, shot->score);
    (void)sqlite3_bind_text(statement, 6, shot->zone, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_text(statement, 7, shot->path, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_int64(statement, 8, bytes);
    ok = sqlite3_step(statement) == SQLITE_DONE;
    sqlite3_finalize(statement);
    return ok;
}

static void read_snapshot(sqlite3_stmt *statement, knvr_snapshot *out)
{
    const unsigned char *text;

    (void)memset(out, 0, sizeof(*out));
    out->event = sqlite3_column_int64(statement, 0);
    text = sqlite3_column_text(statement, 1);
    (void)snprintf(out->camera, sizeof(out->camera), "%s",
                   text != NULL ? (const char *)text : "");
    out->at = sqlite3_column_int64(statement, 2);
    text = sqlite3_column_text(statement, 3);
    (void)snprintf(out->label, sizeof(out->label), "%s",
                   text != NULL ? (const char *)text : "");
    out->score = sqlite3_column_double(statement, 4);
    text = sqlite3_column_text(statement, 5);
    (void)snprintf(out->zone, sizeof(out->zone), "%s",
                   text != NULL ? (const char *)text : "");
    text = sqlite3_column_text(statement, 6);
    (void)snprintf(out->path, sizeof(out->path), "%s",
                   text != NULL ? (const char *)text : "");
}

bool knvr_store_snapshots(
    const knvr_store *store, const char *camera, int64_t event,
    knvr_snapshot *out, size_t capacity, size_t *count)
{
    knvr_store *mutable_store = (knvr_store *)store;
    sqlite3_stmt *statement = NULL;
    size_t found = 0u;

    if (count != NULL) {
        *count = 0u;
    }
    if (store == NULL || out == NULL) {
        return false;
    }
    if (sqlite3_prepare_v2(
            store->db,
            "SELECT event, camera, at, label, score, zone, path FROM snapshot "
            "WHERE (?1 = '' OR camera = ?1) AND (?2 = 0 OR event = ?2) "
            "ORDER BY at DESC LIMIT ?3;",
            -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(mutable_store, "cannot read snapshots");
    }
    (void)sqlite3_bind_text(statement, 1, camera != NULL ? camera : "", -1,
                            SQLITE_TRANSIENT);
    (void)sqlite3_bind_int64(statement, 2, event);
    (void)sqlite3_bind_int64(statement, 3, (int64_t)capacity);
    while (found < capacity && sqlite3_step(statement) == SQLITE_ROW) {
        read_snapshot(statement, &out[found++]);
    }
    sqlite3_finalize(statement);
    if (count != NULL) {
        *count = found;
    }
    return true;
}

bool knvr_store_prune_snapshots(
    knvr_store *store, const char *camera, int days, int64_t now,
    bool dry_run, knvr_prune_result *result)
{
    sqlite3_stmt *statement = NULL;

    if (result != NULL) {
        (void)memset(result, 0, sizeof(*result));
    }
    if (store == NULL || camera == NULL) {
        return false;
    }
    if (days <= 0) {
        return true;
    }
    if (sqlite3_prepare_v2(store->db,
                           "SELECT path, bytes FROM snapshot "
                           "WHERE camera = ?1 AND at < ?2;",
                           -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot select expired snapshots");
    }
    (void)sqlite3_bind_text(statement, 1, camera, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_int64(statement, 2, now - (int64_t)days * 86400);
    while (sqlite3_step(statement) == SQLITE_ROW) {
        const unsigned char *path = sqlite3_column_text(statement, 0);
        const int64_t bytes = sqlite3_column_int64(statement, 1);

        if (path != NULL && !dry_run) {
            (void)unlink((const char *)path);
        }
        if (result != NULL) {
            result->media_removed++;
            result->bytes_freed += (uint64_t)(bytes > 0 ? bytes : 0);
        }
    }
    sqlite3_finalize(statement);
    if (dry_run) {
        return true;
    }
    if (sqlite3_prepare_v2(store->db,
                           "DELETE FROM snapshot WHERE camera = ?1 AND at < ?2;",
                           -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot remove expired snapshots");
    }
    (void)sqlite3_bind_text(statement, 1, camera, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_int64(statement, 2, now - (int64_t)days * 86400);
    if (sqlite3_step(statement) != SQLITE_DONE) {
        sqlite3_finalize(statement);
        return fail_sqlite(store, "cannot remove expired snapshots");
    }
    sqlite3_finalize(statement);
    return true;
}

bool knvr_store_snapshot_cameras(const knvr_store *store, char (*out)[64],
                                 size_t capacity, size_t *count)
{
    knvr_store *mutable_store = (knvr_store *)store;
    sqlite3_stmt *statement = NULL;
    size_t found = 0u;

    if (count != NULL) {
        *count = 0u;
    }
    if (store == NULL || out == NULL) {
        return false;
    }
    if (sqlite3_prepare_v2(store->db,
                           "SELECT DISTINCT camera FROM snapshot ORDER BY 1;",
                           -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(mutable_store, "cannot read snapshot cameras");
    }
    while (found < capacity && sqlite3_step(statement) == SQLITE_ROW) {
        const unsigned char *name = sqlite3_column_text(statement, 0);

        (void)snprintf(out[found++], 64, "%s",
                       name != NULL ? (const char *)name : "");
    }
    sqlite3_finalize(statement);
    if (count != NULL) {
        *count = found;
    }
    return true;
}

/* ------------------------------- findings -------------------------------- */

bool knvr_store_finding_repeats(const knvr_store *store,
                                const knvr_finding *finding, int repeat,
                                bool *repeats)
{
    knvr_store *mutable_store = (knvr_store *)store;
    sqlite3_stmt *statement = NULL;

    if (repeats != NULL) {
        *repeats = false;
    }
    if (store == NULL || finding == NULL || repeats == NULL) {
        return false;
    }
    if (repeat <= 0) {
        return true;
    }
    if (sqlite3_prepare_v2(store->db,
                           "SELECT 1 FROM finding WHERE camera = ?1 AND "
                           "detector = ?2 AND label = ?3 AND at > ?4 AND "
                           "at < ?5 LIMIT 1;",
                           -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(mutable_store, "cannot read findings");
    }
    (void)sqlite3_bind_text(statement, 1, finding->camera, -1,
                            SQLITE_TRANSIENT);
    (void)sqlite3_bind_text(statement, 2, finding->detector, -1,
                            SQLITE_TRANSIENT);
    (void)sqlite3_bind_text(statement, 3, finding->label, -1,
                            SQLITE_TRANSIENT);
    /* Both directions: a sweep can land behind what live already saw. */
    (void)sqlite3_bind_int64(statement, 4, finding->at - repeat);
    (void)sqlite3_bind_int64(statement, 5, finding->at + repeat);
    *repeats = sqlite3_step(statement) == SQLITE_ROW;
    sqlite3_finalize(statement);
    return true;
}

bool knvr_store_add_finding(knvr_store *store, const knvr_finding *finding,
                            int repeat, bool *stored)
{
    sqlite3_stmt *statement = NULL;
    bool repeats = false;
    int status;

    if (stored != NULL) {
        *stored = false;
    }
    if (store == NULL || finding == NULL || finding->camera[0] == '\0' ||
        finding->detector[0] == '\0') {
        return false;
    }
    if (!knvr_store_finding_repeats(store, finding, repeat, &repeats)) {
        return false;
    }
    if (repeats) {
        return true;
    }
    if (sqlite3_prepare_v2(store->db,
                           "INSERT INTO finding (camera, detector, at, label, "
                           "score, x, y, w, h, mode, event, frame_w, frame_h) "
                           "VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, "
                           "?11, ?12, ?13);",
                           -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot store a finding");
    }
    (void)sqlite3_bind_text(statement, 1, finding->camera, -1,
                            SQLITE_TRANSIENT);
    (void)sqlite3_bind_text(statement, 2, finding->detector, -1,
                            SQLITE_TRANSIENT);
    (void)sqlite3_bind_int64(statement, 3, finding->at);
    (void)sqlite3_bind_text(statement, 4, finding->label, -1,
                            SQLITE_TRANSIENT);
    (void)sqlite3_bind_double(statement, 5, (double)finding->score);
    (void)sqlite3_bind_int(statement, 6, finding->x);
    (void)sqlite3_bind_int(statement, 7, finding->y);
    (void)sqlite3_bind_int(statement, 8, finding->w);
    (void)sqlite3_bind_int(statement, 9, finding->h);
    (void)sqlite3_bind_text(statement, 10, finding->mode, -1,
                            SQLITE_TRANSIENT);
    (void)sqlite3_bind_int64(statement, 11, finding->event);
    (void)sqlite3_bind_int(statement, 12, finding->frame_w);
    (void)sqlite3_bind_int(statement, 13, finding->frame_h);
    status = sqlite3_step(statement);
    sqlite3_finalize(statement);
    if (status != SQLITE_DONE) {
        return fail_sqlite(store, "cannot store a finding");
    }
    if (stored != NULL) {
        *stored = true;
    }
    return true;
}

static void copy_column(sqlite3_stmt *statement, int column, char *out,
                        size_t size)
{
    const unsigned char *text = sqlite3_column_text(statement, column);

    (void)snprintf(out, size, "%s", text != NULL ? (const char *)text : "");
}

bool knvr_store_findings(const knvr_store *store, const char *camera,
                         const char *detector, knvr_finding *out,
                         size_t capacity, size_t *count)
{
    knvr_store *mutable_store = (knvr_store *)store;
    sqlite3_stmt *statement = NULL;
    size_t total = 0u;

    if (count != NULL) {
        *count = 0u;
    }
    if (store == NULL) {
        return false;
    }
    if (sqlite3_prepare_v2(store->db,
                           "SELECT camera, detector, at, label, score, x, y, "
                           "w, h, mode, event, id, frame_w, frame_h "
                           "FROM finding "
                           "WHERE (?1 = '' OR camera = ?1) AND "
                           "(?2 = '' OR detector = ?2) "
                           "ORDER BY at DESC, id DESC;",
                           -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(mutable_store, "cannot read findings");
    }
    (void)sqlite3_bind_text(statement, 1, camera != NULL ? camera : "", -1,
                            SQLITE_TRANSIENT);
    (void)sqlite3_bind_text(statement, 2, detector != NULL ? detector : "",
                            -1, SQLITE_TRANSIENT);
    while (sqlite3_step(statement) == SQLITE_ROW) {
        if (out != NULL && total < capacity) {
            knvr_finding *row = &out[total];

            (void)memset(row, 0, sizeof(*row));
            copy_column(statement, 0, row->camera, sizeof(row->camera));
            copy_column(statement, 1, row->detector, sizeof(row->detector));
            row->at = sqlite3_column_int64(statement, 2);
            copy_column(statement, 3, row->label, sizeof(row->label));
            row->score = (float)sqlite3_column_double(statement, 4);
            row->x = sqlite3_column_int(statement, 5);
            row->y = sqlite3_column_int(statement, 6);
            row->w = sqlite3_column_int(statement, 7);
            row->h = sqlite3_column_int(statement, 8);
            copy_column(statement, 9, row->mode, sizeof(row->mode));
            row->event = sqlite3_column_int64(statement, 10);
            row->id = sqlite3_column_int64(statement, 11);
            row->frame_w = sqlite3_column_int(statement, 12);
            row->frame_h = sqlite3_column_int(statement, 13);
        }
        total++;
    }
    sqlite3_finalize(statement);
    if (count != NULL) {
        *count = total;
    }
    return true;
}

bool knvr_store_set_verdict(knvr_store *store, int64_t finding,
                            const char *verdict, const char *label,
                            int64_t at)
{
    sqlite3_stmt *statement = NULL;
    bool clear;
    int status;

    if (store == NULL || verdict == NULL) {
        return false;
    }
    clear = strcmp(verdict, "clear") == 0;
    if (!clear && strcmp(verdict, "agree") != 0 &&
        strcmp(verdict, "disagree") != 0) {
        (void)snprintf(store->error, sizeof(store->error), "%s",
                       "a verdict is agree, disagree or clear");
        return false;
    }
    if (sqlite3_prepare_v2(store->db, "SELECT 1 FROM finding WHERE id = ?1;",
                           -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot read findings");
    }
    (void)sqlite3_bind_int64(statement, 1, finding);
    status = sqlite3_step(statement);
    sqlite3_finalize(statement);
    if (status != SQLITE_ROW) {
        (void)snprintf(store->error, sizeof(store->error), "%s",
                       "no finding has that id");
        return false;
    }
    if (sqlite3_prepare_v2(
            store->db,
            clear ? "DELETE FROM verdict WHERE finding = ?1;"
                  : "INSERT OR REPLACE INTO verdict (finding, verdict, label, "
                    "at) VALUES (?1, ?2, ?3, ?4);",
            -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot store a verdict");
    }
    (void)sqlite3_bind_int64(statement, 1, finding);
    if (!clear) {
        (void)sqlite3_bind_text(statement, 2, verdict, -1, SQLITE_TRANSIENT);
        (void)sqlite3_bind_text(statement, 3, label != NULL ? label : "", -1,
                                SQLITE_TRANSIENT);
        (void)sqlite3_bind_int64(statement, 4, at);
    }
    status = sqlite3_step(statement);
    sqlite3_finalize(statement);
    if (status != SQLITE_DONE) {
        return fail_sqlite(store, "cannot store a verdict");
    }
    return true;
}

int64_t knvr_store_last_id(const knvr_store *store)
{
    return store != NULL ? (int64_t)sqlite3_last_insert_rowid(store->db) : 0;
}

bool knvr_store_request_retrain(knvr_store *store, const char *detector,
                                int64_t at)
{
    sqlite3_stmt *statement = NULL;
    int status;

    if (store == NULL || detector == NULL || detector[0] == '\0') {
        return false;
    }
    if (sqlite3_prepare_v2(store->db,
                           "INSERT OR REPLACE INTO retrain (detector, at) "
                           "VALUES (?1, ?2);",
                           -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot store a retrain request");
    }
    (void)sqlite3_bind_text(statement, 1, detector, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_int64(statement, 2, at);
    status = sqlite3_step(statement);
    sqlite3_finalize(statement);
    if (status != SQLITE_DONE) {
        return fail_sqlite(store, "cannot store a retrain request");
    }
    return true;
}

bool knvr_store_prune_findings(knvr_store *store, const char *camera,
                               int days, int64_t now, size_t *removed)
{
    sqlite3_stmt *statement = NULL;
    int status;

    if (removed != NULL) {
        *removed = 0u;
    }
    if (store == NULL || camera == NULL) {
        return false;
    }
    if (days <= 0) {
        return true;
    }
    if (sqlite3_prepare_v2(store->db,
                           "DELETE FROM finding WHERE camera = ?1 AND at < ?2;",
                           -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot prune findings");
    }
    (void)sqlite3_bind_text(statement, 1, camera, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_int64(statement, 2, now - (int64_t)days * 86400);
    status = sqlite3_step(statement);
    sqlite3_finalize(statement);
    if (status != SQLITE_DONE) {
        return fail_sqlite(store, "cannot prune findings");
    }
    if (removed != NULL) {
        *removed = (size_t)sqlite3_changes(store->db);
    }
    /* Verdicts go with their findings. */
    (void)sqlite3_exec(store->db,
                       "DELETE FROM verdict WHERE finding NOT IN "
                       "(SELECT id FROM finding);",
                       NULL, NULL, NULL);
    return true;
}

bool knvr_store_prune_swept(knvr_store *store, const char *camera, int days,
                            int64_t now)
{
    sqlite3_stmt *statement = NULL;

    if (store == NULL || camera == NULL) {
        return false;
    }
    if (days <= 0) {
        return true;
    }
    /* Sweep progress for segments retention has already taken.  Segment
     * names are local start times, so they compare as strings. */
    {
        char cutoff[32];
        const time_t limit = (time_t)(now - (int64_t)days * 86400);
        struct tm local;

        if (localtime_r(&limit, &local) != NULL &&
            strftime(cutoff, sizeof(cutoff), "%Y-%m-%d_%H.%M.%S", &local) > 0u &&
            sqlite3_prepare_v2(store->db,
                               "DELETE FROM swept WHERE camera = ?1 AND "
                               "segment < ?2;",
                               -1, &statement, NULL) == SQLITE_OK) {
            (void)sqlite3_bind_text(statement, 1, camera, -1,
                                    SQLITE_TRANSIENT);
            (void)sqlite3_bind_text(statement, 2, cutoff, -1,
                                    SQLITE_TRANSIENT);
            (void)sqlite3_step(statement);
            sqlite3_finalize(statement);
        }
    }
    return true;
}

bool knvr_store_swept(const knvr_store *store, const char *camera,
                      const char *detector, const char *segment, bool *done)
{
    knvr_store *mutable_store = (knvr_store *)store;
    sqlite3_stmt *statement = NULL;

    if (done != NULL) {
        *done = false;
    }
    if (store == NULL || camera == NULL || detector == NULL ||
        segment == NULL || done == NULL) {
        return false;
    }
    if (sqlite3_prepare_v2(store->db,
                           "SELECT 1 FROM swept WHERE camera = ?1 AND "
                           "detector = ?2 AND segment = ?3;",
                           -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(mutable_store, "cannot read sweep progress");
    }
    (void)sqlite3_bind_text(statement, 1, camera, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_text(statement, 2, detector, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_text(statement, 3, segment, -1, SQLITE_TRANSIENT);
    *done = sqlite3_step(statement) == SQLITE_ROW;
    sqlite3_finalize(statement);
    return true;
}

bool knvr_store_mark_swept(knvr_store *store, const char *camera,
                           const char *detector, const char *segment)
{
    sqlite3_stmt *statement = NULL;
    int status;

    if (store == NULL || camera == NULL || detector == NULL ||
        segment == NULL) {
        return false;
    }
    if (sqlite3_prepare_v2(store->db,
                           "INSERT OR IGNORE INTO swept (camera, detector, "
                           "segment) VALUES (?1, ?2, ?3);",
                           -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot record sweep progress");
    }
    (void)sqlite3_bind_text(statement, 1, camera, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_text(statement, 2, detector, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_text(statement, 3, segment, -1, SQLITE_TRANSIENT);
    status = sqlite3_step(statement);
    sqlite3_finalize(statement);
    return status == SQLITE_DONE || fail_sqlite(store, "cannot record sweep progress");
}

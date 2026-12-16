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
#include <errno.h>
#include <fcntl.h>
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
    bool preview;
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
    "BEGIN IMMEDIATE;"
    "CREATE TABLE IF NOT EXISTS event ("
    "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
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
    "CREATE TRIGGER IF NOT EXISTS detection_summary AFTER INSERT ON detection BEGIN "
    "UPDATE event SET best_score=NEW.score,best_label=NEW.label "
    "WHERE id=NEW.event AND best_score<NEW.score; END;"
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
/* Compare centers in doubled pixel coordinates. Requiring 70% intersection
 * over union is equivalent to 17 times the intersection covering at least
 * 7 times the sum of the areas. Keep the products in floating point. */
#define CENTER_DELTA(p, pos, size) \
    "(2.0*(NEW." pos "-" p "." pos ")+NEW." size "-" p "." size ")"
#define SAME_CAR_BOX(p, limit) \
    "NEW.zone=" p ".zone AND " p ".w>0 AND " p ".h>0 AND " \
    CENTER_DELTA(p,"x","w") "*" CENTER_DELTA(p,"x","w") "+" \
    CENTER_DELTA(p,"y","h") "*" CENTER_DELTA(p,"y","h") "<=4*" limit "*" limit " AND " \
    "17.0*max(0,min(NEW.x+NEW.w," p ".x+" p ".w)-max(NEW.x," p ".x))" \
    "*max(0,min(NEW.y+NEW.h," p ".y+" p ".h)-max(NEW.y," p ".y))" \
    ">=7.0*NEW.w*NEW.h+7.0*" p ".w*" p ".h"

#define DETECTION_ZONE "(alert_zones='' OR (NEW.zone<>'' AND " \
    "instr(','||alert_zones||',', ','||NEW.zone||',')>0))"
#define ALERT_LABEL "instr(','||alert_labels||',', ','||NEW.label||',')>0"
#define CHECK_CAR "(NEW.label='car' AND car_repeat_seconds>0 AND " \
    "NEW.track>0 AND NEW.w>0 AND NEW.h>0)"

/* Save one reference box when a car raises an alert. Repeated detections
 * never move the reference or extend its lifetime. Require a match against
 * the first car of this event too, so another track or a car moving across
 * several occupied parking spaces can still promote the event. */
#define CAR_ALERT \
    "INSERT INTO car_alert(event,camera,at,x,y,w,h,zone) " \
    "SELECT id,camera,NEW.at,NEW.x,NEW.y,NEW.w,NEW.h,NEW.zone FROM event " \
    "WHERE id=NEW.event AND severity='detection' AND " CHECK_CAR " AND " \
    ALERT_LABEL " AND " DETECTION_ZONE " AND NOT (" \
    "EXISTS(SELECT 1 FROM car_alert a WHERE a.camera=event.camera " \
    "AND a.at>NEW.at-event.car_repeat_seconds AND a.at<=NEW.at " \
    "AND a.event<NEW.event AND " SAME_CAR_BOX("a","16") ") AND " \
    "(SELECT d.track=NEW.track AND " SAME_CAR_BOX("d","18") \
    " FROM detection d WHERE d.event=NEW.event AND d.label='car' ORDER BY d.rowid LIMIT 1));"
#define CAR_GATE \
    " AND (NOT " CHECK_CAR " OR EXISTS(SELECT 1 FROM car_alert WHERE event=NEW.event))"

/* Snapshot the review lists on each event. Reanalysis, live detections and
 * findings then classify against the same rules, in the inserting transaction. */
#define REVIEW_TRIGGER(table, zone_test, prepare, gate) \
    "CREATE TRIGGER IF NOT EXISTS review_" table " AFTER INSERT ON " table \
    " WHEN NEW.event <> 0 BEGIN " prepare \
    "UPDATE event SET severity='alert' WHERE id=NEW.event AND " \
    ALERT_LABEL " AND " zone_test gate ";" \
    "UPDATE event SET review_visible=1 WHERE id=NEW.event AND review_visible=0 AND " \
    "(severity='alert' OR instr(','||detection_labels||',', ','||NEW.label||',')>0); END;"

static bool migrate_review(sqlite3 *db)
{
    /* Replace the earlier trigger only once, in the schema transaction. */
    if (sqlite3_table_column_metadata(db, NULL, "event", "car_repeat_seconds",
                                      NULL, NULL, NULL, NULL, NULL) != SQLITE_OK &&
        sqlite3_exec(db, "ALTER TABLE event ADD COLUMN car_repeat_seconds "
                         "INTEGER NOT NULL DEFAULT 0;"
                         "DROP TRIGGER IF EXISTS review_detection;",
                     NULL, NULL, NULL) != SQLITE_OK) {
        return false;
    }
    return knvr_sqlite_add_column(db, "event", "severity", "TEXT") &&
           knvr_sqlite_add_column(db, "event", "review_visible", "INTEGER NOT NULL DEFAULT 1") &&
           knvr_sqlite_add_column(db, "event", "alert_labels", "TEXT NOT NULL DEFAULT 'person,car'") &&
           knvr_sqlite_add_column(db, "event", "alert_zones", "TEXT NOT NULL DEFAULT ''") &&
           knvr_sqlite_add_column(db, "event", "detection_labels", "TEXT NOT NULL DEFAULT ''") &&
           /* When a person marked it reviewed; 0 means nobody has yet. */
           knvr_sqlite_add_column(db, "event", "reviewed", "INTEGER NOT NULL DEFAULT 0") &&
           knvr_sqlite_add_column(db, "finding", "reviewed", "INTEGER NOT NULL DEFAULT 0") &&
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
               REVIEW_TRIGGER("finding", "alert_zones=''", "", ""),
               NULL, NULL, NULL) == SQLITE_OK &&
           sqlite3_exec(db,
               "CREATE TABLE IF NOT EXISTS car_alert ("
               " event INTEGER PRIMARY KEY REFERENCES event(id) ON DELETE CASCADE,"
               " camera TEXT NOT NULL, at INTEGER NOT NULL, zone TEXT NOT NULL,"
               " x INTEGER NOT NULL, y INTEGER NOT NULL, w INTEGER NOT NULL, h INTEGER NOT NULL);"
               "CREATE INDEX IF NOT EXISTS car_alert_by_time ON car_alert(camera,at);"
               REVIEW_TRIGGER("detection", DETECTION_ZONE, CAR_ALERT, CAR_GATE),
               NULL, NULL, NULL) == SQLITE_OK;
}

static bool migrate_media(sqlite3 *db)
{
    sqlite3_stmt *index = NULL;
    if (sqlite3_prepare_v2(db, "SELECT 1 FROM sqlite_master WHERE "
                                "type='index' AND name='media_identity'", -1,
                           &index, NULL) != SQLITE_OK) return false;
    int rc = sqlite3_step(index);
    sqlite3_finalize(index);
    if (rc == SQLITE_ROW) return true;
    if (rc != SQLITE_DONE) return false;
    return sqlite3_exec(db,
        "DELETE FROM media WHERE rowid NOT IN "
        "(SELECT MAX(rowid) FROM media GROUP BY event,kind,path);"
        "CREATE UNIQUE INDEX IF NOT EXISTS media_identity ON media(event,kind,path);", NULL, NULL, NULL) == SQLITE_OK;
}

static bool migrate(sqlite3 *db)
{
    return migrate_media(db) &&
           sqlite3_exec(db, "CREATE TABLE IF NOT EXISTS sweep_clock (camera TEXT, "
                        "detector TEXT, origin INTEGER NOT NULL, PRIMARY KEY(camera,detector))",
                        NULL, NULL, NULL) == SQLITE_OK &&
           knvr_sqlite_add_column(db, "swept", "next_frame",
                                 "INTEGER NOT NULL DEFAULT -1") &&
           knvr_sqlite_add_column(db, "swept", "visited",
                                  "INTEGER NOT NULL DEFAULT 0") &&
           knvr_sqlite_add_column(db, "detection", "track",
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
    return knvr_store_open_report(out, path, NULL, 0);
}

bool knvr_store_open_report(knvr_store **out, const char *path,
                            char *error, size_t capacity)
{
    knvr_store *store;
    char resolved[KNVR_PATH_MAX];
    char *message = NULL;

    if (error && capacity) snprintf(error, capacity, "cannot open the event store");
    if (out == NULL) {
        return false;
    }
    *out = NULL;
    store = calloc(1u, sizeof(*store));
    if (store == NULL) {
        return false;
    }
    if (path == NULL) {
        if (!knvr_paths_state_db(resolved, sizeof(resolved), "events.db")) {
            if (error && capacity) snprintf(error, capacity,
                "cannot open the event store: %s", strerror(errno));
            free(store);
            return false;
        }
        path = resolved;
    }
    if (sqlite3_open(path, &store->db) != SQLITE_OK) {
        (void)fail_sqlite(store, "cannot open the event store");
        if (error && capacity) snprintf(error, capacity, "%s", store->error);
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
        if (error && capacity) snprintf(error, capacity, "%s", store->error);
        sqlite3_close(store->db);
        free(store);
        return false;
    }
    if (!migrate(store->db)) {
        (void)fail_sqlite(store, "cannot bring the event store up to date");
        if (error && capacity) snprintf(error, capacity, "%s", store->error);
        sqlite3_close(store->db);
        free(store);
        return false;
    }
    /* Older databases used a reusable rowid. Preserve the high-water mark
     * without rebuilding live tables or disturbing their foreign keys. */
    if (sqlite3_exec(store->db,
        "CREATE TABLE IF NOT EXISTS event_serial(slot INTEGER PRIMARY KEY, value INTEGER NOT NULL);"
        "INSERT OR IGNORE INTO event_serial SELECT 1,MAX("
        " COALESCE((SELECT MAX(id) FROM event),0),"
        " COALESCE((SELECT MAX(event) FROM snapshot),0),"
        " COALESCE((SELECT MAX(event) FROM finding),0)) "
        "WHERE NOT EXISTS(SELECT 1 FROM event_serial WHERE slot=1);"
        "CREATE TRIGGER IF NOT EXISTS advance_event_serial AFTER INSERT ON event BEGIN "
        " UPDATE event_serial SET value=MAX(value,NEW.id) WHERE slot=1; END;"
        "CREATE TABLE IF NOT EXISTS pending_clip("
        " event INTEGER PRIMARY KEY REFERENCES event(id) ON DELETE CASCADE);"
        "CREATE TRIGGER IF NOT EXISTS finish_pending_clip AFTER INSERT ON media "
        " WHEN NEW.kind IN ('clip','partial') BEGIN "
        " DELETE FROM pending_clip WHERE event=NEW.event; END;"
        "COMMIT;",
        NULL, NULL, NULL) != SQLITE_OK) {
        (void)fail_sqlite(store, "cannot initialize event numbering or clip queue");
        if (error && capacity) snprintf(error, capacity, "%s", store->error);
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

static bool event_open_locked(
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
            "INSERT INTO event (id, camera, started, trigger, motion_frames, severity, "
            "alert_labels, alert_zones, detection_labels, review_visible, car_repeat_seconds) "
            "SELECT value+1, ?1, ?2, ?3, 1, 'detection', ?4, ?5, ?6, ?6='', ?7 "
            "FROM event_serial WHERE slot=1;",
            -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot open an event");
    }
    (void)sqlite3_bind_text(statement, 1, camera, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_int64(statement, 2, at);
    (void)sqlite3_bind_int(statement, 3, (int)trigger);
    sqlite3_bind_text(statement, 4, policy ? policy->alert_labels : "person,car", -1, SQLITE_TRANSIENT);
    sqlite3_bind_text(statement, 5, policy ? policy->alert_zones : "", -1, SQLITE_TRANSIENT);
    sqlite3_bind_text(statement, 6, policy ? policy->detection_labels : "", -1, SQLITE_TRANSIENT);
    sqlite3_bind_int(statement, 7, policy ? policy->car_repeat_seconds : 0);
    if (sqlite3_step(statement) != SQLITE_DONE) {
        sqlite3_finalize(statement);
        return fail_sqlite(store, "cannot open an event");
    }
    sqlite3_finalize(statement);
    /* Commit the request with the event. A power loss can happen while
     * the event is open, while it waits for rotation or during the cut. */
    int64_t id = sqlite3_last_insert_rowid(store->db);
    if (policy && policy->record == KNVR_RECORD_CLIPS &&
        sqlite3_exec(store->db, "INSERT INTO pending_clip(event) VALUES(last_insert_rowid());",
                     NULL, NULL, NULL) != SQLITE_OK)
        return fail_sqlite(store, "cannot queue an event clip");
    if (event_id != NULL) *event_id = id;
    return true;
}

/* One event, opened in a transaction of its own so its number is reserved
 * from the serial and the insert together. */
static bool open_event(knvr_store *store, const char *camera, knvr_trigger trigger,
                       int64_t at, int64_t *event_id, const knvr_camera *policy)
{
    int64_t id = 0;
    if (!store || !camera || !*camera) return false;
    if (sqlite3_exec(store->db, "BEGIN IMMEDIATE", NULL, NULL, NULL) != SQLITE_OK)
        return fail_sqlite(store, "cannot reserve event writer");
    if (event_open_locked(store, camera, trigger, at, &id, policy) &&
        sqlite3_exec(store->db, "COMMIT", NULL, NULL, NULL) == SQLITE_OK) {
        if (event_id) *event_id = id;
        return true;
    }
    (void)sqlite3_exec(store->db, "ROLLBACK", NULL, NULL, NULL);
    return false;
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
    /* Each committed pulse covers one complete second. A crash may leave
     * the entire batch in memory. In that case the opening second and
     * any saved observations are the only evidence of activity. */
    if (sqlite3_prepare_v2(
            store->db,
            "UPDATE event SET ended = MAX(started, MIN(?2, MAX("
            " COALESCE((SELECT MAX(at)+1 FROM pulse WHERE camera=event.camera "
            "           AND at BETWEEN event.started AND ?2), 0),"
            " started+1,"
            " COALESCE((SELECT MAX(at) FROM detection WHERE event=event.id),0),"
            " COALESCE((SELECT MAX(last_seen) FROM object WHERE event=event.id),0),"
            " COALESCE((SELECT at FROM snapshot WHERE event=event.id),0),"
            " COALESCE((SELECT MAX(at) FROM finding WHERE event=event.id AND event<>0),0)"
            "))) WHERE ended = 0 AND "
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

bool knvr_store_abandon_clip(knvr_store *store, int64_t event_id)
{
    sqlite3_stmt *statement = NULL;
    if (!store) return false;
    if (sqlite3_prepare_v2(store->db, "DELETE FROM pending_clip WHERE event=?1",
                          -1, &statement, NULL) != SQLITE_OK)
        return fail_sqlite(store, "cannot retire failed clip");
    sqlite3_bind_int64(statement, 1, event_id);
    bool ok = sqlite3_step(statement) == SQLITE_DONE;
    sqlite3_finalize(statement);
    return ok || fail_sqlite(store, "cannot retire failed clip");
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

    return true;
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
            "VALUES (?1, ?2, ?3, ?4) ON CONFLICT(event,kind,path) "
            "DO UPDATE SET bytes=excluded.bytes;",
            -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot record media");
    }
    (void)sqlite3_bind_int64(statement, 1, event_id);
    (void)sqlite3_bind_text(statement, 2, kind, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_text(statement, 3, path, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_int64(statement, 4, bytes);
    ok = sqlite3_step(statement) == SQLITE_DONE;
    sqlite3_finalize(statement);
    return ok || fail_sqlite(store, "cannot register media");
}

bool knvr_store_add_media_group(
    knvr_store *store, int64_t event_id, const char *kind,
    const char *const *paths, size_t count)
{
    if (!store || !kind || !paths || !count) return false;
    if (count == 1) return knvr_store_add_media(store, event_id, kind, paths[0]);

    /* Inserting the first clip clears the pending request. Keep that
     * change in the same transaction as the remaining files. */
    if (sqlite3_exec(store->db, "SAVEPOINT media_group", NULL, NULL, NULL) != SQLITE_OK)
        return fail_sqlite(store, "cannot begin media group");
    bool ok = true;
    for (size_t i = 0; i < count; i++) {
        if (!knvr_store_add_media(store, event_id, kind, paths[i])) {
            ok = false;
            break;
        }
    }
    if (ok && sqlite3_exec(store->db, "RELEASE media_group", NULL, NULL, NULL) == SQLITE_OK)
        return true;
    if (ok) (void)fail_sqlite(store, "cannot commit media group");
    (void)sqlite3_exec(store->db, "ROLLBACK TO media_group; RELEASE media_group",
                       NULL, NULL, NULL);
    return false;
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
    if (sqlite3_finalize(statement) != SQLITE_OK)
        return fail_sqlite(mutable_store, "cannot finish reading objects");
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

bool knvr_store_pulses(
    knvr_store *store, const knvr_pulse_row *rows, size_t count)
{
    sqlite3_stmt *statement = NULL;
    bool ok = true;

    if (store == NULL || (rows == NULL && count > 0u)) {
        return false;
    }
    if (count == 0u) {
        return true;
    }
    /* A savepoint rather than BEGIN, so a batch also nests inside a
     * caller's transaction. */
    if (sqlite3_exec(store->db, "SAVEPOINT pulses", NULL, NULL, NULL) !=
        SQLITE_OK) {
        return fail_sqlite(store, "cannot begin the pulse batch");
    }
    if (sqlite3_prepare_v2(
            store->db,
            "INSERT INTO pulse (camera, at, motion, audio, has_regions) "
            "VALUES (?1, ?2, ?3, ?4, ?5) "
            "ON CONFLICT(camera, at) DO UPDATE SET "
            "motion = MAX(pulse.motion, excluded.motion), "
            "has_regions = MAX(COALESCE(pulse.has_regions,pulse.motion>0), excluded.has_regions), "
            "audio = MAX(pulse.audio, excluded.audio);",
            -1, &statement, NULL) != SQLITE_OK) {
        ok = fail_sqlite(store, "cannot record the pulses");
    }
    for (size_t i = 0u; ok && i < count; i++) {
        if (rows[i].camera == NULL || rows[i].camera[0] == '\0') {
            (void)snprintf(store->error, sizeof(store->error),
                           "a pulse has no camera");
            ok = false;
            break;
        }
        (void)sqlite3_bind_text(statement, 1, rows[i].camera, -1,
                                SQLITE_TRANSIENT);
        (void)sqlite3_bind_int64(statement, 2, rows[i].pulse.at);
        (void)sqlite3_bind_double(statement, 3, (double)rows[i].pulse.motion);
        (void)sqlite3_bind_double(statement, 4, (double)rows[i].pulse.audio);
        (void)sqlite3_bind_int(statement, 5, rows[i].has_regions);
        if (sqlite3_step(statement) != SQLITE_DONE) {
            ok = fail_sqlite(store, "cannot record the pulses");
        }
        (void)sqlite3_reset(statement);
    }
    sqlite3_finalize(statement);
    if (ok && sqlite3_exec(store->db, "RELEASE pulses", NULL, NULL, NULL) !=
                  SQLITE_OK) {
        ok = fail_sqlite(store, "cannot commit the pulse batch");
    }
    if (!ok) {
        (void)sqlite3_exec(store->db, "ROLLBACK TO pulses", NULL, NULL, NULL);
        (void)sqlite3_exec(store->db, "RELEASE pulses", NULL, NULL, NULL);
    }
    return ok;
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
    if (sqlite3_finalize(statement) != SQLITE_OK)
        return fail_sqlite(mutable_store, "cannot finish reading pulse series");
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
    {
        const unsigned char *severity = sqlite3_column_text(statement, 8);

        (void)snprintf(out->severity, sizeof(out->severity), "%s",
                       severity != NULL ? (const char *)severity : "");
    }
    out->reviewed = sqlite3_column_int64(statement, 9);
    out->best_score = sqlite3_column_double(statement, 6);
    (void)snprintf(out->best_label, sizeof(out->best_label), "%s",
                   label != NULL ? (const char *)label : "");
}

bool knvr_store_get_event(const knvr_store *store, int64_t id, knvr_event *out)
{
    sqlite3_stmt *statement = NULL;
    if (store == NULL || out == NULL) return false;
    if (sqlite3_prepare_v2(store->db,
            "SELECT id,camera,started,ended,trigger,motion_frames,best_score,best_label,"
            "severity,reviewed FROM event WHERE id=?1", -1, &statement, NULL) != SQLITE_OK) return false;
    sqlite3_bind_int64(statement, 1, id);
    bool found = sqlite3_step(statement) == SQLITE_ROW;
    if (found) read_event(statement, out);
    sqlite3_finalize(statement);
    return found;
}

bool knvr_store_pending_clips(knvr_store *store, const char *camera, int64_t after,
                              knvr_event *out, size_t capacity, size_t *count)
{
    sqlite3_stmt *st = NULL;
    if (!store || !camera || !out || !count || !capacity) return false;
    *count = 0;
    /* Start with the small queue, even on cameras with years of events. */
    if (sqlite3_prepare_v2(store->db,
            "SELECT id,camera,started,ended,trigger,motion_frames,best_score,best_label,"
            "severity,reviewed FROM pending_clip p CROSS JOIN event e "
            "WHERE e.id=p.event AND p.event>?1 AND camera=?2 AND ended>0 "
            "ORDER BY p.event LIMIT ?3", -1, &st, NULL) != SQLITE_OK)
        return fail_sqlite(store, "cannot load interrupted clips");
    sqlite3_bind_int64(st, 1, after);
    sqlite3_bind_text(st, 2, camera, -1, SQLITE_TRANSIENT);
    sqlite3_bind_int64(st, 3, (sqlite3_int64)capacity);
    int rc;
    while ((rc = sqlite3_step(st)) == SQLITE_ROW && *count < capacity)
        read_event(st, &out[(*count)++]);
    sqlite3_finalize(st);
    return rc == SQLITE_DONE || fail_sqlite(store, "cannot read interrupted clips");
}

bool knvr_store_events_counted(
    const knvr_store *store, const knvr_query *query, knvr_event *out,
    size_t capacity, size_t *count, size_t *matches)
{
    knvr_store *mutable_store = (knvr_store *)store;
    knvr_query defaults;
    sqlite3_stmt *statement = NULL;
    size_t total = 0u;

    if (matches) *matches = 0u;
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
            "best_score, best_label, severity, reviewed FROM event WHERE "
            "(?7='' OR severity=?7) AND (?8=0 OR review_visible) AND "
            "(?11=0 OR (?11=1 AND reviewed=0) OR (?11=2 AND reviewed<>0)) AND "
            "(?1 = 0 OR started >= ?1) AND (?2 = 0 OR started <= ?2) AND "
            "(?3 = '' OR camera = ?3) AND best_score >= ?4 AND "
            /* Include both delimiters for literal list membership. */
            "(?6 = '' OR EXISTS (SELECT 1 FROM object WHERE "
            "object.event = event.id AND "
            "instr(',' || object.zone || ',', ',' || ?6 || ',') > 0)) "
            "AND (?10 = 0 OR (started,id) < (?9,?10)) "
            "ORDER BY started DESC, id DESC LIMIT ?5;",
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
    sqlite3_bind_int64(statement, 9, query->before_started);
    sqlite3_bind_int64(statement, 10, query->before_id);
    sqlite3_bind_int(statement, 11, (int)query->reviewed);
    while (sqlite3_step(statement) == SQLITE_ROW) {
        if (out != NULL && total < capacity) {
            read_event(statement, &out[total]);
        }
        total++;
    }
    if (sqlite3_finalize(statement) != SQLITE_OK)
        return fail_sqlite(mutable_store, "cannot finish reading events");
    if (count != NULL) {
        *count = out == NULL ? 0u : (total < capacity ? total : capacity);
    }
    if (matches) *matches = total;
    return true;
}

bool knvr_store_set_reviewed(knvr_store *store, int64_t event_id,
                             bool reviewed, int64_t at)
{
    sqlite3_stmt *statement = NULL;
    bool found = false;

    if (store == NULL || event_id <= 0 || (reviewed && at <= 0)) {
        return false;
    }
    /* The first time it was marked is kept: marking twice is not news. */
    if (sqlite3_prepare_v2(store->db,
            "UPDATE event SET reviewed = CASE WHEN ?2 = 0 THEN 0 "
            "WHEN reviewed <> 0 THEN reviewed ELSE ?2 END WHERE id = ?1",
            -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot mark the event");
    }
    (void)sqlite3_bind_int64(statement, 1, event_id);
    (void)sqlite3_bind_int64(statement, 2, reviewed ? at : 0);
    if (sqlite3_step(statement) == SQLITE_DONE) {
        found = sqlite3_changes(store->db) > 0;
    }
    if (sqlite3_finalize(statement) != SQLITE_OK) {
        return fail_sqlite(store, "cannot mark the event");
    }
    return found;
}

bool knvr_store_mark_reviewed(knvr_store *store, const knvr_query *query,
                              int64_t at, size_t *changed)
{
    knvr_query defaults;
    sqlite3_stmt *statement = NULL;
    int rc;

    if (changed != NULL) {
        *changed = 0u;
    }
    if (store == NULL || at <= 0) {
        return false;
    }
    if (query == NULL) {
        knvr_query_init(&defaults);
        query = &defaults;
    }
    /* What the same query would list, less paging: "everything I can see
     * here" is what a person means by marking it all. */
    if (sqlite3_prepare_v2(store->db,
            "UPDATE event SET reviewed = ?5 WHERE reviewed = 0 AND "
            "(?4 = '' OR severity = ?4) AND (?6 = 0 OR review_visible) AND "
            "(?1 = 0 OR started >= ?1) AND (?2 = 0 OR started <= ?2) AND "
            "(?3 = '' OR camera = ?3)",
            -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot mark events");
    }
    (void)sqlite3_bind_int64(statement, 1, query->since);
    (void)sqlite3_bind_int64(statement, 2, query->until);
    (void)sqlite3_bind_text(statement, 3, query->camera, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_text(statement, 4, query->severity, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_int64(statement, 5, at);
    (void)sqlite3_bind_int(statement, 6, query->review_only);
    rc = sqlite3_step(statement);
    if (rc == SQLITE_DONE && changed != NULL) {
        *changed = (size_t)sqlite3_changes(store->db);
    }
    if (sqlite3_finalize(statement) != SQLITE_OK || rc != SQLITE_DONE) {
        return fail_sqlite(store, "cannot mark events");
    }
    return true;
}

bool knvr_store_set_finding_reviewed(knvr_store *store, int64_t finding,
                                     bool reviewed, int64_t at)
{
    sqlite3_stmt *statement = NULL;
    bool found = false;

    if (store == NULL || finding <= 0 || (reviewed && at <= 0)) {
        return false;
    }
    if (sqlite3_prepare_v2(store->db,
            "UPDATE finding SET reviewed = CASE WHEN ?2 = 0 THEN 0 "
            "WHEN reviewed <> 0 THEN reviewed ELSE ?2 END WHERE id = ?1",
            -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot mark the finding");
    }
    (void)sqlite3_bind_int64(statement, 1, finding);
    (void)sqlite3_bind_int64(statement, 2, reviewed ? at : 0);
    if (sqlite3_step(statement) == SQLITE_DONE) {
        found = sqlite3_changes(store->db) > 0;
    }
    if (sqlite3_finalize(statement) != SQLITE_OK) {
        return fail_sqlite(store, "cannot mark the finding");
    }
    return found;
}

bool knvr_store_events(
    const knvr_store *store, const knvr_query *query, knvr_event *out,
    size_t capacity, size_t *count)
{
    return knvr_store_events_counted(store, query, out, capacity, count, NULL);
}

bool knvr_store_detections_between(
    const knvr_store *store, const char *camera, int64_t since, int64_t until,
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
            "WHERE e.camera = ?1 AND d.at >= ?2 AND d.at <= ?4 AND d.w > 0 "
            "ORDER BY d.at DESC LIMIT ?3;",
            -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(mutable_store, "cannot query recent detections");
    }
    (void)sqlite3_bind_text(statement, 1, camera, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_int64(statement, 2, since);
    (void)sqlite3_bind_int(statement, 3, (int)capacity);
    (void)sqlite3_bind_int64(statement, 4, until);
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
    if (sqlite3_finalize(statement) != SQLITE_OK)
        return fail_sqlite(mutable_store, "cannot finish reading recent detections");
    if (count != NULL) {
        *count = total;
    }
    return true;
}

bool knvr_store_recent_detections(
    const knvr_store *store, const char *camera, int64_t since,
    knvr_detection *out, size_t capacity, size_t *count)
{
    return knvr_store_detections_between(store, camera, since, INT64_MAX,
                                         out, capacity, count);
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
    if (sqlite3_finalize(statement) != SQLITE_OK)
        return fail_sqlite(mutable_store, "cannot finish reading detections");
    if (count != NULL) {
        *count = total;
    }
    return true;
}

knvr_media_status knvr_media_open(const knvr_media *media, int *fd)
{
    if (!fd || !media) return KNVR_MEDIA_ERROR;
    *fd = open(media->path, O_RDONLY | O_CLOEXEC);
    if (*fd >= 0) return KNVR_MEDIA_READY;
    return errno == ENOENT || errno == ENOTDIR ? KNVR_MEDIA_EXPIRED : KNVR_MEDIA_ERROR;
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
            "SELECT kind, path, bytes FROM media WHERE event = ?1 ORDER BY rowid;",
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
    if (sqlite3_finalize(statement) != SQLITE_OK)
        return fail_sqlite(mutable_store, "cannot finish reading media");
    if (count != NULL) {
        *count = total;
    }
    return true;
}

/* ------------------------------- retention ------------------------------ */

/* Keep an immutable list across the database deletion. A rejected DELETE
 * must leave file contents intact. On an unlink error roll the deletion
 * back so the original paths remain available for the next run. */
static bool retire_statement(knvr_store *store, const char *sql, int64_t value,
                             const char *camera)
{
    sqlite3_stmt *st = NULL;
    if (sqlite3_prepare_v2(store->db, sql, -1, &st, NULL) != SQLITE_OK) return false;
    sqlite3_bind_int64(st, 1, value);
    if (camera) sqlite3_bind_text(st, 2, camera, -1, SQLITE_TRANSIENT);
    bool ok = sqlite3_step(st) == SQLITE_DONE;
    sqlite3_finalize(st);
    return ok;
}

static bool retire_files(knvr_store *store, const char *stage, const char *drop,
                         int64_t value, const char *camera, bool dry_run,
                         knvr_prune_result *result)
{
    sqlite3 *db = store->db;
    sqlite3_stmt *files = NULL;
    /* A deferred SAVEPOINT can read an old WAL snapshot while the
     * recorder commits. SQLite cannot upgrade it to a writer, even with
     * a busy timeout. Reserve the writer before staging any paths. Size
     * pruning already owns its transaction, and previews stay read-only. */
    bool own_write = !dry_run && sqlite3_get_autocommit(db);
    const char *begin = own_write ? "BEGIN IMMEDIATE" : "SAVEPOINT retire";
    if (sqlite3_exec(db, begin, NULL, NULL, NULL) != SQLITE_OK)
        return fail_sqlite(store, "cannot reserve retention batch");
    bool ok = sqlite3_exec(db,
        "CREATE TEMP TABLE IF NOT EXISTS retire_file(path TEXT, bytes INTEGER);"
        "DELETE FROM retire_file;", NULL, NULL, NULL) == SQLITE_OK &&
        retire_statement(store, stage, value, camera) &&
        (dry_run || retire_statement(store, drop, value, camera)) &&
        sqlite3_prepare_v2(db, "SELECT path,bytes FROM retire_file", -1,
                           &files, NULL) == SQLITE_OK;
    if (!ok) fail_sqlite(store, "cannot retire media");
    int rc = SQLITE_DONE;
    while (ok && (rc = sqlite3_step(files)) == SQLITE_ROW) {
        const char *path = (const char *)sqlite3_column_text(files, 0);
        struct stat st;
        if (lstat(path, &st) < 0) {
            if (errno == ENOENT) continue;
        } else if (dry_run || unlink(path) == 0) {
            if (result) {
                result->media_removed++;
                result->bytes_freed += (uint64_t)st.st_size;
            }
            continue;
        } else if (errno == ENOENT) {
            continue;
        }
        snprintf(store->error, sizeof(store->error), "cannot remove media: %s", strerror(errno));
        ok = false;
    }
    sqlite3_finalize(files);
    if (rc != SQLITE_DONE && rc != SQLITE_ROW) ok = fail_sqlite(store, "cannot read retention batch");
    if (ok) {
        if (sqlite3_exec(db, own_write ? "COMMIT" : "RELEASE retire",
                         NULL, NULL, NULL) == SQLITE_OK) return true;
        fail_sqlite(store, "cannot commit retention batch");
    }
    (void)sqlite3_exec(db, own_write ? "ROLLBACK" : "ROLLBACK TO retire; RELEASE retire",
                       NULL, NULL, NULL);
    return false;
}

static bool remove_event(knvr_store *store, int64_t event_id, bool dry_run,
                         knvr_prune_result *result)
{
    if (!retire_files(store, "INSERT INTO retire_file SELECT path,bytes FROM media WHERE event=?1",
                      "DELETE FROM event WHERE id=?1", event_id, NULL, dry_run, result))
        return false;
    if (result) result->events_removed++;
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

static const char PREVIEW_TABLE[] =
    "CREATE TEMP TABLE IF NOT EXISTS prune_excluded(id INTEGER PRIMARY KEY);";

bool knvr_store_begin_prune_preview(knvr_store *store)
{
    if (!store || sqlite3_exec(store->db, "BEGIN", NULL, NULL, NULL) != SQLITE_OK)
        return false;
    store->preview = sqlite3_exec(store->db, PREVIEW_TABLE, NULL, NULL, NULL) == SQLITE_OK;
    return store->preview;
}

static bool exclude_event(knvr_store *store, int64_t id)
{
    return retire_statement(store, "INSERT OR IGNORE INTO prune_excluded VALUES(?1)", id, NULL);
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

    int64_t cursor = 0;
    do {
        if (sqlite3_prepare_v2(store->db,
                "SELECT id FROM event WHERE ended > 0 AND ended < ?1 "
                "AND (?2='' OR camera=?2) AND id>?3 ORDER BY id LIMIT 512",
                -1, &statement, NULL) != SQLITE_OK)
            return fail_sqlite(store, "cannot select expired events");
        sqlite3_bind_int64(statement, 1, cutoff);
        sqlite3_bind_text(statement, 2, rule->camera, -1, SQLITE_TRANSIENT);
        sqlite3_bind_int64(statement, 3, cursor);
        count = 0;
        while (sqlite3_step(statement) == SQLITE_ROW)
            doomed[count++] = sqlite3_column_int64(statement, 0);
        if (sqlite3_finalize(statement) != SQLITE_OK)
            return fail_sqlite(store, "cannot read expired events");
        for (size_t i = 0; i < count; i++) {
            /* A busy recorder can sleep through every brief unlock
             * between consecutive commits on a slow disk. */
            if (!dry_run && i && i % 32 == 0) sqlite3_sleep(10);
            cursor = doomed[i];
            if (!remove_event(store, cursor, dry_run, result) ||
                (store->preview && !exclude_event(store, cursor))) return false;
        }
    } while (count == sizeof(doomed) / sizeof(doomed[0]));
    return true;
}

/* Whether the store already counts this file as an event's media. */
static bool registered_path(knvr_store *store, const char *path, bool *found)
{
    sqlite3_stmt *statement = NULL;
    int rc;

    if (sqlite3_prepare_v2(store->db, "SELECT 1 FROM media WHERE path=?1 LIMIT 1",
                           -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot match media paths");
    }
    sqlite3_bind_text(statement, 1, path, -1, SQLITE_TRANSIENT);
    rc = sqlite3_step(statement);
    sqlite3_finalize(statement);
    if (rc != SQLITE_ROW && rc != SQLITE_DONE) {
        return fail_sqlite(store, "cannot match media paths");
    }
    *found = rc == SQLITE_ROW;
    return true;
}

static bool prune_size_locked(
    knvr_store *store, uint64_t limit_bytes, const knvr_size_files *files,
    bool dry_run, knvr_prune_result *result, knvr_prune_result *files_result)
{
    sqlite3_stmt *statement = NULL;
    uint64_t total = 0u;
    knvr_prune_result local, local_files;
    knvr_size_file *outside = NULL;
    size_t outside_count = 0u, next_file = 0u;
    bool ok = false;

    if (result == NULL) result = &local;
    if (files_result == NULL) files_result = &local_files;
    (void)memset(result, 0, sizeof(*result));
    (void)memset(files_result, 0, sizeof(*files_result));
    if (store == NULL) {
        return false;
    }
    if (sqlite3_exec(store->db, PREVIEW_TABLE, NULL, NULL, NULL) != SQLITE_OK ||
        (!store->preview && sqlite3_exec(store->db, "DELETE FROM prune_excluded",
                                        NULL, NULL, NULL) != SQLITE_OK)) return false;
    if (sqlite3_prepare_v2(store->db, "SELECT COALESCE(SUM(bytes), 0) FROM media "
                                      "WHERE event NOT IN (SELECT id FROM prune_excluded);",
                           -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot measure the store");
    }
    if (sqlite3_step(statement) != SQLITE_ROW) {
        sqlite3_finalize(statement);
        return fail_sqlite(store, "cannot read archive size");
    }
    total = (uint64_t)sqlite3_column_int64(statement, 0);
    sqlite3_finalize(statement);

    /* The files outside the store - segments - are listed only now, under
     * the lock, so two prunes cannot both count a file one of them has
     * already deleted.  A file an event already owns is counted once. */
    if (files != NULL && files->list != NULL) {
        size_t kept = 0u;

        if (!files->list(files->context, &outside, &outside_count)) {
            free(outside);
            (void)snprintf(store->error, sizeof(store->error),
                           "cannot list recorded segments");
            return false;
        }
        for (size_t i = 0u; i < outside_count; i++) {
            bool owned = false;

            if (!registered_path(store, outside[i].path, &owned)) {
                free(outside);
                return false;
            }
            if (!owned) {
                outside[kept++] = outside[i];
                total += outside[i].bytes;
            }
        }
        outside_count = kept;
    }
    if (total <= limit_bytes) {
        free(outside);
        return true;
    }

    /* Oldest first, events and outside files on one timeline, one at a
     * time, stopping the moment the store is under the cap.  Deleting a
     * batch and re-measuring would overshoot, and the footage removed past
     * the cap is not recoverable. */
    while (total > limit_bytes) {
        int64_t oldest = 0;
        int64_t oldest_started = 0;
        bool have_event = false;
        uint64_t logical_bytes;

        if (sqlite3_prepare_v2(
                store->db, "SELECT id FROM event WHERE ended > 0 AND id NOT IN "
                           "(SELECT id FROM prune_excluded) ORDER BY started,id LIMIT 1;",
                -1, &statement, NULL) != SQLITE_OK) {
            (void)fail_sqlite(store, "cannot select the oldest event");
            goto done;
        }
        int next = sqlite3_step(statement);
        if (next == SQLITE_ROW) {
            oldest = sqlite3_column_int64(statement, 0);
            have_event = true;
        }
        sqlite3_finalize(statement);
        if (next != SQLITE_ROW && next != SQLITE_DONE) {
            (void)fail_sqlite(store, "cannot select oldest event");
            goto done;
        }
        if (have_event && next_file < outside_count) {
            if (sqlite3_prepare_v2(store->db, "SELECT started FROM event WHERE id=?1",
                                   -1, &statement, NULL) != SQLITE_OK) {
                (void)fail_sqlite(store, "cannot date the oldest event");
                goto done;
            }
            sqlite3_bind_int64(statement, 1, oldest);
            next = sqlite3_step(statement);
            if (next == SQLITE_ROW) oldest_started = sqlite3_column_int64(statement, 0);
            sqlite3_finalize(statement);
            if (next != SQLITE_ROW) {
                (void)fail_sqlite(store, "cannot date the oldest event");
                goto done;
            }
        }
        if (next_file < outside_count &&
            (!have_event || outside[next_file].at < oldest_started)) {
            const knvr_size_file *file = &outside[next_file++];

            if (!dry_run && !files->remove(files->context, file)) {
                if (errno != ENOENT) {
                    const char *name = strrchr(file->path, '/');

                    (void)snprintf(store->error, sizeof(store->error),
                                   "cannot remove segment %.96s: %.64s",
                                   name != NULL ? name + 1 : file->path, strerror(errno));
                    goto done;
                }
                /* Gone already: its bytes are off the disk all the same. */
            } else {
                files_result->media_removed++;
                files_result->bytes_freed += file->bytes;
            }
            total = file->bytes >= total ? 0u : total - file->bytes;
            continue;
        }
        if (!have_event) {
            break;   /* nothing left to remove */
        }

        if (sqlite3_prepare_v2(store->db, "SELECT COALESCE(SUM(bytes),0) FROM media WHERE event=?",
                               -1, &statement, NULL) != SQLITE_OK) goto done;
        sqlite3_bind_int64(statement, 1, oldest);
        int rc = sqlite3_step(statement);
        logical_bytes = rc == SQLITE_ROW ? (uint64_t)sqlite3_column_int64(statement, 0) : 0;
        sqlite3_finalize(statement);
        if (rc != SQLITE_ROW) goto done;
        if (!remove_event(store, oldest, dry_run, result)) {
            goto done;
        }
        {
            const uint64_t freed = logical_bytes;

            total = freed >= total ? 0u : total - freed;
        }
        if (dry_run && !exclude_event(store, oldest)) goto done;
    }
    ok = true;
done:
    free(outside);
    return ok;
}

bool knvr_store_prune_size_files(knvr_store *store, uint64_t limit_bytes,
                                 const knvr_size_files *files, bool dry_run,
                                 knvr_prune_result *result,
                                 knvr_prune_result *files_result)
{
    if (store == NULL) return false;
    if (files != NULL && (files->list == NULL || files->remove == NULL)) return false;
    if (store->preview)
        return dry_run && prune_size_locked(store, limit_bytes, files, true, result,
                                            files_result);
    if (sqlite3_exec(store->db, dry_run ? "BEGIN" : "BEGIN IMMEDIATE",
                     NULL, NULL, NULL) != SQLITE_OK)
        return fail_sqlite(store, "cannot start size prune");
    if (prune_size_locked(store, limit_bytes, files, dry_run, result, files_result) &&
        sqlite3_exec(store->db, "COMMIT", NULL, NULL, NULL) == SQLITE_OK)
        return true;
    (void)sqlite3_exec(store->db, "ROLLBACK", NULL, NULL, NULL);
    return false;
}

bool knvr_store_prune_size(knvr_store *store, uint64_t limit_bytes, bool dry_run,
                           knvr_prune_result *result)
{
    return knvr_store_prune_size_files(store, limit_bytes, NULL, dry_run, result, NULL);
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
    if (sqlite3_finalize(statement) != SQLITE_OK)
        return fail_sqlite(mutable_store, "cannot finish reading snapshots");
    if (count != NULL) {
        *count = found;
    }
    return true;
}

bool knvr_store_prune_snapshots(
    knvr_store *store, const char *camera, int days, int64_t now,
    bool dry_run, knvr_prune_result *result)
{
    if (result) memset(result, 0, sizeof(*result));
    if (!store || !camera) return false;
    if (days <= 0) return true;
    return retire_files(store,
        "INSERT INTO retire_file SELECT path,bytes FROM snapshot WHERE camera=?2 AND at<?1",
        "DELETE FROM snapshot WHERE camera=?2 AND at<?1",
        now - (int64_t)days * 86400, camera, dry_run, result);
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
    if (sqlite3_finalize(statement) != SQLITE_OK)
        return fail_sqlite(mutable_store, "cannot finish reading snapshot cameras");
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
    const int status = sqlite3_step(statement);
    *repeats = status == SQLITE_ROW;
    if (sqlite3_finalize(statement) != SQLITE_OK) {
        return fail_sqlite(mutable_store, "cannot finish reading finding repeats");
    }
    return status == SQLITE_ROW || status == SQLITE_DONE ||
           fail_sqlite(mutable_store, "cannot read findings");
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
    if (sqlite3_finalize(statement) != SQLITE_OK)
        return fail_sqlite(mutable_store, "cannot finish reading findings");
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
                           "DELETE FROM finding WHERE camera = ?1 AND at < ?2 "
                           "AND mode <> 'manual' AND NOT EXISTS "
                           "(SELECT 1 FROM verdict v WHERE v.finding=finding.id);",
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
    /* Reviewed findings stay addressable by their original IDs. */
    return true;
}

bool knvr_store_prune_pulse(knvr_store *store, const char *camera, int64_t before)
{
    sqlite3_stmt *st = NULL;
    if (!store || !camera || sqlite3_prepare_v2(store->db,
            "DELETE FROM pulse WHERE camera=?1 AND at IN "
            "(SELECT at FROM pulse WHERE camera=?1 AND at<?2 ORDER BY at LIMIT 512)", -1, &st, NULL) != SQLITE_OK)
        return false;
    sqlite3_bind_text(st, 1, camera, -1, SQLITE_TRANSIENT);
    sqlite3_bind_int64(st, 2, before);
    /* Release the writer between chunks even after a long outage. */
    bool ok;
    for (;;) {
        ok = sqlite3_step(st) == SQLITE_DONE;
        if (!ok || sqlite3_changes(store->db) < 512) break;
        sqlite3_reset(st);
        sqlite3_sleep(10);
    }
    sqlite3_finalize(st);
    return ok || fail_sqlite(store, "cannot prune pulse history");
}

bool knvr_store_prune_swept_before(knvr_store *store, const char *camera, int64_t before)
{
    sqlite3_stmt *st = NULL;
    char cutoff[32];
    struct tm local;
    time_t at = (time_t)before;
    if (!store || !camera || !localtime_r(&at, &local) ||
        !strftime(cutoff, sizeof(cutoff), "%Y-%m-%d_%H.%M.%S", &local) ||
        sqlite3_prepare_v2(store->db, "DELETE FROM swept WHERE camera=?1 AND segment<?2",
                           -1, &st, NULL) != SQLITE_OK) return false;
    sqlite3_bind_text(st, 1, camera, -1, SQLITE_TRANSIENT);
    sqlite3_bind_text(st, 2, cutoff, -1, SQLITE_TRANSIENT);
    bool ok = sqlite3_step(st) == SQLITE_DONE;
    sqlite3_finalize(st);
    return ok || fail_sqlite(store, "cannot prune sweep markers");
}

bool knvr_store_prune_swept_missing(knvr_store *store, const char *camera,
                                    const char *const *present, size_t count)
{
    sqlite3_stmt *st = NULL;
    bool ok;

    if (!store || !camera || (count > 0u && !present)) return false;
    if (sqlite3_exec(store->db,
                     "SAVEPOINT swept_missing;"
                     "CREATE TEMP TABLE IF NOT EXISTS swept_present(name TEXT PRIMARY KEY);"
                     "DELETE FROM swept_present;", NULL, NULL, NULL) != SQLITE_OK)
        return fail_sqlite(store, "cannot prune sweep markers");
    ok = sqlite3_prepare_v2(store->db, "INSERT OR IGNORE INTO swept_present VALUES(?1)",
                            -1, &st, NULL) == SQLITE_OK;
    for (size_t i = 0u; ok && i < count; i++) {
        sqlite3_reset(st);
        sqlite3_bind_text(st, 1, present[i], -1, SQLITE_TRANSIENT);
        ok = sqlite3_step(st) == SQLITE_DONE;
    }
    sqlite3_finalize(st);
    st = NULL;
    if (ok) {
        ok = sqlite3_prepare_v2(store->db,
                                "DELETE FROM swept WHERE camera=?1 AND segment GLOB "
                                "'[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9]"
                                "[0-9][0-9][0-9]Z-*' AND segment NOT IN "
                                "(SELECT name FROM swept_present)", -1, &st, NULL) == SQLITE_OK;
        if (ok) {
            sqlite3_bind_text(st, 1, camera, -1, SQLITE_TRANSIENT);
            ok = sqlite3_step(st) == SQLITE_DONE;
        }
        sqlite3_finalize(st);
    }
    if (ok && sqlite3_exec(store->db, "DELETE FROM swept_present; RELEASE swept_missing;",
                           NULL, NULL, NULL) == SQLITE_OK)
        return true;
    (void)sqlite3_exec(store->db, "ROLLBACK TO swept_missing; RELEASE swept_missing;",
                       NULL, NULL, NULL);
    return fail_sqlite(store, "cannot prune sweep markers");
}

bool knvr_store_prune_swept(knvr_store *store, const char *camera, int days,
                            int64_t now)
{
    return store && camera && (days <= 0 ||
           knvr_store_prune_swept_before(store, camera, now - (int64_t)days * 86400));
}

bool knvr_store_swept(const knvr_store *store, const char *camera,
                      const char *detector, const char *segment, bool *done)
{
    int64_t next, visited;
    if (done == NULL) { return false; }
    *done = false;
    if (!knvr_store_sweep_cursor((knvr_store *)store, camera, detector, segment,
                                 &next, &visited)) { return false; }
    *done = next < 0;
    return true;
}

bool knvr_store_sweep_cursor(knvr_store *store, const char *camera,
                             const char *detector, const char *segment,
                             int64_t *next, int64_t *visited)
{
    sqlite3_stmt *statement = NULL;
    if (!store || !camera || !detector || !segment || !next || !visited) {
        return false;
    }
    if (sqlite3_prepare_v2(store->db, "SELECT next_frame,visited FROM swept "
                           "WHERE camera=?1 AND detector=?2 AND segment=?3;",
                           -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot read sweep cursor");
    }
    sqlite3_bind_text(statement, 1, camera, -1, SQLITE_TRANSIENT);
    sqlite3_bind_text(statement, 2, detector, -1, SQLITE_TRANSIENT);
    sqlite3_bind_text(statement, 3, segment, -1, SQLITE_TRANSIENT);
    const int rc = sqlite3_step(statement);
    *next = rc == SQLITE_ROW ? sqlite3_column_int64(statement, 0) : 0;
    *visited = rc == SQLITE_ROW ? sqlite3_column_int64(statement, 1) : 0;
    if (sqlite3_finalize(statement) != SQLITE_OK) {
        return fail_sqlite(store, "cannot finish reading sweep cursor");
    }
    return rc == SQLITE_DONE || rc == SQLITE_ROW || fail_sqlite(store, "cannot read sweep cursor");
}

bool knvr_store_mark_swept(knvr_store *store, const char *camera,
                           const char *detector, const char *segment)
{
    return knvr_store_set_sweep_cursor(store, camera, detector, segment, -1);
}

bool knvr_store_set_sweep_cursor(knvr_store *store, const char *camera,
                                 const char *detector, const char *segment,
                                 int64_t next)
{
    sqlite3_stmt *statement = NULL;
    int status;

    if (store == NULL || camera == NULL || detector == NULL ||
        segment == NULL) {
        return false;
    }
    if (sqlite3_prepare_v2(store->db,
                           "INSERT INTO swept (camera,detector,segment,next_frame,visited) "
                           "VALUES (?1,?2,?3,?4,strftime('%s','now')) "
                           "ON CONFLICT(camera,detector,segment) DO UPDATE SET "
                           "next_frame=excluded.next_frame,visited=excluded.visited;",
                           -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot record sweep progress");
    }
    (void)sqlite3_bind_text(statement, 1, camera, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_text(statement, 2, detector, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_text(statement, 3, segment, -1, SQLITE_TRANSIENT);
    sqlite3_bind_int64(statement, 4, next);
    status = sqlite3_step(statement);
    sqlite3_finalize(statement);
    return status == SQLITE_DONE || fail_sqlite(store, "cannot record sweep progress");
}

bool knvr_store_add_sweep_frame(knvr_store *store, const char *camera,
                                const char *detector, const char *segment,
                                int64_t next, const knvr_finding *findings,
                                size_t count, int repeat, size_t *stored)
{
    if (!store || !stored || (!findings && count)) { return false; }
    *stored = 0;
    if (sqlite3_exec(store->db, "BEGIN IMMEDIATE", NULL, NULL, NULL) != SQLITE_OK) {
        return fail_sqlite(store, "cannot start sweep frame");
    }
    size_t inserted = 0;
    bool ok = true;
    for (size_t i = 0; ok && i < count; ++i) {
        bool added = false;
        ok = knvr_store_add_finding(store, &findings[i], repeat, &added);
        if (added) { ++inserted; }
    }
    if (ok && knvr_store_set_sweep_cursor(store, camera, detector, segment, next) &&
        sqlite3_exec(store->db, "COMMIT", NULL, NULL, NULL) == SQLITE_OK) {
        *stored = inserted;
        return true;
    }
    (void)sqlite3_exec(store->db, "ROLLBACK", NULL, NULL, NULL);
    return false;
}

bool knvr_store_sweep_origin(knvr_store *store, const char *camera,
                             const char *detector, int64_t *origin)
{
    if (!store || !camera || !detector || !origin) { return false; }
    sqlite3_stmt *stmt = NULL;
    if (sqlite3_prepare_v2(store->db, "INSERT OR IGNORE INTO sweep_clock VALUES (?1,?2,?3)",
                           -1, &stmt, NULL) != SQLITE_OK) { return false; }
    sqlite3_bind_text(stmt, 1, camera, -1, SQLITE_TRANSIENT);
    sqlite3_bind_text(stmt, 2, detector, -1, SQLITE_TRANSIENT);
    sqlite3_bind_int64(stmt, 3, *origin);
    int rc = sqlite3_step(stmt);
    sqlite3_finalize(stmt);
    if (rc != SQLITE_DONE ||
        sqlite3_prepare_v2(store->db, "SELECT origin FROM sweep_clock WHERE camera=?1 AND detector=?2",
                           -1, &stmt, NULL) != SQLITE_OK) { return false; }
    sqlite3_bind_text(stmt, 1, camera, -1, SQLITE_TRANSIENT);
    sqlite3_bind_text(stmt, 2, detector, -1, SQLITE_TRANSIENT);
    rc = sqlite3_step(stmt);
    if (rc == SQLITE_ROW) { *origin = sqlite3_column_int64(stmt, 0); }
    sqlite3_finalize(stmt);
    return rc == SQLITE_ROW;
}

bool knvr_store_add_manual_finding(knvr_store *store, const knvr_finding *finding,
                                   int64_t *id)
{
    if (store == NULL || finding == NULL || id == NULL) return false;
    *id = 0;
    if (sqlite3_exec(store->db, "BEGIN IMMEDIATE", NULL, NULL, NULL) != SQLITE_OK)
        return fail_sqlite(store, "cannot begin manual finding");
    bool ok = knvr_store_add_finding(store, finding, 0, NULL);
    int64_t row = knvr_store_last_id(store);
    if (ok) ok = knvr_store_set_verdict(store, row, "agree", "", finding->at);
    if (ok && sqlite3_exec(store->db, "COMMIT", NULL, NULL, NULL) != SQLITE_OK)
        ok = fail_sqlite(store, "cannot commit manual finding");
    if (!ok) {
        (void)sqlite3_exec(store->db, "ROLLBACK", NULL, NULL, NULL);
        return false;
    }
    *id = row;
    return true;
}

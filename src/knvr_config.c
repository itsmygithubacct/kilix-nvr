/*
 * The per-camera capability store.
 *
 * sqlite rather than a config file of our own, for one reason that
 * outweighs the rest: the event store is already sqlite, and a system with
 * two persistence mechanisms has two things to get right on every upgrade.
 * The schema is small enough that this costs nothing.
 *
 * Every capability defaults off, and the defaults live in the schema so a
 * row inserted by any route - this code, a migration, somebody with the
 * sqlite shell - lands in the same safe state.
 */

#include "knvr_config.h"
#include "knvr_store.h"
#include "knvr_paths.h"
#include "knvr_sqlite.h"
#include "kilix_object_detect.h"
#include "kilix_sound_detect.h"

#include <errno.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <sqlite3.h>

#define ERROR_MAX 160

struct knvr_config {
    sqlite3 *db;
    char error[ERROR_MAX];
};

static bool fail(knvr_config *config, const char *reason)
{
    if (config != NULL) {
        (void)snprintf(config->error, sizeof(config->error), "%s", reason);
    }
    return false;
}

static bool fail_sqlite(knvr_config *config, const char *what)
{
    if (config != NULL) {
        (void)snprintf(config->error, sizeof(config->error), "%s: %s", what,
                       sqlite3_errmsg(config->db));
    }
    return false;
}

const char *knvr_config_error(const knvr_config *config)
{
    if (config == NULL || config->error[0] == '\0') {
        return NULL;
    }
    return config->error;
}

/*
 * The defaults are in the DDL, not in the insert.  A row created by a
 * migration or by hand then lands in the same off-by-default state as one
 * created here, which is the property that makes "a new camera does
 * nothing" true rather than merely usual.
 */
static const char SCHEMA[] =
    "PRAGMA journal_mode=WAL;"
    "CREATE TABLE IF NOT EXISTS camera ("
    "  name TEXT PRIMARY KEY NOT NULL,"
    "  record INTEGER NOT NULL DEFAULT 0,"
    "  detect INTEGER NOT NULL DEFAULT 0,"
    "  motion INTEGER NOT NULL DEFAULT 0,"
    "  audio INTEGER NOT NULL DEFAULT 1,"
    "  sound_events INTEGER NOT NULL DEFAULT 0,"
    "  retain_days INTEGER NOT NULL DEFAULT 14,"
    "  mask TEXT NOT NULL DEFAULT '',"
    "  zones TEXT NOT NULL DEFAULT '',"
    "  min_score REAL NOT NULL DEFAULT 0.5,"
    "  objects TEXT NOT NULL DEFAULT "
    "'" KNVR_DEFAULT_OBJECTS "',"
    "  snapshot_days INTEGER NOT NULL DEFAULT 30,"
    "  threshold REAL NOT NULL DEFAULT 0.7,"
    "  video_days INTEGER NOT NULL DEFAULT 0"
    ");"
    "CREATE TABLE IF NOT EXISTS retired_policy ("
    " name TEXT PRIMARY KEY, record INTEGER, retain_days INTEGER,"
    " snapshot_days INTEGER, video_days INTEGER);"
    "CREATE TRIGGER IF NOT EXISTS retire_camera AFTER DELETE ON camera BEGIN "
    "INSERT OR REPLACE INTO retired_policy VALUES "
    "(OLD.name, OLD.record, OLD.retain_days, OLD.snapshot_days, OLD.video_days); END;"
    "CREATE TRIGGER IF NOT EXISTS readd_camera AFTER INSERT ON camera BEGIN "
    "DELETE FROM retired_policy WHERE name=NEW.name; END;"
    "CREATE TABLE IF NOT EXISTS setting ("
    "  key TEXT PRIMARY KEY NOT NULL,"
    "  value INTEGER NOT NULL"
    ");"
    "CREATE TABLE IF NOT EXISTS detector ("
    "  camera TEXT NOT NULL,"
    "  name TEXT NOT NULL,"
    "  mode INTEGER NOT NULL DEFAULT 1,"
    "  min_score REAL NOT NULL DEFAULT 0.5,"
    "  interval INTEGER NOT NULL DEFAULT 2,"
    "  labels TEXT NOT NULL DEFAULT '',"
    "  repeat INTEGER NOT NULL DEFAULT 30,"
    "  PRIMARY KEY (camera, name)"
    ");"
    "CREATE TRIGGER IF NOT EXISTS detector_override_collision "
    "BEFORE INSERT ON detector WHEN EXISTS (SELECT 1 FROM detector "
    "WHERE name <> NEW.name AND replace(name,'-','_') = "
    "replace(NEW.name,'-','_')) BEGIN "
    "SELECT RAISE(ABORT,'ambiguous detector override name'); END;";

/* Added after the first release, so it has to reach databases that
 * already describe five cameras. */
static bool migrate(sqlite3 *db)
{
    return knvr_sqlite_add_column(db, "camera", "zones",
                                  "TEXT NOT NULL DEFAULT ''") &&
           knvr_sqlite_add_column(db, "camera", "min_score",
                                  "REAL NOT NULL DEFAULT 0.5") &&
           knvr_sqlite_add_column(db, "camera", "objects",
                                  "TEXT NOT NULL DEFAULT '"
                                  KNVR_DEFAULT_OBJECTS "'") &&
           knvr_sqlite_add_column(db, "camera", "snapshot_days",
                                  "INTEGER NOT NULL DEFAULT 30") &&
           knvr_sqlite_add_column(db, "camera", "threshold",
                                  "REAL NOT NULL DEFAULT 0.7") &&
           knvr_sqlite_add_column(db, "camera", "video_days",
                                  "INTEGER NOT NULL DEFAULT 0") &&
           knvr_sqlite_add_column(db, "camera", "retain_mode",
                                  "TEXT NOT NULL DEFAULT 'all'") &&
           knvr_sqlite_add_column(db, "camera", "alert_labels",
                                  "TEXT NOT NULL DEFAULT 'person,car'") &&
           knvr_sqlite_add_column(db, "camera", "alert_zones",
                                  "TEXT NOT NULL DEFAULT ''") &&
           knvr_sqlite_add_column(db, "camera", "detection_labels",
                                  "TEXT NOT NULL DEFAULT ''") &&
           knvr_sqlite_add_column(db, "camera", "sound_labels",
                                  "TEXT NOT NULL DEFAULT ''") &&
           knvr_sqlite_add_column(db, "camera", "sound_thresholds",
                                  "TEXT NOT NULL DEFAULT ''") &&
           knvr_sqlite_add_column(db, "camera", "strict_decode",
                                  "INTEGER NOT NULL DEFAULT 0") &&
           knvr_sqlite_add_column(db, "camera", "car_repeat_seconds",
                                  "INTEGER NOT NULL DEFAULT 0") &&
           knvr_sqlite_add_column(db, "detector", "repeat",
                                  "INTEGER NOT NULL DEFAULT 30");
}

bool knvr_config_open(knvr_config **out, const char *path)
{
    return knvr_config_open_report(out, path, NULL, 0);
}

bool knvr_config_open_report(knvr_config **out, const char *path,
                            char *error, size_t capacity)
{
    knvr_config *config;
    char resolved[KNVR_PATH_MAX];
    char *message = NULL;

    if (error && capacity) snprintf(error, capacity, "cannot open the policy store");
    if (out == NULL) {
        return false;
    }
    *out = NULL;
    config = calloc(1u, sizeof(*config));
    if (config == NULL) {
        return false;
    }
    if (path == NULL) {
        if (!knvr_paths_state_db(resolved, sizeof(resolved),
                                   "cameras.db")) {
            if (error && capacity) snprintf(error, capacity,
                "cannot open the policy store: %s", strerror(errno));
            free(config);
            return false;
        }
        path = resolved;
    }
    if (sqlite3_open(path, &config->db) != SQLITE_OK) {
        (void)fail_sqlite(config, "cannot open the policy store");
        if (error && capacity) snprintf(error, capacity, "%s", config->error);
        sqlite3_close(config->db);
        free(config);
        return false;
    }
    sqlite3_busy_timeout(config->db, 5000);
    if (sqlite3_exec(config->db, SCHEMA, NULL, NULL, &message) != SQLITE_OK) {
        (void)snprintf(config->error, sizeof(config->error),
                       "cannot prepare the policy store: %s",
                       message != NULL ? message : "unknown");
        sqlite3_free(message);
        if (error && capacity) snprintf(error, capacity, "%s", config->error);
        sqlite3_close(config->db);
        free(config);
        return false;
    }
    if (!migrate(config->db)) {
        (void)fail_sqlite(config, "cannot bring the policy store up to date");
        if (error && capacity) snprintf(error, capacity, "%s", config->error);
        sqlite3_close(config->db);
        free(config);
        return false;
    }
    *out = config;
    return true;
}

void knvr_config_close(knvr_config *config)
{
    if (config == NULL) {
        return;
    }
    sqlite3_close(config->db);
    free(config);
}

/* ------------------------------- cameras -------------------------------- */

static bool name_is_safe(const char *name)
{
    size_t length;

    if (name == NULL) {
        return false;
    }
    length = strlen(name);
    if (length == 0u || length >= KNVR_NAME_MAX) {
        return false;
    }
    for (size_t i = 0u; i < length; i++) {
        const char c = name[i];
        const bool ok = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
                        (c >= '0' && c <= '9') || c == '-' || c == '_';

        if (!ok) {
            /* Names become path components for masks and media, so the
             * set is restricted here rather than escaped everywhere. */
            return false;
        }
    }
    return true;
}

bool knvr_config_add(knvr_config *config, const char *name)
{
    sqlite3_stmt *statement = NULL;
    int status;

    if (config == NULL) {
        return false;
    }
    if (!name_is_safe(name)) {
        return fail(config,
                    "a camera name is 1-63 characters of letters, digits, "
                    "'-' or '_'");
    }
    if (sqlite3_prepare_v2(config->db,
                           "INSERT INTO camera (name, retain_days, record, motion, audio) "
                           "VALUES (?1, ?2, ?3, 1, 1);", -1,
                           &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(config, "cannot add");
    }
    (void)sqlite3_bind_text(statement, 1, name, -1, SQLITE_TRANSIENT);
    /* Explicit rather than left to the column default: a store created
     * before the default changed still carries the old one in its DDL. */
    (void)sqlite3_bind_int(statement, 2, KNVR_DEFAULT_RETAIN_DAYS);
    /* A new camera records continuously, kept for the default retention,
     * with motion detection on so motion detectors and events work from
     * the start; `set NAME motion=off` turns it off. */
    (void)sqlite3_bind_int(statement, 3, KNVR_RECORD_CONTINUOUS);
    status = sqlite3_step(statement);
    sqlite3_finalize(statement);
    if (status == SQLITE_CONSTRAINT) {
        return fail(config, "that camera already has a policy; use `set`");
    }
    if (status != SQLITE_DONE) {
        return fail_sqlite(config, "cannot add");
    }
    return true;
}

bool knvr_config_begin_edit(knvr_config *config)
{
    return sqlite3_exec(config->db, "BEGIN IMMEDIATE", NULL, NULL, NULL) == SQLITE_OK ||
           fail_sqlite(config, "cannot start policy edit");
}

bool knvr_config_finish_edit(knvr_config *config, bool ok)
{
    if (ok && sqlite3_exec(config->db, "COMMIT", NULL, NULL, NULL) == SQLITE_OK) return true;
    if (ok) (void)fail_sqlite(config, "cannot commit policy edit");
    (void)sqlite3_exec(config->db, "ROLLBACK", NULL, NULL, NULL);
    return false;
}

static bool remove_camera_rows(knvr_config *config, const char *name)
{
    sqlite3_stmt *statement = NULL;
    int status;

    if (config == NULL || !name_is_safe(name)) {
        return false;
    }
    if (sqlite3_prepare_v2(config->db, "DELETE FROM camera WHERE name = ?1;",
                           -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(config, "cannot remove");
    }
    (void)sqlite3_bind_text(statement, 1, name, -1, SQLITE_TRANSIENT);
    status = sqlite3_step(statement);
    sqlite3_finalize(statement);
    if (status != SQLITE_DONE) {
        return fail_sqlite(config, "cannot remove");
    }
    if (sqlite3_changes(config->db) == 0) {
        return false;
    }
    /* Its detectors go with it: a camera re-added under the same name
     * starts as new cameras do, running nothing. */
    if (sqlite3_prepare_v2(config->db,
                           "DELETE FROM detector WHERE camera = ?1;", -1,
                           &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(config, "cannot remove");
    }
    (void)sqlite3_bind_text(statement, 1, name, -1, SQLITE_TRANSIENT);
    status = sqlite3_step(statement);
    sqlite3_finalize(statement);
    return status == SQLITE_DONE || fail_sqlite(config, "cannot remove detectors");
}

bool knvr_config_remove(knvr_config *config, const char *name)
{
    if (config == NULL || !knvr_config_begin_edit(config)) return false;
    return knvr_config_finish_edit(config, remove_camera_rows(config, name));
}

static void read_row(sqlite3_stmt *statement, knvr_camera *out)
{
    const unsigned char *name = sqlite3_column_text(statement, 0);
    const unsigned char *mask = sqlite3_column_text(statement, 7);
    const unsigned char *zones = sqlite3_column_text(statement, 8);
    const unsigned char *objects = sqlite3_column_text(statement, 10);

    (void)memset(out, 0, sizeof(*out));
    (void)snprintf(out->name, sizeof(out->name), "%s",
                   name != NULL ? (const char *)name : "");
    out->record = (knvr_record_mode)sqlite3_column_int(statement, 1);
    out->detect = (knvr_detect_policy)sqlite3_column_int(statement, 2);
    out->motion = sqlite3_column_int(statement, 3) != 0;
    out->audio = sqlite3_column_int(statement, 4) != 0;
    out->sound_events = sqlite3_column_int(statement, 5) != 0;
    out->retain_days = sqlite3_column_int(statement, 6);
    (void)snprintf(out->mask, sizeof(out->mask), "%s",
                   mask != NULL ? (const char *)mask : "");
    (void)snprintf(out->zones, sizeof(out->zones), "%s",
                   zones != NULL ? (const char *)zones : "");
    out->min_score = sqlite3_column_double(statement, 9);
    (void)snprintf(out->objects, sizeof(out->objects), "%s",
                   objects != NULL ? (const char *)objects : "");
    out->snapshot_days = sqlite3_column_int(statement, 11);
    out->threshold = sqlite3_column_double(statement, 12);
    (void)snprintf(out->retain_mode, sizeof(out->retain_mode), "%s",
                   sqlite3_column_text(statement, 14));
    (void)snprintf(out->alert_labels, sizeof(out->alert_labels), "%s",
                   sqlite3_column_text(statement, 15));
    (void)snprintf(out->alert_zones, sizeof(out->alert_zones), "%s",
                   sqlite3_column_text(statement, 16));
    (void)snprintf(out->detection_labels, sizeof(out->detection_labels), "%s",
                   sqlite3_column_text(statement, 17));
    out->video_days = sqlite3_column_int(statement, 13);
    (void)snprintf(out->sound_labels, sizeof(out->sound_labels), "%s",
                   sqlite3_column_text(statement, 18));
    (void)snprintf(out->sound_thresholds, sizeof(out->sound_thresholds), "%s",
                   sqlite3_column_text(statement, 19));
    out->strict_decode = sqlite3_column_int(statement, 20) != 0;
    out->car_repeat_seconds = sqlite3_column_int(statement, 21);
}

static const char SELECT_COLUMNS[] =
    "SELECT name, record, detect, motion, audio, sound_events, retain_days, "
    "mask, zones, min_score, objects, snapshot_days, threshold, video_days, "
    "retain_mode, alert_labels, alert_zones, detection_labels, sound_labels, "
    "sound_thresholds, strict_decode, car_repeat_seconds FROM camera";

bool knvr_config_get(
    const knvr_config *config, const char *name, knvr_camera *out)
{
    knvr_config *mutable_config = (knvr_config *)config;
    sqlite3_stmt *statement = NULL;
    char query[sizeof(SELECT_COLUMNS) + 32];
    bool found = false;

    if (config == NULL || out == NULL || !name_is_safe(name)) {
        return false;
    }
    (void)snprintf(query, sizeof(query), "%s WHERE name = ?1;",
                   SELECT_COLUMNS);
    if (sqlite3_prepare_v2(config->db, query, -1, &statement, NULL) !=
        SQLITE_OK) {
        return fail_sqlite(mutable_config, "cannot read");
    }
    (void)sqlite3_bind_text(statement, 1, name, -1, SQLITE_TRANSIENT);
    if (sqlite3_step(statement) == SQLITE_ROW) {
        read_row(statement, out);
        found = true;
    }
    sqlite3_finalize(statement);
    return found;
}

bool knvr_config_size_cap(const knvr_config *config, uint64_t *megabytes)
{
    knvr_config *mutable_config = (knvr_config *)config;
    sqlite3_stmt *statement = NULL;
    int step;

    if (config == NULL || megabytes == NULL) {
        return false;
    }
    *megabytes = 0u;
    if (sqlite3_prepare_v2(config->db,
                           "SELECT value FROM setting WHERE key = 'size_cap_mb';",
                           -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(mutable_config, "cannot read the size cap");
    }
    step = sqlite3_step(statement);
    if (step == SQLITE_ROW) {
        sqlite3_int64 value = sqlite3_column_int64(statement, 0);

        *megabytes = value > 0 ? (uint64_t)value : 0u;
    }
    sqlite3_finalize(statement);
    if (step != SQLITE_ROW && step != SQLITE_DONE) {
        return fail_sqlite(mutable_config, "cannot read the size cap");
    }
    return true;
}

bool knvr_config_set_size_cap(knvr_config *config, uint64_t megabytes)
{
    sqlite3_stmt *statement = NULL;
    bool ok;

    if (config == NULL || megabytes > (uint64_t)INT64_MAX) {
        return false;
    }
    if (sqlite3_prepare_v2(config->db,
                           megabytes == 0u
                               ? "DELETE FROM setting WHERE key = 'size_cap_mb';"
                               : "INSERT INTO setting (key, value) "
                                 "VALUES ('size_cap_mb', ?1) ON CONFLICT(key) "
                                 "DO UPDATE SET value = excluded.value;",
                           -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(config, "cannot save the size cap");
    }
    if (megabytes != 0u) {
        (void)sqlite3_bind_int64(statement, 1, (sqlite3_int64)megabytes);
    }
    ok = sqlite3_step(statement) == SQLITE_DONE;
    sqlite3_finalize(statement);
    return ok || fail_sqlite(config, "cannot save the size cap");
}

bool knvr_config_put(knvr_config *config, const knvr_camera *camera)
{
    sqlite3_stmt *statement = NULL;
    int status;

    if (config == NULL || camera == NULL || !name_is_safe(camera->name)) {
        return false;
    }
    if (!camera->motion && camera->detect != KNVR_DETECT_OFF)
        return fail(config, "object detection requires motion=on");
    if (sqlite3_prepare_v2(
            config->db,
            "UPDATE camera SET record = ?2, detect = ?3, motion = ?4, "
            "audio = ?5, sound_events = ?6, retain_days = ?7, mask = ?8, "
            "zones = ?9, min_score = ?10, objects = ?11, "
            "snapshot_days = ?12, threshold = ?13, video_days = ?14, "
            "retain_mode = ?15, alert_labels = ?16, alert_zones = ?17, detection_labels = ?18, "
            "sound_labels = ?19, sound_thresholds = ?20, strict_decode = ?21, "
            "car_repeat_seconds = ?22 WHERE name = ?1;",
            -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(config, "cannot write");
    }
    (void)sqlite3_bind_text(statement, 1, camera->name, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_int(statement, 2, (int)camera->record);
    (void)sqlite3_bind_int(statement, 3, (int)camera->detect);
    (void)sqlite3_bind_int(statement, 4, camera->motion ? 1 : 0);
    (void)sqlite3_bind_int(statement, 5, camera->audio ? 1 : 0);
    (void)sqlite3_bind_int(statement, 6, camera->sound_events ? 1 : 0);
    (void)sqlite3_bind_int(statement, 7, camera->retain_days);
    (void)sqlite3_bind_text(statement, 8, camera->mask, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_text(statement, 9, camera->zones, -1,
                            SQLITE_TRANSIENT);
    (void)sqlite3_bind_double(statement, 10, camera->min_score);
    (void)sqlite3_bind_text(statement, 11, camera->objects, -1,
                            SQLITE_TRANSIENT);
    (void)sqlite3_bind_int(statement, 12, camera->snapshot_days);
    (void)sqlite3_bind_double(statement, 13, camera->threshold);
    (void)sqlite3_bind_int(statement, 14, camera->video_days);
    (void)sqlite3_bind_text(statement, 15, camera->retain_mode, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_text(statement, 16, camera->alert_labels, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_text(statement, 17, camera->alert_zones, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_text(statement, 18, camera->detection_labels, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_text(statement, 19, camera->sound_labels, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_text(statement, 20, camera->sound_thresholds, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_int(statement, 21, camera->strict_decode ? 1 : 0);
    (void)sqlite3_bind_int(statement, 22, camera->car_repeat_seconds);
    status = sqlite3_step(statement);
    sqlite3_finalize(statement);
    if (status != SQLITE_DONE) {
        return fail_sqlite(config, "cannot write");
    }
    if (sqlite3_changes(config->db) == 0) {
        return fail(config, "no such camera");
    }
    return true;
}

bool knvr_config_list(
    const knvr_config *config, knvr_camera *out, size_t capacity,
    size_t *count)
{
    knvr_config *mutable_config = (knvr_config *)config;
    sqlite3_stmt *statement = NULL;
    char query[sizeof(SELECT_COLUMNS) + 32];
    size_t total = 0u;

    if (count != NULL) {
        *count = 0u;
    }
    if (config == NULL) {
        return false;
    }
    (void)snprintf(query, sizeof(query), "%s ORDER BY name;", SELECT_COLUMNS);
    if (sqlite3_prepare_v2(config->db, query, -1, &statement, NULL) !=
        SQLITE_OK) {
        return fail_sqlite(mutable_config, "cannot list");
    }
    int status;
    while ((status = sqlite3_step(statement)) == SQLITE_ROW) {
        if (out != NULL && total < capacity) {
            read_row(statement, &out[total]);
        }
        total++;
    }
    sqlite3_finalize(statement);
    if (status != SQLITE_DONE) return fail_sqlite(mutable_config, "cannot finish listing");
    if (count != NULL) {
        *count = total;
    }
    return true;
}

bool knvr_config_retention_cameras(const knvr_config *config, knvr_camera **out,
                                   size_t *count)
{
    sqlite3_stmt *rows = NULL;
    const char *sql =
        "SELECT name,record,retain_days,snapshot_days,video_days,retain_mode FROM camera "
        "UNION ALL SELECT name,record,retain_days,snapshot_days,video_days,'all' "
        "FROM retired_policy";
    *out = NULL;
    *count = 0;
    if (!config || sqlite3_prepare_v2(config->db, sql, -1, &rows, NULL) != SQLITE_OK)
        return false;
    size_t capacity = 0;
    int rc;
    while ((rc = sqlite3_step(rows)) == SQLITE_ROW) {
        if (*count == capacity) {
            capacity = capacity ? capacity * 2 : 16;
            knvr_camera *grown = realloc(*out, capacity * sizeof(**out));
            if (!grown) break;
            *out = grown;
        }
        knvr_camera *camera = &(*out)[(*count)++];
        memset(camera, 0, sizeof(*camera));
        snprintf(camera->name, sizeof(camera->name), "%s", sqlite3_column_text(rows, 0));
        camera->record = (knvr_record_mode)sqlite3_column_int(rows, 1);
        camera->retain_days = sqlite3_column_int(rows, 2);
        camera->snapshot_days = sqlite3_column_int(rows, 3);
        camera->video_days = sqlite3_column_int(rows, 4);
        /* A retired camera keeps its record mode's default: nothing
         * remembers a stricter choice once the camera is gone. */
        snprintf(camera->retain_mode, sizeof(camera->retain_mode), "%s",
                 sqlite3_column_text(rows, 5) != NULL
                     ? (const char *)sqlite3_column_text(rows, 5) : "all");
    }
    sqlite3_finalize(rows);
    if (rc == SQLITE_DONE) return true;
    free(*out);
    *out = NULL;
    *count = 0;
    return false;
}

/* ------------------------------- settings ------------------------------- */

const char *knvr_camera_retain_mode(const knvr_camera *camera)
{
    if (camera->record == KNVR_RECORD_MOTION && strcmp(camera->retain_mode, "all") == 0) {
        return "motion";
    }
    return camera->retain_mode;
}

const char *knvr_record_mode_name(knvr_record_mode mode)
{
    switch (mode) {
    case KNVR_RECORD_MOTION:     return "motion";
    case KNVR_RECORD_OFF:        return "off";
    case KNVR_RECORD_STILLS:     return "stills";
    case KNVR_RECORD_CLIPS:      return "clips";
    case KNVR_RECORD_CONTINUOUS: return "continuous";
    default:                     return "?";
    }
}

const char *knvr_detect_policy_name(knvr_detect_policy policy)
{
    switch (policy) {
    case KNVR_DETECT_OFF:     return "off";
    case KNVR_DETECT_ALWAYS:  return "always";
    case KNVR_DETECT_ON_VIEW: return "on-view";
    default:                  return "?";
    }
}

static bool parse_bool(const char *text, bool *out)
{
    static const char *const yes[] = {"on", "yes", "true", "1"};
    static const char *const no[] = {"off", "no", "false", "0"};

    for (size_t i = 0u; i < sizeof(yes) / sizeof(yes[0]); i++) {
        if (strcmp(text, yes[i]) == 0) {
            *out = true;
            return true;
        }
        if (strcmp(text, no[i]) == 0) {
            *out = false;
            return true;
        }
    }
    return false;
}

bool knvr_camera_set(
    knvr_camera *camera, const char *assignment, const char **reason)
{
    const char *equals;
    char key[32];
    const char *value;
    size_t key_length;

    if (reason != NULL) {
        *reason = NULL;
    }
    if (camera == NULL || assignment == NULL) {
        return false;
    }
    equals = strchr(assignment, '=');
    if (equals == NULL || equals == assignment) {
        if (reason != NULL) {
            *reason = "settings look like key=value";
        }
        return false;
    }
    key_length = (size_t)(equals - assignment);
    if (key_length >= sizeof(key)) {
        if (reason != NULL) {
            *reason = "unknown setting";
        }
        return false;
    }
    (void)memcpy(key, assignment, key_length);
    key[key_length] = '\0';
    value = equals + 1;

    if (strcmp(key, "record") == 0) {
        for (int mode = KNVR_RECORD_OFF; mode <= KNVR_RECORD_MOTION;
             mode++) {
            if (strcmp(value, knvr_record_mode_name(
                                  (knvr_record_mode)mode)) != 0) {
                continue;
            }
            camera->record = (knvr_record_mode)mode;
            return true;
        }
        if (reason != NULL) {
            *reason = "record is off, stills, clips, continuous or motion";
        }
        return false;
    }
    if (strcmp(key, "detect") == 0) {
        for (int policy = KNVR_DETECT_OFF; policy <= KNVR_DETECT_ON_VIEW;
             policy++) {
            if (strcmp(value, knvr_detect_policy_name(
                                  (knvr_detect_policy)policy)) == 0) {
                camera->detect = (knvr_detect_policy)policy;
                return true;
            }
        }
        if (reason != NULL) {
            *reason = "detect is off, always or on-view";
        }
        return false;
    }
    if (strcmp(key, "motion") == 0) {
        if (parse_bool(value, &camera->motion)) {
            return true;
        }
        if (reason != NULL) {
            *reason = "motion is on or off";
        }
        return false;
    }
    if (strcmp(key, "audio") == 0) {
        if (parse_bool(value, &camera->audio)) {
            return true;
        }
        if (reason != NULL) {
            *reason = "audio is on or off";
        }
        return false;
    }
    if (strcmp(key, "strict_decode") == 0) {
        if (parse_bool(value, &camera->strict_decode)) return true;
        if (reason != NULL) *reason = "strict_decode is on or off";
        return false;
    }
    if (strcmp(key, "sound_events") == 0) {
        if (parse_bool(value, &camera->sound_events)) {
            return true;
        }
        if (reason != NULL) {
            *reason = "sound_events is on or off";
        }
        return false;
    }
    if (strcmp(key, "car_repeat_seconds") == 0) {
        char *end = NULL;
        long seconds = strtol(value, &end, 10);
        if (end == value || *end != '\0' || seconds < 0 || seconds > 3600) {
            if (reason != NULL) *reason = "car_repeat_seconds is 0 (off) to 3600";
            return false;
        }
        camera->car_repeat_seconds = (int)seconds;
        return true;
    }
    if (strcmp(key, "retain_days") == 0) {
        char *end = NULL;
        long days = strtol(value, &end, 10);

        /* Refused rather than clamped: a retention silently reduced to
         * something the operator did not ask for is a promise about how
         * long footage lasts that nobody made. */
        if (end == value || *end != '\0' || days < 0 || days > 3650) {
            if (reason != NULL) {
                *reason = "retain_days is 0 (no limit) to 3650";
            }
            return false;
        }
        camera->retain_days = (int)days;
        return true;
    }
    if (strcmp(key, "mask") == 0) {
        if (strlen(value) >= sizeof(camera->mask)) {
            if (reason != NULL) {
                *reason = "that mask path is too long";
            }
            return false;
        }
        (void)snprintf(camera->mask, sizeof(camera->mask), "%s", value);
        return true;
    }
    if (strcmp(key, "zones") == 0) {
        if (strlen(value) >= sizeof(camera->zones)) {
            if (reason != NULL) {
                *reason = "that zone map path is too long";
            }
            return false;
        }
        (void)snprintf(camera->zones, sizeof(camera->zones), "%s", value);
        return true;
    }
    if (strcmp(key, "min_score") == 0) {
        char *end = NULL;
        double score = strtod(value, &end);

        if (end == value || *end != '\0' || !(score >= 0.0) ||
            score > 1.0) {
            if (reason != NULL) {
                *reason = "min_score is 0 to 1";
            }
            return false;
        }
        camera->min_score = score;
        return true;
    }
    if (strcmp(key, "threshold") == 0) {
        char *end = NULL;
        double score = strtod(value, &end);

        if (end == value || *end != '\0' || !(score >= 0.0) ||
            score > 1.0) {
            if (reason != NULL) {
                *reason = "threshold is 0 to 1";
            }
            return false;
        }
        camera->threshold = score;
        return true;
    }
    if (strcmp(key, "retain_mode") == 0) {
        if (strcmp(value, "all") != 0 && strcmp(value, "motion") != 0 &&
            strcmp(value, "active_objects") != 0) {
            if (reason != NULL) { *reason = "retain_mode is all, motion or active_objects"; }
            return false;
        }
        (void)snprintf(camera->retain_mode, sizeof(camera->retain_mode), "%s", value);
        return true;
    }
    if (strcmp(key, "alert_labels") == 0 || strcmp(key, "alert_zones") == 0 ||
        strcmp(key, "detection_labels") == 0) {
        char *list = camera->detection_labels;
        if (strcmp(key, "alert_labels") == 0) { list = camera->alert_labels; }
        if (strcmp(key, "alert_zones") == 0) { list = camera->alert_zones; }
        if (strlen(value) >= sizeof(camera->alert_labels) ||
            strpbrk(value, "\r\n\t") != NULL) {
            if (reason != NULL) { *reason = "invalid review list"; }
            return false;
        }
        strcpy(list, value);
        return true;
    }
    if (strcmp(key, "sound_labels") == 0) {
        char copy[sizeof(camera->sound_labels)];
        char *save = NULL;
        const size_t length = strlen(value);

        if (length >= sizeof(copy) ||
            (length > 0 && (value[0] == ',' || value[length - 1] == ',' ||
                            strstr(value, ",,") != NULL))) {
            if (reason != NULL) *reason = "sound_labels is a comma list of sound classes";
            return false;
        }
        (void)snprintf(copy, sizeof(copy), "%s", value);
        for (char *label = strtok_r(copy, ",", &save); label != NULL;
             label = strtok_r(NULL, ",", &save)) {
            if (ksd_class_from_name(label) < 0) {
                if (reason != NULL) {
                    *reason = "sound labels are speech, shout, dog, glass, alarm, "
                              "siren, gunshot, vehicle and knock";
                }
                return false;
            }
        }
        (void)snprintf(camera->sound_labels, sizeof(camera->sound_labels), "%s", value);
        return true;
    }
    if (strcmp(key, "sound_thresholds") == 0) {
        char copy[sizeof(camera->sound_thresholds)];
        char *save = NULL;
        bool seen[KSD_CLASS_COUNT] = {false};
        const size_t length = strlen(value);

        if (length >= sizeof(copy) ||
            (length > 0 && (value[0] == ',' || value[length - 1] == ',' ||
                            strstr(value, ",,") != NULL))) {
            if (reason != NULL) *reason = "sound_thresholds is label:score,...";
            return false;
        }
        (void)snprintf(copy, sizeof(copy), "%s", value);
        for (char *item = strtok_r(copy, ",", &save); item != NULL;
             item = strtok_r(NULL, ",", &save)) {
            char *colon = strchr(item, ':');
            char *end = NULL;
            int class_id;
            double score;

            if (colon == NULL) {
                if (reason != NULL) *reason = "sound_thresholds is label:score,...";
                return false;
            }
            *colon = '\0';
            class_id = ksd_class_from_name(item);
            score = strtod(colon + 1, &end);
            if (class_id < 0 || class_id >= KSD_CLASS_COUNT || seen[class_id] ||
                end == colon + 1 || *end != '\0' || !isfinite(score) ||
                score < 0.0 || score > 1.0) {
                if (reason != NULL) {
                    *reason = "sound_thresholds names each sound class once, "
                              "with a score from 0 to 1";
                }
                return false;
            }
            seen[class_id] = true;
        }
        (void)snprintf(camera->sound_thresholds, sizeof(camera->sound_thresholds), "%s",
                       value);
        return true;
    }
    if (strcmp(key, "objects") == 0) {
        char copy[sizeof(camera->objects)];
        char *save = NULL;

        if (strlen(value) >= sizeof(camera->objects)) {
            if (reason != NULL) {
                *reason = "that object list is too long";
            }
            return false;
        }
        size_t length = strlen(value);
        if (length > 0 && (value[0] == ',' || value[length - 1] == ',' ||
                           strstr(value, ",,") != NULL)) {
            if (reason != NULL) *reason = "objects contains an empty label";
            return false;
        }
        (void)snprintf(copy, sizeof(copy), "%s", value);
        for (char *label = strtok_r(copy, ",", &save); label != NULL;
             label = strtok_r(NULL, ",", &save)) {
            if (kod_class_from_name(label) < 0) {
                if (reason != NULL) {
                    *reason = "objects are detector labels such as "
                              "person,dog,car";
                }
                return false;
            }
        }
        (void)snprintf(camera->objects, sizeof(camera->objects), "%s", value);
        return true;
    }
    if (strcmp(key, "snapshot_days") == 0) {
        char *end = NULL;
        long days = strtol(value, &end, 10);

        if (end == value || *end != '\0' || days < 0 || days > 3650) {
            if (reason != NULL) {
                *reason = "snapshot_days is 0 (no limit) to 3650";
            }
            return false;
        }
        camera->snapshot_days = (int)days;
        return true;
    }
    if (strcmp(key, "video_days") == 0) {
        char *end = NULL;
        long days = strtol(value, &end, 10);

        if (end == value || *end != '\0' || days < 0 || days > 3650) {
            if (reason != NULL) {
                *reason = "video_days is 0 (pre-roll only) to 3650";
            }
            return false;
        }
        camera->video_days = (int)days;
        return true;
    }
    if (reason != NULL) {
        *reason = "unknown setting";
    }
    return false;
}

bool knvr_camera_keeps(const knvr_camera *camera, const char *label)
{
    const char *at;
    size_t length;

    if (camera == NULL || label == NULL) {
        return false;
    }
    if (camera->objects[0] == '\0') {
        return true;
    }
    length = strlen(label);
    for (at = camera->objects; *at != '\0';) {
        const char *comma = strchr(at, ',');
        const size_t span = comma != NULL ? (size_t)(comma - at) : strlen(at);

        if (span == length && strncmp(at, label, length) == 0) {
            return true;
        }
        if (comma == NULL) {
            break;
        }
        at = comma + 1;
    }
    return false;
}

bool knvr_camera_hears(const knvr_camera *camera, const char *label)
{
    if (camera == NULL || label == NULL) {
        return false;
    }
    if (camera->sound_labels[0] == '\0') {
        return true;
    }
    const size_t length = strlen(label);
    for (const char *at = camera->sound_labels; *at != '\0';) {
        const char *comma = strchr(at, ',');
        const size_t span = comma != NULL ? (size_t)(comma - at) : strlen(at);

        if (span == length && strncmp(at, label, length) == 0) {
            return true;
        }
        if (comma == NULL) {
            break;
        }
        at = comma + 1;
    }
    return false;
}

size_t knvr_camera_sound_thresholds(const knvr_camera *camera, float *values,
                                    size_t count)
{
    char copy[sizeof(camera->sound_thresholds)];
    char *save = NULL;
    size_t applied = 0u;

    if (camera == NULL || values == NULL) {
        return 0u;
    }
    /* Validated when it was set; anything unreadable is skipped. */
    (void)snprintf(copy, sizeof(copy), "%s", camera->sound_thresholds);
    for (char *item = strtok_r(copy, ",", &save); item != NULL;
         item = strtok_r(NULL, ",", &save)) {
        char *colon = strchr(item, ':');
        char *end = NULL;

        if (colon == NULL) {
            continue;
        }
        *colon = '\0';
        const int class_id = ksd_class_from_name(item);
        const double score = strtod(colon + 1, &end);
        if (class_id < 0 || (size_t)class_id >= count || *end != '\0' ||
            !isfinite(score) || score < 0.0 || score > 1.0) {
            continue;
        }
        values[class_id] = (float)score;
        applied++;
    }
    return applied;
}

bool knvr_camera_is_blind(const knvr_camera *camera, bool viewer_attached)
{
    if (camera == NULL) {
        return false;
    }
    return camera->detect == KNVR_DETECT_ON_VIEW && !viewer_attached;
}

/* --------------------------- custom detectors --------------------------- */

#define DEFAULT_DETECTOR_INTERVAL 2

bool knvr_detector_init(knvr_detector *detector, const char *camera,
                        const char *name)
{
    if (detector == NULL) return false;
    (void)memset(detector, 0, sizeof(*detector));
    if (camera == NULL || strlen(camera) >= sizeof(detector->camera) ||
        name == NULL || strlen(name) >= sizeof(detector->name)) return false;
    (void)snprintf(detector->camera, sizeof(detector->camera), "%s",
                   camera != NULL ? camera : "");
    (void)snprintf(detector->name, sizeof(detector->name), "%s",
                   name != NULL ? name : "");
    detector->mode = KNVR_DETECTOR_MOTION;
    detector->min_score = KNVR_DEFAULT_MIN_SCORE;
    detector->interval = DEFAULT_DETECTOR_INTERVAL;
    detector->repeat = KNVR_DEFAULT_DETECTOR_REPEAT;
    return true;
}

/* Lower case, digits, '-' and '_': the name becomes an environment
 * variable and part of a command name, and both want it plain. */
bool knvr_detector_name_is_safe(const char *name)
{
    size_t length;

    if (name == NULL) {
        return false;
    }
    length = strlen(name);
    if (length == 0u || length >= KNVR_DETECTOR_NAME_MAX) {
        return false;
    }
    for (size_t i = 0u; i < length; i++) {
        const char c = name[i];

        if (!((c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') ||
              c == '-' || c == '_')) {
            return false;
        }
    }
    return true;
}

const char *knvr_detector_mode_name(knvr_detector_mode mode)
{
    switch (mode) {
    case KNVR_DETECTOR_LIVE:   return "live";
    case KNVR_DETECTOR_MOTION: return "motion";
    case KNVR_DETECTOR_SWEEP:  return "sweep";
    default:                   return "?";
    }
}

static bool refuse(const char **reason, const char *why)
{
    if (reason != NULL) {
        *reason = why;
    }
    return false;
}

bool knvr_detector_set(knvr_detector *detector, const char *assignment,
                       const char **reason)
{
    const char *value;

    if (reason != NULL) {
        *reason = NULL;
    }
    if (detector == NULL || assignment == NULL) {
        return false;
    }
    value = strchr(assignment, '=');
    if (value == NULL || value == assignment) {
        return refuse(reason, "settings look like key=value");
    }
    value++;
#define KEY_IS(k) (strncmp(assignment, k "=", sizeof(k)) == 0)
    if (KEY_IS("mode")) {
        for (int mode = KNVR_DETECTOR_LIVE; mode <= KNVR_DETECTOR_SWEEP;
             mode++) {
            if (strcmp(value, knvr_detector_mode_name(
                                  (knvr_detector_mode)mode)) == 0) {
                detector->mode = (knvr_detector_mode)mode;
                return true;
            }
        }
        return refuse(reason, "mode is live, motion or sweep");
    }
    if (KEY_IS("min_score")) {
        char *end = NULL;
        const double score = strtod(value, &end);

        if (end == value || *end != '\0' || !(score >= 0.0) || score > 1.0) {
            return refuse(reason, "min_score is 0 to 1");
        }
        detector->min_score = score;
        return true;
    }
    if (KEY_IS("interval")) {
        char *end = NULL;
        const long seconds = strtol(value, &end, 10);

        if (end == value || *end != '\0' || seconds < 1 || seconds > 3600) {
            return refuse(reason, "interval is 1 to 3600 seconds");
        }
        detector->interval = (int)seconds;
        return true;
    }
    if (KEY_IS("repeat")) {
        char *end = NULL;
        const long seconds = strtol(value, &end, 10);

        if (end == value || *end != '\0' || seconds < 0 || seconds > 86400) {
            return refuse(reason, "repeat is 0 to 86400 seconds");
        }
        detector->repeat = (int)seconds;
        return true;
    }
    if (KEY_IS("labels")) {
        if (strlen(value) >= sizeof(detector->labels)) {
            return refuse(reason, "that label list is too long");
        }
        for (const char *label = value; *label;) {
            size_t bytes = strcspn(label, ",");
            if (bytes >= KNVR_CLASS_NAME_MAX) {
                return refuse(reason, "that class name is too long");
            }
            label += bytes;
            if (*label) label++;
        }
        for (const char *c = value; *c != '\0'; c++) {
            /* Tabs and newlines would break the listing formats. */
            if ((unsigned char)*c < 0x20) {
                return refuse(reason, "labels are a comma list");
            }
        }
        (void)snprintf(detector->labels, sizeof(detector->labels), "%s",
                       value);
        return true;
    }
#undef KEY_IS
    return refuse(reason, "unknown detector setting");
}

void knvr_detector_label(const knvr_detector *detector, int class_id,
                         char *out, size_t size)
{
    const char *at;
    int index = 0;

    if (out == NULL || size == 0u) {
        return;
    }
    (void)snprintf(out, size, "class %d", class_id);
    if (detector == NULL || class_id < 0) {
        return;
    }
    for (at = detector->labels; *at != '\0'; index++) {
        const char *comma = strchr(at, ',');
        const size_t span = comma != NULL ? (size_t)(comma - at) : strlen(at);

        if (index == class_id) {
            if (span > 0u) {
                (void)snprintf(out, size, "%.*s", (int)span, at);
            }
            return;
        }
        if (comma == NULL) {
            return;
        }
        at = comma + 1;
    }
}

static bool detector_write(knvr_config *config, const knvr_detector *detector,
                           bool insert)
{
    sqlite3_stmt *statement = NULL;
    knvr_camera camera;
    int status;

    if (config == NULL || detector == NULL) {
        return false;
    }
    if (!knvr_detector_name_is_safe(detector->name)) {
        return fail(config, "a detector name is 1-31 characters of a-z, "
                            "0-9, '-' or '_'");
    }
    if (!knvr_config_get(config, detector->camera, &camera)) {
        return fail(config, "no such camera");
    }
    if (sqlite3_prepare_v2(
            config->db,
            insert ? "INSERT INTO detector (camera, name, mode, min_score, "
                     "interval, labels, repeat) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7);"
                   : "UPDATE detector SET mode = ?3, min_score = ?4, "
                     "interval = ?5, labels = ?6, repeat = ?7 "
                     "WHERE camera = ?1 AND name = ?2;",
            -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(config, "cannot write the detector");
    }
    (void)sqlite3_bind_text(statement, 1, detector->camera, -1,
                            SQLITE_TRANSIENT);
    (void)sqlite3_bind_text(statement, 2, detector->name, -1,
                            SQLITE_TRANSIENT);
    (void)sqlite3_bind_int(statement, 3, (int)detector->mode);
    (void)sqlite3_bind_double(statement, 4, detector->min_score);
    (void)sqlite3_bind_int(statement, 5, detector->interval);
    (void)sqlite3_bind_text(statement, 6, detector->labels, -1,
                            SQLITE_TRANSIENT);
    (void)sqlite3_bind_int(statement, 7, detector->repeat);
    status = sqlite3_step(statement);
    sqlite3_finalize(statement);
    if (status == SQLITE_CONSTRAINT &&
        sqlite3_extended_errcode(config->db) == SQLITE_CONSTRAINT_TRIGGER) {
        return fail_sqlite(config, "cannot add detector");
    }
    if (status == SQLITE_CONSTRAINT) {
        return fail(config, "that camera already has that detector; use "
                            "`detector set`");
    }
    if (status != SQLITE_DONE) {
        return fail_sqlite(config, "cannot write the detector");
    }
    if (!insert && sqlite3_changes(config->db) == 0) {
        return fail(config, "that camera has no such detector");
    }
    return true;
}

bool knvr_config_detector_add(knvr_config *config,
                              const knvr_detector *detector)
{
    return detector_write(config, detector, true);
}

bool knvr_config_detector_put(knvr_config *config,
                              const knvr_detector *detector)
{
    return detector_write(config, detector, false);
}

bool knvr_config_detector_remove(knvr_config *config, const char *camera,
                                 const char *name)
{
    sqlite3_stmt *statement = NULL;
    int status;

    if (config == NULL || !name_is_safe(camera) ||
        !knvr_detector_name_is_safe(name)) {
        return false;
    }
    if (sqlite3_prepare_v2(config->db,
                           "DELETE FROM detector WHERE camera = ?1 AND "
                           "name = ?2;",
                           -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(config, "cannot remove the detector");
    }
    (void)sqlite3_bind_text(statement, 1, camera, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_text(statement, 2, name, -1, SQLITE_TRANSIENT);
    status = sqlite3_step(statement);
    sqlite3_finalize(statement);
    if (status != SQLITE_DONE) {
        return fail_sqlite(config, "cannot remove the detector");
    }
    if (sqlite3_changes(config->db) == 0) {
        return fail(config, "that camera has no such detector");
    }
    return true;
}

static void read_detector(sqlite3_stmt *statement, knvr_detector *out)
{
    const unsigned char *camera = sqlite3_column_text(statement, 0);
    const unsigned char *name = sqlite3_column_text(statement, 1);
    const unsigned char *labels = sqlite3_column_text(statement, 5);

    knvr_detector_init(out, camera != NULL ? (const char *)camera : "",
                       name != NULL ? (const char *)name : "");
    out->mode = (knvr_detector_mode)sqlite3_column_int(statement, 2);
    out->min_score = sqlite3_column_double(statement, 3);
    out->interval = sqlite3_column_int(statement, 4);
    (void)snprintf(out->labels, sizeof(out->labels), "%s",
                   labels != NULL ? (const char *)labels : "");
    out->repeat = sqlite3_column_int(statement, 6);
}

#define DETECTOR_COLUMNS \
    "SELECT camera, name, mode, min_score, interval, labels, repeat " \
    "FROM detector "

bool knvr_config_detector_get(const knvr_config *config, const char *camera,
                              const char *name, knvr_detector *out)
{
    knvr_config *mutable_config = (knvr_config *)config;
    sqlite3_stmt *statement = NULL;
    bool found = false;

    if (config == NULL || out == NULL || !name_is_safe(camera) ||
        !knvr_detector_name_is_safe(name)) {
        return false;
    }
    if (sqlite3_prepare_v2(config->db,
                           DETECTOR_COLUMNS
                           "WHERE camera = ?1 AND name = ?2;",
                           -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(mutable_config, "cannot read the detector");
    }
    (void)sqlite3_bind_text(statement, 1, camera, -1, SQLITE_TRANSIENT);
    (void)sqlite3_bind_text(statement, 2, name, -1, SQLITE_TRANSIENT);
    if (sqlite3_step(statement) == SQLITE_ROW) {
        read_detector(statement, out);
        found = true;
    }
    sqlite3_finalize(statement);
    return found;
}

bool knvr_config_detector_list(const knvr_config *config, const char *camera,
                               knvr_detector *out, size_t capacity,
                               size_t *count)
{
    knvr_config *mutable_config = (knvr_config *)config;
    sqlite3_stmt *statement = NULL;
    size_t total = 0u;

    if (count != NULL) {
        *count = 0u;
    }
    if (config == NULL) {
        return false;
    }
    if (sqlite3_prepare_v2(config->db,
                           DETECTOR_COLUMNS
                           "WHERE ?1 IS NULL OR camera = ?1 "
                           "ORDER BY camera, name;",
                           -1, &statement, NULL) != SQLITE_OK) {
        return fail_sqlite(mutable_config, "cannot list detectors");
    }
    if (camera != NULL) {
        (void)sqlite3_bind_text(statement, 1, camera, -1, SQLITE_TRANSIENT);
    }
    int status;
    while ((status = sqlite3_step(statement)) == SQLITE_ROW) {
        if (out != NULL && total < capacity) {
            read_detector(statement, &out[total]);
        }
        total++;
    }
    sqlite3_finalize(statement);
    if (status != SQLITE_DONE) return fail_sqlite(mutable_config, "cannot finish listing");
    if (count != NULL) {
        *count = total;
    }
    return true;
}

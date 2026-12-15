#ifndef KNVR_STORE_H
#define KNVR_STORE_H

/*
 * What happened, and when.
 *
 * An event opens when a camera starts moving and closes when it stops.
 * Detections and media hang off it, so a person reviewing the day reads a
 * list of things that happened rather than a list of frames.
 *
 * Times are Unix seconds, UTC, everywhere.  That is not a style choice:
 * the archive this design was measured against is stamped UTC while the
 * machine is UTC-7, and a "night" sample taken by local hour turned out
 * to be an afternoon one.  Local time is a presentation concern and is
 * converted at the edge, once.
 */

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define KNVR_STORE_NAME_MAX 64
#define KNVR_STORE_LABEL_MAX 32
#define KNVR_STORE_PATH_MAX 512
#define KNVR_STORE_ZONES_MAX 128

typedef struct knvr_store knvr_store;

/* Why an event opened.  Motion is the gate; a detection is what the
 * detector made of it afterwards. */
typedef enum knvr_trigger {
    KNVR_TRIGGER_MOTION = 0,
    KNVR_TRIGGER_SOUND,
    KNVR_TRIGGER_DETECTOR   /* a custom detector's finding */
} knvr_trigger;

typedef struct knvr_event {
    int64_t id;
    char camera[KNVR_STORE_NAME_MAX];
    int64_t started;      /* Unix seconds, UTC */
    int64_t ended;        /* 0 while still open */
    knvr_trigger trigger;
    int64_t motion_frames;
    /* Best detection score on this event, 0 when nothing was detected.
     * Stored rather than derived so the common query - "show me events
     * that were probably a person" - does not join every detection. */
    double best_score;
    char severity[12];
    char best_label[KNVR_STORE_LABEL_MAX];
    /* When a person marked it reviewed (Unix seconds), 0 while it is new. */
    int64_t reviewed;
} knvr_event;

typedef struct knvr_detection {
    int64_t event;
    int64_t at;
    char label[KNVR_STORE_LABEL_MAX];
    double score;
    int x;
    int y;
    int w;
    int h;
    /* The tracked object this detection belongs to, or 0 when nothing was
     * tracking - a sound event, or a detection from before tracking
     * existed. */
    bool active;  /* moving tracked object at this observation */
    int64_t track;
    /* The zone it was standing in, or empty. */
    char zone[KNVR_STORE_LABEL_MAX];
} knvr_detection;

/*
 * A tracked object: one row for one thing that was there, however many
 * frames it appeared in.
 *
 * `track` is the tracker's id, unique only within the run that produced
 * it, so identity in the store is the (event, track) pair.
 */
typedef struct knvr_object {
    int64_t id;
    int64_t event;
    int64_t track;
    char camera[KNVR_STORE_NAME_MAX];
    char label[KNVR_STORE_LABEL_MAX];
    double score;
    int64_t first_seen;
    int64_t last_seen;
    int travelled;      /* px the centroid covered */
    bool stationary;
    /*
     * On write: the zone it is in now, or empty.  On read: every zone it
     * has been in, comma-separated.  Asymmetric on purpose - the caller
     * knows where the thing is, and only the store can know where it has
     * been.
     */
    char zone[KNVR_STORE_ZONES_MAX];
} knvr_object;

/* ------------------------------- lifetime ------------------------------- */

/* `path` may be NULL for the conventional location under the state
 * directory. */
bool knvr_store_open(knvr_store **store, const char *path);
/* On failure, copy the diagnostic to caller-owned storage. */
bool knvr_store_open_report(knvr_store **store, const char *path,
                            char *error, size_t capacity);
void knvr_store_close(knvr_store *store);
const char *knvr_store_error(const knvr_store *store);

/* -------------------------------- events -------------------------------- */

/*
 * Open an event, or return the one already open for this camera.
 *
 * Reopening rather than duplicating is what makes the caller's loop
 * simple: it can say "something moved" on every frame without tracking
 * whether it has said so already.
 */
bool knvr_store_event_open(
    knvr_store *store, const char *camera, knvr_trigger trigger,
    int64_t at, int64_t *event_id);

struct knvr_camera;
bool knvr_store_event_open_policy(knvr_store *store, const struct knvr_camera *policy,
                                  knvr_trigger trigger, int64_t at, int64_t *event_id);

bool knvr_store_segment_activity(knvr_store *store, const char *camera, int64_t from,
                                 int64_t to, bool active_objects, bool *keep);

/* Missing samples between known readings inside [from, to]. Padding can
 * supply a reading on either side, but gaps in padding alone do not count. */
bool knvr_store_motion_gap(knvr_store *store, const char *camera, int64_t from,
                           int64_t to, int padding, bool *gap);

/* Note another frame of movement against the open event. */
bool knvr_store_event_touch(knvr_store *store, int64_t event_id);

/* Close it.  Closing an already-closed event is not an error: the quiet
 * timer and a shutdown can both reach for it. */
bool knvr_store_event_close(
    knvr_store *store, int64_t event_id, int64_t at);

/* Close interrupted events at the last recorded activity, bounded by
 * the restart time. With no later evidence, keep the opening second. */
bool knvr_store_close_stale(knvr_store *store, const char *camera,
                            int64_t at);

/* Only events opened under the clips policy enter this queue. Registration
 * of a full or partial clip retires the request in the same transaction. */
bool knvr_store_pending_clips(knvr_store *store, const char *camera, int64_t after,
                              knvr_event *out, size_t capacity, size_t *count);
bool knvr_store_abandon_clip(knvr_store *store, int64_t event_id);

bool knvr_store_add_detection(
    knvr_store *store, const knvr_detection *detection);

/*
 * Record a tracked object, or update the one already recorded.
 *
 * Called on every frame the object is seen: the row is keyed on
 * (event, track), the score only ever rises, and the zone is added to the
 * list of zones it has been in rather than replacing it.
 */
bool knvr_store_put_object(knvr_store *store, const knvr_object *object);

bool knvr_store_objects(
    const knvr_store *store, int64_t event_id, knvr_object *out,
    size_t capacity, size_t *count);

/* A still, a clip or a segment belonging to an event.  `kind` is the
 * caller's word for it; the store does not interpret it. */
bool knvr_store_add_media(
    knvr_store *store, int64_t event_id, const char *kind,
    const char *path);

/* -------------------------------- queries ------------------------------- */

/* Which events by review state; ANY is what a zeroed query asks for. */
typedef enum knvr_reviewed_filter {
    KNVR_REVIEWED_ANY = 0,
    KNVR_REVIEWED_NO,
    KNVR_REVIEWED_YES
} knvr_reviewed_filter;

typedef struct knvr_query {
    /* Unix seconds; 0 means unbounded. */
    int64_t since;
    int64_t until;
    /* Empty means every camera. */
    char camera[KNVR_STORE_NAME_MAX];
    /* Only events whose best detection scored at least this. */
    double min_score;
    /* Only events with an object that was in this zone.  Empty means any,
     * and a name no zone has means none. */
    char zone[KNVR_STORE_LABEL_MAX];
    /* 0 means the store's default. */
    int limit;
    char severity[12];
    bool review_only;
    /* Exclusive continuation key; before_id == 0 starts the first page. */
    int64_t before_started;
    int64_t before_id;
    knvr_reviewed_filter reviewed;
} knvr_query;

void knvr_query_init(knvr_query *query);

/*
 * Newest first, which is the order a person reviewing wants.  `count`
 * receives how many were written; a caller wanting more asks with a
 * bigger buffer rather than paging, because the limit is the point.
 */
bool knvr_store_get_event(const knvr_store *store, int64_t id, knvr_event *out);

bool knvr_store_events(
    const knvr_store *store, const knvr_query *query, knvr_event *out,
    size_t capacity, size_t *count);

/*
 * Review state.  Marking keeps the time it was first marked; clearing
 * makes the event new again.  False when no event has that id.
 */
bool knvr_store_set_reviewed(knvr_store *store, int64_t event_id,
                             bool reviewed, int64_t at);

/* Mark every unreviewed event the query's camera, severity, time range and
 * review_only would list (paging and limit ignored); `changed` counts them. */
bool knvr_store_mark_reviewed(knvr_store *store, const knvr_query *query,
                              int64_t at, size_t *changed);

/* The same for a custom detector's finding. */
bool knvr_store_set_finding_reviewed(knvr_store *store, int64_t finding,
                                     bool reviewed, int64_t at);

/* Also report total matches within the query limit for paged displays. */
bool knvr_store_events_counted(
    const knvr_store *store, const knvr_query *query, knvr_event *out,
    size_t capacity, size_t *count, size_t *matches);

typedef struct knvr_media {
    char kind[KNVR_STORE_LABEL_MAX];
    char path[KNVR_STORE_PATH_MAX];
    int64_t bytes;
} knvr_media;

typedef enum knvr_media_status {
    KNVR_MEDIA_READY,
    KNVR_MEDIA_EXPIRED,
    KNVR_MEDIA_ERROR
} knvr_media_status;

/* Open the resolved pathname once. READY transfers a descriptor to the caller,
 * valid through concurrent unlink; EXPIRED means the directory entry is gone. */
knvr_media_status knvr_media_open(const knvr_media *media, int *fd);

/* The files belonging to an event, for review and for playback. */
bool knvr_store_media(
    const knvr_store *store, int64_t event_id, knvr_media *out,
    size_t capacity, size_t *count);

bool knvr_store_detections(
    const knvr_store *store, int64_t event_id, knvr_detection *out,
    size_t capacity, size_t *count);

/*
 * What a camera has seen lately, newest first.
 *
 * For a live viewer attached to a recorder's frames: it knows the camera
 * on screen and has no reason to know which event is open, and asking
 * the recorder's answer beats loading a second copy of the model to
 * re-derive it.
 */
bool knvr_store_detections_between(
    const knvr_store *store, const char *camera, int64_t since, int64_t until,
    knvr_detection *out, size_t capacity, size_t *count);

bool knvr_store_recent_detections(
    const knvr_store *store, const char *camera, int64_t since,
    knvr_detection *out, size_t capacity, size_t *count);

/* -------------------------------- the pulse ------------------------------ */

/*
 * How much a camera was moving and how loud it was, once a second.
 *
 * Both numbers already exist on every frame - kmd_result.motion_fraction
 * and ksd_level() - and both were thrown away.  Kept, they turn a camera
 * into something you can read at a glance over an hour: a bark with
 * nothing moving is a different fact from a bark with a shape at the
 * gate, and no list of events shows that.
 *
 * Peak rather than mean, deliberately: a loud instant in a quiet second
 * is the thing worth seeing, and averaging is how it disappears.
 */
typedef struct knvr_pulse {
    int64_t at;      /* Unix seconds, UTC */
    float motion;    /* 0..1, the second's peak */
    float audio;     /* 0..1, the second's peak */
} knvr_pulse;

/*
 * Record one second.  Calling it repeatedly within the same second keeps
 * the larger value, so a caller can hand over every frame without
 * tracking which second it is in.
 */
bool knvr_store_motion_sample(knvr_store *store, const char *camera, int64_t at,
                              float motion, float audio, bool has_regions);

bool knvr_store_pulse(
    knvr_store *store, const char *camera, int64_t at, float motion,
    float audio);

/* One camera's second, for knvr_store_pulses(). */
typedef struct knvr_pulse_row {
    const char *camera;
    knvr_pulse pulse;
    bool has_regions;   /* motion inside the camera's regions, not just a level */
} knvr_pulse_row;

/*
 * Record several seconds, typically every camera's just-completed one, in
 * a single transaction: all of them or none.  Each row merges with what
 * is stored the way knvr_store_pulse() does.
 *
 * A commit costs a durable write to the WAL, and the recorder steps every
 * camera on one thread, so one commit per camera per second puts storage
 * latency between each camera and the next.  Zero rows is a no-op.
 */
bool knvr_store_pulses(
    knvr_store *store, const knvr_pulse_row *rows, size_t count);

/*
 * The series between two times, resampled into `count` buckets.
 *
 * Resampled here rather than in the drawing, because the width of a
 * strip in pixels is what decides how many buckets there are, and a
 * caller asking for a day at 900 pixels wants 900 numbers rather than
 * 86,400.  Empty buckets read as zero, which is the truth: nothing was
 * recorded then.
 */
bool knvr_store_pulse_series(
    const knvr_store *store, const char *camera, int64_t from, int64_t to,
    knvr_pulse *out, size_t count);

/* ------------------------------- retention ------------------------------ */

typedef struct knvr_retention {
    /* Per-camera days; 0 disables the age rule for that camera. */
    int days;
    char camera[KNVR_STORE_NAME_MAX];
} knvr_retention;

typedef struct knvr_prune_result {
    size_t events_removed;
    size_t media_removed;
    uint64_t bytes_freed;
} knvr_prune_result;

/*
 * Apply one camera's age rule.
 *
 * Media files are unlinked, not merely forgotten: a retention policy that
 * leaves the footage on disk is not a retention policy.  `dry_run`
 * reports what would go without touching anything, because the first
 * question about a delete is always "what exactly".
 */
/* Share one read snapshot across age and size preview on this handle until close. */
bool knvr_store_begin_prune_preview(knvr_store *store);

bool knvr_store_prune_age(
    knvr_store *store, const knvr_retention *rule, int64_t now,
    bool dry_run, knvr_prune_result *result);

/*
 * The backstop: delete oldest-first across every camera until the whole
 * store is under `limit_bytes`.
 *
 * Behind the per-camera rule rather than instead of it, because a size cap
 * alone silently shortens the retention of whichever camera happens to be
 * busiest.
 */
bool knvr_store_prune_size(
    knvr_store *store, uint64_t limit_bytes, bool dry_run,
    knvr_prune_result *result);

/*
 * Files the cap counts beside the store's own media: a camera's finished
 * segments, which ffmpeg writes without telling the store.  `list` is
 * called once the prune holds the store's write lock and fills a malloc'd
 * array, oldest first; `remove` deletes one, false with errno set when it
 * cannot.  Only files that are safe to delete may be listed.
 */
typedef struct knvr_size_file {
    char path[KNVR_STORE_PATH_MAX];
    int64_t at;          /* when it began: its place among events by age */
    uint64_t bytes;
    size_t tag;          /* the caller's */
} knvr_size_file;

typedef struct knvr_size_files {
    bool (*list)(void *context, knvr_size_file **files, size_t *count);
    bool (*remove)(void *context, const knvr_size_file *file);
    void *context;
} knvr_size_files;

/* The cap over events and `files` together, oldest first across both; a
 * file an event already owns is counted once.  `files_result` counts the
 * outside files removed. */
bool knvr_store_prune_size_files(
    knvr_store *store, uint64_t limit_bytes, const knvr_size_files *files,
    bool dry_run, knvr_prune_result *result, knvr_prune_result *files_result);

/* ------------------------------- snapshots ------------------------------ */

/* One event's best picture: the frame of its highest-scoring kept
 * detection, with the boxes drawn on, as a PNG. */
typedef struct knvr_snapshot {
    int64_t event;
    char camera[64];
    int64_t at;
    char label[KNVR_STORE_LABEL_MAX];
    double score;
    char zone[KNVR_STORE_LABEL_MAX];
    char path[4096];
} knvr_snapshot;

/* Insert or replace the event's snapshot. */
bool knvr_store_put_snapshot(knvr_store *store, const knvr_snapshot *shot);

/* Newest first; `camera` "" for all, `event` 0 for all. */
bool knvr_store_snapshots(
    const knvr_store *store, const char *camera, int64_t event,
    knvr_snapshot *out, size_t capacity, size_t *count);

/* Delete one camera's snapshots older than `days`; 0 keeps them all. */
bool knvr_store_prune_snapshots(
    knvr_store *store, const char *camera, int days, int64_t now,
    bool dry_run, knvr_prune_result *result);

/* Every camera that has snapshots, so a removed camera's are found. */
bool knvr_store_snapshot_cameras(const knvr_store *store, char (*out)[64],
                                 size_t capacity, size_t *count);

/* ------------------------------- findings -------------------------------- */

/*
 * What a custom detector saw.  Not an event: a sweep finds things hours
 * later in footage no event covers.  docs/custom-detectors.md.
 */
/* Training accepts 40 Unicode characters, up to four UTF-8 bytes each. */
#define KNVR_CLASS_NAME_MAX 161

typedef struct knvr_finding {
    char camera[KNVR_STORE_NAME_MAX];
    char detector[KNVR_STORE_LABEL_MAX];
    int64_t at;
    char label[KNVR_CLASS_NAME_MAX];
    float score;
    int x, y, w, h;        /* frame pixels */
    int frame_w, frame_h;  /* the frame those pixels are of; 0 when stored
                            * before this was recorded */
    char mode[8];          /* live, motion or sweep */
    int64_t event;         /* the event it opened or joined, 0 for none */
    int64_t id;            /* set when read back */
} knvr_finding;

/* Would this finding repeat one already stored within `repeat` seconds
 * (same camera, detector and label)?  0 never repeats. */
bool knvr_store_finding_repeats(const knvr_store *store,
                                const knvr_finding *finding, int repeat,
                                bool *repeats);

/* Store one finding.  `stored` (may be NULL) says false when it fell
 * inside the repeat window of an earlier one. */
/* Insert a manual finding and its agreement in the same transaction. */
bool knvr_store_add_manual_finding(knvr_store *store, const knvr_finding *finding,
                                   int64_t *id);

bool knvr_store_add_finding(knvr_store *store, const knvr_finding *finding,
                            int repeat, bool *stored);

/* The id of the row this connection inserted last (0 for none). */
int64_t knvr_store_last_id(const knvr_store *store);

/* Newest first; "" or NULL for any camera or detector. */
bool knvr_store_findings(const knvr_store *store, const char *camera,
                         const char *detector, knvr_finding *out,
                         size_t capacity, size_t *count);

/* Expire automatic findings without verdicts after `days`; 0 keeps all. */
bool knvr_store_prune_findings(knvr_store *store, const char *camera,
                               int days, int64_t now, size_t *removed);

/* Forget sweep progress for segments older than `days` (how long the
 * camera's segments are kept, not its findings); 0 keeps it. */
bool knvr_store_prune_pulse(knvr_store *store, const char *camera, int64_t before);
bool knvr_store_prune_swept_before(knvr_store *store, const char *camera, int64_t before);
/* Forget sweep progress for every numbered segment of `camera` not among
 * the `count` names still on disk.  Its name carries no date for the rule
 * above to compare, so it goes when its file does. */
bool knvr_store_prune_swept_missing(knvr_store *store, const char *camera,
                                    const char *const *present, size_t count);
bool knvr_store_prune_swept(knvr_store *store, const char *camera, int days,
                            int64_t now);

/*
 * A person's verdict on a finding, the review loop that grows a detector's
 * training set: "agree" (it is what the detector said), "disagree" (it is
 * not), optionally with `label`, the class it really is.  "clear" removes
 * a verdict.  Fails when no finding has that id.
 */
/* Ask the training machine to retrain a detector now. */
bool knvr_store_request_retrain(knvr_store *store, const char *detector,
                                int64_t at);
bool knvr_store_set_verdict(knvr_store *store, int64_t finding,
                            const char *verdict, const char *label,
                            int64_t at);

/* Sweep progress: whether `segment` (a file name, not a path) has been
 * run through `detector` for `camera`, and recording that it has. */
bool knvr_store_swept(const knvr_store *store, const char *camera,
                      const char *detector, const char *segment, bool *done);
bool knvr_store_add_sweep_frame(knvr_store *store, const char *camera,
                                const char *detector, const char *segment,
                                int64_t next, const knvr_finding *findings,
                                size_t count, int repeat, size_t *stored);

bool knvr_store_sweep_origin(knvr_store *store, const char *camera,
                             const char *detector, int64_t *origin);

/* A negative next frame denotes a completed segment. */
bool knvr_store_sweep_cursor(knvr_store *store, const char *camera,
                             const char *detector, const char *segment,
                             int64_t *next, int64_t *visited);
bool knvr_store_set_sweep_cursor(knvr_store *store, const char *camera,
                                 const char *detector, const char *segment,
                                 int64_t next);
bool knvr_store_mark_swept(knvr_store *store, const char *camera,
                           const char *detector, const char *segment);

#ifdef __cplusplus
}
#endif

#endif /* KNVR_STORE_H */

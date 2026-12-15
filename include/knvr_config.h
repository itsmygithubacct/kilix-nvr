#ifndef KNVR_CONFIG_H
#define KNVR_CONFIG_H

/*
 * What each camera is allowed to do.
 *
 * The cameras themselves - names, URLs, groups - already live in
 * kilix-rtsp's cameras.conf, and are read from there with
 * krtsp_config_load().  This is the other half: the per-camera policy that
 * says whether a camera records, whether it looks for motion, whether it
 * runs a detector and when.  Two files rather than one because they have
 * different owners: the URLs are the operator's description of the
 * hardware, and this is the operator's description of what to do with it.
 *
 * Everything defaults to off.  A camera that has just been added views and
 * nothing else, and that is the safety property the rest of the design
 * leans on: no recording starts, no detector runs, and no disk fills
 * because somebody typed a URL.  Turning a capability on is always a
 * deliberate act.
 */

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define KNVR_NAME_MAX 64
#define KNVR_CAMERA_MAX 64

/*
 * How a camera records.  These are modes rather than flags because they
 * are mutually exclusive: a camera writing continuous segments is not also
 * writing event clips of the same footage.
 */
typedef enum knvr_record_mode {
    KNVR_RECORD_OFF = 0,
    KNVR_RECORD_STILLS,      /* a frame per event */
    KNVR_RECORD_CLIPS,       /* re-encoded event clips; the later phase */
    KNVR_RECORD_CONTINUOUS,  /* segments, always, with pre-roll for free */
    KNVR_RECORD_MOTION
} knvr_record_mode;

/*
 * When the object detector runs.  `on-view` is the interesting one: it
 * detects only while somebody is watching, which is cheap and honest about
 * being blind the rest of the time - a fact `cameras` reports and nothing
 * else does.
 */
typedef enum knvr_detect_policy {
    KNVR_DETECT_OFF = 0,
    KNVR_DETECT_ALWAYS,
    KNVR_DETECT_ON_VIEW
} knvr_detect_policy;

typedef struct knvr_camera {
    char name[KNVR_NAME_MAX];

    knvr_record_mode record;
    knvr_detect_policy detect;
    bool motion;
    bool audio;          /* record sound alongside video */
    bool sound_events;   /* and run the sound-event detector */
    bool strict_decode;  /* limit damaged video reaching the motion detector */

    /* Days to keep this camera's footage.  New cameras get
     * KNVR_DEFAULT_RETAIN_DAYS; 0 means the global size cap is the only
     * limit, which an operator has to ask for. */
    int retain_days;
    char retain_mode[16];
    char alert_labels[192];
    char alert_zones[192];
    char detection_labels[192];
    int car_repeat_seconds; /* same-position car alerts, zero disables filtering */

    /* Mask painted with kilix-mask, or empty for none.  Relative to the
     * config directory, so a data directory stays movable. */
    char mask[KNVR_NAME_MAX * 2];

    /*
     * Zone map, also painted with kilix-mask, and a separate file from
     * the mask on purpose: one says which pixels to ignore entirely and
     * the other says what the pixels that matter are called.  Merging
     * them would make "ignore the road" and "the road is a zone"
     * impossible to express at once.
     */
    char zones[KNVR_NAME_MAX * 2];

    /* Detections below this score are discarded before tracking.  The
     * detector itself reports from 0.25 so a weak first sighting can
     * still start a track; this is the camera's own bar. */
    double min_score;

    /* Frigate's threshold: a tracked object counts - is stored, pictured
     * and shown - only once its best score reaches this.  min_score lets
     * a weak first sighting start a track; this keeps a weak track from
     * ever becoming an event's subject. */
    double threshold;

    /* Comma-separated labels this camera keeps, e.g. "person,dog".
     * Empty keeps everything the detector reports. */
    char objects[192];

    /* Days to keep the per-event snapshot, independent of the clip:
     * a picture of who came to the door outlives the minute of video. */
    int snapshot_days;

    /* Days to keep the full video when recording clips (0 = only the
     * short pre-roll buffer).  The clips themselves keep retain_days. */
    int video_days;

    /* Sound classes that raise and extend events, e.g. "dog,glass";
     * empty hears all of them (Frigate's audio `listen`). */
    char sound_labels[128];

    /* Per-class score bars, "dog:0.65,glass:0.2"; a class not named keeps
     * the classifier's default (KILIX_SOUND_THRESHOLDS, else 0.5). */
    char sound_thresholds[192];
} knvr_camera;

/* What a camera gets when it is added and nobody has said otherwise. */
#define KNVR_DEFAULT_RETAIN_DAYS 14
#define KNVR_DEFAULT_SNAPSHOT_DAYS 30
#define KNVR_DEFAULT_MIN_SCORE 0.5
#define KNVR_DEFAULT_THRESHOLD 0.7
#define KNVR_DEFAULT_OBJECTS "person,bird,cat,dog,horse,sheep,cow,bear"

/* True when `label` passes the camera's object list. */
bool knvr_camera_keeps(const knvr_camera *camera, const char *label);

/* True when a sound `label` passes the camera's sound list. */
bool knvr_camera_hears(const knvr_camera *camera, const char *label);

/* Write the camera's own threshold over values[class id] (kilix-sound-detect
 * ids, `count` of them) for each class it names; returns how many. */
size_t knvr_camera_sound_thresholds(const knvr_camera *camera, float *values,
                                    size_t count);

typedef struct knvr_config knvr_config;

/* ------------------------------- lifetime ------------------------------- */

/*
 * Open the policy store, creating it if this is the first run.  `path` is
 * the sqlite file; NULL uses the conventional location under the state
 * directory.
 */
bool knvr_config_open(knvr_config **config, const char *path);
/* On failure, copy the diagnostic to caller-owned storage. */
bool knvr_config_open_report(knvr_config **config, const char *path,
                            char *error, size_t capacity);
void knvr_config_close(knvr_config *config);

/* The last failure, as a short phrase for an error message, or NULL. */
const char *knvr_config_error(const knvr_config *config);

/* Serialize a read-modify-write edit. Finish with false to roll it back. */
bool knvr_config_begin_edit(knvr_config *config);
bool knvr_config_finish_edit(knvr_config *config, bool ok);

/* -------------------------------- cameras ------------------------------- */

/*
 * Add a camera with continuous recording, motion on and 14 days of retention.  Fails if the name is already
 * known - changing one is what `set` is for, and silently overwriting a
 * camera's policy because its name was typed twice is how a recording
 * stops without anybody noticing.
 */
bool knvr_config_add(knvr_config *config, const char *name);
bool knvr_config_remove(knvr_config *config, const char *name);

/* Read one camera's policy.  Returns false when the name is unknown. */
bool knvr_config_get(
    const knvr_config *config, const char *name, knvr_camera *out);

/* Write it back.  The name field selects the row. */
bool knvr_config_put(knvr_config *config, const knvr_camera *camera);

/*
 * Every camera with a policy, ordered by name.  Writes up to `capacity`
 * and reports the number available through `count`, so a caller can tell a
 * full buffer from an exact fit.
 */
/* Caller frees the complete active and retired recording-policy inventory. */
bool knvr_config_retention_cameras(const knvr_config *config, knvr_camera **out,
                                   size_t *count);

bool knvr_config_list(
    const knvr_config *config, knvr_camera *out, size_t capacity,
    size_t *count);

/*
 * The operator's global size cap, in MiB, which every `prune` applies
 * unless told otherwise for one run; 0 is none.  Kept here so the hourly
 * job, which runs `prune` with no arguments, enforces it too.
 */
bool knvr_config_size_cap(const knvr_config *config, uint64_t *megabytes);
bool knvr_config_set_size_cap(knvr_config *config, uint64_t megabytes);

/* ------------------------------- settings ------------------------------- */

/*
 * Apply one `key=value` to a camera in memory.
 *
 * Parsing lives here rather than in the command so that the command, a
 * future config file and any test all reject the same strings.  Returns
 * false with a reason for an unknown key or an unparseable value; an
 * out-of-range number is a refusal, not a clamp, because a silently
 * clamped retention is a promise the operator did not make.
 */
bool knvr_camera_set(
    knvr_camera *camera, const char *assignment, const char **reason);

/* The spellings `set` accepts and `cameras` prints, so the two cannot
 * drift apart. */
const char *knvr_camera_retain_mode(const knvr_camera *camera);
const char *knvr_record_mode_name(knvr_record_mode mode);
const char *knvr_detect_policy_name(knvr_detect_policy policy);

/*
 * True when this camera is configured to detect but will not be looking
 * right now.  Surfaced by `cameras` and deliberately nowhere else: it is a
 * fact about the policy, not an error, and a warning printed on every
 * frame would train people to ignore it.
 */
bool knvr_camera_is_blind(const knvr_camera *camera, bool viewer_attached);

/* --------------------------- custom detectors --------------------------- */

/*
 * A model other than the shared COCO detector, attached to one camera.
 * docs/custom-detectors.md has the whole design; in short, the command is
 * found from the name (KILIX_DETECTOR_<NAME>, else kilix-detect-<name>)
 * and the attachment says when it runs and what its classes are called.
 */
typedef enum knvr_detector_mode {
    KNVR_DETECTOR_LIVE = 0,   /* whole frame every `interval` seconds */
    KNVR_DETECTOR_MOTION,     /* the crops around movement */
    KNVR_DETECTOR_SWEEP       /* retained segments, after the fact */
} knvr_detector_mode;

#define KNVR_DETECTOR_LABELS_MAX 4096
#define KNVR_DETECTOR_NAME_MAX 32
#define KNVR_DETECTOR_MAX 64   /* attachments across all cameras */

typedef struct knvr_detector {
    char camera[KNVR_NAME_MAX];
    char name[KNVR_DETECTOR_NAME_MAX];
    knvr_detector_mode mode;
    double min_score;
    int interval;            /* seconds; live and sweep */
    char labels[KNVR_DETECTOR_LABELS_MAX];        /* comma list naming class 0, 1, ...; empty
                              * asks the detector (`--labels`) */
    int repeat;              /* seconds before the same label is stored
                              * again; 0 stores every one */
} knvr_detector;

#define KNVR_DEFAULT_DETECTOR_REPEAT 30

/* The defaults an attachment gets before any key=value is applied. */
bool knvr_detector_init(knvr_detector *detector, const char *camera,
                        const char *name);
bool knvr_detector_name_is_safe(const char *name);
const char *knvr_detector_mode_name(knvr_detector_mode mode);

/* mode=, min_score=, interval=, labels=, repeat=; the same refusal rules as
 * knvr_camera_set. */
bool knvr_detector_set(knvr_detector *detector, const char *assignment,
                       const char **reason);

/* The name of `class_id` from the labels list, else "class N". */
void knvr_detector_label(const knvr_detector *detector, int class_id,
                         char *out, size_t size);

/* Add fails when the camera is unknown or the pair already exists; put
 * fails when it does not. */
bool knvr_config_detector_add(knvr_config *config,
                              const knvr_detector *detector);
bool knvr_config_detector_put(knvr_config *config,
                              const knvr_detector *detector);
bool knvr_config_detector_get(const knvr_config *config, const char *camera,
                              const char *name, knvr_detector *out);
bool knvr_config_detector_remove(knvr_config *config, const char *camera,
                                 const char *name);

/* Every attachment, or one camera's when `camera` is not NULL, ordered by
 * camera then name.  Same count convention as knvr_config_list. */
bool knvr_config_detector_list(const knvr_config *config, const char *camera,
                               knvr_detector *out, size_t capacity,
                               size_t *count);

#ifdef __cplusplus
}
#endif

#endif /* KNVR_CONFIG_H */

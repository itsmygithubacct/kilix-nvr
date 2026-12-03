#ifndef KNVR_CUSTOM_H
#define KNVR_CUSTOM_H

/*
 * Custom detectors at run time: live and motion inside `run`, sweep over
 * retained segments.  docs/custom-detectors.md has the design.
 */

#include "knvr_config.h"
#include "knvr_store.h"
#include "kilix_object_detect.h"

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define KNVR_CUSTOM_WORDS_MAX (KOD_ARGV_MAX + 1)

/*
 * The command for detector `name`: the words of KILIX_DETECTOR_<NAME>
 * (upper case, '-' as '_'), else the bundled or PATH kilix-detect-<name>.
 * `storage` holds the words `argv` points into; argv is NULL-terminated.
 */
bool knvr_custom_command(const char *name, char *storage, size_t size,
                         const char **argv, size_t capacity);

/*
 * Called for each finding that passed min_score and is not a repeat,
 * before it is stored, so the caller can open or join an event and set
 * finding->event.  May be NULL.
 */
typedef void (*knvr_finding_sink)(void *context, knvr_finding *finding);

/* Store what one detector reported for one frame, after its min_score,
 * naming classes from its labels and skipping repeats.  Live and motion
 * findings are announced (knvr_custom_announce).  Returns how many were
 * stored.  frame_w x frame_h is the frame the boxes are in pixels of. */
size_t knvr_custom_record(knvr_store *store, const knvr_detector *detector,
                          const kod_box *boxes, size_t count, int64_t at,
                          int frame_w, int frame_h,
                          knvr_finding_sink sink, void *context);

/*
 * Tell the outside world, without waiting: KILIX_NVR_NOTIFY (a command,
 * split on spaces, given KNVR_CAMERA, KNVR_DETECTOR, KNVR_LABEL,
 * KNVR_SCORE, KNVR_AT and KNVR_MODE in its environment) and
 * KILIX_NVR_FRIGATE_URL (a Frigate base URL: a manual event is created
 * on the camera of the same name).  Either may be unset.
 */
void knvr_custom_announce(const knvr_finding *finding);

/*
 * Ask detector `name` for its class names: the command run with
 * `--labels` should print one name per line in class order and exit.
 * Commas and control characters are dropped from names.  Empty `out`
 * when it says nothing within ten seconds.
 */
void knvr_custom_probe_labels(const char *name, char *out, size_t size);

typedef struct knvr_custom knvr_custom;

/* The live and motion attachments of `cameras`, one detector process per
 * distinct name.  *out stays NULL (and true is returned) when there are
 * none.  `size` is the model square; `log_path` may be NULL. */
bool knvr_custom_open(knvr_custom **out, const knvr_config *config,
                      const char *const *cameras, size_t camera_count,
                      int size, const char *log_path);
void knvr_custom_close(knvr_custom *custom);

/* A frame from `camera` and the regions that moved in it (already through
 * the zone filters).  Offers it to every idle detector that wants it. */
void knvr_custom_frame(knvr_custom *custom, const char *camera,
                       const uint8_t *bgra, int width, int height,
                       const kod_rect *moved, size_t moved_count,
                       int64_t now);

/* Collect answers that have arrived and store them. */
void knvr_custom_poll(knvr_custom *custom, knvr_store *store, bool verbose,
                      knvr_finding_sink sink, void *context);

/* How many attachments are live or motion: zero means nothing to do. */
size_t knvr_custom_count(const knvr_custom *custom);

typedef struct knvr_sweep_stats {
    size_t segments;     /* swept to the end this run */
    size_t frames;
    size_t findings;
    size_t failed;       /* segments ffmpeg or the detector gave up on */
} knvr_sweep_stats;

/*
 * Run every sweep attachment (of `camera`, or all when NULL) over the
 * retained segments it has not seen yet, oldest first, for at most
 * `budget_seconds` (0 = no limit).  Segments written in the last
 * 65 seconds are left for next time.
 */
bool knvr_sweep(const knvr_config *config, knvr_store *store,
                const char *camera, int budget_seconds, bool verbose,
                knvr_sweep_stats *stats);

#ifdef __cplusplus
}
#endif

#endif /* KNVR_CUSTOM_H */

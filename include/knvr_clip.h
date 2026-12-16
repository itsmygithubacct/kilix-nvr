#ifndef KNVR_CLIP_H
#define KNVR_CLIP_H

/*
 * Events cut out of the segments they span.
 *
 * `record=clips` is this: capture continuously, because pre-roll cannot
 * be invented after the fact, cut each event out when it closes, and let
 * the segments behind it go early while the clips keep the camera's
 * retention.  That is the arrangement every NVR converges on, and the
 * reason is that the ten seconds before somebody walks into frame is the
 * part you actually want and the only way to have it is to have been
 * recording already.
 *
 * The cut is `-c copy`, so it costs I/O and no CPU and the clip is
 * bit-identical to the archive.  It also means the clip starts at the
 * keyframe at or before the moment asked for, which is right for footage
 * and wrong for anything counting frames.
 *
 * Two ways to run it, deliberately.  The recorder cannot wait - it has
 * cameras to decode - so it starts one and collects it later, the same
 * shape as the detector.  A person typing `kilix-nvr clip 12` has nothing
 * else to do and gets the blocking one.
 */

#include "knvr_config.h"
#include "knvr_store.h"

#include <stdbool.h>
#include <stddef.h>
#include <sys/types.h>
#include <time.h>

#include "kilix_rtsp.h"

/* The start of a segment named by the recorder's old wall-clock pattern.
 * Numbered segments carry no time in their names: see knvr_clip_segments. */
bool knvr_clip_segment_started(const char *name, time_t *out);

/* The segment file containing a moment, or false when nothing covers it. */
#ifdef __cplusplus
extern "C" {
#endif

bool knvr_clip_segment_covering(
    const char *camera, int64_t at, char *out, size_t size);

/* The same, with the wall-clock second the segment began. */
bool knvr_clip_segment_at(
    const char *camera, int64_t at, char *out, size_t size, int64_t *start);

/*
 * A camera's segments, oldest start first, with the times and finished
 * state the recorder's index gives them (krtsp_segments_list), old-style
 * names included.  `directory` receives their directory.  The caller
 * frees the array; NULL when the directory cannot be read.
 */
krtsp_segment *knvr_clip_segments(
    const char *camera, char *directory, size_t size, size_t *count);

/*
 * Cut an event and index it, waiting for ffmpeg.
 *
 * `out`, when not NULL, receives the path written.  False means there was
 * no footage covering the event, or the cut failed.
 */
bool knvr_clip_cut(
    knvr_store *store, const knvr_event *event, char *out, size_t size);

/*
 * The same cut, started and left running.
 *
 * Returns the child's pid, or -1.  `out` receives the path it is writing,
 * which the caller keeps until knvr_clip_finish() succeeds - ffmpeg is
 * told the name once and nothing else knows it.
 */
pid_t knvr_clip_start(const knvr_event *event, char *out, size_t size);

/* Automatic recording keeps each contiguous span that overlaps the
 * event in its own .partial.mkv file when footage is missing. Finish
 * registers those parts together. The returned path always names the
 * intended complete cut. */
pid_t knvr_clip_record_start(const knvr_event *event, char *out, size_t size);

/*
 * Whether the footage for an event is finished being written.
 *
 * Cutting the instant an event closes reads a segment ffmpeg still has
 * open, so the tail of the clip is whatever happened to be flushed - the
 * last seconds, which are the ones somebody is going to watch.  A cut is
 * ready once a later segment exists, because that means the one holding
 * the event was closed and completed.
 *
 * `patience` seconds after the event ended it is called ready anyway: a
 * camera that stops producing frames would otherwise hold its last event
 * unclipped for ever.
 */
bool knvr_clip_ready(const knvr_event *event, int64_t now, int patience);

/*
 * Collect a started cut without blocking.
 *
 * Returns false while it is still running.  When it has finished, the
 * media row is added if it succeeded, `*ok` says which, and the caller's
 * pid is spent.
 */
bool knvr_clip_finish(
    knvr_store *store, pid_t child, int64_t event_id, const char *path,
    bool *ok);

/*
 * Why the last cut failed, in words for the log: no footage for the
 * event's start, a hole in the footage and where, footage ending before
 * the event did, ffmpeg's exit and first error line, and so on.  Set when
 * knvr_clip_start() returns -1, when knvr_clip_finish() reports !*ok, and
 * when knvr_clip_cut() returns false; empty after a success.  Per thread.
 */
const char *knvr_clip_error(void);

/*
 * Delete segments nothing needs any more.
 *
 * Segments are the one thing retention never touched: they are written by
 * ffmpeg without telling the store, so nothing indexed them and nothing
 * deleted them.  A camera on `continuous` therefore filled the disk with
 * a prune timer running and reporting success, which is the worst shape a
 * retention bug can take.
 *
 * The rule follows the camera's mode.  `continuous` keeps segments for
 * its own retain_days, because the segments *are* the archive.  `clips`
 * keeps them only long enough to cut from - the clips are the archive
 * there, and holding both would be paying for continuous twice.
 */
int64_t knvr_clip_segment_retention(const knvr_camera *camera);

bool knvr_clip_prune_segments(
    knvr_config *config, int64_t now, bool dry_run,
    knvr_prune_result *result);
bool knvr_clip_prune_segments_with_store(
    knvr_config *config, knvr_store *store, int64_t now, bool dry_run,
    knvr_prune_result *result);

/*
 * The segments the global size cap may take, for
 * knvr_store_prune_size_files(): every finished segment of every camera
 * with a policy, listed only when the prune holds the store's lock.  The
 * one being written is never among them.  Free with
 * knvr_clip_segment_files_free().
 */
bool knvr_clip_segment_files(knvr_config *config, int64_t now,
                             knvr_size_files *out);
void knvr_clip_segment_files_free(knvr_size_files *files);

#ifdef __cplusplus
}
#endif

#endif /* KNVR_CLIP_H */

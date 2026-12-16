/*
 * The viewer.
 *
 * A feed per camera on screen: frames from kilix-rtsp, motion from
 * kilix-motion-detect, boxes from kilix-object-detect on the one being
 * watched, level from kilix-sound-detect.  Every second, the peak of the
 * first and the last goes into the store as a pulse row, so the strips
 * survive the program and a day can be scrolled back through.
 *
 * The expensive thing is deliberately not uniform: every feed differences
 * frames and measures loudness, because both are arithmetic, and only the
 * focused feed runs a detector, because a detector is hundreds of
 * megabytes.  A grid of nine cameras that each loaded a model would be a
 * grid nobody could open.
 */

#include "knvr_view.h"
#include "knvr_motion_input.h"

#include "knvr_run.h"
#include "knvr_clip.h"

#include "knvr_listen.h"
#include "knvr_paths.h"
#include "knvr_strip.h"
#include "knvr_track.h"

#include "kilix_motion_detect.h"
#include "kilix_object_detect.h"
#include "kilix_rtsp.h"
#include "kilix_sound_detect.h"
#include "kitty_terminal_session.h"
#include "soft_raster.h"

#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <signal.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define FEED_MAX 9
#define HISTORY 120            /* seconds of live strip */
#define EVENTS_SHOWN 64
#define DECODE_W 640
#define DECODE_H 360
#define MOTION_HEIGHT 100
#define STRIP_H 26

#define BACKDROP 0x00101014u
#define PANEL 0x00181820u
#define TEXT 0x00C8C8D4u
#define DIM 0x00707884u
#define PICKED 0x002A4A66u
#define MOTION_COLOUR 0x0060B0FFu
#define SOUND_COLOUR 0x0060FF80u
#define LIVE 0x0060FF80u

typedef struct feed {
    char name[KNVR_NAME_MAX];
    /*
     * Exactly one of these two.
     *
     * `attached` is the recorder's ring: when `kilix-nvr run` is already
     * decoding this camera, watching it should cost nothing more than a
     * memcpy.  A second RTSP session to the same camera is the thing to
     * avoid - some of these cameras allow only a handful, and the ones
     * that allow more answer the extra one by dropping frames on both.
     * `source` is the fallback for a camera nobody is recording.
     */
    krtsp_frame *attached;
    /* A replacement for a silent `attached`, held between probes: the
     * recorder copies frames into a ring only while it has a reader, so
     * the attachment itself is what gets this ring a fresh frame. */
    krtsp_frame *candidate;
    krtsp_source *source;
    kmd_detector *motion;
    uint8_t *visible;
    uint8_t *motion_frame;
    kod_detector *detector;
    ksd_listener *sound;
    knvr_ring motion_ring;
    knvr_ring sound_ring;
    kod_box boxes[KOD_BOX_MAX];
    size_t box_count;
    /* An attached feed has no detector to test for, so whether boxes are
     * wanted has to be its own answer. */
    bool showing_boxes;
    uint8_t *frame;            /* the last frame, with overlays drawn */
    uint64_t seen;             /* frame counter at the last borrow */
    uint64_t frames;
    time_t last_fresh;
    time_t last_probe;
    int64_t second;            /* the second being accumulated */
    float motion_peak;
    bool has_regions;
    float sound_peak;
    float scores[KSD_CLASS_COUNT];
    bool online;
    const char *sound_label;
    bool sound_failed;
    krtsp_tls_relay *sound_relay;
    bool detector_failed;
} feed;

/*
 * Replay: a recording opened at a moment.
 *
 * The same krtsp_source everything else here uses, pointed at a segment
 * instead of a camera and told where to start.  Boxes come from the
 * store rather than from re-running a model: they are what the recorder
 * actually decided, and re-detecting on replay would show the archive
 * something it never saw.  `reanalyze` stays the deliberate exception.
 */
typedef struct replay {
    bool active;
    char camera[KNVR_NAME_MAX];
    char segment[KNVR_PATH_MAX];
    krtsp_source *source;
    uint8_t *frame;
    uint64_t seen;           /* frames shown since the event was opened */
    int64_t started;         /* wall time of the segment's first frame */
    int64_t at;              /* wall time of the frame on screen */
    int64_t event_at;        /* the moment being replayed */
    int offset;              /* seconds into the segment the decoder began */
    /*
     * Time comes from the recording, not from counting frames.  With an
     * ffmpeg that reports frame timestamps the decoder hands over every
     * frame with its presentation time and waits to be asked for the
     * next, so this side paces: a frame goes on screen when the playback
     * clock reaches its timestamp, at one or four times real time, and
     * pausing is simply not asking.  Without timestamps (ffmpeg before
     * 6.1) the old arrangement stands: ffmpeg paces itself and the
     * position is estimated from elapsed time.
     */
    bool timed;
    int64_t media_us;        /* the frame on screen, from the file's start */
    uint64_t sequence;       /* newest frame taken from the decoder */
    uint8_t *pending;        /* decoded and taken, not yet due */
    bool has_pending;
    int64_t pending_us;
    bool anchored;           /* playback clock: media time at clock time */
    int64_t anchor_media_us;
    int64_t anchor_clock_us;
    int64_t opened_us;       /* clock time the decoder was started */
    bool stepping;           /* paused: show the next frame once */
    /* Stepping back: show the last frame before land_us.  The decoder is
     * restarted land_window seconds earlier and run forward to it; a
     * window with no frame in it is widened. */
    int64_t land_us;
    int land_window;
    bool landed_any;
    bool retained;           /* the file is the event's own retained clip */
    bool fast;
    bool paused;
    bool ended;
    bool muted;
    pid_t player;            /* ffplay on the same segment, same offset */
    /* Where the day strip was last drawn, so a click on it can be turned
     * back into a time.  Kept from the drawing rather than recomputed,
     * because two places deciding where a widget is is how a scrubber
     * seeks to somewhere you did not point at. */
    int strip_x;
    int strip_w;
    int strip_y;
    bool dragging;
    char day_camera[KNVR_NAME_MAX];
    int64_t loaded_day;
    knvr_store *store;
    int64_t marks_at;
    knvr_detection marks[64];
    size_t mark_count;
    float day[720];          /* the day's motion, one bucket per column */
    float day_audio[720];
    int64_t day_from;
    int64_t day_to;
} replay;

typedef struct view {
    feed feeds[FEED_MAX];
    size_t count;
    size_t focus;
    bool grid;
    knvr_store *store;
    knvr_event events[EVENTS_SHOWN];
    size_t event_count;
    size_t event_picked;
    time_t events_read;
    bool detect;
    /* Where the pointer is, and whether it has ever been anywhere: at
     * startup there is no position to draw, and drawing an arrow in the
     * corner nobody put there is worse than none. */
    int mouse_x;
    int mouse_y;
    bool mouse_seen;
    replay back;
} view;

/* ------------------------------- the feeds ------------------------------- */

static bool resolve_url(const char *name, char *out, size_t size)
{
    krtsp_config *config = NULL;
    char directory[1024];
    char path[1088];
    char error[256];
    bool found = false;

    if (!krtsp_paths_dir("config", directory, sizeof(directory))) {
        return false;
    }
    if (snprintf(path, sizeof(path), "%s/cameras.conf", directory) < 0) {
        return false;
    }
    if (!krtsp_config_load(&config, path, error, sizeof(error))) {
        return false;
    }
    for (size_t i = 0u; i < krtsp_config_camera_count(config); i++) {
        const krtsp_camera *camera = krtsp_config_camera_at(config, i);

        if (camera == NULL || strcmp(camera->name, name) != 0) {
            continue;
        }
        /* The substream: this is a view, and the archive is somebody
         * else's job. */
        if (camera->url_sub[0] != '\0' && strlen(camera->url_sub) < size) {
            (void)snprintf(out, size, "%s", camera->url_sub);
            found = true;
        } else if (strlen(camera->url_main) < size) {
            (void)snprintf(out, size, "%s", camera->url_main);
            found = true;
        }
        break;
    }
    krtsp_config_free(config);
    return found;
}

static void feed_stop(feed *at)
{
    knvr_listener_close(at->sound, at->sound_relay);
    at->sound = NULL;
    at->sound_relay = NULL;
    kod_close(at->detector);
    kmd_detector_free(at->motion);
    free(at->visible);
    free(at->motion_frame);
    /* Never unlinked: the recorder owns the object, and a viewer that
     * removes it on the way out takes the camera down for everyone. */
    krtsp_frame_free(at->attached);
    krtsp_frame_free(at->candidate);
    krtsp_source_stop(at->source);
    knvr_ring_free(&at->motion_ring);
    knvr_ring_free(&at->sound_ring);
    free(at->frame);
    (void)memset(at, 0, sizeof(*at));
}

static bool feed_start(feed *at, const knvr_camera *camera, bool listen)
{
    const char *name = camera->name;
    krtsp_source_options source_options;
    kmd_config motion_config;
    ksd_options sound_options;
    char url[KRTSP_URL_MAX];
    char log_path[KNVR_PATH_MAX];
    char ring_name[KRTSP_FRAME_NAME_MAX];

    (void)memset(at, 0, sizeof(*at));
    (void)snprintf(at->name, sizeof(at->name), "%.*s",
                   (int)sizeof(at->name) - 1, name);
    if (!resolve_url(name, url, sizeof(url))) {
        return false;
    }
    /*
     * The recorder's frames if it is running, this camera's own if not.
     *
     * Checked by size rather than trusted: the ring carries whatever
     * geometry the recorder chose, and treating a differently-shaped
     * frame as this one would read every pixel at the wrong offset.
     */
    if (knvr_run_ring_name(name, ring_name, sizeof(ring_name)) &&
        krtsp_frame_attach(&at->attached, ring_name) &&
        krtsp_frame_size(at->attached) !=
            (size_t)DECODE_W * (size_t)DECODE_H * 4u) {
        krtsp_frame_free(at->attached);
        at->attached = NULL;
    }
    if (at->attached == NULL) {
        krtsp_source_options_init(&source_options);
        source_options.pixfmt = KRTSP_PIXFMT_BGRA;
        source_options.width = DECODE_W;
        source_options.height = DECODE_H;
        source_options.letterbox = true;
        if (knvr_paths_state_file(log_path, sizeof(log_path), "ffmpeg.log")) {
            source_options.log_path = log_path;
        }
        if (!krtsp_source_start(&at->source, url, &source_options)) {
            return false;
        }
    }
    /*
     * Attached to a recorder, this measures nothing.
     *
     * The recorder is already differencing this camera, classifying its
     * sound and running a detector over what moved, and all three answers
     * reach the store a moment later.  Measuring them again here is a
     * second copy of every model on the machine - the mistake the runner
     * had to un-make internally, and no better across two processes than
     * it was across three cameras.
     */
    if (at->attached == NULL && camera->motion) {
        kmd_config_init(&motion_config);
        motion_config.width = DECODE_W;
        motion_config.height = DECODE_H;
        motion_config.pixfmt = KMD_PIXFMT_BGRA;
        motion_config.detect_height = MOTION_HEIGHT;
        if (!kmd_detector_create(&at->motion, &motion_config)) {
            feed_stop(at);
            return false;
        }
        if (camera->mask[0]) {
            char directory[KNVR_PATH_MAX], path[KNVR_PATH_MAX];
            int n = knvr_paths_subdir(directory, sizeof(directory), "masks")
                ? snprintf(path, sizeof(path), "%s/%s", directory, camera->mask) : -1;
            if (n < 0 || (size_t)n >= sizeof(path) ||
                knvr_motion_mask_load(at->motion, path, DECODE_W, DECODE_H,
                                      &at->visible, &at->motion_frame)) {
                feed_stop(at);
                return false;
            }
        }
    }
    at->frame = malloc((size_t)DECODE_W * (size_t)DECODE_H * 4u);
    if (at->frame == NULL ||
        !knvr_ring_init(&at->motion_ring, HISTORY) ||
        !knvr_ring_init(&at->sound_ring, HISTORY)) {
        feed_stop(at);
        return false;
    }
    if (listen && at->attached == NULL) {
        char classifier_log[KNVR_PATH_MAX];
        ksd_options_init(&sound_options);
        sound_options.nonblocking = true;
        if (knvr_paths_state_file(log_path, sizeof(log_path),
                                  "ffmpeg-audio.log")) {
            sound_options.log_path = log_path;
        }
        /* Both subprocesses muzzled: this program owns the screen, and one
         * line from a model loader corrupts it. */
        if (knvr_paths_state_file(classifier_log, sizeof(classifier_log),
                                  "classify.log")) {
            sound_options.classifier_log_path = classifier_log;
        }
        {
            /* Muzzled like the rest: the refusal shows as a failed
             * listener, and the provider's own log says the rest. */
            char error[320];

            at->sound_failed = !knvr_listener_open(
                &at->sound, &at->sound_relay, url, &sound_options, error,
                sizeof(error));
        }
    }
    return true;
}

/* The detector follows the focus: started when a feed becomes the one
 * being watched, stopped when it stops being. */
static void feed_detector(feed *at, bool wanted)
{
    kod_options options;
    char log_path[KNVR_PATH_MAX];

    /* Attached: the recorder's detector is the detector, and its boxes
     * arrive through the store.  `d` still toggles whether they are
     * drawn, so the key does what it says either way. */
    if (at->attached != NULL) {
        at->showing_boxes = wanted;
        if (!wanted) {
            at->box_count = 0u;
        }
        return;
    }
    if (wanted == (at->detector != NULL)) {
        return;
    }
    if (!wanted) {
        kod_close(at->detector);
        at->detector = NULL;
        at->box_count = 0u;
        return;
    }
    kod_options_init(&options);
    options.size = 320;
    if (knvr_paths_state_file(log_path, sizeof(log_path), "detect.log")) {
        options.log_path = log_path;
    }
    at->detector_failed = !kod_open(&at->detector, &options);
}

/*
 * The recorder's detections for this camera, as boxes.
 *
 * Stored by label rather than by class id - the store is meant to outlive
 * any one model's numbering - so the name is mapped back through the same
 * allowlist that produced it.  A label this build does not know is
 * skipped rather than drawn in a default colour, because a box whose
 * class is a guess is worse than no box.
 */
static void read_recent_boxes(feed *at, const knvr_store *store, int64_t now)
{
    knvr_detection recent[KOD_BOX_MAX];
    size_t count = 0u;

    at->box_count = 0u;
    if (!at->showing_boxes) {
        return;
    }
    /* Three seconds: long enough that a detection survives a couple of
     * quiet frames, short enough that a car which has left stops being
     * drawn over an empty drive. */
    if (!knvr_store_recent_detections(store, at->name, now - 3, recent,
                                      KOD_BOX_MAX, &count)) {
        return;
    }
    for (size_t i = 0u; i < count && at->box_count < KOD_BOX_MAX; i++) {
        const int class_id = kod_class_from_name(recent[i].label);

        if (class_id < 0 || recent[i].w <= 0 || recent[i].h <= 0) {
            continue;
        }
        at->boxes[at->box_count].class_id = class_id;
        at->boxes[at->box_count].score = (float)recent[i].score;
        at->boxes[at->box_count].at.x = recent[i].x;
        at->boxes[at->box_count].at.y = recent[i].y;
        at->boxes[at->box_count].at.w = recent[i].w;
        at->boxes[at->box_count].at.h = recent[i].h;
        at->boxes[at->box_count].region = -1;
        at->box_count++;
    }
}

/*
 * One frame through one feed.
 *
 * Returns true when a new frame arrived.  The pulse is accumulated as a
 * peak within the second and written when the second turns over, so the
 * store sees one row a second however fast the camera is.
 */
static bool feed_step(feed *at, knvr_store *store)
{
    krtsp_source_stats stats;
    const uint8_t *pixels;
    kmd_box motion[32];
    kmd_result result = {0};
    kod_rect moved[32];
    kod_rect crops[KOD_REGION_MAX];
    size_t moved_count;
    size_t crop_count;
    int age_ms = 0;
    const int64_t now = (int64_t)time(NULL);

    if (at->sound != NULL) {
        ksd_event heard[KSD_CLASS_COUNT];
        size_t count = 0u;

        if (ksd_step(at->sound, heard, KSD_CLASS_COUNT, &count)) {
            const float *scores = ksd_scores(at->sound);
            const float level = ksd_level(at->sound);

            at->sound_label = count ? ksd_label(heard[0].class_id) : NULL;
            if (scores != NULL) {
                (void)memcpy(at->scores, scores, sizeof(at->scores));
            }
            if (level > at->sound_peak) {
                at->sound_peak = level;
            }
        } else if (ksd_error(at->sound) != NULL) {
            at->sound_label = NULL;
            at->sound_failed = strcmp(ksd_error(at->sound), "the audio ended") != 0;
            (void)memset(at->scores, 0, sizeof(at->scores));
            knvr_listener_close(at->sound, at->sound_relay);
            at->sound = NULL;
            at->sound_relay = NULL;
        }
    }
    /*
     * Nothing new is the common case and has to be cheap.  Borrowing
     * anyway would hand back the same frame and difference it against
     * itself, which reads as a camera that has stopped moving - and on an
     * attached ring it would also count the recorder's frame twice.
     */
    if (at->attached != NULL) {
        uint64_t sequence = 0u;

        pixels = krtsp_frame_borrow(at->attached, &sequence, &age_ms);
        if (pixels != NULL && sequence == at->seen) {
            krtsp_frame_release(at->attached);
            pixels = NULL;
        } else if (pixels != NULL) {
            at->seen = sequence;
        }
    } else {
        krtsp_source_get_stats(at->source, &stats);
        pixels = stats.frames == at->seen
                     ? NULL
                     : krtsp_source_borrow(at->source, &age_ms);
        if (pixels != NULL) {
            at->seen = stats.frames;
        }
    }
    if (pixels == NULL && now - at->last_fresh >= 2) {
        at->online = false;
        if (at->attached != NULL && now != at->last_probe) {
            char name[KRTSP_FRAME_NAME_MAX];
            at->last_probe = now;
            /* A candidate attached at the previous probe has had a
             * second to receive a frame; one still silent is dropped and
             * the name resolved again.  A new one waits for the next
             * probe, since nothing was published while nobody read. */
            for (int attempt = 0; attempt < 2; attempt++) {
                const bool held = at->candidate != NULL;
                uint64_t sequence = 0;

                if (!held &&
                    (!knvr_run_ring_name(at->name, name, sizeof(name)) ||
                     !krtsp_frame_attach(&at->candidate, name))) {
                    break;
                }
                if (krtsp_frame_size(at->candidate) !=
                    (size_t)DECODE_W * DECODE_H * 4u) {
                    krtsp_frame_free(at->candidate);
                    at->candidate = NULL;
                    break;
                }
                pixels = krtsp_frame_borrow(at->candidate, &sequence, &age_ms);
                if (pixels && age_ms < 2000) {
                    krtsp_frame_free(at->attached);
                    at->attached = at->candidate;
                    at->candidate = NULL;
                    at->seen = sequence;
                    break;
                }
                if (pixels != NULL) {
                    krtsp_frame_release(at->candidate);
                    pixels = NULL;
                }
                if (!held) {
                    break;
                }
                krtsp_frame_free(at->candidate);
                at->candidate = NULL;
            }
        }
    }
    if (at->attached != NULL) {
        if (at->second == 0) {
            at->second = now;
        } else if (now != at->second) {
            knvr_pulse pulse;

            (void)memset(&pulse, 0, sizeof(pulse));
            if (knvr_store_pulse_series(store, at->name, at->second, now,
                                        &pulse, 1u)) {
                knvr_ring_push(&at->motion_ring, pulse.motion);
                knvr_ring_push(&at->sound_ring, pulse.audio);
            } else {
                knvr_ring_push(&at->motion_ring, 0.0f);
                knvr_ring_push(&at->sound_ring, 0.0f);
            }
            at->second = now;
            read_recent_boxes(at, store, now);
        }
    }
    if (pixels == NULL) {
        if (at->attached == NULL && at->second != 0 && now != at->second) {
            (void)knvr_store_motion_sample(store, at->name, at->second,
                                           at->motion_peak, at->sound_peak,
                                           at->has_regions);
            at->has_regions = false;
            knvr_ring_push(&at->motion_ring, at->motion_peak);
            knvr_ring_push(&at->sound_ring, at->sound_peak);
            at->motion_peak = 0.0f;
            at->sound_peak = 0.0f;
            at->second = now;
        }
        return false;
    }
    at->last_fresh = now;
    /* Live again: a held replacement would only keep its recorder copying
     * frames nobody reads. */
    krtsp_frame_free(at->candidate);
    at->candidate = NULL;
    at->frames++;
    at->online = true;
    (void)memcpy(at->frame, pixels,
                 (size_t)DECODE_W * (size_t)DECODE_H * 4u);
    if (at->attached != NULL) {
        krtsp_frame_release(at->attached);
        /*
         * Attached: the recorder measured all of this, so read it back
         * once a second rather than deriving it again.  A query at 1 Hz
         * against a local sqlite is nothing; a second motion detector,
         * classifier and object detector per camera is not.
         */
        kod_draw_boxes(at->frame, DECODE_W, DECODE_H, at->boxes, at->box_count);
        return true;
    }
    const uint8_t *input = knvr_motion_input(pixels, at->visible, at->motion_frame,
                                             (size_t)DECODE_W * DECODE_H);
    moved_count = at->motion ? kmd_detect(at->motion, input, motion,
                                          sizeof(motion) / sizeof(motion[0]), &result) : 0;
    krtsp_source_release(at->source);

    if (result.motion_fraction > at->motion_peak && !result.calibrating) {
        at->motion_peak = result.motion_fraction;
    }
    if (at->second == 0) {
        at->second = now;
    } else if (now != at->second) {
        (void)knvr_store_motion_sample(store, at->name, at->second, at->motion_peak,
                               at->sound_peak, at->has_regions);
        at->has_regions = false;
        knvr_ring_push(&at->motion_ring, at->motion_peak);
        knvr_ring_push(&at->sound_ring, at->sound_peak);
        at->motion_peak = 0.0f;
        at->sound_peak = 0.0f;
        at->second = now;
    }

    at->has_regions |= moved_count > 0u && !result.calibrating;
    at->box_count = 0u;
    if (at->detector != NULL && moved_count > 0u) {
        for (size_t i = 0u; i < moved_count && i < 32u; i++) {
            moved[i].x = motion[i].x0;
            moved[i].y = motion[i].y0;
            moved[i].w = motion[i].x1 - motion[i].x0;
            moved[i].h = motion[i].y1 - motion[i].y0;
        }
        crop_count = kod_regions(moved, moved_count, DECODE_W, DECODE_H, 320,
                                 crops, KOD_REGION_MAX, NULL);
        if (crop_count > 0u) {
            if (!kod_detect_regions(at->detector, at->frame, DECODE_W,
                                     DECODE_H, crops, crop_count, at->boxes,
                                     KOD_BOX_MAX, &at->box_count)) {
                at->detector_failed = true;
                at->box_count = 0;
                kod_close(at->detector);
                at->detector = NULL;
            }
        }
    }
    /* Outlines from the module, so the recorder and the analyzer cannot
     * draw a person a different colour. */
    kod_draw_boxes(at->frame, DECODE_W, DECODE_H, at->boxes, at->box_count);
    return true;
}

/*
 * Who shows boxes.
 *
 * A feed that owns its stream must load a model to answer, so only the
 * one being watched does.  An attached feed only has to ask the store,
 * which costs a query a second, so all of them can - and a grid where
 * every camera shows what the recorder saw is the thing this was for.
 */
static void view_detect(view *state)
{
    for (size_t i = 0u; i < state->count; i++) {
        if (state->feeds[i].attached != NULL) {
            feed_detector(&state->feeds[i], state->detect);
        }
    }
    feed_detector(&state->feeds[state->focus], state->detect);
}

/* -------------------------------- replay --------------------------------- */

struct view;
static void replay_open(struct view *state, const knvr_event *event);

static bool segment_at(const char *camera, int64_t when, char *out,
                       size_t size, int64_t *starts)
{
    return knvr_clip_segment_at(camera, when, out, size, starts);
}

static bool retained_clip(const knvr_store *store, int64_t event_id,
                          char *path, size_t size)
{
    knvr_media media[8];
    size_t count = 0;
    if (event_id <= 0 || !knvr_store_media(store, event_id, media, 8, &count)) {
        return false;
    }
    const char *partial = NULL;
    for (size_t i = 0; i < count && i < 8; i++) {
        if (!partial && strcmp(media[i].kind, "partial") == 0 &&
            access(media[i].path, R_OK) == 0)
            partial = media[i].path;
        if (strcmp(media[i].kind, "clip") == 0 && access(media[i].path, R_OK) == 0) {
            return snprintf(path, size, "%s", media[i].path) < (int)size;
        }
    }
    return partial != NULL && snprintf(path, size, "%s", partial) < (int)size;
}

/*
 * Sound on replay, as its own ffplay on the same file at the same
 * offset.
 *
 * Not pcm-mixer, which is a cue bank for game audio and has nothing to
 * say about a recording's soundtrack; and not decoded in-process,
 * because that would mean an audio device, a resampler and a clock this
 * program has no other use for.  Two readers of one file, started
 * together, is close enough to synchronised for reviewing a doorbell -
 * and it is honest that it is only close: the picture is paced by the
 * ring and the sound by ffplay, so a long clip drifts.
 */
static void audio_stop(replay *back)
{
    int status;

    if (back->player <= 0) {
        return;
    }
    (void)kill(back->player, SIGTERM);
    for (int waited = 0; waited < 1000; waited += 20) {
        struct timespec pause = {0, 20 * 1000 * 1000};

        if (waitpid(back->player, &status, WNOHANG) == back->player) {
            back->player = 0;
            return;
        }
        (void)nanosleep(&pause, NULL);
    }
    (void)kill(back->player, SIGKILL);
    (void)waitpid(back->player, &status, 0);
    back->player = 0;
}

static void audio_start(replay *back)
{
    char offset[32];

    audio_stop(back);
    if (back->muted || back->fast || back->segment[0] == '\0' ||
        back->paused) {
        /* Nothing at x4: a soundtrack at four times speed is a noise, not
         * information. */
        return;
    }
    (void)snprintf(offset, sizeof(offset), "%lld",
                   (long long)(back->media_us / 1000000));
    back->player = fork();
    if (back->player < 0) {
        back->player = 0;
        return;
    }
    if (back->player == 0) {
        const int null_fd = open("/dev/null", O_WRONLY);

        if (null_fd >= 0) {
            (void)dup2(null_fd, STDOUT_FILENO);
            (void)dup2(null_fd, STDERR_FILENO);
            (void)close(null_fd);
        }
        (void)execlp("ffplay", "ffplay", "-nodisp", "-autoexit", "-loglevel",
                     "quiet", "-vn", "-ss", offset, back->segment,
                     (char *)NULL);
        _exit(127);
    }
}

static void replay_stop(replay *back)
{
    audio_stop(back);
    krtsp_source_stop(back->source);
    free(back->frame);
    free(back->pending);
    back->source = NULL;
    back->frame = NULL;
    back->pending = NULL;
    back->has_pending = false;
    back->active = false;
    back->ended = false;
}

static int64_t replay_clock_us(void)
{
    struct timespec now;

    if (clock_gettime(CLOCK_MONOTONIC, &now) != 0) {
        return 0;
    }
    return (int64_t)now.tv_sec * 1000000 + (int64_t)now.tv_nsec / 1000;
}

static int replay_rate(const replay *back)
{
    return back->fast ? 4 : 1;
}

/* Where the playback clock says the recording is. */
static int64_t replay_media_now(const replay *back, int64_t now_us)
{
    return back->anchor_media_us +
           (now_us - back->anchor_clock_us) * replay_rate(back);
}

/* Hold the clock at the frame on screen: after a pause, a speed change
 * or a step, playing continues from the picture rather than from
 * wherever the clock had got to. */
static void replay_anchor(replay *back, int64_t now_us)
{
    back->anchored = true;
    back->anchor_media_us = back->media_us;
    back->anchor_clock_us = now_us;
}

/*
 * Start the decoder on the open file, `offset` whole seconds in.
 *
 * The picture on screen is kept, so stepping back replaces it with the
 * frame landed on rather than with "opening the recording".
 */
static bool replay_decode_from(replay *back, int offset)
{
    krtsp_source_options options;
    char log_path[KNVR_PATH_MAX];
    const char *ffmpeg = getenv("KILIX_RTSP_FFMPEG");
    const size_t size = (size_t)DECODE_W * (size_t)DECODE_H * 4u;

    audio_stop(back);
    krtsp_source_stop(back->source);
    back->source = NULL;
    back->has_pending = false;
    back->sequence = 0u;
    back->anchored = false;
    back->stepping = false;
    back->ended = false;
    back->offset = offset < 0 ? 0 : offset;
    back->timed = krtsp_ffmpeg_supports_frame_timestamps(ffmpeg);

    krtsp_source_options_init(&options);
    options.pixfmt = KRTSP_PIXFMT_BGRA;
    options.width = DECODE_W;
    options.height = DECODE_H;
    options.letterbox = true;
    /* Timed playback is paced here, so ffmpeg decodes as fast as it is
     * asked; untimed playback is paced by ffmpeg reading in real time. */
    options.realtime = !back->timed && !back->fast;
    options.timestamps = back->timed;
    options.sequential = back->timed;
    options.low_latency = false;
    /* A local recording ends at EOF. Never apply camera reconnect policy. */
    options.max_consecutive_failures = 1;
    options.stable_ms = INT_MAX;
    options.seek_seconds = back->offset;
    if (knvr_paths_state_file(log_path, sizeof(log_path), "ffmpeg.log")) {
        options.log_path = log_path;
    }
    if (back->frame == NULL) {
        back->frame = malloc(size);
    }
    if (back->pending == NULL) {
        back->pending = malloc(size);
    }
    if (back->frame == NULL || back->pending == NULL ||
        !krtsp_source_start(&back->source, back->segment, &options)) {
        return false;
    }
    back->opened_us = replay_clock_us();
    return true;
}

/* The boxes the recorder wrote for the second on screen.  Drawn from the
 * store rather than re-detected: this is what it decided at the time, and
 * a different answer now would be a different archive. */
static void replay_marks(replay *back)
{
    kod_box shown[KOD_BOX_MAX];
    size_t count = 0u;

    if (back->at != back->marks_at) {
        back->marks_at = back->at;
        (void)knvr_store_detections_between(back->store, back->camera,
            back->at - 1, back->at + 1, back->marks, 64, &back->mark_count);
    }
    for (size_t i = 0u; i < back->mark_count && count < KOD_BOX_MAX; i++) {
        const knvr_detection *mark = &back->marks[i];

        if (mark->at < back->at - 1 || mark->at > back->at + 1) {
            continue;
        }
        shown[count].class_id = kod_class_from_name(mark->label);
        shown[count].score = (float)mark->score;
        shown[count].at.x = mark->x;
        shown[count].at.y = mark->y;
        shown[count].at.w = mark->w;
        shown[count].at.h = mark->h;
        shown[count].region = -1;
        count++;
    }
    kod_draw_boxes(back->frame, DECODE_W, DECODE_H, shown, count);
}

/* Take the decoder's next frame, if it has one, into `pending`.  Taking it
 * is what lets a timed decoder go on to the one after. */
static bool replay_take(replay *back)
{
    krtsp_frame_info info;
    const uint8_t *pixels;

    if (back->has_pending) {
        return true;
    }
    if (back->source == NULL) {
        return false;
    }
    pixels = krtsp_source_borrow_frame(back->source, &info, NULL);
    if (pixels == NULL) {
        return false;
    }
    if (info.sequence != back->sequence) {
        back->sequence = info.sequence;
        (void)memcpy(back->pending, pixels,
                     (size_t)DECODE_W * (size_t)DECODE_H * 4u);
        back->has_pending = true;
        back->pending_us = info.has_pts ? info.pts_us : -1;
    }
    krtsp_source_release(back->source);
    return back->has_pending;
}

/* Put the pending frame on screen at its own time. */
static void replay_present(replay *back, int64_t now_us)
{
    uint8_t *swap = back->frame;

    back->frame = back->pending;
    back->pending = swap;
    back->has_pending = false;
    if (back->timed && back->pending_us >= 0) {
        back->media_us = back->pending_us;
    } else {
        /* No timestamp: the best available is the decoder's own pace
         * since it started, which -re makes real time at x1. */
        back->media_us = (int64_t)back->offset * 1000000 +
                         (now_us - back->opened_us) * replay_rate(back);
    }
    back->at = back->started + back->media_us / 1000000;
    back->seen++;
}

/* Every frame the decoder will produce has been taken. */
static bool replay_drained(replay *back)
{
    krtsp_source_stats stats;
    /* Status first: once it reports failure the reader has finished, so
     * the frame count read after it is final. */
    const bool over = krtsp_source_status(back->source) == KRTSP_FAILED;

    krtsp_source_get_stats(back->source, &stats);
    return over && !back->has_pending && stats.frames == back->sequence;
}

static void replay_land(replay *back, int64_t now_us)
{
    /* The frames run through on the way are not new pictures; only the
     * one landed on counts. */
    const uint64_t seen = back->seen;

    while (replay_take(back)) {
        if (back->pending_us < 0 || back->pending_us >= back->land_us) {
            break;
        }
        replay_present(back, now_us);
        back->seen = seen;
        back->landed_any = true;
    }
    if (!back->has_pending && !replay_drained(back)) {
        return;                     /* the decoder is still working */
    }
    if (!back->landed_any && back->offset > 0) {
        /* Nothing in the window before the target: look further back. */
        back->land_window *= 2;
        if (!replay_decode_from(back,
                (int)(back->land_us / 1000000) - back->land_window)) {
            back->land_us = -1;
            back->ended = true;
        }
        return;
    }
    if (!back->landed_any && back->has_pending) {
        /* Already at the first frame: there is nothing before it. */
        replay_present(back, now_us);
    }
    back->seen = seen + 1u;
    back->land_us = -1;
    replay_anchor(back, now_us);
    if (back->seen > 0u) {
        replay_marks(back);
    }
}

/*
 * One pass of playback at clock time `now_us` (CLOCK_MONOTONIC
 * microseconds; a parameter so the pacing can be checked exactly).
 */
static void replay_advance(replay *back, int64_t now_us)
{
    bool shown = false;

    if (!back->active || back->source == NULL) {
        return;
    }
    if (back->land_us >= 0) {
        replay_land(back, now_us);
        return;
    }
    if (!back->timed && back->paused) {
        /* Untimed: ffmpeg keeps reading; resuming reopens at the picture. */
        return;
    }
    while (replay_take(back)) {
        bool due;

        if (!back->timed || back->pending_us < 0) {
            due = !back->paused;
        } else if (!back->anchored) {
            /* The first frame after opening, seeking or stepping back is
             * shown at once, paused or not, and starts the clock. */
            due = true;
        } else if (back->paused) {
            due = back->stepping;
            back->stepping = false;
        } else {
            due = replay_media_now(back, now_us) >= back->pending_us;
        }
        if (!due) {
            break;
        }
        replay_present(back, now_us);
        shown = true;
        if (!back->anchored || back->paused ||
            replay_media_now(back, now_us) - back->media_us > 1000000) {
            /* Started, stepped, or fallen more than a second behind - a
             * decoder that cannot keep up, or a stall - in which case
             * catching up in a burst would be worse than slipping. */
            replay_anchor(back, now_us);
        }
        if (back->paused || !back->timed) {
            break;
        }
    }
    if (shown) {
        replay_marks(back);
    } else if (replay_drained(back)) {
        /* A recording that has stopped producing frames has ended - which
         * for a file is the ordinary way it finishes, not a fault. */
        back->ended = true;
    }
}

static void replay_step(replay *back)
{
    replay_advance(back, replay_clock_us());
}

/* Load the day the replay is in, for the scrubber, and the marks for the
 * moment on screen. */
static void replay_day(struct view *state, const char *camera,
                       int64_t when, bool reload)
{
    replay *back = &state->back;
    struct tm parts;
    time_t midnight;

    back->store = state->store;
    back->marks_at = back->at;
    (void)knvr_store_detections_between(back->store, back->camera, back->at - 1,
                                         back->at + 1, back->marks, 64,
                                         &back->mark_count);
    /* The day the event is in, for the scrubber. */
    midnight = (time_t)when;
    if (localtime_r(&midnight, &parts) != NULL) {
        parts.tm_hour = 0;
        parts.tm_min = 0;
        parts.tm_sec = 0;
        parts.tm_isdst = -1;
        back->day_from = (int64_t)mktime(&parts);
        parts.tm_mday++;
        parts.tm_isdst = -1;
        back->day_to = (int64_t)mktime(&parts);
    } else {
        back->day_from = when - 43200;
        back->day_to = back->day_from + 86400;
    }
    {
        knvr_pulse day[720];

        if (back->loaded_day == back->day_from &&
            strcmp(back->day_camera, camera) == 0 && !reload) {
            return;
        }
        if (knvr_store_pulse_series(state->store, camera,
                                    back->day_from, back->day_to, day,
                                    720u)) {
            snprintf(back->day_camera, sizeof(back->day_camera), "%s", camera);
            back->loaded_day = back->day_from;
            for (size_t i = 0u; i < 720u; i++) {
                back->day[i] = day[i].motion;
                back->day_audio[i] = day[i].audio;
            }
        }
    }
}

/*
 * Open `file`, which starts at wall time `starts`, with the picture at
 * `when`.  An empty file is the no-footage state.
 */
static void replay_load(struct view *state, const char *camera,
                        const char *file, int64_t starts, int64_t when,
                        bool reload_day)
{
    replay *back = &state->back;

    replay_stop(back);
    (void)snprintf(back->camera, sizeof(back->camera), "%.*s",
                   (int)sizeof(back->camera) - 1, camera);
    (void)snprintf(back->segment, sizeof(back->segment), "%s", file);
    back->started = starts;
    back->at = when;
    back->media_us = (when - starts) * 1000000;
    back->seen = 0u;
    back->land_us = -1;
    back->active = true;
    if (back->segment[0] == '\0') {
        /* Said rather than silently doing nothing: "there is no footage"
         * is the answer, and a camera on stills has none by design.  The
         * day still draws - the pulse is kept whether or not anything was
         * recorded, and skimming an empty night is most of the point. */
        back->ended = true;
    } else if (!replay_decode_from(back, (int)(when - starts))) {
        replay_stop(back);
        return;
    } else {
        audio_start(back);
    }
    replay_day(state, camera, when, reload_day);
}

static void replay_open(struct view *state, const knvr_event *event)
{
    replay *back = &state->back;
    char file[KNVR_PATH_MAX];
    int64_t starts = 0;
    int64_t when;

    if (event == NULL) {
        replay_stop(back);
        return;
    }
    back->event_at = event->started;
    back->retained = retained_clip(state->store, event->id, file, sizeof(file));
    if (back->retained) {
        starts = event->started - 10;
    } else if (!segment_at(event->camera, event->started, file,
                           sizeof(file), &starts)) {
        file[0] = '\0';
        starts = event->started;
    }
    /* Ten seconds of pre-roll on entering an event, which costs nothing:
     * the footage before the trigger was already being written.  Only
     * here - a seek or a resume goes exactly where it was asked to. */
    when = event->started - 10;
    if (when < starts) {
        when = starts;
    }
    back->paused = false;
    replay_load(state, event->camera, file, starts, when, true);
}

/*
 * Go to a moment in the day being replayed, exactly: no pre-roll, and
 * paused stays paused (showing the new moment).
 */
static void replay_seek(struct view *state, int64_t when)
{
    replay *back = &state->back;
    char file[KNVR_PATH_MAX];
    char camera[KNVR_NAME_MAX];
    int64_t starts = 0;

    if (!back->active || back->camera[0] == '\0') {
        return;
    }
    if (when < back->day_from) { when = back->day_from; }
    if (when > back->day_to) { when = back->day_to; }
    (void)snprintf(camera, sizeof(camera), "%s", back->camera);
    if (segment_at(camera, when, file, sizeof(file), &starts)) {
        back->retained = false;
    } else if (back->retained && when >= back->started) {
        /* A retained clip outlives the segments it was cut from, so
         * moving within it must not depend on them. */
        (void)snprintf(file, sizeof(file), "%s", back->segment);
        starts = back->started;
    } else {
        file[0] = '\0';
        starts = when;
    }
    replay_load(state, camera, file, starts, when, false);
}

/* Paused: one frame forward, or back to the frame before this one. */
static void replay_frame_step(struct view *state, int direction)
{
    replay *back = &state->back;

    if (!back->active || back->segment[0] == '\0' || back->seen == 0u ||
        back->land_us >= 0) {
        return;
    }
    if (!back->timed) {
        /* No frame times: a second is the finest step there is. */
        replay_seek(state, back->at + (direction > 0 ? 1 : -1));
        return;
    }
    if (direction > 0) {
        back->stepping = true;
        return;
    }
    if (back->media_us <= 0) {
        return;
    }
    back->land_us = back->media_us;
    back->land_window = 2;
    back->landed_any = false;
    if (!replay_decode_from(back,
            (int)(back->land_us / 1000000) - back->land_window)) {
        back->land_us = -1;
        back->ended = true;
    }
}

static void replay_set_paused(struct view *state, bool paused)
{
    replay *back = &state->back;

    back->paused = paused;
    if (paused) {
        audio_stop(back);
    } else if (!back->timed) {
        /* Untimed, ffmpeg went on reading: reopen at the picture. */
        replay_seek(state, back->at);
    } else {
        /* Resuming picks up where the picture is, sound included. */
        replay_anchor(back, replay_clock_us());
        audio_start(back);
    }
}

static void replay_set_fast(struct view *state, bool fast)
{
    replay *back = &state->back;

    back->fast = fast;
    if (!back->active || back->segment[0] == '\0') {
        return;
    }
    if (!back->timed) {
        /* Untimed, speed is how fast ffmpeg is told to read. */
        replay_seek(state, back->at);
        return;
    }
    replay_anchor(back, replay_clock_us());
    audio_start(back);
}

/* -------------------------------- drawing -------------------------------- */

static void draw_labels(sr_canvas *canvas, const feed *at, int x, int y,
                        int width, int height)
{
    if (at->sound_label != NULL) {
        sr_text(canvas, (float)(x + 8), (float)(y + 8), at->sound_label,
                SOUND_COLOUR, 1.0f, 1);
    }
    if (at->sound_failed || at->detector_failed) {
        sr_text(canvas, (float)(x + 8), (float)(y + 28),
                at->sound_failed && at->detector_failed ? "sound and detector unavailable" :
                at->sound_failed ? "sound unavailable" : "detector unavailable",
                0x00FF6060u, 1.0f, 1);
    }
    for (size_t i = 0u; i < at->box_count; i++) {
        const kod_box *box = &at->boxes[i];
        const char *label = kod_label(box->class_id);
        char text[64];
        float bx;
        float by;

        if (label == NULL) {
            continue;
        }
        (void)snprintf(text, sizeof(text), "%s %.2f", label,
                       (double)box->score);
        /* Scaled here, once, in the same place the picture was scaled:
         * two scalings in two functions is how boxes end up beside the
         * thing they are meant to be around. */
        bx = (float)x + (float)box->at.x * (float)width / (float)DECODE_W;
        by = (float)y + (float)box->at.y * (float)height / (float)DECODE_H;
        if (by < (float)y + 14.0f) {
            by += 16.0f;
        } else {
            by -= 14.0f;
        }
        sr_fill_rect(canvas, bx, by,
                     (float)sr_text_width_in(SR_FONT_FIXED_8X16, text, 1) +
                         4.0f,
                     14.0f, 0x000000u, 0.55f);
        sr_text(canvas, bx + 2.0f, by, text,
                kod_class_colour(box->class_id), 1.0f, 1);
    }
}

/*
 * The pointer.
 *
 * Drawn rather than left to the terminal, which is not a preference: kitty
 * hides its own pointer a few seconds after it stops moving, and in a
 * full-screen picture that reads as a program with no cursor at all.  A
 * viewer whose day strip can be dragged has to show what is doing the
 * dragging.
 *
 * The same arrow kilix-cap draws, for the same reason and to the same
 * shape - black outline, white fill, so it is visible over a bright sky
 * and a dark drive alike, which a single-colour pointer is not.
 */
static const char *const POINTER[] = {
    "#       ",
    "##      ",
    "#.#     ",
    "#..#    ",
    "#...#   ",
    "#....#  ",
    "#.....# ",
    "#......#",
    "#...####",
    "#..#    ",
    "#.#     ",
    "##      "
};

static void draw_pointer(sr_canvas *canvas, int x, int y)
{
    for (size_t row = 0u; row < sizeof(POINTER) / sizeof(POINTER[0]); row++) {
        const char *bits = POINTER[row];

        for (int column = 0; bits[column] != '\0'; column++) {
            if (bits[column] == '#') {
                sr_px(canvas, x + column, y + (int)row, 0x00000000u);
            } else if (bits[column] == '.') {
                sr_px(canvas, x + column, y + (int)row, 0x00FFFFFFu);
            }
        }
    }
}

static void draw_picture(sr_canvas *canvas, const feed *at, int x, int y,
                         int width, int height)
{
    sr_canvas picture;
    float scale;
    int drawn_w;
    int drawn_h;

    if (at->frame == NULL || !at->online) {
        sr_fill_rect(canvas, (float)x, (float)y, (float)width, (float)height,
                     PANEL, 1.0f);
        sr_text(canvas, (float)(x + 8), (float)(y + height / 2),
                at->source != NULL || at->attached != NULL
                    ? "waiting for a frame"
                    : "offline",
                DIM, 1.0f, 1);
        return;
    }
    {
        const float sx = (float)width / (float)DECODE_W;
        const float sy = (float)height / (float)DECODE_H;

        scale = sx < sy ? sx : sy;
        drawn_w = (int)((float)DECODE_W * scale);
        drawn_h = (int)((float)DECODE_H * scale);
    }
    sr_canvas_wrap(&picture, (uint32_t *)(void *)(uintptr_t)at->frame,
                   DECODE_W, DECODE_H);
    sr_blit_scaled(canvas, &picture, x, y, drawn_w, drawn_h, 1.0f);
    draw_labels(canvas, at, x, y, drawn_w, drawn_h);
}

static void draw_strips(sr_canvas *canvas, const feed *at, int x, int y,
                        int width, bool compact)
{
    float motion[HISTORY];
    float sound[HISTORY];
    knvr_strip strip;

    knvr_ring_read(&at->motion_ring, motion, HISTORY);
    knvr_ring_read(&at->sound_ring, sound, HISTORY);

    (void)memset(&strip, 0, sizeof(strip));
    strip.label = compact ? NULL : "motion";
    strip.samples = motion;
    strip.count = HISTORY;
    strip.colour = MOTION_COLOUR;
    strip.threshold = -1.0f;
    strip.cursor = -1.0f;
    knvr_strip_draw(canvas, &strip, x, y, width,
                    compact ? STRIP_H / 2 : STRIP_H);

    strip.label = compact ? NULL : "sound";
    strip.samples = sound;
    strip.colour = SOUND_COLOUR;
    /* This is PCM amplitude, not an event-class probability. */
    strip.threshold = -1.0f;
    knvr_strip_draw(canvas, &strip, x, y + (compact ? STRIP_H / 2 : STRIP_H),
                    width, compact ? STRIP_H / 2 : STRIP_H);
}

static void draw_events(sr_canvas *canvas, const view *state, int x, int y,
                        int width, int height)
{
    char line[160];
    int row = y;

    sr_fill_rect(canvas, (float)x, (float)y, (float)width, (float)height,
                 PANEL, 1.0f);
    sr_text(canvas, (float)(x + 8), (float)(y + 6), "what happened", DIM,
            1.0f, 1);
    row += 24;
    if (state->event_count == 0u) {
        sr_text(canvas, (float)(x + 8), (float)row, "no recorded events", DIM,
                1.0f, 1);
        sr_text(canvas, (float)(x + 8), (float)(row + 18),
                "viewing does not record", DIM, 1.0f, 1);
        return;
    }
    const size_t rows = height > 40 ? (size_t)((height - 41) / 18 + 1) : 0;
    const size_t top = rows && state->event_picked >= rows
                           ? state->event_picked - rows + 1 : 0;
    for (size_t i = top; i < state->event_count && row + 16 < y + height;
         i++) {
        const knvr_event *event = &state->events[i];
        const time_t when = (time_t)event->started;
        struct tm parts;
        char stamp[16] = "?";
        uint32_t colour = DIM;

        if (localtime_r(&when, &parts) != NULL) {
            (void)strftime(stamp, sizeof(stamp), "%H:%M:%S", &parts);
        }
        if (i == state->event_picked) {
            sr_fill_rect(canvas, (float)x, (float)(row - 3), (float)width,
                         18.0f, PICKED, 1.0f);
        }
        if (event->best_score > 0.0) {
            colour = strcmp(event->severity, "alert") == 0 ? LIVE
                                                              : 0x00FFB020u;
            (void)snprintf(line, sizeof(line), "%c%s %-10s %s %s %.2f",
                           event->reviewed != 0 ? ' ' : '*', stamp,
                           event->camera, event->severity, event->best_label,
                           event->best_score);
        } else {
            (void)snprintf(line, sizeof(line), "%c%s %-10s %s motion",
                           event->reviewed != 0 ? ' ' : '*', stamp,
                           event->camera, event->severity);
        }
        if (event->reviewed != 0) {
            colour = DIM;
        }
        sr_text(canvas, (float)(x + 8), (float)row, line, colour, 1.0f, 1);
        row += 18;
    }
}

static void refresh_events(view *state)
{
    knvr_query query;

    if (time(NULL) == state->events_read) {
        return;
    }
    const int64_t picked = state->event_picked < state->event_count
                               ? state->events[state->event_picked].id : 0;
    state->events_read = time(NULL);
    knvr_query_init(&query);
    query.review_only = true;
    query.limit = EVENTS_SHOWN;
    (void)knvr_store_events(state->store, &query, state->events,
                            EVENTS_SHOWN, &state->event_count);
    if (state->event_count > EVENTS_SHOWN) {
        state->event_count = EVENTS_SHOWN;
    }
    for (size_t i = 0; picked && i < state->event_count; i++) {
        if (state->events[i].id == picked) {
            state->event_picked = i;
            return;
        }
    }
    if (picked || state->event_picked >= state->event_count) {
        state->event_picked = 0u;
    }
}

static void compose_replay(sr_canvas *canvas, view *state)
{
    replay *back = &state->back;
    const int width = canvas->w;
    const int height = canvas->h;
    const int list_width = width / 4 < 280 ? 280 : width / 4;
    const int stage_w = width - list_width - 16;
    const int picture_h = height - 40 - 2 * STRIP_H - 30;
    char line[256];
    struct tm parts;
    char stamp[32] = "?";
    knvr_strip strip;
    const time_t at = (time_t)back->at;

    sr_clear(canvas, BACKDROP);
    sr_fill_rect(canvas, 0.0f, 0.0f, (float)width, 26.0f, PANEL, 1.0f);
    if (localtime_r(&at, &parts) != NULL) {
        (void)strftime(stamp, sizeof(stamp), "%Y-%m-%d %H:%M:%S", &parts);
    }
    (void)snprintf(line, sizeof(line), "%s   %s   %s%s", back->camera, stamp,
                   back->paused ? "paused" : (back->fast ? "x4" : "x1"),
                   back->ended ? "   end" : "");
    sr_text(canvas, 8.0f, 7.0f, line, TEXT, 1.0f, 1);
    sr_text(canvas,
            (float)(width - 8 -
                    sr_text_width_in(SR_FONT_FIXED_8X16,
                                     "space  f fast  m mute  arrows seek/step  l live  q quit",
                                     1)),
            7.0f, "space  f fast  m mute  arrows seek/step  l live  q quit", DIM, 1.0f, 1);

    if (back->frame != NULL && back->seen > 0) {
        sr_canvas picture;
        const float sx = (float)stage_w / (float)DECODE_W;
        const float sy = (float)picture_h / (float)DECODE_H;
        const float scale = sx < sy ? sx : sy;

        sr_canvas_wrap(&picture, (uint32_t *)(void *)(uintptr_t)back->frame,
                       DECODE_W, DECODE_H);
        sr_blit_scaled(canvas, &picture, 8, 32,
                       (int)((float)DECODE_W * scale),
                       (int)((float)DECODE_H * scale), 1.0f);
    } else {
        sr_fill_rect(canvas, 8.0f, 32.0f, (float)stage_w, (float)picture_h,
                     PANEL, 1.0f);
        sr_text(canvas, 16.0f, (float)(32 + picture_h / 2),
                back->segment[0] == '\0'
                    ? "no footage for this event - the camera was not recording"
                    : "opening the recording",
                DIM, 1.0f, 1);
    }

    /* The day, and where in it this is.  The strip is how an empty night
     * gets skimmed; the list of events cannot do that. */
    (void)memset(&strip, 0, sizeof(strip));
    strip.label = "motion";
    strip.samples = back->day;
    strip.count = 720u;
    strip.colour = MOTION_COLOUR;
    strip.threshold = -1.0f;
    strip.cursor = -1.0f;
    if (back->day_to > back->day_from) {
        strip.cursor = (float)((back->at - back->day_from) * 720 /
                               (back->day_to - back->day_from));
    }
    knvr_strip_draw(canvas, &strip, 8, 32 + picture_h + 8, stage_w, STRIP_H);
    /* 64 is the strip's own label gutter; the plot starts after it. */
    back->strip_y = 32 + picture_h + 8;
    back->strip_x = 8 + 64;
    back->strip_w = stage_w - 64;
    strip.label = "sound";
    strip.samples = back->day_audio;
    strip.colour = SOUND_COLOUR;
    strip.threshold = -1.0f;
    knvr_strip_draw(canvas, &strip, 8, 32 + picture_h + 8 + STRIP_H, stage_w,
                    STRIP_H);
    sr_text(canvas, 72.0f, (float)(32 + picture_h + 12 + 2 * STRIP_H),
            "00:00", DIM, 1.0f, 1);
    sr_text(canvas, (float)(stage_w - 40),
            (float)(32 + picture_h + 12 + 2 * STRIP_H), "24:00", DIM, 1.0f,
            1);

    draw_events(canvas, state, width - list_width, 32, list_width - 8,
                height - 40);
}

static void compose_live(sr_canvas *canvas, view *state);

/*
 * Everything, in the order it stacks.
 *
 * The pointer goes on last and over both modes: it is the one thing that
 * must never be behind what it is pointing at.
 */
static void compose(sr_canvas *canvas, view *state)
{
    if (state->back.active) {
        compose_replay(canvas, state);
    } else {
        compose_live(canvas, state);
    }
    if (state->mouse_seen) {
        draw_pointer(canvas, state->mouse_x, state->mouse_y);
    }
}

static void compose_live(sr_canvas *canvas, view *state)
{
    char line[256];
    const int width = canvas->w;
    const int height = canvas->h;
    const int list_width = width / 4 < 280 ? 280 : width / 4;
    const int stage_w = width - list_width - 16;

    sr_clear(canvas, BACKDROP);
    sr_fill_rect(canvas, 0.0f, 0.0f, (float)width, 26.0f, PANEL, 1.0f);
    if (state->grid) {
        (void)snprintf(line, sizeof(line), "%zu cameras", state->count);
    } else {
        const feed *at = &state->feeds[state->focus];

        /* Whether this picture cost the camera a second connection is
         * worth saying: it is the difference between watching being free
         * and watching competing with the recorder for the stream. */
        (void)snprintf(line, sizeof(line), "%s%s%s", at->name,
                       at->attached != NULL ? "   recorder's frames"
                                            : "   own stream",
                       at->detector != NULL || (at->attached != NULL &&
                                                at->showing_boxes)
                           ? "   detecting"
                           : "");
    }
    sr_text(canvas, 8.0f, 7.0f, line, TEXT, 1.0f, 1);
    sr_text(canvas,
            (float)(width - 8 -
                    sr_text_width_in(SR_FONT_FIXED_8X16,
                                     "q quit  tab camera  g grid  d detect",
                                     1)),
            7.0f, "q quit  tab camera  g grid  d detect", DIM, 1.0f, 1);

    if (state->grid) {
        /* Two across is the readable maximum at this size; more cameras
         * make more rows and smaller tiles rather than a wall of stamps. */
        const size_t columns = state->count > 1u ? 2u : 1u;
        const size_t rows = (state->count + columns - 1u) / columns;
        const int tile_w = (stage_w - 8) / (int)columns;
        const int tile_h = (height - 40) / (int)rows;

        for (size_t i = 0u; i < state->count; i++) {
            const int x = 8 + (int)(i % columns) * tile_w;
            const int y = 32 + (int)(i / columns) * tile_h;
            const int picture_h = tile_h - STRIP_H - 20;

            sr_text(canvas, (float)x, (float)y, state->feeds[i].name,
                    i == state->focus ? TEXT : DIM, 1.0f, 1);
            draw_picture(canvas, &state->feeds[i], x, y + 16, tile_w - 8,
                         picture_h);
            draw_strips(canvas, &state->feeds[i], x, y + 16 + picture_h + 2,
                        tile_w - 8, true);
        }
    } else {
        const int picture_h = height - 40 - 2 * STRIP_H - 8;

        draw_picture(canvas, &state->feeds[state->focus], 8, 32, stage_w,
                     picture_h);
        draw_strips(canvas, &state->feeds[state->focus], 8,
                    32 + picture_h + 6, stage_w, false);
    }
    draw_events(canvas, state, width - list_width, 32, list_width - 8,
                height - 40);
}

/* --------------------------------- running ------------------------------- */

void knvr_view_options_init(knvr_view_options *options)
{
    if (options == NULL) {
        return;
    }
    (void)memset(options, 0, sizeof(*options));
    options->detect = true;
}

static bool write_ppm(const char *path, const sr_canvas *canvas)
{
    return sr_write_ppm(canvas, path);
}

int knvr_view(
    knvr_config *config, knvr_store *store, const knvr_view_options *options)
{
    knvr_view_options defaults;
    view state;
    kittyts_session session;
    kittyts_options session_options;
    sr_canvas canvas;
    uint8_t *rgba = NULL;
    knvr_camera cameras[KNVR_CAMERA_MAX];
    size_t configured = 0u;
    time_t deadline;
    time_t last_draw = 0;
    bool running = true;
    bool headless;
    int width = 960;
    int height = 540;
    int status = 0;

    if (config == NULL || store == NULL) {
        return 1;
    }
    if (options == NULL) {
        knvr_view_options_init(&defaults);
        options = &defaults;
    }
    headless = options->render != NULL;
    (void)memset(&state, 0, sizeof(state));
    state.store = store;
    state.detect = options->detect;
    state.grid = options->camera == NULL;

    if (options->camera != NULL) {
        /* A named view must work even when it sorts beyond the grid's
         * bounded camera list. */
        if (knvr_config_get(config, options->camera, &cameras[0])) {
            configured = 1u;
        }
    } else {
        if (!knvr_config_list(config, cameras, KNVR_CAMERA_MAX, &configured)) {
            return 1;
        }
        if (configured > KNVR_CAMERA_MAX) {
            (void)fprintf(stderr,
                          "kilix-nvr: too many cameras for the grid; "
                          "select a camera by name\n");
            return 1;
        }
    }
    for (size_t i = 0u; i < configured && i < KNVR_CAMERA_MAX &&
                        state.count < FEED_MAX; i++) {
        if (options->camera != NULL &&
            strcmp(cameras[i].name, options->camera) != 0) {
            continue;
        }
        if (feed_start(&state.feeds[state.count], &cameras[i], true)) {
            state.count++;
        }
    }
    if (options->replay && options->camera != NULL) {
        knvr_query query;
        knvr_event event;
        size_t count = 0;
        knvr_query_init(&query);
        if (strlen(options->camera) < sizeof(query.camera)) {
            snprintf(query.camera, sizeof(query.camera), "%s", options->camera);
            query.limit = 1;
            if (knvr_store_events(store, &query, &event, 1, &count) && count) {
                replay_open(&state, &event);
            }
        }
    }
    if (state.count == 0u && !state.back.active) {
        (void)fprintf(stderr,
                      options->camera != NULL
                          ? "kilix-nvr: no such camera, or no stream for it\n"
                          : "kilix-nvr: no cameras configured; add one with "
                            "`kilix-nvr add <name>`\n");
        return 1;
    }
    if (state.count) view_detect(&state);

    if (!headless) {
        kittyts_session_init(&session);
        kittyts_options_init(&session_options);
        session_options.framebuffer.max_width = 3840;
        session_options.framebuffer.max_height = 2160;
        /* Dragging the day is the natural way to move through it, and the
         * strip already knows where it was drawn. */
        session_options.mouse_tracking = KITTYIN_MOUSE_TRACKING_DRAG;
        session_options.pixel_mouse = true;
        /* A view the wall killed cannot unlink its frames; take back any
         * whose process is gone before adding our own. */
        (void)kittyts_reap_orphans();
        if (kittyts_start(&session, STDIN_FILENO, STDOUT_FILENO,
                          &session_options) != 0) {
            (void)fprintf(stderr, "kilix-nvr: %s\n",
                          errno == ENOTSUP
                              ? "this terminal does not support graphics"
                              : strerror(errno));
            replay_stop(&state.back);
            for (size_t i = 0u; i < state.count; i++) {
                feed_stop(&state.feeds[i]);
            }
            return 1;
        }
        width = kittyts_width(&session);
        height = kittyts_height(&session);
    }
    if (!sr_canvas_init(&canvas, width, height)) {
        status = 1;
        running = false;
    } else if (!headless) {
        rgba = malloc((size_t)width * (size_t)height * 4u);
        if (rgba == NULL) {
            status = 1;
            running = false;
        }
    }
    if (options->replay && options->camera == NULL) {
        refresh_events(&state);
        for (size_t i = 0u; i < state.event_count; i++) {
            /* The newest event on the camera that was asked for, rather
             * than the newest anywhere: `view sample-camera --replay` meaning
             * "the drive camera's last event" would be a surprise. */
            if (options->camera == NULL ||
                strcmp(state.events[i].camera, options->camera) == 0) {
                state.event_picked = i;
                replay_open(&state, &state.events[i]);
                break;
            }
        }
    }
    deadline = options->seconds > 0 ? time(NULL) + options->seconds : 0;

    while (running) {
        struct pollfd descriptor = {STDIN_FILENO, POLLIN, 0};
        kittyin_event event;
        kittykb_event key;
        bool fresh = false;

        if (deadline > 0 && time(NULL) >= deadline) {
            break;
        }
        if (!headless) {
            int next_width, next_height;

            if (kittyts_check_resize(&session, &next_width, &next_height)) {
                sr_canvas next_canvas = {0};
                uint8_t *next_rgba;

                /* Terminal pixel geometry can change after startup when the
                 * window manager moves/maximizes a window onto another output.
                 * Keep decoding at the shared feed size; only the presentation
                 * canvas changes, preserving live/replay sources and history. */
                if (!sr_canvas_init(&next_canvas, next_width, next_height)) {
                    status = 1;
                    break;
                }
                next_rgba = malloc((size_t)next_width * (size_t)next_height * 4u);
                if (next_rgba == NULL) {
                    sr_canvas_free(&next_canvas);
                    status = 1;
                    break;
                }
                free(rgba);
                sr_canvas_free(&canvas);
                rgba = next_rgba;
                canvas = next_canvas;
                width = next_width;
                height = next_height;
                state.mouse_seen = false;
                last_draw = 0;
            }
        }
        if (state.back.active) {
            uint64_t before = state.back.seen;
            bool ended = state.back.ended;
            replay_step(&state.back);
            fresh = before != state.back.seen || ended != state.back.ended;
        } else {
            for (size_t i = 0u; i < state.count; i++) {
                if (feed_step(&state.feeds[i], store)) {
                    fresh = true;
                }
            }
        }
        refresh_events(&state);

        if (headless) {
            /* One frame, once every feed has something to show - a
             * picture of "waiting for a frame" proves only that the
             * program starts. */
            bool ready = true;

            for (size_t i = 0u; i < state.count; i++) {
                /* A frame is not enough: the strips are the point, and
                 * they have nothing in them until a few seconds have
                 * turned over.  A render that proves only "a picture
                 * appeared" is a render that cannot catch an empty
                 * strip. */
                if (!state.feeds[i].online ||
                    state.feeds[i].motion_ring.count < 5u) {
                    ready = false;
                }
            }
            if (state.back.active) {
                ready = state.back.seen > 0 || state.back.segment[0] == '\0';
                if (!ready && (state.back.ended ||
                        (deadline > 0 && time(NULL) + 1 >= deadline))) {
                    status = 1;
                    break;
                }
            }
            if (ready || (!state.back.active && deadline > 0 && time(NULL) + 2 >= deadline)) {
                compose(&canvas, &state);
                status = write_ppm(options->render, &canvas) ? 0 : 1;
                break;
            }
            {
                struct timespec pause = {0, 50 * 1000 * 1000};

                (void)nanosleep(&pause, NULL);
            }
            continue;
        }
        if (fresh || time(NULL) != last_draw) {
            last_draw = time(NULL);
            compose(&canvas, &state);
            if (!sr_pack_rgba(&canvas, rgba,
                              (size_t)width * (size_t)height * 4u) ||
                !kittyts_present(&session, rgba, width, height)) {
                fprintf(stderr, "kilix-nvr: framebuffer presentation failed\n");
                status = 1;
                break;
            }
        }
        int ready_input = poll(&descriptor, 1u, 20);
        if ((ready_input < 0 && errno != EINTR) ||
            (descriptor.revents & (POLLHUP | POLLERR | POLLNVAL)) ||
            (ready_input >= 0 && kittyts_read_input(&session) < 0)) {
            fprintf(stderr, "kilix-nvr: terminal input closed or failed\n");
            status = 1;
            break;
        }
        while (kittyts_next_event(&session, &event)) {
            if (event.kind == KITTYIN_EVENT_MOUSE) {
                const kittyin_mouse_event *mouse = &event.data.mouse;

                /* Where it is, whatever it is over and whatever it is
                 * doing: the arrow has to follow the hand even when the
                 * hand is not on anything that responds. */
                const int mouse_x = mouse->x - kittyts_origin_x(&session);
                const int mouse_y = mouse->y - kittyts_origin_y(&session);
                if (mouse_x != state.mouse_x || mouse_y != state.mouse_y ||
                    !state.mouse_seen) {
                    state.mouse_x = mouse_x;
                    state.mouse_y = mouse_y;
                    state.mouse_seen = true;
                    last_draw = 0;
                }

                /* A press or a drag on the day seeks to where it points.
                 * The geometry comes from the drawing rather than being
                 * recomputed here: two places deciding where a widget is
                 * is how a scrubber seeks to somewhere nobody pointed. */
                const bool on_strip = state.back.active && state.back.strip_w > 0 &&
                    mouse_y >= state.back.strip_y &&
                    mouse_y < state.back.strip_y + 2 * STRIP_H &&
                    mouse_x >= state.back.strip_x &&
                    mouse_x < state.back.strip_x + state.back.strip_w;
                if (mouse->action == KITTYIN_MOUSE_PRESS && mouse->button == 1) {
                    state.back.dragging = on_strip;
                }
                if (mouse->action == KITTYIN_MOUSE_RELEASE && state.back.dragging) {
                    state.back.dragging = false;
                    if (!on_strip) continue;
                    const double across =
                        (double)(mouse_x - state.back.strip_x) /
                        (double)state.back.strip_w;

                    replay_seek(&state, state.back.day_from +
                                            (int64_t)(across *
                                                      (double)(state.back.day_to -
                                                               state.back.day_from)));
                    last_draw = 0;
                }
                continue;
            }
            if (event.kind != KITTYIN_EVENT_KEY) {
                continue;
            }
            key = event.data.key;
            if (key.action == KITTYKB_ACTION_RELEASE) {
                continue;
            }
            /* In a recording the arrows move through time - ten seconds
             * while playing, one frame while paused; live, they move
             * between cameras.  Same keys, and in each mode the only thing
             * they could sensibly mean. */
            if (state.back.active &&
                (key.key == KITTYKB_KEY_LEFT ||
                 key.key == KITTYKB_KEY_RIGHT)) {
                if (state.back.paused) {
                    replay_frame_step(&state,
                                      key.key == KITTYKB_KEY_RIGHT ? 1 : -1);
                } else {
                    replay_seek(&state,
                                state.back.at +
                                    (key.key == KITTYKB_KEY_RIGHT ? 10 : -10));
                }
                last_draw = 0;
                continue;
            }
            if (state.back.active && key.key == 'm') {
                state.back.muted = !state.back.muted;
                audio_start(&state.back);
                last_draw = 0;
                continue;
            }
            if (key.key == 'q' || key.key == KITTYKB_KEY_ESCAPE) {
                running = false;
                break;
            }
            if (!state.count && key.key == 'l') {
                running = false;
                break;
            }
            if (!state.count && (key.key == KITTYKB_KEY_TAB || key.key == 'g' || key.key == 'd')) {
                continue;
            }
            if (key.key == KITTYKB_KEY_TAB || key.key == KITTYKB_KEY_RIGHT) {
                feed_detector(&state.feeds[state.focus], false);
                state.focus = (state.focus + 1u) % state.count;
                view_detect(&state);
                state.grid = false;
            } else if (key.key == KITTYKB_KEY_LEFT) {
                feed_detector(&state.feeds[state.focus], false);
                state.focus = (state.focus + state.count - 1u) % state.count;
                view_detect(&state);
                state.grid = false;
            } else if (key.key == 'g') {
                state.grid = !state.grid;
            } else if (key.key == 'd') {
                state.detect = !state.detect;
                view_detect(&state);
            } else if (key.key == KITTYKB_KEY_ENTER || key.key == 'r') {
                /* Into the recording at the moment that was picked.  The
                 * live feeds keep running behind it: coming back out
                 * should not mean waiting for three cameras to reconnect. */
                if (state.event_count > 0u) {
                    replay_open(&state, &state.events[state.event_picked]);
                }
            } else if (key.key == 'l') {
                replay_stop(&state.back);
            } else if (key.key == ' ') {
                replay_set_paused(&state, !state.back.paused);
            } else if (key.key == 'f') {
                replay_set_fast(&state, !state.back.fast);
            } else if (key.key == KITTYKB_KEY_DOWN) {
                if (state.event_picked + 1u < state.event_count) {
                    state.event_picked++;
                }
            } else if (key.key == KITTYKB_KEY_UP) {
                if (state.event_picked > 0u) {
                    state.event_picked--;
                }
            }
            last_draw = 0;
        }
    }

    replay_stop(&state.back);
    for (size_t i = 0u; i < state.count; i++) {
        feed_stop(&state.feeds[i]);
    }
    free(rgba);
    sr_canvas_free(&canvas);
    if (!headless) {
        kittyts_stop(&session);
    }
    return status;
}

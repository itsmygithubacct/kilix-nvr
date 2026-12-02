/*
 * Every camera at once, until told to stop.
 *
 * One pipeline per camera, all in one process and all in one loop: a
 * camera that is quiet costs a borrow that returns nothing, and a camera
 * that is busy costs what it always cost.  Nothing here is threaded,
 * because the expensive things - decoding and inference - already are
 * their own processes, and the arithmetic between them is not what makes
 * a recorder slow.
 *
 * `watch` is this with one camera and the commentary turned on.  Two
 * recorders that drift apart is the failure this family is arranged to
 * avoid, so there is one.
 */

#include "knvr_run.h"

#include "knvr_clip.h"
#include "knvr_custom.h"
#include "knvr_detect.h"
#include "knvr_paths.h"
#include "knvr_relay.h"
#include <errno.h>
#include "knvr_store.h"
#include "knvr_track.h"
#include "knvr_watch.h"
#include "knvr_zone.h"
#include "knvr_png.h"

#include "kilix_object_detect.h"
#include "kilix_rtsp.h"
#include "kilix_sound_detect.h"

#include <fcntl.h>
#include <signal.h>
#include <sys/file.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#define QUIET_SECONDS 5
#define BIRDSEYE_ACTIVE_SECONDS 10
/* A dropped audio stream is retried after this long, doubling to the
 * maximum: short enough that an infrared switch costs seconds of sound,
 * long enough that a camera with none costs nothing to keep asking. */
#define SOUND_RETRY_MIN 5
#define SOUND_RETRY_MAX 300
#define CROP_SIZE 320
#define RING_READERS 4
/* Events waiting to be cut.  Deep enough for a burst, shallow enough that
 * a camera which cannot keep up says so instead of growing. */
#define CLIP_QUEUE_MAX 8
/* How long to wait for the segment holding an event to rotate before
 * cutting anyway.  Longer than a segment, so the ordinary case is always
 * the clean one; short enough that a camera which stops does not hold its
 * last event unclipped. */
#define CLIP_PATIENCE_SECONDS 150

/*
 * Set by a signal and read by the loop.
 *
 * The only thing a handler may safely touch, and the reason the loop
 * checks it rather than the handler doing the stopping: half a shutdown
 * from inside a signal is how a store ends up with an event that never
 * closed.
 */
static volatile sig_atomic_t stop_requested;

static void on_signal(int signal_number)
{
    (void)signal_number;
    stop_requested = 1;
}

typedef struct camera_run {
    char name[KNVR_NAME_MAX];
    knvr_camera policy;
    knvr_watch *watch;
    knvr_watch_options options;
    /*
     * Whether this camera's crops go to the detector, which is shared.
     * Measured, and the reason this is not a per-camera detector: three
     * cameras each opening their own meant three model processes, six
     * with the sound classifiers, and on an eight-core machine with
     * 7 GB free every one of them died before it answered.  A detector
     * costs its model once; giving each camera its own multiplies the
     * one part of the pipeline that is genuinely expensive.
     */
    bool detects;
    /*
     * The listener is restarted rather than stood down for good.
     *
     * A camera that drops its audio stream for a minute - which these do,
     * nightly, when they switch to infrared - used to cost sound for the
     * life of the process, and the recorder is now a service that runs
     * for weeks.  Backoff doubles from 5 seconds to five minutes so a
     * camera with genuinely no audio is asked twelve times an hour rather
     * than fifty times a second.
     */
    bool wants_sound;
    /* Detection only while a viewer is attached to this camera's ring. */
    bool on_view;
    time_t sound_retry_at;
    int sound_backoff;
    uint32_t sound_restarts;
    /*
     * The frame whose crops are with the model, and when it was taken.
     *
     * A copy, because the answer comes back several frames later and the
     * still saved for the event has to be the picture the detection was
     * actually made in - not whatever the camera has produced since.
     */
    uint8_t *offered;
    int64_t offered_at;
    /*
     * An exclusive lock on this camera, held for the run.
     *
     * Two recorders on one camera is silent damage, not a clash: both
     * archive it, both write into one segments directory with one
     * manifest, both open the camera, both publish to a ring only one can
     * own, and both write events.  Nothing errors - the footage simply
     * becomes two interleaved series and the disk fills twice as fast.
     * It is also the ordinary mistake: a service is running and somebody
     * types `kilix-nvr run` to see what it is doing, which is exactly how
     * this was found.
     */
    int lock_fd;
    ksd_listener *sound;
    knvr_tracker *tracker;
    knvr_zones *zones;
    krtsp_frame *ring;

    int64_t event_id;
    /* Which tracks were alive at the last update, so the ones that are no
     * longer can be released from the zone table.  Its slots are finite,
     * and a recorder that never frees one runs for a week and then loses
     * inertia entirely - with no symptom except zones that fire on the
     * first frame. */
    int64_t live[KNVR_TRACK_MAX];
    size_t live_count;
    time_t last_motion;
    uint64_t suppressed;
    uint64_t filtered;     /* detections under min_score or not wanted */
    uint64_t outside;      /* motion outside every required zone */
    int64_t second;
    float motion_peak;
    bool has_regions;
    float sound_peak;
    bool still_saved;
    bool rendered;
    /* Best kept score this event has a snapshot for; 0 before the first. */
    double snapshot_score;

    /*
     * A clip being cut, and the events waiting their turn.
     *
     * Started rather than waited for, the same reason the detector is:
     * ffmpeg copying a minute of video takes a few hundred milliseconds,
     * and spending those inside the frame loop would stall every camera -
     * which is precisely the mistake this loop already had to un-make
     * once.  One at a time per camera, because a queue that grows is a
     * queue that never drains on a busy driveway.
     */
    pid_t clipper;
    int64_t clip_event;
    char clip_path[KNVR_PATH_MAX];
    int64_t clip_queue[CLIP_QUEUE_MAX];
    size_t clip_queued;
    uint32_t clips_cut;
    uint32_t clips_dropped;

    /* Held for the lifetime of the watch: knvr_watch_options keeps the
     * pointers rather than copying them. */
    char url[KRTSP_URL_MAX];
    char record_url[KRTSP_URL_MAX];
    char record_dir[KNVR_PATH_MAX];
    char mask_path[KNVR_PATH_MAX];
    char zones_path[KNVR_PATH_MAX];
    char log_path[KNVR_PATH_MAX];
    knvr_relay *relay;
    int64_t bird_active_until;
    int64_t bird_next_frame;
    char sound_input[KNVR_PATH_MAX];
    char sound_log[KNVR_PATH_MAX];
    char classify_log[KNVR_PATH_MAX];
} camera_run;

void knvr_run_options_init(knvr_run_options *options)
{
    if (options == NULL) {
        return;
    }
    (void)memset(options, 0, sizeof(*options));
    options->publish = true;
}

bool knvr_run_ring_name(const char *camera, char *out, size_t size)
{
    if (camera == NULL || out == NULL) {
        return false;
    }
    /* Composed in one place so a viewer and a recorder cannot disagree
     * about what a camera's ring is called. */
    return snprintf(out, size, "kilix-nvr.%s", camera) > 0;
}

/* --------------------------- starting a camera --------------------------- */

static bool is_rtsp(const char *url)
{
    return strncmp(url, "rtsp://", 7) == 0 || strncmp(url, "rtsps://", 8) == 0;
}

/*
 * The camera's audio, as a listener.
 *
 * One function for the first attempt and every retry, because a listener
 * started two different ways is two things to keep in step - and the
 * retry path is the one that runs for weeks.
 */
static bool start_listener(camera_run *run)
{
    ksd_options sound_options;
    const char *source = run->record_url;

    if (run->sound != NULL) {
        return true;
    }
    ksd_options_init(&sound_options);
    /* Its own log.  Two ffmpegs sharing one file makes "which of them is
     * complaining" a guess. */
    if (knvr_paths_state_file(run->sound_log, sizeof(run->sound_log),
                              "ffmpeg-audio.log")) {
        sound_options.log_path = run->sound_log;
    }
    if (knvr_paths_state_file(run->classify_log, sizeof(run->classify_log),
                              "classify.log")) {
        sound_options.classifier_log_path = run->classify_log;
    }
    /* The main stream, which is where the audio is: substreams frequently
     * carry none at all. */
    if (is_rtsp(source) && krtsp_url_has_userinfo(source)) {
        krtsp_args_request request;
        char leaf[KNVR_NAME_MAX + 24];
        snprintf(leaf, sizeof(leaf), "%s-audio.ffconcat", run->name);
        krtsp_args_request_init(&request);
        request.url = source;
        request.legacy_timeout_flag = krtsp_ffmpeg_needs_legacy_timeout("ffmpeg");
        if (!knvr_paths_state_file(run->sound_input, sizeof(run->sound_input), leaf) ||
            !krtsp_write_input_file(&request, run->sound_input)) return false;
        source = run->sound_input;
        sound_options.rtsp_manifest = true;
    }
    return ksd_open(&run->sound, source, &sound_options);
}

/*
 * Claim a camera, or report who has it.
 *
 * flock rather than a pid file: the kernel drops it when the process
 * dies, however it dies, so a recorder killed with -9 does not lock a
 * camera out until somebody notices a stale file.
 */
static bool camera_claim(camera_run *run)
{
    char path[KNVR_PATH_MAX];
    char leaf[KNVR_NAME_MAX + 8];
    char line[64];

    if (snprintf(leaf, sizeof(leaf), "%s.lock", run->name) < 0 ||
        !knvr_paths_state_file(path, sizeof(path), leaf)) {
        return true;   /* cannot lock: recording matters more than the guard */
    }
    run->lock_fd = open(path, O_RDWR | O_CREAT | O_CLOEXEC, 0600);
    if (run->lock_fd < 0) {
        return true;
    }
    if (flock(run->lock_fd, LOCK_EX | LOCK_NB) != 0) {
        char holder[64] = "";
        const ssize_t got = read(run->lock_fd, holder, sizeof(holder) - 1u);

        if (got > 0) {
            holder[got] = '\0';
        }
        (void)fprintf(stderr,
                      "kilix-nvr: %s: already being recorded%s%s; skipping\n",
                      run->name, holder[0] != '\0' ? " by pid " : "",
                      holder[0] != '\0' ? holder : "");
        (void)close(run->lock_fd);
        run->lock_fd = -1;
        return false;
    }
    /* Whose it is, for the message the next one prints. */
    if (ftruncate(run->lock_fd, 0) == 0 &&
        snprintf(line, sizeof(line), "%ld", (long)getpid()) > 0) {
        (void)write(run->lock_fd, line, strlen(line));
    }
    return true;
}

static void camera_release(camera_run *run)
{
    if (run->lock_fd >= 0) {
        /* Closing drops the lock; the file stays so the next run can read
         * who had it while it is still held. */
        (void)close(run->lock_fd);
        run->lock_fd = -1;
    }
}

static void camera_stop(camera_run *run)
{
    knvr_watch_stop(run->watch);
    free(run->offered);
    ksd_close(run->sound);
    knvr_tracker_free(run->tracker);
    knvr_zones_free(run->zones);
    /* The producer owns the object, so it unlinks it: a ring left behind
     * by a dead recorder is a viewer attaching to frames that stopped. */
    krtsp_frame_free(run->ring);
    if (run->sound_input[0]) unlink(run->sound_input);
    camera_release(run);
    (void)memset(run, 0, sizeof(*run));
}

static bool camera_start(camera_run *run, const knvr_run_options *options)
{
    const knvr_camera *policy = &run->policy;
    knvr_watch_options_init(&run->options);
    /* A camera told not to watch is decoded and recorded and not
     * differenced, which is what makes `motion=off` cost something less
     * than motion=on rather than exactly the same. */
    run->options.motion = policy->motion || policy->record == KNVR_RECORD_MOTION;
    /* ffmpeg's stderr goes to a file, never the terminal: one warning in
     * the alternate screen corrupts a display, and a flaky camera
     * produces plenty. */
    if (knvr_paths_state_file(run->log_path, sizeof(run->log_path),
                              "ffmpeg.log")) {
        run->options.log_path = run->log_path;
    }
    /* `clips` captures continuously as well: pre-roll cannot be invented
     * after the fact, so the ten seconds before an event exist only if
     * something was already recording.  What differs is retention - the
     * segments go early and the clips keep the camera's days. */
    if (policy->record == KNVR_RECORD_CONTINUOUS || policy->record == KNVR_RECORD_MOTION ||
        policy->record == KNVR_RECORD_CLIPS) {
        char segments[KNVR_PATH_MAX];

        /* The main stream for the archive, the substream for motion:
         * full-quality footage without decoding it. */
        run->options.record_url = run->record_url;
        if (knvr_paths_subdir(segments, sizeof(segments), "segments") &&
            snprintf(run->record_dir, sizeof(run->record_dir), "%s/%s",
                     segments, run->name) > 0) {
            (void)mkdir(run->record_dir, 0700);
            run->options.record_dir = run->record_dir;
            /* Matroska, measured: pcm_alaw survives -c copy untouched,
             * which mp4 cannot promise. */
            run->options.segment_seconds = 60;
            run->options.record_audio = policy->audio;
        }
    }
    if (policy->mask[0] != '\0') {
        char masks[KNVR_PATH_MAX];

        if (knvr_paths_subdir(masks, sizeof(masks), "masks") &&
            snprintf(run->mask_path, sizeof(run->mask_path), "%s/%s", masks,
                     policy->mask) > 0) {
            run->options.mask_path = run->mask_path;
        }
    }
    if (!knvr_watch_start(&run->watch, run->url, &run->options)) {
        (void)fprintf(stderr, "kilix-nvr: %s: %s\n", run->name,
                      knvr_watch_error(run->watch) != NULL
                          ? knvr_watch_error(run->watch)
                          : "could not start the camera");
        knvr_watch_stop(run->watch);
        run->watch = NULL;
        camera_release(run);
        return false;
    }
    run->offered = malloc((size_t)knvr_watch_width(run->watch) *
                          (size_t)knvr_watch_height(run->watch) * 4u);
    if (run->offered == NULL) {
        knvr_watch_stop(run->watch);
        run->watch = NULL;
        camera_release(run);
        return false;
    }
    {
        knvr_tracker_options track_options;

        knvr_tracker_options_init(&track_options);
        if (!knvr_tracker_create(&run->tracker, &track_options)) {
            (void)fprintf(stderr,
                          "kilix-nvr: %s: no tracker; detections only\n",
                          run->name);
        }
    }
    /* Loaded after the camera, because the map has to be reconciled
     * against the geometry the boxes will actually arrive in. */
    if (policy->zones[0] != '\0') {
        char directory[KNVR_PATH_MAX];

        if (knvr_paths_subdir(directory, sizeof(directory), "zones") &&
            snprintf(run->zones_path, sizeof(run->zones_path), "%s/%s",
                     directory, policy->zones) > 0 &&
            !knvr_zones_load(&run->zones, run->zones_path,
                             knvr_watch_width(run->watch),
                             knvr_watch_height(run->watch))) {
            (void)fprintf(stderr,
                          "kilix-nvr: %s: cannot read the zone map; no "
                          "zones\n", run->name);
        }
    }
    run->wants_sound = policy->sound_events;
    if (run->wants_sound && !start_listener(run)) {
        (void)fprintf(stderr, "kilix-nvr: %s: no listener yet; retrying\n",
                      run->name);
    }
    /*
     * `always` runs it.  `on-view` waits for a viewer to attach to this
     * camera's ring, which is the promise the name makes and the runner
     * could not keep until the ring could say who was reading it.
     */
    run->detects = policy->detect == KNVR_DETECT_ALWAYS;
    run->on_view = policy->detect == KNVR_DETECT_ON_VIEW;
    if (options->publish) {
        char ring[KNVR_NAME_MAX + 32];

        if (knvr_run_ring_name(run->name, ring, sizeof(ring)) &&
            !krtsp_frame_init_shared(&run->ring, ring,
                                     knvr_watch_width(run->watch),
                                     knvr_watch_height(run->watch),
                                     RING_READERS)) {
            /* Said once and carried on: a recorder that refuses to record
             * because nothing can watch it has the priority backwards. */
            (void)fprintf(stderr,
                          "kilix-nvr: %s: cannot publish frames; a viewer "
                          "will open its own\n", run->name);
            run->ring = NULL;
        }
    }
    return true;
}

/* ------------------------------- one frame ------------------------------- */

/* BGRA to a binary PPM.  The one format both feh and the review browser
 * open without a decoder, which is what a still saved at three in the
 * morning has to be. */
static bool write_ppm(const char *path, const uint8_t *bgra, int width,
                      int height)
{
    FILE *file = fopen(path, "wb");

    if (file == NULL) {
        return false;
    }
    (void)fprintf(file, "P6\n%d %d\n255\n", width, height);
    for (int i = 0; i < width * height; i++) {
        (void)fputc(bgra[i * 4 + 2], file);
        (void)fputc(bgra[i * 4 + 1], file);
        (void)fputc(bgra[i * 4 + 0], file);
    }
    return fclose(file) == 0;
}

static void write_pulse(camera_run *run, knvr_store *store, int64_t now,
                        float motion, bool has_regions)
{
    if (run->second && now != run->second) {
        (void)knvr_store_motion_sample(store, run->name, run->second, run->motion_peak,
                                       run->sound_peak, run->has_regions);
        run->motion_peak = 0.0f;
        run->sound_peak = 0.0f;
        run->has_regions = false;
    }
    run->second = now;
    if (motion > run->motion_peak) { run->motion_peak = motion; }
    run->has_regions |= has_regions;
}

static void save_still(knvr_store *store, camera_run *run,
                       const uint8_t *frame)
{
    char directory[KNVR_PATH_MAX];
    char path[KNVR_PATH_MAX];

    /* One per event, not one per detection: twenty stills of the same
     * person crossing the same yard is a directory nobody reads. */
    if (run->still_saved || run->event_id == 0) {
        return;
    }
    if (!knvr_paths_subdir(directory, sizeof(directory), "media")) {
        return;
    }
    if (snprintf(path, sizeof(path), "%s/%s-%lld.ppm", directory, run->name,
                 (long long)run->event_id) < 0) {
        return;
    }
    if (write_ppm(path, frame, knvr_watch_width(run->watch),
                  knvr_watch_height(run->watch))) {
        (void)knvr_store_add_media(store, run->event_id, "still", path);
        run->still_saved = true;
    }
}

/*
 * Frigate's snapshot, here: the frame of the event's best detection with
 * every kept box drawn on it, as a PNG.  Rewritten only when a detection
 * beats the one already pictured, so the file is always the clearest look
 * the event got.
 */
static void save_snapshot(knvr_store *store, camera_run *run,
                          const kod_box *seen, size_t detections, int64_t at)
{
    const int width = knvr_watch_width(run->watch);
    const int height = knvr_watch_height(run->watch);
    char directory[KNVR_PATH_MAX];
    knvr_snapshot shot;
    size_t best = 0u;
    uint8_t *copy;

    if (run->event_id == 0 || run->offered == NULL || detections == 0u) {
        return;
    }
    for (size_t i = 1u; i < detections; i++) {
        if (seen[i].score > seen[best].score) {
            best = i;
        }
    }
    if ((double)seen[best].score <= run->snapshot_score) {
        return;
    }
    if (!knvr_paths_subdir(directory, sizeof(directory), "snapshots")) {
        return;
    }
    copy = malloc((size_t)width * (size_t)height * 4u);
    if (copy == NULL) {
        return;
    }
    (void)memcpy(copy, run->offered, (size_t)width * (size_t)height * 4u);
    for (size_t i = 0u; i < detections; i++) {
        const knvr_detection_box box = knvr_detect_from(&seen[i]);

        knvr_png_draw_rect(copy, width, height, box.x, box.y, box.w, box.h,
                           2, i == best ? 0x30e070u : 0xe0c030u);
    }
    (void)memset(&shot, 0, sizeof(shot));
    shot.event = run->event_id;
    shot.at = at;
    shot.score = (double)seen[best].score;
    (void)snprintf(shot.camera, sizeof(shot.camera), "%s", run->name);
    (void)snprintf(shot.label, sizeof(shot.label), "%s",
                   kod_label(seen[best].class_id));
    if (snprintf(shot.path, sizeof(shot.path), "%s/%s-%lld.png", directory,
                 run->name, (long long)run->event_id) <
            (int)sizeof(shot.path) &&
        knvr_png_write_bgra(shot.path, copy, width, height) &&
        knvr_store_put_snapshot(store, &shot)) {
        run->snapshot_score = shot.score;
    }
    free(copy);
}

static int64_t monotonic_ms(void)
{
    struct timespec now;

    if (clock_gettime(CLOCK_MONOTONIC, &now) != 0) {
        return (int64_t)time(NULL) * 1000;
    }
    return (int64_t)now.tv_sec * 1000 + now.tv_nsec / 1000000;
}

/*
 * Whether this camera's crops should go to the model right now.
 *
 * `always` is unconditional.  `on-view` asks the camera's own ring how
 * many processes are attached to it, which is the whole point of the
 * policy: a camera nobody is looking at costs decoding and differencing
 * and no inference at all.  Answerable only since the ring learned to
 * count attachment rather than borrows - before that the recorder had to
 * treat on-view as off, which made the setting a lie.
 *
 * A camera with publishing turned off has no ring and therefore no
 * viewer, so on-view means off there, which is the truthful reading.
 */
static bool camera_detects(const camera_run *run)
{
    if (run->detects) {
        return true;
    }
    if (!run->on_view || run->ring == NULL) {
        return false;
    }
    return krtsp_frame_readers(run->ring) > 0u;
}

/*
 * Ask, without waiting for the answer.
 *
 * The crops go out and the loop carries on decoding; the reply is picked
 * up in some later iteration by take_detections().  Measured before this
 * split: inference in the frame loop dropped three cameras from 30 frames
 * a second to under 5 - including the cameras nothing was moving in,
 * because they were all queued behind one model.
 */
static bool offer_detections(camera_run *run, kod_detector *detector,
                             const uint8_t *frame, const knvr_box *boxes,
                             size_t count)
{
    kod_rect crops[KOD_REGION_MAX];
    kod_rect moved[KNVR_MOTION_BOX_MAX];
    size_t crop_count;

    if (!camera_detects(run) || detector == NULL || run->offered == NULL) {
        return false;
    }
    /* Crops around what moved, and the boxes handed in here have already
     * been through the preclusive-zone filter - so an ignored zone costs
     * no inference at all. */
    for (size_t i = 0u; i < count && i < KNVR_MOTION_BOX_MAX; i++) {
        moved[i].x = boxes[i].x;
        moved[i].y = boxes[i].y;
        moved[i].w = boxes[i].w;
        moved[i].h = boxes[i].h;
    }
    crop_count = kod_regions(moved, count, knvr_watch_width(run->watch),
                             knvr_watch_height(run->watch), CROP_SIZE, crops,
                             KOD_REGION_MAX, NULL);
    if (crop_count == 0u) {
        return false;
    }
    if (!kod_offer(detector, frame, knvr_watch_width(run->watch),
                   knvr_watch_height(run->watch), crops, crop_count)) {
        return false;
    }
    /* Kept because the still belongs to the frame the model was shown,
     * not to whatever has arrived by the time it answers. */
    (void)memcpy(run->offered, frame,
                 (size_t)knvr_watch_width(run->watch) *
                     (size_t)knvr_watch_height(run->watch) * 4u);
    run->offered_at = (int64_t)time(NULL);
    return true;
}

/* Whether a track's best score has reached the camera's threshold. */
static bool track_counts(const camera_run *run, int64_t track_id)
{
    if (track_id == 0) {
        return false;
    }
    for (size_t t = 0u; t < KNVR_TRACK_MAX; t++) {
        const knvr_track *object = knvr_tracker_at(run->tracker, t);

        if (object == NULL) {
            break;
        }
        if (object->id == track_id) {
            return (double)object->score >= run->policy.threshold;
        }
    }
    return false;
}

static void apply_detections(camera_run *run, knvr_store *store,
                             const kod_box *seen, size_t detections,
                             int64_t at, bool verbose)
{
    char zone_of[KNVR_TRACK_MAX][KNVR_STORE_LABEL_MAX];
    bool active[KNVR_TRACK_MAX];
    int64_t zone_track[KNVR_TRACK_MAX];
    size_t zone_count = 0u;

    kod_box kept[KOD_BOX_MAX];
    size_t kept_count = 0u;
    kod_box counted[KOD_BOX_MAX];
    size_t counted_count = 0u;

    /* The camera's own bar, before anything is tracked or stored: what
     * fails it did not happen as far as this camera is concerned. */
    for (size_t i = 0u; i < detections && kept_count < KOD_BOX_MAX; i++) {
        if ((double)seen[i].score < run->policy.min_score ||
            !knvr_camera_keeps(&run->policy, kod_label(seen[i].class_id))) {
            run->filtered++;
            continue;
        }
        kept[kept_count++] = seen[i];
    }
    seen = kept;
    detections = kept_count;
    {
        knvr_detection_box found[KOD_BOX_MAX];

        for (size_t i = 0u; i < detections; i++) {
            found[i] = knvr_detect_from(&seen[i]);
        }
        (void)knvr_tracker_update(run->tracker, found, detections,
                                  monotonic_ms());
    }
    /* Tracks age out inside update() and nowhere else, so this is the one
     * moment at which "gone" is knowable. */
    if (run->zones != NULL) {
        int64_t still_here[KNVR_TRACK_MAX];
        size_t here = 0u;

        for (size_t t = 0u; t < KNVR_TRACK_MAX; t++) {
            const knvr_track *object = knvr_tracker_at(run->tracker, t);

            if (object == NULL) {
                break;
            }
            still_here[here++] = object->id;
        }
        for (size_t was = 0u; was < run->live_count; was++) {
            bool found = false;

            for (size_t is = 0u; is < here && !found; is++) {
                found = still_here[is] == run->live[was];
            }
            if (!found) {
                knvr_zones_forget(run->zones, run->live[was]);
            }
        }
        (void)memcpy(run->live, still_here, here * sizeof(*still_here));
        run->live_count = here;
    }
    /* Zones per track rather than per detection: inertia belongs to the
     * object - "has been in the drive for three frames" is a fact about
     * the car, not about the frame. */
    for (size_t t = 0u; t < KNVR_TRACK_MAX; t++) {
        const knvr_track *object = knvr_tracker_at(run->tracker, t);
        knvr_object row;
        knvr_zone_hit hit;

        if (object == NULL) {
            break;
        }
        (void)memset(&hit, 0, sizeof(hit));
        if (run->zones != NULL) {
            (void)knvr_zones_track(run->zones, object->id, &object->box,
                                   monotonic_ms(), &hit);
        }
        active[zone_count] = object->confirmed && !object->stationary;
        zone_track[zone_count] = object->id;
        zone_of[zone_count][0] = '\0';
        if (hit.settled) {
            const char *zone_name = knvr_zone_name(run->zones, hit.region);

            if (zone_name != NULL) {
                (void)snprintf(zone_of[zone_count], KNVR_STORE_LABEL_MAX,
                               "%s", zone_name);
            }
        }
        zone_count++;
        if (!object->confirmed ||
            (double)object->score < run->policy.threshold) {
            continue;
        }
        (void)memset(&row, 0, sizeof(row));
        row.event = run->event_id;
        row.track = object->id;
        (void)snprintf(row.camera, sizeof(row.camera), "%s", run->name);
        (void)snprintf(row.label, sizeof(row.label), "%s",
                       kod_label(object->class_id));
        row.score = (double)object->score;
        row.first_seen = at;
        row.last_seen = at;
        row.travelled = object->travelled;
        row.stationary = object->stationary;
        (void)snprintf(row.zone, sizeof(row.zone), "%.*s",
                       KNVR_STORE_LABEL_MAX - 1, zone_of[zone_count - 1u]);
        (void)knvr_store_put_object(store, &row);
    }
    for (size_t d = 0u; d < detections; d++) {
        knvr_detection record;
        const knvr_detection_box box = knvr_detect_from(&seen[d]);

        /* Only detections whose object has earned the threshold are
         * evidence; the rest stay in the tracker and nowhere else. */
        if (!track_counts(run, knvr_tracker_assigned(run->tracker, d))) {
            continue;
        }
        counted[counted_count++] = seen[d];
        (void)memset(&record, 0, sizeof(record));
        record.event = run->event_id;
        record.at = at;
        (void)snprintf(record.label, sizeof(record.label), "%s",
                       knvr_detect_label(box.class_id));
        record.score = (double)box.score;
        record.x = box.x;
        record.y = box.y;
        record.w = box.w;
        record.h = box.h;
        record.track = knvr_tracker_assigned(run->tracker, d);
        for (size_t z = 0u; z < zone_count; z++) {
            if (zone_track[z] == record.track) {
                record.active = active[z];
                (void)snprintf(record.zone, sizeof(record.zone), "%.*s",
                               KNVR_STORE_LABEL_MAX - 1, zone_of[z]);
                break;
            }
        }
        (void)knvr_store_add_detection(store, &record);
        if (verbose) {
            (void)printf("  %s: %s %.2f%s%s (track %lld)\n", run->name,
                         record.label, record.score,
                         record.zone[0] != '\0' ? " in " : "", record.zone,
                         (long long)record.track);
        }
    }
    if (counted_count > 0u) run->bird_active_until = at + BIRDSEYE_ACTIVE_SECONDS;
    if (counted_count > 0u && run->policy.record != KNVR_RECORD_OFF) {
        save_still(store, run, run->offered);
        save_snapshot(store, run, counted, counted_count, at);
    }
}

static void listen(camera_run *run, knvr_store *store, bool verbose)
{
    ksd_event heard[KSD_CLASS_COUNT];
    size_t count = 0u;

    if (run->sound == NULL) {
        if (!run->wants_sound || time(NULL) < run->sound_retry_at) {
            return;
        }
        if (!start_listener(run)) {
            if (run->sound_restarts == 0u)
                (void)fprintf(stderr, "kilix-nvr: %s: cannot start sound provider; retrying\n", run->name);
            run->sound_backoff = run->sound_backoff > 0
                                     ? run->sound_backoff * 2
                                     : SOUND_RETRY_MIN;
            if (run->sound_backoff > SOUND_RETRY_MAX) {
                run->sound_backoff = SOUND_RETRY_MAX;
            }
            run->sound_retry_at = time(NULL) + run->sound_backoff;
            run->sound_restarts++;
            return;
        }
        if (run->sound_restarts > 0u && verbose) {
            (void)printf("  %s: listening again\n", run->name);
        }
        return;
    }
    if (!ksd_step(run->sound, heard, KSD_CLASS_COUNT, &count)) {
        if (ksd_error(run->sound) != NULL) {
            /* Said once per outage, not once per attempt: a camera with
             * no audio at all would otherwise write a line every five
             * seconds for a week. */
            if (run->sound_restarts == 0u) {
                (void)fprintf(stderr, "kilix-nvr: %s: %s; retrying\n",
                              run->name, ksd_error(run->sound));
            }
            ksd_close(run->sound);
            run->sound = NULL;
            run->sound_backoff = run->sound_backoff > 0
                                     ? run->sound_backoff * 2
                                     : SOUND_RETRY_MIN;
            if (run->sound_backoff > SOUND_RETRY_MAX) {
                run->sound_backoff = SOUND_RETRY_MAX;
            }
            run->sound_retry_at = time(NULL) + run->sound_backoff;
            run->sound_restarts++;
        }
        return;
    }
    /* It answered, so whatever was wrong is over and the next outage
     * starts from the short delay again. */
    run->sound_backoff = 0;
    if (ksd_level(run->sound) > run->sound_peak) {
        run->sound_peak = ksd_level(run->sound);
    }
    for (size_t h = 0u; h < count; h++) {
        knvr_detection record;
        const int64_t at = (int64_t)time(NULL);

        /* A sound with nothing moving still deserves an event: a noise in
         * the dark is exactly what a motion gate cannot see. */
        if (run->event_id == 0 &&
            knvr_store_event_open_policy(store, &run->policy, KNVR_TRIGGER_SOUND, at,
                                  &run->event_id)) {
            run->last_motion = (time_t)at;
            run->still_saved = false;
            run->snapshot_score = 0.0;
        }
        /* Continued sound extends the same event's quiet interval, just
         * as continued motion does. Otherwise a long sound is split. */
        run->last_motion = (time_t)at;
        (void)memset(&record, 0, sizeof(record));
        record.event = run->event_id;
        record.at = at;
        (void)snprintf(record.label, sizeof(record.label), "%s",
                       ksd_label(heard[h].class_id));
        record.score = (double)heard[h].score;
        (void)knvr_store_add_detection(store, &record);
        if (verbose) {
            (void)printf("  %s: heard %s %.2f\n", run->name, record.label,
                         record.score);
        }
    }
}

/*
 * Move the clip queue along by one step, without waiting for anything.
 *
 * Collect first, then start: a cut that finished this iteration frees the
 * slot for the next one in the same pass, so a queue of two events does
 * not take two spare iterations to drain.
 */
static void clips_step(camera_run *run, knvr_store *store, bool verbose)
{
    knvr_query query;
    knvr_event events[16];
    size_t count = 0u;

    if (run->clipper > 0) {
        bool ok = false;

        if (!knvr_clip_finish(store, run->clipper, run->clip_event,
                              run->clip_path, &ok)) {
            return;
        }
        run->clipper = 0;
        if (ok) {
            run->clips_cut++;
            if (verbose) {
                (void)printf("  %s: clip %s\n", run->name, run->clip_path);
            }
        }
    }
    if (run->clip_queued == 0u) {
        return;
    }
    /*
     * The event is re-read rather than remembered, because its end time
     * is written when it closes and the clip's length comes from that.
     * Asking the store is one query per event, against the answer it
     * already holds.
     */
    knvr_query_init(&query);
    query.limit = 16;
    (void)snprintf(query.camera, sizeof(query.camera), "%.*s",
                   (int)sizeof(query.camera) - 1, run->name);
    if (knvr_store_events(store, &query, events, 16u, &count)) {
        for (size_t i = 0u; i < count && i < 16u; i++) {
            if (events[i].id != run->clip_queue[0]) {
                continue;
            }
            /* Held back until the segment holding it has rotated: cutting
             * from a file ffmpeg still has open gives a clip whose last
             * seconds - the ones anybody watches - are whatever happened
             * to be flushed. */
            if (!knvr_clip_ready(&events[i], (int64_t)time(NULL),
                                 CLIP_PATIENCE_SECONDS)) {
                return;
            }
            run->clipper = knvr_clip_start(&events[i], run->clip_path,
                                           sizeof(run->clip_path));
            run->clip_event = events[i].id;
            break;
        }
    }
    /* Dropped from the queue either way: an event whose footage is gone
     * is not going to acquire some, and retrying it every iteration would
     * block everything behind it for ever. */
    for (size_t i = 1u; i < run->clip_queued; i++) {
        run->clip_queue[i - 1u] = run->clip_queue[i];
    }
    run->clip_queued--;
}

static void camera_step(camera_run *run, kod_detector *detector,
                        knvr_custom *custom, knvr_store *store,
                        const knvr_run_options *options, bool *offered)
{
    knvr_box boxes[KNVR_MOTION_BOX_MAX];
    knvr_watch_stats stats;
    const uint8_t *frame = NULL;
    size_t count = 0u;
    const int64_t now = (int64_t)time(NULL);

    listen(run, store, options->verbose);
    clips_step(run, store, options->verbose);
    if (run->watch == NULL) {
        return;
    }
    if (!knvr_watch_step(run->watch, &frame, boxes, KNVR_MOTION_BOX_MAX,
                         &count)) {
        /* No new frame.  The second still has to turn over, or a quiet
         * camera's pulse stops rather than reading zero. */
        write_pulse(run, store, now, 0.0f, false);
        return;
    }
    knvr_watch_get_stats(run->watch, &stats);
    write_pulse(run, store, now, stats.motion_fraction, count > 0u);

    if (run->ring != NULL) {
        /* Published before anything is drawn on it: a viewer wants the
         * camera's frame, and what a recorder thinks about it arrives
         * through the store. */
        uint8_t *back = krtsp_frame_back(run->ring);
        const size_t size = krtsp_frame_size(run->ring);
        bool dropped = false;

        if (back != NULL && size > 0u) {
            (void)memcpy(back, frame, size);
            krtsp_frame_publish(run->ring, &dropped);
        }
    }

    /*
     * Preclusive zones act at the gate, which is where ZoneMinder puts
     * them: movement in a zone marked preclusive is not evidence, so it
     * must not open an event and must not wake the detector.
     */
    if (run->zones != NULL && count > 0u) {
        size_t kept = 0u;

        for (size_t b = 0u; b < count; b++) {
            const uint8_t region = knvr_zones_at_point(
                run->zones, boxes[b].x + boxes[b].w / 2,
                boxes[b].y + boxes[b].h - 1);

            if (knvr_zone_is_preclusive(run->zones, region)) {
                run->suppressed++;
                continue;
            }
            boxes[kept++] = boxes[b];
        }
        count = kept;
    }
    /*
     * Required zones, Frigate's required_zones: when a camera marks any
     * zone required, movement only counts where it touches the ground
     * inside one of them.  A tree tossing above the drive is still seen
     * by the motion detector; it just is not an event.
     */
    if (run->zones != NULL && count > 0u && knvr_zones_any_required(run->zones)) {
        size_t kept = 0u;

        for (size_t b = 0u; b < count; b++) {
            const uint8_t region = knvr_zones_at_point(
                run->zones, boxes[b].x + boxes[b].w / 2,
                boxes[b].y + boxes[b].h - 1);

            if (!knvr_zone_is_required(run->zones, region)) {
                run->outside++;
                continue;
            }
            boxes[kept++] = boxes[b];
        }
        count = kept;
    }
    if (count > 0u) run->bird_active_until = now + BIRDSEYE_ACTIVE_SECONDS;
    if (run->relay && run->relay->birdseye && now < run->bird_active_until) {
        int64_t ms = monotonic_ms();
        if (ms >= run->bird_next_frame) {
            knvr_relay_frame(run->relay, run->name, frame,
                             knvr_watch_width(run->watch), knvr_watch_height(run->watch));
            run->bird_next_frame = ms + 200;
        }
    }
    if (custom != NULL) {
        /* After the zone filters, so a custom motion detector is spared
         * the same ignored movement the main one is. */
        kod_rect moved[KNVR_MOTION_BOX_MAX];

        for (size_t b = 0u; b < count && b < KNVR_MOTION_BOX_MAX; b++) {
            moved[b].x = boxes[b].x;
            moved[b].y = boxes[b].y;
            moved[b].w = boxes[b].w;
            moved[b].h = boxes[b].h;
        }
        knvr_custom_frame(custom, run->name, frame,
                          knvr_watch_width(run->watch),
                          knvr_watch_height(run->watch), moved, count, now);
    }
    if (count > 0u) {
        if (run->event_id == 0) {
            if (knvr_store_event_open_policy(store, &run->policy, KNVR_TRIGGER_MOTION,
                                      now, &run->event_id)) {
                run->still_saved = false;
                run->snapshot_score = 0.0;
                if (options->verbose) {
                    (void)printf("  %s: event %lld opened\n", run->name,
                                 (long long)run->event_id);
                }
            }
        } else {
            (void)knvr_store_event_touch(store, run->event_id);
        }
        run->last_motion = (time_t)now;
        if (options->verbose) {
            (void)printf("  %s: motion, %zu region%s\n", run->name, count,
                         count == 1u ? "" : "s");
        }
        /*
         * At most one camera's crops are with the model at a time, and
         * whoever gets there first this iteration takes it.  Offering is
         * refused rather than queued: a queue of crops is a queue of
         * stale pictures, and a detection reported thirty seconds after
         * the car left is worse than no detection.
         */
        if (offered != NULL && !*offered) {
            *offered = offer_detections(run, detector, frame, boxes, count);
        }
        if (options->render != NULL && !run->rendered) {
            const int width = knvr_watch_width(run->watch);
            const int height = knvr_watch_height(run->watch);
            uint8_t *copy = malloc((size_t)width * (size_t)height * 4u);

            if (copy != NULL) {
                (void)memcpy(copy, frame,
                             (size_t)width * (size_t)height * 4u);
                knvr_watch_draw_boxes(copy, width, height, boxes, count);
                knvr_track_draw(copy, width, height, run->tracker);
                {
                    FILE *file = fopen(options->render, "wb");

                    if (file != NULL) {
                        (void)fprintf(file, "P6\n%d %d\n255\n", width,
                                      height);
                        for (int i = 0; i < width * height; i++) {
                            (void)fputc(copy[i * 4 + 2], file);
                            (void)fputc(copy[i * 4 + 1], file);
                            (void)fputc(copy[i * 4 + 0], file);
                        }
                        if (fclose(file) == 0) {
                            run->rendered = true;
                            (void)printf("  wrote %s\n", options->render);
                        }
                    }
                }
                free(copy);
            }
        }
    } else if (run->event_id != 0 &&
               now - (int64_t)run->last_motion >= QUIET_SECONDS) {
        /* Quiet for long enough to call it over.  Closing on the next
         * still frame would split one person walking past into a dozen
         * events. */
        (void)knvr_store_event_close(store, run->event_id, now);
        if (options->verbose) {
            (void)printf("  %s: event %lld closed\n", run->name,
                         (long long)run->event_id);
        }
        /* Queued now, cut later: the segment holding it has to be on disk
         * before there is anything to copy, and it is - the segmenter is
         * a separate ffmpeg that has been writing all along. */
        if (run->policy.record == KNVR_RECORD_CLIPS) {
            if (run->clip_queued < CLIP_QUEUE_MAX) {
                run->clip_queue[run->clip_queued++] = run->event_id;
            } else {
                run->clips_dropped++;
            }
        }
        run->event_id = 0;
    }
}

/*
 * A custom detector's finding becomes part of the camera's event, opening
 * one if none is open.  That is what gives a clips camera a clip of it
 * and puts it in `events`; the event closes after the same quiet as one
 * opened by motion, counted from the finding.
 */
typedef struct finding_context {
    camera_run *runs;
    size_t count;
    knvr_store *store;
    bool verbose;
} finding_context;

static void finding_event(void *context, knvr_finding *finding)
{
    finding_context *where = context;

    for (size_t i = 0u; i < where->count; i++) {
        camera_run *run = &where->runs[i];

        if (strcmp(run->name, finding->camera) != 0) {
            continue;
        }
        if (run->event_id == 0) {
            if (!knvr_store_event_open_policy(where->store, &run->policy,
                                       KNVR_TRIGGER_DETECTOR, finding->at,
                                       &run->event_id)) {
                return;
            }
            run->still_saved = false;
            run->snapshot_score = 0.0;
            if (where->verbose) {
                (void)printf("  %s: event %lld opened by %s\n", run->name,
                             (long long)run->event_id, finding->detector);
            }
        } else {
            (void)knvr_store_event_touch(where->store, run->event_id);
        }
        run->last_motion = time(NULL);
        run->bird_active_until = finding->at + BIRDSEYE_ACTIVE_SECONDS;
        /* Linked by finding->event only: a copy in `detection` would be
         * drawn twice on the wall and counted as an ordinary object. */
        finding->event = run->event_id;
        return;
    }
}

/* --------------------------------- running -------------------------------- */

static bool shares_rtsp_input(const camera_run *run, const char *url)
{
    return is_rtsp(url) &&
           (strcmp(url, run->url) == 0 || strcmp(url, run->record_url) == 0);
}

/* Build the relay from the selected, claimed cameras before starting ffmpeg.
 * Local files can still feed the recorder and Birdseye directly. */
static bool prepare_relay(knvr_relay *relay, camera_run *runs, size_t count)
{
    char home[KNVR_PATH_MAX], settings[KNVR_PATH_MAX + 16];
    struct stat st;
    if (!knvr_paths_home(home, sizeof(home))) return false;
    snprintf(settings, sizeof(settings), "%s/relay.json", home);
    bool public = lstat(settings, &st) == 0;
    if (!public && errno != ENOENT) return false;
    bool needed = public;
    for (size_t i = 0; i < count && !needed; i++) {
        const camera_run *r = &runs[i];
        needed = r->policy.sound_events && is_rtsp(r->record_url);
        for (size_t j = 0; j < i && !needed; j++) {
            const camera_run *other = &runs[j];
            needed = shares_rtsp_input(other, r->url) ||
                     shares_rtsp_input(other, r->record_url);
        }
    }
    if (!needed) return true;
    if (!knvr_relay_open(relay, public ? settings : "-")) return false;
    for (size_t i = 0; i < count; i++) {
        camera_run *r = &runs[i];
        char sub[KNVR_NAME_MAX + 5];
        snprintf(sub, sizeof(sub), "%s/sub", r->name);
        if (is_rtsp(r->record_url) && !knvr_relay_path(relay, r->name, r->record_url))
            return false;
        if (is_rtsp(r->url) && !knvr_relay_path(relay, sub, r->url)) return false;
    }
    if (!knvr_relay_ready(relay)) return false;
    for (size_t i = 0; i < count; i++) {
        camera_run *r = &runs[i];
        bool same = strcmp(r->url, r->record_url) == 0;
        if (is_rtsp(r->url))
            snprintf(r->url, sizeof(r->url), "%s/%s%s", relay->base, r->name,
                     same ? "" : "/sub");
        if (is_rtsp(r->record_url))
            snprintf(r->record_url, sizeof(r->record_url), "%s/%s", relay->base, r->name);
    }
    return true;
}

int knvr_run(knvr_config *config, const knvr_run_options *options)
{
    knvr_run_options defaults;
    knvr_camera cameras[KNVR_CAMERA_MAX];
    camera_run *runs;
    knvr_store *store = NULL;
    kod_detector *detector = NULL;
    knvr_custom *custom = NULL;
    /* The camera whose crops are with the model, and where the next
     * offer starts looking. */
    camera_run *waiting = NULL;
    size_t turn = 0u;
    knvr_relay relay = {.fd = -1};
    krtsp_config *sources = NULL;
    char error[256];
    int result = 0;
    size_t prepared = 0;
    size_t configured = 0u;
    size_t count = 0u;
    time_t deadline;
    struct sigaction action;

    if (config == NULL) {
        return 1;
    }
    if (options == NULL) {
        knvr_run_options_init(&defaults);
        options = &defaults;
    }
    if (!knvr_config_list(config, cameras, KNVR_CAMERA_MAX, &configured)) {
        (void)fprintf(stderr, "kilix-nvr: cannot list cameras\n");
        return 1;
    }
    if (configured == 0u) {
        (void)fprintf(stderr,
                      "kilix-nvr: no cameras configured; add one with "
                      "`kilix-nvr add <name>`\n");
        return 1;
    }
    if (!knvr_store_open(&store, NULL)) {
        (void)fprintf(stderr, "kilix-nvr: cannot open the event store\n");
        return 1;
    }
    runs = calloc(KNVR_CAMERA_MAX, sizeof(*runs));
    if (runs == NULL) {
        knvr_store_close(store);
        return 1;
    }

    if (!krtsp_config_load(&sources, NULL, error, sizeof(error))) {
        fprintf(stderr, "kilix-nvr: cannot read cameras.conf: %s\n", error);
        free(runs);
        knvr_store_close(store);
        return 1;
    }
    for (size_t i = 0u; i < configured && i < KNVR_CAMERA_MAX; i++) {
        bool wanted = options->cameras == NULL;

        for (size_t w = 0u; w < options->count && !wanted; w++) {
            wanted = strcmp(options->cameras[w], cameras[i].name) == 0;
        }
        if (!wanted) {
            continue;
        }
        const krtsp_camera *source = krtsp_config_find(sources, cameras[i].name);
        camera_run *r = &runs[prepared];
        if (!source) {
            fprintf(stderr, "kilix-nvr: %s: no stream URL in cameras.conf\n", cameras[i].name);
            continue;
        }
        r->lock_fd = -1;
        r->policy = cameras[i];
        strcpy(r->name, cameras[i].name);
        if (!camera_claim(r)) continue;
        strcpy(r->url, krtsp_camera_url(source, KRTSP_TIER_SUB));
        strcpy(r->record_url, krtsp_camera_url(source, KRTSP_TIER_MAIN));
        r->relay = &relay;
        prepared++;
    }
    krtsp_config_free(sources);
    if (prepared && !prepare_relay(&relay, runs, prepared)) {
        fprintf(stderr, "kilix-nvr: cannot start the stream relay\n");
        for (size_t i = 0; i < prepared; i++) camera_release(&runs[i]);
        prepared = 0;
    }
    for (size_t i = 0; i < prepared; i++) {
        if (count != i) runs[count] = runs[i];
        /* Anything this camera left open belongs to a previous run: an
         * event with no end time never appears in a query bounded by when
         * it finished, so a crash must not leave one behind. */
        (void)knvr_store_close_stale(store, runs[count].name,
                                     (int64_t)time(NULL));
        if (camera_start(&runs[count], options)) {
            (void)printf("%s at %dx%d%s%s%s%s\n", runs[count].name,
                         knvr_watch_width(runs[count].watch),
                         knvr_watch_height(runs[count].watch),
                         runs[count].options.mask_path != NULL ? " masked" : "",
                         runs[count].zones != NULL ? " zoned" : "",
                         runs[count].detects
                             ? " detecting"
                             : (runs[count].on_view ? " detecting on view"
                                                    : ""),
                         runs[count].ring != NULL ? " published" : "");
            count++;
        }
    }
    if (count == 0u) {
        (void)fprintf(stderr, "kilix-nvr: no camera could be started\n");
        knvr_relay_close(&relay);
        free(runs);
        knvr_store_close(store);
        return 1;
    }
    /*
     * One detector for every camera, opened only if some camera wants it.
     *
     * Cameras take turns rather than run at once, which is the honest
     * arrangement: inference is serial on this hardware whatever the
     * caller pretends, and queueing for one process is how that shows up
     * as latency instead of as six processes fighting over eight cores.
     */
    for (size_t i = 0u; i < count; i++) {
        kod_options detector_options;
        char detect_log[KNVR_PATH_MAX];

        /* Opened when any camera could ever want it, including an
         * on-view one nobody is watching yet: loading the model takes
         * ninety seconds, and doing that only when a viewer appears would
         * mean the first minute and a half of watching sees nothing. */
        if (!runs[i].detects && !runs[i].on_view) {
            continue;
        }
        kod_options_init(&detector_options);
        detector_options.size = CROP_SIZE;
        if (knvr_paths_state_file(detect_log, sizeof(detect_log),
                                  "detect.log")) {
            detector_options.log_path = detect_log;
        }
        if (!kod_open(&detector, &detector_options)) {
            /* A degradation, not a fault: motion-only still records. */
            (void)fprintf(stderr, "kilix-nvr: no detector; motion only\n");
            detector = NULL;
        }
        break;
    }

    {
        const char *names[KNVR_CAMERA_MAX];
        char custom_log[KNVR_PATH_MAX];
        const bool logged = knvr_paths_state_file(custom_log,
                                                  sizeof(custom_log),
                                                  "detect-custom.log");

        for (size_t i = 0u; i < count; i++) {
            names[i] = runs[i].name;
        }
        if (!knvr_custom_open(&custom, config, names, count, CROP_SIZE,
                              logged ? custom_log : NULL)) {
            (void)fprintf(stderr, "kilix-nvr: cannot read custom detectors\n");
            custom = NULL;
        } else if (custom != NULL) {
            (void)printf("custom detectors: %zu\n", knvr_custom_count(custom));
        }
    }

    /* Signals rather than a keypress: this is meant to be a service, and
     * a service is stopped by its supervisor. */
    stop_requested = 0;
    (void)memset(&action, 0, sizeof(action));
    action.sa_handler = on_signal;
    (void)sigaction(SIGINT, &action, NULL);
    (void)sigaction(SIGTERM, &action, NULL);

    deadline = options->seconds > 0 ? time(NULL) + options->seconds : 0;
    while (!stop_requested) {
        struct timespec pause = {0, 20 * 1000 * 1000};
        bool offered = detector == NULL || kod_busy(detector);

        if (!knvr_relay_alive(&relay)) {
            fprintf(stderr, "kilix-nvr: stream relay exited\n");
            result = 1;
            break;
        }
        if (deadline > 0 && time(NULL) >= deadline) {
            break;
        }
        /*
         * The answer to the last question, if it has arrived.  Collected
         * before the cameras are stepped so the model is free again as
         * early as possible, and always against the camera that asked -
         * `waiting` is why the detector may be shared at all.
         */
        if (detector != NULL && kod_busy(detector) && waiting != NULL) {
            kod_box seen[KOD_BOX_MAX];
            size_t detections = 0u;
            bool done = false;

            if (!kod_take(detector, seen, KOD_BOX_MAX, &detections, &done)) {
                /* The detector is shared, so losing it costs every camera.
                 * Reported against the one that was using it at the time,
                 * because that is the only camera whose crops are known. */
                (void)fprintf(stderr,
                              "kilix-nvr: %s: %s; motion only from here\n",
                              waiting->name,
                              kod_error(detector) != NULL
                                  ? kod_error(detector)
                                  : "the detector failed");
                kod_close(detector);
                detector = NULL;
                waiting = NULL;
            } else if (done) {
                apply_detections(waiting, store, seen, detections,
                                 waiting->offered_at, options->verbose);
                waiting = NULL;
            }
        }
        {
            finding_context where = {runs, count, store, options->verbose};

            knvr_custom_poll(custom, store, options->verbose, finding_event,
                             &where);
        }
        /*
         * Started from a different camera each time.  Without this the
         * first camera in the list takes the detector on every iteration
         * it has motion, and a busy driveway starves a quiet doorway of
         * the one thing that would say a person was at it.
         */
        for (size_t n = 0u; n < count; n++) {
            const size_t i = (turn + n) % count;
            bool took = offered;

            camera_step(&runs[i], detector, custom, store, options, &took);
            if (took && !offered) {
                offered = true;
                waiting = &runs[i];
                turn = (i + 1u) % count;
            }
        }
        (void)nanosleep(&pause, NULL);
    }
    /* A batch still in flight at shutdown is abandoned: its camera is
     * about to be torn down, and there is nothing left to attribute the
     * answer to. */

    for (size_t i = 0u; i < count; i++) {
        knvr_watch_stats stats;

        if (runs[i].second) {
            knvr_store_motion_sample(store, runs[i].name, runs[i].second, runs[i].motion_peak,
                                     runs[i].sound_peak, runs[i].has_regions);
        }
        if (runs[i].event_id != 0) {
            (void)knvr_store_event_close(store, runs[i].event_id,
                                         (int64_t)time(NULL));
        }
        knvr_watch_get_stats(runs[i].watch, &stats);
        (void)printf("%s: %llu frames, %llu with motion, %lld object%s%s",
                     runs[i].name, (unsigned long long)stats.frames,
                     (unsigned long long)stats.motion_frames,
                     (long long)knvr_tracker_total(runs[i].tracker),
                     knvr_tracker_total(runs[i].tracker) == 1 ? "" : "s",
                     runs[i].suppressed > 0u ? "" : "\n");
        if (runs[i].suppressed > 0u) {
            (void)printf(", %llu suppressed by preclusive zones\n",
                         (unsigned long long)runs[i].suppressed);
        }
        camera_stop(&runs[i]);
    }
    if (detector != NULL) {
        /* Shared, so it is reported once and not per camera.  This is the
         * number that separates "the gate never woke it" from "it looked
         * and there was nothing there" - two very different faults that
         * produce the same empty event list. */
        (void)printf("detector: %llu crops\n",
                     (unsigned long long)kod_crops(detector));
    }
    kod_close(detector);
    knvr_custom_close(custom);
    knvr_relay_close(&relay);
    free(runs);
    knvr_store_close(store);
    return result;
}

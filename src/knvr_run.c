/*
 * Every camera at once, until told to stop.
 *
 * One pipeline per camera. A capture worker publishes frames and collects
 * motion across the cameras. The recorder thread owns the event connection
 * and consumes those frames alongside inference, image and clip results.
 *
 * `watch` is this with one camera and the commentary turned on.  Two
 * recorders that drift apart is the failure this family is arranged to
 * avoid, so there is one.
 */

#include "knvr_run.h"

#include "knvr_clip.h"
#include "knvr_custom.h"
#include "knvr_detect.h"
#include "knvr_listen.h"
#include "knvr_paths.h"
#include "knvr_relay.h"
#include <errno.h>
#include "knvr_store.h"
#include "knvr_track.h"
#include "knvr_watch.h"
#include "knvr_zone.h"
#include "knvr_object_mask.h"
#include "knvr_png.h"

#include "kilix_object_detect.h"
#include "kilix_rtsp.h"
#include "kilix_sound_detect.h"

#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <pthread.h>
#include <stdatomic.h>
#include <sqlite3.h>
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
#define CLIP_QUEUE_MAX 32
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

typedef struct image_writer image_writer;
typedef struct camera_input camera_input;

typedef struct clip_check {
    pthread_t thread;
    knvr_event event;
    int64_t now;
    bool active, ready;
    atomic_bool finished;
} clip_check;

typedef struct camera_run {
    image_writer *images;
    camera_input *input;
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
    int64_t offered_event;
    bool offered_still_saved;
    double offered_snapshot_score;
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
    knvr_object_masks *object_masks;  /* where a class does not count */
    krtsp_frame *ring;

    int64_t event_id;
    int64_t event_started;
    bool event_store_failed;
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
    /* A completed second, waiting for the pass's single commit. */
    knvr_pulse staged;
    bool pulse_staged;
    bool staged_regions;
    bool relay_source_ready;
    bool prepared;          /* claimed, with its URLs resolved */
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
    knvr_event clip_queue[CLIP_QUEUE_MAX];
    size_t clip_queued;
    int64_t resume_after;  /* Last recovered event, or -1 after the startup backlog. */
    int64_t clip_check_ms;
    clip_check check;
    uint32_t clips_cut;
    uint32_t clips_dropped;

    /* Held for the lifetime of the watch: knvr_watch_options keeps the
     * pointers rather than copying them. */
    char url[KRTSP_URL_MAX];
    int start_delay;
    int64_t start_retry_ms;
    bool archive_pending;
    int archive_delay;
    int64_t archive_retry_ms;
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
    krtsp_tls_relay *sound_relay;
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
    char home[KNVR_PATH_MAX];
    struct stat info;
    int n;

    if (camera == NULL || out == NULL || !knvr_paths_home(home, sizeof(home)) ||
        stat(home, &info) != 0) {
        return false;
    }
    /* Composed in one place so a viewer and a recorder cannot disagree
     * about what a camera's ring is called. */
    n = snprintf(out, size, "kilix-nvr.%jx.%jx.%jx.%s", (uintmax_t)geteuid(),
                 (uintmax_t)info.st_dev, (uintmax_t)info.st_ino, camera);
    return n > 0 && (size_t)n < size;
}

/* --------------------------- starting a camera --------------------------- */

static bool is_rtsp(const char *url)
{
    return strncmp(url, "rtsp://", 7) == 0 || strncmp(url, "rtsps://", 8) == 0;
}

static bool resolve_url(const char *name, bool prefer_sub, char *out,
                        size_t size)
{
    krtsp_config *config = NULL;
    char error[256];
    bool found = false;

    if (!krtsp_config_load(&config, NULL, error, sizeof(error))) {
        int line;
        if (sscanf(error, "line %d:", &line) == 1)
            (void)fprintf(stderr, "kilix-nvr: invalid cameras.conf at line %d\n", line);
        else
            (void)fprintf(stderr, "kilix-nvr: %s\n", error);
        return false;
    }
    for (size_t i = 0u; i < krtsp_config_camera_count(config); i++) {
        const krtsp_camera *camera = krtsp_config_camera_at(config, i);
        const char *url;

        if (camera == NULL || strcmp(camera->name, name) != 0) {
            continue;
        }
        url = krtsp_camera_url(camera, prefer_sub ? KRTSP_TIER_SUB : KRTSP_TIER_MAIN);
        if (url != NULL && strlen(url) < size) {
            (void)snprintf(out, size, "%s", url);
            found = true;
        }
        break;
    }
    krtsp_config_free(config);
    if (!found) (void)fprintf(stderr, "kilix-nvr: %s: no stream URL in cameras.conf\n", name);
    return found;
}

/*
 * The camera's audio, as a listener.
 *
 * One function for the first attempt and every retry, because a listener
 * started two different ways is two things to keep in step - and the
 * retry path is the one that runs for weeks.
 */
/*
 * The camera's own score bar for each sound class it names, over the
 * classifier's defaults (KILIX_SOUND_THRESHOLDS, else 0.5).  Applied on
 * every open, because a reopened listener starts from the defaults.
 */
static void apply_sound_thresholds(camera_run *run)
{
    float values[KSD_CLASS_COUNT];

    if (run->policy.sound_thresholds[0] == '\0') {
        return;
    }
    for (int c = 0; c < KSD_CLASS_COUNT; c++) {
        values[c] = ksd_threshold(run->sound, c);
    }
    if (knvr_camera_sound_thresholds(&run->policy, values, KSD_CLASS_COUNT) > 0u &&
        !ksd_set_thresholds(run->sound, values)) {
        (void)fprintf(stderr, "kilix-nvr: %s: sound thresholds rejected; "
                              "using the defaults\n", run->name);
    }
}

static bool start_listener(camera_run *run)
{
    ksd_options sound_options;
    char sound_url[KRTSP_URL_MAX];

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
    if (run->record_url[0] != '\0') {
        /* The relay's copy when one runs, so the camera serves one stream. */
        (void)snprintf(sound_url, sizeof(sound_url), "%s", run->record_url);
    } else if (!resolve_url(run->name, false, sound_url, sizeof(sound_url))) {
        return false;
    }
    {
        char error[320];

        if (knvr_listener_open(&run->sound, &run->sound_relay, sound_url,
                               &sound_options, error, sizeof(error))) {
            apply_sound_thresholds(run);
            return true;
        }
        if (error[0] != '\0' && run->sound_restarts == 0u) {
            (void)fprintf(stderr, "kilix-nvr: %s: sound: %s\n", run->name,
                          error);
        }
        return false;
    }
}

bool knvr_listener_open(ksd_listener **listener, krtsp_tls_relay **relay,
                        const char *url, const ksd_options *options,
                        char *error, size_t capacity)
{
    krtsp_tls_policy tls;
    char relayed[KRTSP_URL_MAX + 64];

    *relay = NULL;
    if (capacity > 0u) {
        error[0] = '\0';
    }
    krtsp_tls_policy_for_url(url, &tls);
    if (krtsp_tls_needs_relay(url, &tls)) {
        if (!krtsp_tls_relay_start(relay, url, &tls, relayed,
                                   sizeof(relayed), error, capacity)) {
            return false;
        }
        url = relayed;
    }
    if (!ksd_open(listener, url, options)) {
        krtsp_tls_relay_stop(*relay);
        *relay = NULL;
        return false;
    }
    return true;
}

void knvr_listener_close(ksd_listener *listener, krtsp_tls_relay *relay)
{
    /* The provider's FFmpeg first, then the relay it was reading. */
    ksd_close(listener);
    krtsp_tls_relay_stop(relay);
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
        (void)fprintf(stderr, "kilix-nvr: %s: cannot resolve camera lock\n", run->name);
        return false;
    }
    run->lock_fd = open(path, O_RDWR | O_CREAT | O_CLOEXEC, 0600);
    if (run->lock_fd < 0) {
        (void)fprintf(stderr, "kilix-nvr: %s: cannot open camera lock: %s\n", run->name, strerror(errno));
        return false;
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
    knvr_listener_close(run->sound, run->sound_relay);
    knvr_tracker_free(run->tracker);
    knvr_zones_free(run->zones);
    knvr_object_masks_free(run->object_masks);
    run->object_masks = NULL;
    /* The producer owns the object, so it unlinks it: a ring left behind
     * by a dead recorder is a viewer attaching to frames that stopped. */
    krtsp_frame_free(run->ring);
    camera_release(run);
    (void)memset(run, 0, sizeof(*run));
}

static int64_t monotonic_ms(void);

/* The camera's segment directory, made if it is missing. */
static bool record_dir_ready(camera_run *run)
{
    char segments[KNVR_PATH_MAX];
    int length;

    if (!knvr_paths_subdir(segments, sizeof(segments), "segments")) {
        return false;
    }
    length = snprintf(run->record_dir, sizeof(run->record_dir), "%s/%s",
                      segments, run->name);
    return length > 0 && (size_t)length < sizeof(run->record_dir) &&
           knvr_paths_mkdirs(run->record_dir);
}

static void archive_step(camera_run *run)
{
    if (!run->archive_pending || monotonic_ms() < run->archive_retry_ms) {
        return;
    }
    if (record_dir_ready(run)) {
        run->options.record_dir = run->record_dir;
        if (knvr_watch_start_archive(run->watch, run->record_url, &run->options)) {
            run->archive_pending = false;
            return;
        }
    }
    if (run->archive_delay == 0) {
        (void)fprintf(stderr, "kilix-nvr: %s: cannot start archive; retrying\n", run->name);
        run->archive_delay = 1;
    } else if (run->archive_delay < 60) {
        run->archive_delay *= 2;
        if (run->archive_delay > 60) run->archive_delay = 60;
    }
    run->archive_retry_ms = monotonic_ms() + run->archive_delay * 1000;
}

/*
 * Claim a camera and find its streams, before any of them is opened: the
 * relay, if one runs, is built from every prepared camera and rewrites
 * these URLs to its own.  A camera that fails here is prepared again on
 * its retry, reading the camera directly.
 */
static bool camera_prepare(camera_run *run, knvr_store *store, const knvr_camera *policy)
{
    (void)memset(run, 0, sizeof(*run));
    run->lock_fd = -1;
    run->policy = *policy;
    (void)snprintf(run->name, sizeof(run->name), "%.*s",
                   (int)sizeof(run->name) - 1, policy->name);

    if (!camera_claim(run)) {
        return false;
    }
    if (!resolve_url(run->name, true, run->url, sizeof(run->url))) {
        camera_release(run);
        return false;
    }
    /* The main stream for the archive and the audio, the substream for
     * motion: full-quality footage without decoding it. */
    if (!resolve_url(run->name, false, run->record_url, sizeof(run->record_url))) {
        (void)snprintf(run->record_url, sizeof(run->record_url), "%s", run->url);
    }
    /* Anything this camera left open belongs to a previous run: an event
     * with no end time never appears in a query bounded by when it
     * finished, so a crash must not leave one behind. */
    if (!knvr_store_close_stale(store, run->name, (int64_t)time(NULL))) {
        (void)fprintf(stderr, "kilix-nvr: %s: cannot close stale events\n", run->name);
        camera_release(run);
        return false;
    }
    run->prepared = true;
    return true;
}

/* Start a prepared camera.  A failure keeps the claim and the URLs, so the
 * retry starts the same camera the same way. */
static bool camera_start(camera_run *run, const knvr_run_options *options)
{
    const knvr_camera *policy = &run->policy;
    camera_run keep = *run;

    (void)memset(run, 0, sizeof(*run));
    run->lock_fd = keep.lock_fd;
    run->policy = keep.policy;
    run->relay = keep.relay;
    run->relay_source_ready = keep.relay_source_ready;
    run->prepared = keep.prepared;
    run->start_delay = keep.start_delay;
    run->start_retry_ms = keep.start_retry_ms;
    (void)memcpy(run->name, keep.name, sizeof(run->name));
    (void)memcpy(run->url, keep.url, sizeof(run->url));
    (void)memcpy(run->record_url, keep.record_url, sizeof(run->record_url));
    knvr_watch_options_init(&run->options);
    run->options.strict_decode = policy->strict_decode;
    run->options.local_relay = run->relay_source_ready;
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
    if (policy->mask[0] != '\0') {
        char masks[KNVR_PATH_MAX];

        if (knvr_paths_subdir(masks, sizeof(masks), "masks") &&
            snprintf(run->mask_path, sizeof(run->mask_path), "%s/%s", masks,
                     policy->mask) > 0) {
            run->options.mask_path = run->mask_path;
        }
    }
    /* One stream for both: the decoder's FFmpeg writes the segments too,
     * so the camera serves one session.  A separate main stream gets its
     * own copying process, started and retried on its own. */
    const bool records = policy->record == KNVR_RECORD_CONTINUOUS ||
                         policy->record == KNVR_RECORD_MOTION ||
                         policy->record == KNVR_RECORD_CLIPS;
    const bool shared = records && strcmp(run->record_url, run->url) == 0 &&
                        record_dir_ready(run);
    if (records) {
        run->options.segment_seconds = 60;
        run->options.record_audio = policy->audio;
    }
    if (shared) {
        run->options.record_dir = run->record_dir;
    }
    char startup_error[160];
    if (!knvr_watch_start_with_error(&run->watch, run->url, &run->options,
                                     startup_error, sizeof(startup_error))) {
        (void)fprintf(stderr, "kilix-nvr: %s: %s\n", run->name, startup_error);
        knvr_watch_stop(run->watch);
        run->watch = NULL;
        return false;
    }
    if (records && !shared) {
        /* record_url was resolved when the camera was prepared, and is the
         * relay's copy when one runs. */
        run->archive_pending = true;
        archive_step(run);
    }
    run->offered = malloc((size_t)knvr_watch_width(run->watch) *
                          (size_t)knvr_watch_height(run->watch) * 4u);
    if (run->offered == NULL) {
        knvr_watch_stop(run->watch);
        run->watch = NULL;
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
    {
        char directory[KNVR_PATH_MAX];
        char problem[96];

        if (knvr_paths_subdir(directory, sizeof(directory), "object-masks") &&
            knvr_object_masks_load(&run->object_masks, directory, run->name,
                                   knvr_watch_width(run->watch),
                                   knvr_watch_height(run->watch), problem,
                                   sizeof(problem)) &&
            problem[0] != '\0') {
            (void)fprintf(stderr, "kilix-nvr: %s: %s; ignoring it\n", run->name, problem);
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
    run->detects = policy->motion && policy->detect == KNVR_DETECT_ALWAYS;
    run->on_view = policy->motion && policy->detect == KNVR_DETECT_ON_VIEW;
    if (options->publish) {
        char ring[KRTSP_FRAME_NAME_MAX];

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

bool knvr_run_publish_frame(krtsp_frame *ring, const uint8_t *frame)
{
    uint8_t *back;
    size_t size;
    bool dropped = false;

    /* Attachment is counted in the ring's full reader table, and an
     * attachment it cannot record is refused, so zero means unwatched. */
    if (ring == NULL || frame == NULL || krtsp_frame_readers(ring) == 0u) {
        return false;
    }
    back = krtsp_frame_back(ring);
    size = krtsp_frame_size(ring);
    if (back == NULL || size == 0u) {
        return false;
    }
    (void)memcpy(back, frame, size);
    krtsp_frame_publish(ring, &dropped);
    return true;
}

/* BGRA to a binary PPM.  The one format both feh and the review browser
 * open without a decoder, which is what a still saved at three in the
 * morning has to be. */
static bool write_ppm(const char *path, const uint8_t *bgra, int width,
                      int height)
{
    char temporary[KNVR_PATH_MAX + 4];
    int n = snprintf(temporary, sizeof(temporary), "%s.tmp", path);
    FILE *file;

    if (n <= 0 || (size_t)n >= sizeof(temporary)) return false;
    /* A clip worker or a reconnect can start during this write. */
    file = fopen(temporary, "wbe");
    if (file == NULL) {
        return false;
    }
    (void)fprintf(file, "P6\n%d %d\n255\n", width, height);
    for (size_t i = 0; i < (size_t)width * (size_t)height; i++) {
        (void)fputc(bgra[i * 4 + 2], file);
        (void)fputc(bgra[i * 4 + 1], file);
        (void)fputc(bgra[i * 4 + 0], file);
    }
    const bool ok = !ferror(file);
    if (fclose(file) != 0 || !ok || rename(temporary, path) != 0) {
        (void)remove(temporary);
        return false;
    }
    return true;
}

/*
 * Close the second being accumulated and stage it for flush_pulses().
 *
 * Not committed here: this runs inside a camera's step, on the one thread
 * that steps every camera, and a commit waits for a WAL sync - so each
 * camera's motion, frame publication and detector submission would wait
 * on storage for every camera before it.  A camera that completes another
 * second before the pass commits (a pass longer than a second) writes the
 * older one on its own rather than lose it.
 */
static void stage_pulse(camera_run *run, knvr_store *store)
{
    if (run->pulse_staged) {
        (void)knvr_store_motion_sample(store, run->name, run->staged.at,
                                       run->staged.motion, run->staged.audio,
                                       run->staged_regions);
    }
    run->staged.at = run->second;
    run->staged.motion = run->motion_peak;
    run->staged.audio = run->sound_peak;
    run->staged_regions = run->has_regions;
    run->pulse_staged = true;
    run->motion_peak = 0.0f;
    run->sound_peak = 0.0f;
    run->has_regions = false;
}

static void write_pulse(camera_run *run, knvr_store *store, int64_t now,
                        float motion, float audio, bool has_regions)
{
    if (run->second != 0 && run->second != now) {
        stage_pulse(run, store);
    }
    run->second = now;
    if (motion > run->motion_peak) run->motion_peak = motion;
    if (audio > run->sound_peak) run->sound_peak = audio;
    run->has_regions |= has_regions;
}

/* Activity has its own connection. A WAL sync or checkpoint can take
 * several camera passes. Keep the in-flight rows in the queue until the
 * write returns, and wait for space only at the limit. The names point
 * into runs[] and stay fixed from camera startup through the final join. */
#define PULSE_BATCH 32u
#define PULSE_CAPACITY (4u * PULSE_BATCH)

typedef struct pulse_writer {
    pthread_mutex_t mutex;
    pthread_cond_t changed;
    pthread_t thread;
    knvr_store *store;
    knvr_pulse_row rows[PULSE_CAPACITY];
    size_t queued;
    bool active, closing, failing;
} pulse_writer;

static bool commit_pulses(pulse_writer *writer, const knvr_pulse_row *rows,
                          size_t count)
{
    const bool ok = knvr_store_pulses(writer->store, rows, count);

    if (!ok && !writer->failing) {
        const char *error = knvr_store_error(writer->store);

        (void)fprintf(stderr, "kilix-nvr: cannot record activity: %s\n",
                      error != NULL ? error : "unknown error");
    } else if (ok && writer->failing) {
        (void)fprintf(stderr, "kilix-nvr: recording activity again\n");
    }
    writer->failing = !ok;
    return ok;
}

static void *write_pulses(void *arg)
{
    pulse_writer *writer = arg;

    pthread_mutex_lock(&writer->mutex);
    for (;;) {
        while (writer->queued == 0u && !writer->closing) {
            pthread_cond_wait(&writer->changed, &writer->mutex);
        }
        if (writer->queued == 0u) break;
        const size_t count = writer->queued;

        /* The producer can append while SQLite reads the prefix. */
        pthread_mutex_unlock(&writer->mutex);
        if (!commit_pulses(writer, writer->rows, count)) {
            /* A concurrent writer can outlast the busy timeout. Retrying
             * once is safe because each camera second merges by peak. */
            (void)commit_pulses(writer, writer->rows, count);
        }
        pthread_mutex_lock(&writer->mutex);
        writer->queued -= count;
        if (writer->queued > 0u) {
            memmove(writer->rows, writer->rows + count,
                    writer->queued * sizeof(*writer->rows));
        }
        pthread_cond_signal(&writer->changed);
    }
    pthread_mutex_unlock(&writer->mutex);
    return NULL;
}

/* If a second connection or the worker is unavailable the caller
 * continues committing each pass on its original connection. */
static bool start_pulses(pulse_writer *writer, knvr_store *store,
                         const char *path)
{
    writer->store = store;
    if (!sqlite3_threadsafe() || pthread_mutex_init(&writer->mutex, NULL) != 0)
        return false;
    if (pthread_cond_init(&writer->changed, NULL) == 0) {
        if (knvr_store_open(&writer->store, path)) {
            if (pthread_create(&writer->thread, NULL, write_pulses, writer) == 0) {
                writer->active = true;
                return true;
            }
            knvr_store_close(writer->store);
        }
        writer->store = store;
        pthread_cond_destroy(&writer->changed);
    }
    pthread_mutex_destroy(&writer->mutex);
    return false;
}

static void stop_pulses(pulse_writer *writer)
{
    if (!writer->active) return;
    pthread_mutex_lock(&writer->mutex);
    writer->closing = true;
    pthread_cond_signal(&writer->changed);
    pthread_mutex_unlock(&writer->mutex);
    (void)pthread_join(writer->thread, NULL);
    knvr_store_close(writer->store);
    writer->active = false;
    writer->store = NULL;
    pthread_cond_destroy(&writer->changed);
    pthread_mutex_destroy(&writer->mutex);
}

static void submit_pulses(pulse_writer *writer, const knvr_pulse_row *rows,
                          size_t count)
{
    if (!writer->active) {
        (void)commit_pulses(writer, rows, count);
        return;
    }
    pthread_mutex_lock(&writer->mutex);
    while (count > PULSE_CAPACITY - writer->queued) {
        pthread_cond_wait(&writer->changed, &writer->mutex);
    }
    memcpy(writer->rows + writer->queued, rows, count * sizeof(*rows));
    writer->queued += count;
    pthread_cond_signal(&writer->changed);
    pthread_mutex_unlock(&writer->mutex);
}

static void collect_pulse(camera_run *run, pulse_writer *writer,
                          knvr_pulse_row *rows, size_t *used)
{
    if (!run->pulse_staged) return;
    rows[*used].camera = run->name;
    rows[*used].pulse = run->staged;
    rows[*used].has_regions = run->staged_regions;
    run->pulse_staged = false;
    if (++*used == PULSE_BATCH) {
        submit_pulses(writer, rows, *used);
        *used = 0u;
    }
}

static void flush_pulses(camera_run *runs, size_t count, pulse_writer *writer)
{
    knvr_pulse_row rows[PULSE_BATCH];
    size_t used = 0u;

    for (size_t i = 0u; i < count; i++) {
        collect_pulse(&runs[i], writer, rows, &used);
    }
    if (used) submit_pulses(writer, rows, used);
}

/* A slow disk must not stop the other cameras while a still or a better
 * snapshot is being saved. Only the writer owns the copied pixels. The
 * recorder thread owns the queue, the event state and the database. */
#define IMAGE_QUEUE_MAX 16

typedef struct image_job {
    camera_run *owner;
    knvr_snapshot shot;
    char still[KNVR_PATH_MAX];
    bool want_still;
    bool wrote_still;
    bool wrote_snapshot;
    int width, height;
    size_t count, best;
    kod_box boxes[KOD_BOX_MAX];
    atomic_bool finished;
    uint8_t pixels[];
} image_job;

struct image_writer {
    image_job *jobs[IMAGE_QUEUE_MAX];
    size_t count;
    pthread_t thread;
    bool running;
};

static void *write_images(void *arg)
{
    image_job *job = arg;
    knvr_snapshot *shot = &job->shot;
    char directory[KNVR_PATH_MAX];

    /* The event's first picture has no overlays. Draw on the private
     * copy only after writing it, even when both use the same frame. */
    if (job->want_still && knvr_paths_subdir(directory, sizeof(directory), "media")) {
        int n = snprintf(job->still, sizeof(job->still), "%s/%s-%lld.ppm",
                         directory, shot->camera, (long long)shot->event);

        if (n > 0 && (size_t)n < sizeof(job->still)) {
            job->wrote_still = write_ppm(job->still, job->pixels, job->width, job->height);
        }
    }
    if (job->count && knvr_paths_subdir(directory, sizeof(directory), "snapshots")) {
        int n = snprintf(shot->path, sizeof(shot->path), "%s/%s-%lld.png",
                         directory, shot->camera, (long long)shot->event);

        for (size_t i = 0; i < job->count; i++) {
            const knvr_detection_box box = knvr_detect_from(&job->boxes[i]);

            knvr_png_draw_rect(job->pixels, job->width, job->height, box.x, box.y, box.w, box.h,
                               2, i == job->best ? 0x30e070u : 0xe0c030u);
        }
        if (n > 0 && (size_t)n < sizeof(shot->path)) {
            job->wrote_snapshot = knvr_png_write_bgra(shot->path, job->pixels,
                                                      job->width, job->height);
        }
    }
    atomic_store(&job->finished, true);
    return NULL;
}

static void register_images(image_writer *writer, knvr_store *store)
{
    image_job *job = writer->jobs[0];
    camera_run *run = job->owner;
    const int64_t event = job->shot.event;

    /* The event may have closed or the next one may already be open.
     * Remember a successful save only for its original event. */
    if (job->want_still && job->wrote_still &&
        knvr_store_add_media(store, event, "still", job->still)) {
        if (run->event_id == event) run->still_saved = true;
        if (run->offered_event == event) run->offered_still_saved = true;
    } else if (job->want_still) {
        fprintf(stderr, "kilix-nvr: cannot save still for event %lld\n", (long long)event);
    }
    if (job->count && job->wrote_snapshot && knvr_store_put_snapshot(store, &job->shot)) {
        if (run->event_id == event) run->snapshot_score = job->shot.score;
        if (run->offered_event == event) run->offered_snapshot_score = job->shot.score;
    } else if (job->count) {
        fprintf(stderr, "kilix-nvr: cannot save snapshot for event %lld\n", (long long)event);
    }
    free(job);
    writer->count--;
    memmove(writer->jobs, writer->jobs + 1, writer->count * sizeof(writer->jobs[0]));
}

/* Register a finished file before another update can replace it. Wait
 * only when draining at shutdown or making room in a full queue. */
static void images_step(image_writer *writer, knvr_store *store, bool wait)
{
    if (writer->running) {
        if (!wait && !atomic_load(&writer->jobs[0]->finished)) return;
        (void)pthread_join(writer->thread, NULL);
        writer->running = false;
        register_images(writer, store);
    }
    while (writer->count) {
        if (pthread_create(&writer->thread, NULL, write_images, writer->jobs[0]) == 0) {
            writer->running = true;
            return;
        }
        /* Keep the image if this host cannot start another thread. */
        (void)write_images(writer->jobs[0]);
        register_images(writer, store);
    }
}

static void save_images(knvr_store *store, camera_run *run, int64_t event,
                        const uint8_t *frame, const kod_box *seen, size_t count, int64_t at)
{
    image_writer *writer = run->images;
    const bool current = event == run->event_id;
    bool still = !(current ? run->still_saved : run->offered_still_saved);
    double score = current ? run->snapshot_score : run->offered_snapshot_score;
    size_t best = 0, replace = IMAGE_QUEUE_MAX;
    image_job *job;

    if (!event || !frame || count > KOD_BOX_MAX || (!still && !count)) return;
    for (size_t i = 1; i < count; i++) {
        if (seen[i].score > seen[best].score) best = i;
    }
    /* Account for outstanding saves without marking anything saved
     * before it succeeds. Failed writes can be retried on a later frame. */
    for (size_t i = 0; i < writer->count; i++) {
        const image_job *pending = writer->jobs[i];

        if (pending->shot.event != event) continue;
        if (pending->want_still) still = false;
        /* The active job owns its frame. Preserve the first still as
         * well. A waiting snapshot alone can yield to a better one. */
        if (i > 0 && !pending->want_still) replace = i;
        if (pending->shot.score > score) score = pending->shot.score;
    }
    if (count && (double)seen[best].score <= score) count = 0;
    if (!still && !count) return;
    if (!count) replace = IMAGE_QUEUE_MAX;
    if (writer->count == IMAGE_QUEUE_MAX && replace == IMAGE_QUEUE_MAX) {
        images_step(writer, store, true);
    }

    const int width = knvr_watch_width(run->watch);
    const int height = knvr_watch_height(run->watch);
    if (width <= 0 || height <= 0 ||
        (size_t)width > (SIZE_MAX - sizeof(*job)) / 4 / (size_t)height) return;
    const size_t bytes = (size_t)width * (size_t)height * 4u;

    job = malloc(sizeof(*job) + bytes);
    if (!job) {
        fprintf(stderr, "kilix-nvr: cannot allocate event image\n");
        return;
    }
    (void)memset(job, 0, sizeof(*job));
    atomic_init(&job->finished, false);
    job->owner = run;
    job->width = width;
    job->height = height;
    job->want_still = still;
    job->shot.event = event;
    job->shot.at = at;
    (void)snprintf(job->shot.camera, sizeof(job->shot.camera), "%s", run->name);
    if (count) {
        job->count = count;
        job->best = best;
        job->shot.score = (double)seen[best].score;
        (void)snprintf(job->shot.label, sizeof(job->shot.label), "%s",
                       kod_label(seen[best].class_id));
        (void)memcpy(job->boxes, seen, count * sizeof(*seen));
    }
    (void)memcpy(job->pixels, frame, bytes);
    if (replace < IMAGE_QUEUE_MAX) {
        free(writer->jobs[replace]);
        writer->jobs[replace] = job;
    } else {
        writer->jobs[writer->count++] = job;
    }
    if (!writer->running) images_step(writer, store, false);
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
/* At most one crop batch is owned by this worker. Its frame belongs to
 * the submitting camera until the main thread collects or cancels it. */
typedef struct detector_job {
    pthread_t thread;
    atomic_bool finished;
    bool active;
    bool ok;
    kod_detector *detector;
    const uint8_t *frame;
    int width, height;
    kod_rect crops[KOD_REGION_MAX];
    size_t crop_count;
    kod_box boxes[KOD_BOX_MAX];
    size_t count;
} detector_job;

static void *detect_batch(void *context)
{
    detector_job *job = context;
    job->ok = kod_detect_regions(job->detector, job->frame, job->width, job->height,
                                 job->crops, job->crop_count, job->boxes,
                                 KOD_BOX_MAX, &job->count);
    atomic_store(&job->finished, true);
    return NULL;
}

static bool offer_detections(camera_run *run, kod_detector *detector, detector_job *job,
                             const uint8_t *frame, const knvr_box *boxes,
                             size_t count, int64_t at)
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
    (void)memcpy(run->offered, frame,
                 (size_t)knvr_watch_width(run->watch) *
                     (size_t)knvr_watch_height(run->watch) * 4u);
    run->offered_event = run->event_id;
    run->offered_still_saved = run->still_saved;
    run->offered_snapshot_score = run->snapshot_score;
    run->offered_at = at;
    job->frame = run->offered;
    job->width = knvr_watch_width(run->watch);
    job->height = knvr_watch_height(run->watch);
    job->detector = detector;
    job->crop_count = crop_count;
    memcpy(job->crops, crops, crop_count * sizeof(*crops));
    atomic_store(&job->finished, false);
    job->active = pthread_create(&job->thread, NULL, detect_batch, job) == 0;
    if (!job->active) (void)fprintf(stderr, "kilix-nvr: cannot start inference worker\n");
    return job->active;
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
            !knvr_camera_keeps(&run->policy, kod_label(seen[i].class_id)) ||
            knvr_object_masks_hide(run->object_masks, kod_label(seen[i].class_id),
                                   seen[i].at.x, seen[i].at.y, seen[i].at.w,
                                   seen[i].at.h)) {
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
        row.event = run->offered_event;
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
        if (hit.loitering && !hit.loiter_reported && object->misses == 0) {
            knvr_detection dwell = {.event = row.event, .at = at, .track = row.track,
                                    .score = row.score, .x = object->box.x, .y = object->box.y,
                                    .w = object->box.w, .h = object->box.h};
            (void)snprintf(dwell.label, sizeof(dwell.label), "loiter");
            (void)snprintf(dwell.zone, sizeof(dwell.zone), "%.*s",
                           (int)sizeof(dwell.zone) - 1, row.zone);
            if (knvr_store_add_detection(store, &dwell))
                knvr_zones_mark_loiter(run->zones, row.track);
        }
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
        record.event = run->offered_event;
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
        save_images(store, run, run->offered_event, run->offered, counted, counted_count, at);
    }
}

static bool event_write(camera_run *run, knvr_store *store, bool ok)
{
    if (!ok && !run->event_store_failed) {
        const char *error = knvr_store_error(store);
        (void)fprintf(stderr, "kilix-nvr: %s: event storage failed: %s\n",
                      run->name, error != NULL ? error : "write failed");
    } else if (ok && run->event_store_failed) {
        (void)fprintf(stderr, "kilix-nvr: %s: event storage recovered\n", run->name);
    }
    run->event_store_failed = !ok;
    return ok;
}

static float listen(camera_run *run, knvr_store *store, bool verbose)
{
    ksd_event heard[KSD_CLASS_COUNT];
    size_t count = 0u;

    if (run->sound == NULL) {
        if (!run->wants_sound || time(NULL) < run->sound_retry_at) {
            return 0.0f;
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
            return 0.0f;
        }
        return 0.0f;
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
            knvr_listener_close(run->sound, run->sound_relay);
            run->sound = NULL;
            run->sound_relay = NULL;
            run->sound_backoff = run->sound_backoff > 0
                                     ? run->sound_backoff * 2
                                     : SOUND_RETRY_MIN;
            if (run->sound_backoff > SOUND_RETRY_MAX) {
                run->sound_backoff = SOUND_RETRY_MAX;
            }
            run->sound_retry_at = time(NULL) + run->sound_backoff;
            run->sound_restarts++;
        }
        return 0.0f;
    }
    /* It answered, so whatever was wrong is over and the next outage
     * starts from the short delay again. */
    run->sound_backoff = 0;
    if (run->sound_restarts > 0u && verbose) {
        (void)printf("  %s: listening again\n", run->name);
    }
    run->sound_restarts = 0u;
    for (size_t h = 0u; h < count; h++) {
        knvr_detection record;
        const int64_t at = (int64_t)time(NULL);
        const char *label = ksd_label(heard[h].class_id);

        /* A sound the camera does not listen for did not happen here. */
        if (label == NULL || !knvr_camera_hears(&run->policy, label)) {
            continue;
        }

        /* A sound with nothing moving still deserves an event: a noise in
         * the dark is exactly what a motion gate cannot see. */
        if (run->event_id == 0 &&
            event_write(run, store, knvr_store_event_open_policy(store, &run->policy, KNVR_TRIGGER_SOUND, at,
                                  &run->event_id))) {
            run->event_started = at;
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
    return ksd_level(run->sound);
}

/*
 * Move the clip queue along by one step, without waiting for anything.
 *
 * Collect first, then start: a cut that finished this iteration frees the
 * slot for the next one in the same pass, so a queue of two events does
 * not take two spare iterations to drain.
 */
static void clip_failed(camera_run *run, knvr_store *store, int64_t id, const char *reason)
{
    run->clips_dropped++;
    (void)fprintf(stderr, "kilix-nvr: %s: clip for event %lld failed: %s\n",
                  run->name, (long long)id, reason);
    if (!knvr_store_abandon_clip(store, id))
        (void)fprintf(stderr, "kilix-nvr: %s: cannot retire failed clip\n", run->name);
}

static void enqueue_clip(camera_run *run, knvr_store *store, int64_t ended)
{
    if (run->policy.record != KNVR_RECORD_CLIPS) return;
    if (run->clip_queued == CLIP_QUEUE_MAX) {
        clip_failed(run, store, run->event_id, "queue full");
        return;
    }
    knvr_event *event = &run->clip_queue[run->clip_queued++];
    event->id = run->event_id;
    event->started = run->event_started;
    event->ended = ended;
    _Static_assert(sizeof(event->camera) >= sizeof(run->name), "camera name fits clip queue");
    memcpy(event->camera, run->name, sizeof(run->name));
}

/* Scanning a large recording directory can outlast many frame periods.
 * One scan owns a copy of this camera's queue head. Only the recorder
 * thread can remove it, after joining the scan. */
static void *scan_clip(void *arg)
{
    clip_check *check = arg;

    check->ready = knvr_clip_ready(&check->event, check->now, CLIP_PATIENCE_SECONDS);
    atomic_store(&check->finished, true);
    return NULL;
}

static void clips_step(camera_run *run, knvr_store *store, bool verbose, bool draining)
{
    if (run->clipper > 0) {
        bool ok = false;
        if (!knvr_clip_finish(store, run->clipper, run->clip_event, run->clip_path, &ok)) return;
        run->clipper = 0;
        if (ok) {
            run->clips_cut++;
            if (verbose) (void)printf("  %s: saved media for event %lld\n", run->name,
                                      (long long)run->clip_event);
        } else {
            clip_failed(run, store, run->clip_event,
                        knvr_clip_error()[0] ? knvr_clip_error() : "cut did not complete");
        }
    }
    /* A clean exit drains the queue. After an interruption recover only
     * this camera's unfinished requests, a bounded batch at a time. */
    if (!draining && run->policy.record == KNVR_RECORD_CLIPS &&
        run->clip_queued == 0u && run->resume_after >= 0) {
        size_t count = 0;
        if (!knvr_store_pending_clips(store, run->name, run->resume_after,
                                      run->clip_queue, CLIP_QUEUE_MAX, &count)) {
            (void)fprintf(stderr, "kilix-nvr: %s: cannot recover interrupted clips\n", run->name);
            run->resume_after = -1;
        } else {
            run->clip_queued = count;
            run->resume_after = count == CLIP_QUEUE_MAX ? run->clip_queue[count - 1].id : -1;
        }
    }
    if (run->clip_queued == 0u) return;
    const knvr_event *event = &run->clip_queue[0];
    clip_check *check = &run->check;
    if (check->active) {
        if (!draining && !atomic_load(&check->finished)) return;
        (void)pthread_join(check->thread, NULL);
        check->active = false;
        if (!draining && !check->ready) return;
    } else if (!draining) {
        int64_t now_ms = monotonic_ms();
        if (now_ms < run->clip_check_ms) return;
        run->clip_check_ms = now_ms + 1000;
        check->event = *event;
        check->now = (int64_t)time(NULL);
        atomic_init(&check->finished, false);
        check->active = pthread_create(&check->thread, NULL, scan_clip, check) == 0;
        if (check->active) return;
        if (!knvr_clip_ready(event, check->now, CLIP_PATIENCE_SECONDS)) return;
    }
    run->clip_check_ms = 0;
    run->clipper = knvr_clip_record_start(event, run->clip_path, sizeof(run->clip_path));
    run->clip_event = event->id;
    if (run->clipper <= 0)
        clip_failed(run, store, event->id, knvr_clip_error()[0] ? knvr_clip_error() : "cannot start cut");
    run->clip_queued--;
    memmove(run->clip_queue, run->clip_queue + 1, run->clip_queued * sizeof(*event));
}

static void expire_event(camera_run *run, knvr_store *store, int64_t now, bool verbose)
{
    if (run->event_id != 0 &&
               now - (int64_t)run->last_motion >= QUIET_SECONDS) {
        /* Quiet for long enough to call it over.  Closing on the next
         * still frame would split one person walking past into a dozen
         * events. */
        if (!event_write(run, store, knvr_store_event_close(store, run->event_id, now))) return;
        if (verbose) {
            (void)printf("  %s: event %lld closed\n", run->name,
                         (long long)run->event_id);
        }
        /* Queued now, cut later: the segment holding it has to be on disk
         * before there is anything to copy, and it is - the segmenter is
         * a separate ffmpeg that has been writing all along. */
        enqueue_clip(run, store, now);
        run->event_id = 0;
    }
}

/* Activity includes raw motion. Only a frame that also passed the zones
 * can displace pending event evidence while the event store is busy. */
typedef struct motion_frame {
    const uint8_t *pixels;
    knvr_box boxes[KNVR_MOTION_BOX_MAX];
    size_t count;
    int64_t first, at;
    float motion;
    bool regions;
} motion_frame;

static void capture_frame(camera_run *run, motion_frame *sample)
{
    knvr_watch_stats stats;
    size_t count = 0u;
    knvr_box *boxes = sample->boxes;

    if (!knvr_watch_step(run->watch, &sample->pixels, boxes, KNVR_MOTION_BOX_MAX,
                         &count)) return;

    knvr_watch_get_stats(run->watch, &stats);
    sample->motion = stats.motion_fraction;
    sample->regions = count > 0u;
    (void)knvr_run_publish_frame(run->ring, sample->pixels);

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
    sample->count = count;
}

/* One producer, one consumer. Only the producer steps the watch and
 * publishes the ring. A swap gives the event loop a stable frame through
 * its next turn without holding the mutex across any event work. */
struct camera_input {
    camera_run *run;
    pthread_mutex_t mutex;
    uint8_t *ready, *taken;
    size_t bytes;
    motion_frame pending;
    float next_audio;
};

typedef struct capture_group {
    camera_input *inputs;
    size_t capacity;
    atomic_size_t count;
    atomic_bool stop;
    pthread_t thread;
    pulse_writer *writer;
} capture_group;

static void capture_input(camera_input *input)
{
    camera_run *run = input->run;
    motion_frame sample = {0};

    capture_frame(run, &sample);
    pthread_mutex_lock(&input->mutex);
    const int64_t now = (int64_t)time(NULL);
    /* Every turn drains the staged row before the next sample, even if
     * the source has no frame. The capture thread never calls SQLite. */
    write_pulse(run, NULL, now, sample.motion, input->next_audio, sample.regions);
    input->next_audio = 0.0f;
    const motion_frame *prev = &input->pending;
    const bool recent = prev->pixels && prev->count && now >= prev->at &&
                        now - prev->at < QUIET_SECONDS;

    if (sample.pixels && (sample.count || !recent)) {
        sample.at = now;
        sample.first = recent ? prev->first : now;
        memcpy(input->ready, sample.pixels, input->bytes);
        sample.pixels = input->ready;
        input->pending = sample;
    }
    pthread_mutex_unlock(&input->mutex);
}

static void take_input(camera_input *input, motion_frame *sample, float audio)
{
    pthread_mutex_lock(&input->mutex);
    /* The event loop samples audio. If the wall second changed before
     * the next capture pass, save that peak for the new second. */
    float *peak = input->run->second == (int64_t)time(NULL)
                    ? &input->run->sound_peak : &input->next_audio;
    if (audio > *peak) *peak = audio;
    if (input->pending.pixels) {
        *sample = input->pending;
        input->pending.pixels = NULL;
        uint8_t *swap = input->taken;
        input->taken = input->ready;
        input->ready = swap;
    }
    pthread_mutex_unlock(&input->mutex);
}

static void *capture_frames(void *arg)
{
    capture_group *group = arg;
    const struct timespec pause = {0, 10000000};

    while (!atomic_load(&group->stop)) {
        knvr_pulse_row rows[PULSE_BATCH];
        size_t used = 0u;
        const size_t count = atomic_load(&group->count);
        for (size_t i = 0; i < count; ++i) {
            camera_input *input = &group->inputs[i];

            capture_input(input);
            collect_pulse(input->run, group->writer, rows, &used);
        }
        if (used) submit_pulses(group->writer, rows, used);
        (void)nanosleep(&pause, NULL);
    }
    return NULL;
}

/* Attach a camera only after startup succeeds. A retry can append to the
 * array without invalidating any camera the worker already owns. */
static bool attach_input(capture_group *group, camera_run *run)
{
    const size_t index = atomic_load(&group->count);
    const int width = knvr_watch_width(run->watch);
    const int height = knvr_watch_height(run->watch);

    if (index >= group->capacity || width <= 0 || height <= 0 ||
        (size_t)width > SIZE_MAX / 4u / (size_t)height) return false;
    camera_input *input = &group->inputs[index];

    input->bytes = (size_t)width * (size_t)height * 4u;
    input->ready = malloc(input->bytes);
    input->taken = malloc(input->bytes);
    if (!input->ready || !input->taken ||
        pthread_mutex_init(&input->mutex, NULL) != 0) {
        free(input->ready);
        free(input->taken);
        return false;
    }
    input->run = run;
    run->input = input;
    atomic_store(&group->count, index + 1u);
    return true;
}

static void detach_input(camera_input *input)
{
    if (input->next_audio > 0.0f) {
        write_pulse(input->run, NULL, (int64_t)time(NULL), 0.0f,
                    input->next_audio, false);
    }
    input->run->input = NULL;
    pthread_mutex_destroy(&input->mutex);
    free(input->ready);
    free(input->taken);
}

static void free_inputs(capture_group *group)
{
    for (size_t i = 0; i < atomic_load(&group->count); ++i) {
        detach_input(&group->inputs[i]);
    }
    free(group->inputs);
    group->inputs = NULL;
}

static void stop_capture(capture_group *group)
{
    if (!group->inputs) return;
    atomic_store(&group->stop, true);
    (void)pthread_join(group->thread, NULL);
    free_inputs(group);
}

static bool start_capture(capture_group *group, camera_run *runs, size_t count,
                          pulse_writer *writer)
{
    group->inputs = calloc(count, sizeof(*group->inputs));
    if (!group->inputs) return false;
    group->capacity = count;
    group->writer = writer;
    atomic_init(&group->count, 0u);
    atomic_init(&group->stop, false);
    for (size_t i = 0; i < count; ++i) {
        if (runs[i].watch && !attach_input(group, &runs[i])) {
            free_inputs(group);
            return false;
        }
    }
    if (pthread_create(&group->thread, NULL, capture_frames, group) != 0) {
        free_inputs(group);
        return false;
    }
    return true;
}

static void camera_step(camera_run *run, kod_detector *detector, detector_job *job,
                        knvr_custom *custom, knvr_store *store,
                        const knvr_run_options *options, bool *offered)
{
    motion_frame sample = {0};

    archive_step(run);
    float audio = listen(run, store, options->verbose);
    clips_step(run, store, options->verbose, false);
    if (run->watch == NULL) return;
    if (run->input) {
        take_input(run->input, &sample, audio);
    } else {
        capture_frame(run, &sample);
        sample.at = sample.first = (int64_t)time(NULL);
        write_pulse(run, store, sample.at, sample.motion, audio, sample.regions);
    }
    const uint8_t *frame = sample.pixels;
    if (!frame) {
        expire_event(run, store, (int64_t)time(NULL), options->verbose);
        return;
    }
    const knvr_box *boxes = sample.boxes;
    const size_t count = sample.count;
    const int64_t now = sample.at;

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
            if (event_write(run, store, knvr_store_event_open_policy(store, &run->policy, KNVR_TRIGGER_MOTION,
                                      sample.first, &run->event_id))) {
                run->event_started = sample.first;
                run->still_saved = false;
                run->snapshot_score = 0.0;
                if (options->verbose) {
                    (void)printf("  %s: event %lld opened\n", run->name,
                                 (long long)run->event_id);
                }
            }
        } else {
            (void)event_write(run, store, knvr_store_event_touch(store, run->event_id));
        }
        if (run->policy.record == KNVR_RECORD_STILLS) {
            save_images(store, run, run->event_id, frame, NULL, 0, now);
        }
        /* A sound or custom finding may be newer than this captured frame. */
        if (now > (int64_t)run->last_motion) run->last_motion = (time_t)now;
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
        if (run->event_id != 0 && offered != NULL && !*offered) {
            *offered = offer_detections(run, detector, job, frame, boxes, count, now);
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
    } else {
        expire_event(run, store, now, options->verbose);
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
            if (!event_write(run, where->store, knvr_store_event_open_policy(where->store, &run->policy,
                                       KNVR_TRIGGER_DETECTOR, finding->at,
                                       &run->event_id))) {
                return;
            }
            run->event_started = finding->at;
            run->still_saved = false;
            run->snapshot_score = 0.0;
            if (where->verbose) {
                (void)printf("  %s: event %lld opened by %s\n", run->name,
                             (long long)run->event_id, finding->detector);
            }
        } else {
            (void)event_write(run, where->store, knvr_store_event_touch(where->store, run->event_id));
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

/* Keep both tiers on the certificate-checked client path if either uses TLS. */
static bool relay_camera(const camera_run *r)
{
    return (is_rtsp(r->url) || is_rtsp(r->record_url)) &&
           strncmp(r->url, "rtsps://", 8) != 0 && strncmp(r->record_url, "rtsps://", 8) != 0;
}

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
        if (!relay_camera(r)) continue;
        needed = r->policy.sound_events && is_rtsp(r->record_url);
        for (size_t j = 0; j < i && !needed; j++) {
            const camera_run *other = &runs[j];
            if (!relay_camera(other)) continue;
            needed = shares_rtsp_input(other, r->url) ||
                     shares_rtsp_input(other, r->record_url);
        }
    }
    if (!needed) return true;
    if (!knvr_relay_open(relay, public ? settings : "-")) return false;
    for (size_t i = 0; i < count; i++) {
        camera_run *r = &runs[i];
        char sub[KNVR_NAME_MAX + 5];
        if (!relay_camera(r)) continue;
        snprintf(sub, sizeof(sub), "%s/sub", r->name);
        if (is_rtsp(r->record_url) && !knvr_relay_path(relay, r->name, r->record_url))
            return false;
        if (is_rtsp(r->url) && !knvr_relay_path(relay, sub, r->url)) return false;
    }
    if (!knvr_relay_ready(relay)) return false;
    /* One answer per registered camera, in registration order. Keep all
     * original URLs until the worker has completed the handshake. */
    for (size_t i = 0; i < count; i++) {
        camera_run *r = &runs[i];
        char ready;
        if (!relay_camera(r)) continue;
        if (read(relay->fd, &ready, 1) != 1 || (ready != '1' && ready != '0'))
            return false;
        r->relay_source_ready = ready == '1';
        if (!r->relay_source_ready)
            fprintf(stderr, "kilix-nvr: %s: reading directly; relay source unavailable\n", r->name);
    }
    for (size_t i = 0; i < count; i++) {
        camera_run *r = &runs[i];
        if (!r->relay_source_ready) continue;
        bool same = strcmp(r->url, r->record_url) == 0;
        if (is_rtsp(r->url))
            snprintf(r->url, sizeof(r->url), "%s/%s%s", relay->base, r->name,
                     same ? "" : "/sub");
        if (is_rtsp(r->record_url))
            snprintf(r->record_url, sizeof(r->record_url), "%s/%s", relay->base, r->name);
    }
    return true;
}

static bool open_shared_detector(kod_detector **detector)
{
    kod_options options;
    char log[KNVR_PATH_MAX];

    kod_options_init(&options);
    options.size = CROP_SIZE;
    if (knvr_paths_state_file(log, sizeof(log), "detect.log")) options.log_path = log;
    return kod_open(detector, &options);
}

static int64_t detector_retry(int *delay)
{
    *delay = *delay == 0 ? 1 : (*delay < 30 ? *delay * 2 : 60);
    return monotonic_ms() + *delay * 1000;
}

static knvr_camera *load_run_policies(knvr_config *config, const knvr_run_options *options,
                                      size_t *count)
{
    knvr_camera *policies = NULL;
    size_t capacity = 0;
    if (options->cameras != NULL) {
        policies = calloc(options->count, sizeof(*policies));
        if (policies == NULL) return NULL;
        for (size_t i = 0; i < options->count; i++) {
            bool duplicate = false;
            for (size_t j = 0; j < *count; j++)
                if (strcmp(options->cameras[i], policies[j].name) == 0) duplicate = true;
            if (duplicate) continue;
            if (!knvr_config_get(config, options->cameras[i], &policies[*count])) {
                (void)fprintf(stderr, "kilix-nvr: no policy for requested camera '%s'\n",
                              options->cameras[i]);
                free(policies);
                return NULL;
            }
            (*count)++;
        }
        return policies;
    }
    for (;;) {
        if (!knvr_config_list(config, policies, capacity, count)) break;
        if (policies != NULL && *count <= capacity) return policies;
        free(policies);
        capacity = *count > 0 ? *count : 1;
        policies = calloc(capacity, sizeof(*policies));
        if (policies == NULL) return NULL;
    }
    free(policies);
    return NULL;
}

static int run_cameras(knvr_config *config, const knvr_run_options *options)
{
    knvr_run_options defaults;
    knvr_camera *cameras;
    camera_run *runs;
    knvr_store *store = NULL;
    kod_detector *detector = NULL;
    knvr_custom *custom = NULL;
    /* The camera whose crops are with the model, and where the next
     * offer starts looking. */
    camera_run *waiting = NULL;
    detector_job job = {0};
    image_writer images = {0};
    pulse_writer pulses = {0};
    capture_group capture = {0};
    size_t turn = 0u;
    knvr_relay relay = {.fd = -1};
    int result = 0;
    size_t prepared = 0;
    size_t configured = 0u;
    size_t started = 0u;
    size_t count = 0u;
    time_t deadline;

    if (config == NULL) {
        return 1;
    }
    if (options == NULL) {
        knvr_run_options_init(&defaults);
        options = &defaults;
    }
    cameras = load_run_policies(config, options, &configured);
    if (cameras == NULL) {
        (void)fprintf(stderr, "kilix-nvr: cannot list cameras\n");
        return 1;
    }
    if (configured == 0u) {
        free(cameras);
        (void)fprintf(stderr,
                      "kilix-nvr: no cameras configured; add one with "
                      "`kilix-nvr add <name>`\n");
        return 1;
    }
    if (!knvr_store_open(&store, NULL)) {
        free(cameras);
        (void)fprintf(stderr, "kilix-nvr: cannot open the event store\n");
        return 1;
    }
    runs = calloc(configured, sizeof(*runs));
    if (runs == NULL) {
        free(cameras);
        knvr_store_close(store);
        return 1;
    }

    for (size_t i = 0u; i < configured; i++) {
        if (stop_requested) break;
        if (camera_prepare(&runs[prepared], store, &cameras[i])) {
            runs[prepared].relay = &relay;
            prepared++;
        } else {
            /* Not claimed or not found: kept, unprepared, for a retry. */
            runs[prepared].policy = cameras[i];
            (void)snprintf(runs[prepared].name, sizeof(runs[prepared].name), "%.*s",
                           (int)sizeof(runs[prepared].name) - 1, cameras[i].name);
            runs[prepared].lock_fd = -1;
            prepared++;
        }
    }
    if (!stop_requested && !prepare_relay(&relay, runs, prepared)) {
        /* Recording matters more than sharing: without the relay each
         * camera is read directly, as it was before there was one. */
        (void)fprintf(stderr, "kilix-nvr: cannot start the stream relay; reading cameras directly\n");
        knvr_relay_close(&relay);
        for (size_t i = 0u; i < prepared; i++) runs[i].relay = NULL;
    }
    for (size_t i = 0u; i < prepared; i++) {
        if (stop_requested) break;
        if (runs[count].prepared && camera_start(&runs[count], options)) {
            (void)printf("%s at %dx%d%s%s%s%s%s\n", runs[count].name,
                         knvr_watch_width(runs[count].watch),
                         knvr_watch_height(runs[count].watch),
                         runs[count].options.mask_path != NULL ? " masked" : "",
                         knvr_object_masks_count(runs[count].object_masks) > 0u
                             ? " object-masked" : "",
                         runs[count].zones != NULL ? " zoned" : "",
                         runs[count].detects
                             ? " detecting"
                             : (runs[count].on_view ? " detecting on view"
                                                    : ""),
                         runs[count].ring != NULL ? " published" : "");
            started++;
        } else {
            runs[count].start_delay = 1;
            runs[count].start_retry_ms = monotonic_ms() + 1000;
        }
        count++;
    }
    free(cameras);
    if (started == 0u) {
        if (!stop_requested) (void)fprintf(stderr, "kilix-nvr: no camera could be started\n");
        knvr_relay_close(&relay);
        free(runs);
        knvr_store_close(store);
        return stop_requested ? 0 : 1;
    }
    /*
     * One detector for every camera, opened only if some camera wants it.
     *
     * Cameras take turns rather than run at once, which is the honest
     * arrangement: inference is serial on this hardware whatever the
     * caller pretends, and queueing for one process is how that shows up
     * as latency instead of as six processes fighting over eight cores.
     */
    bool wants_detector = false;
    int detector_delay = 0;
    int64_t detector_retry_ms = 0;
    for (size_t i = 0; i < count; i++) {
        if (runs[i].policy.motion && runs[i].policy.detect != KNVR_DETECT_OFF) wants_detector = true;
    }

    if (!stop_requested) {
        const char **names = calloc(count, sizeof(*names));
        char custom_log[KNVR_PATH_MAX];
        const bool logged = knvr_paths_state_file(custom_log,
                                                  sizeof(custom_log),
                                                  "detect-custom.log");

        for (size_t i = 0u; names != NULL && i < count; i++) {
            names[i] = runs[i].name;
        }
        if (names == NULL || !knvr_custom_open(&custom, config, names, count, CROP_SIZE,
                              logged ? custom_log : NULL)) {
            (void)fprintf(stderr, "kilix-nvr: cannot read custom detectors\n");
            custom = NULL;
        } else if (custom != NULL) {
            (void)printf("custom detectors: %zu\n", knvr_custom_count(custom));
        }
        free(names);
    }

    if (!start_pulses(&pulses, store, NULL)) {
        (void)fprintf(stderr, "kilix-nvr: recording activity on the camera thread\n");
    } else if (!start_capture(&capture, runs, count, &pulses)) {
        (void)fprintf(stderr, "kilix-nvr: using synchronous capture\n");
    }
    deadline = options->seconds > 0 ? time(NULL) + options->seconds : 0;
    while (!stop_requested) {
        struct timespec pause = {0, 20 * 1000 * 1000};
        if (wants_detector && detector == NULL && monotonic_ms() >= detector_retry_ms) {
            if (!open_shared_detector(&detector)) {
                if (detector_delay == 0)
                    (void)fprintf(stderr, "kilix-nvr: detector unavailable; retrying\n");
                detector_retry_ms = detector_retry(&detector_delay);
            }
        }
        bool offered = detector == NULL || job.active;

        images_step(&images, store, false);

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
        if (job.active && atomic_load(&job.finished)) {
            (void)pthread_join(job.thread, NULL);
            job.active = false;
            if (!job.ok) {
                const char *reason = kod_error(detector);
                (void)fprintf(stderr, "kilix-nvr: %s: %s; retrying detector\n",
                              waiting->name, reason != NULL ? reason : "inference failed");
                kod_close(detector);
                detector = NULL;
                detector_retry_ms = detector_retry(&detector_delay);
            } else {
                detector_delay = 0;
                apply_detections(waiting, store, job.boxes, job.count,
                                 waiting->offered_at, options->verbose);
            }
            waiting = NULL;
            offered = detector == NULL;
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
        const size_t first = turn;
        for (size_t n = 0u; n < count; n++) {
            const size_t i = (first + n) % count;
            bool took = offered;

            if (runs[i].watch == NULL) {
                const knvr_camera policy = runs[i].policy;
                const int delay = runs[i].start_delay < 30 ? runs[i].start_delay * 2 : 60;

                if (monotonic_ms() < runs[i].start_retry_ms) {
                    continue;
                }
                if ((!runs[i].prepared && !camera_prepare(&runs[i], store, &policy)) ||
                    !camera_start(&runs[i], options)) {
                    runs[i].start_delay = delay;
                    runs[i].start_retry_ms = monotonic_ms() + delay * 1000;
                    continue;
                }
                (void)fprintf(stderr, "kilix-nvr: %s: camera started on retry\n", runs[i].name);
            }
            if (capture.inputs && !runs[i].input && !attach_input(&capture, &runs[i])) {
                stop_capture(&capture);
                (void)fprintf(stderr, "kilix-nvr: using synchronous capture\n");
            }
            runs[i].images = &images;
            camera_step(&runs[i], detector, &job, custom, store, options, &took);
            if (took && !offered) {
                offered = true;
                waiting = &runs[i];
                turn = (i + 1u) % count;
            }
        }
        if (!capture.inputs) flush_pulses(runs, count, &pulses);
        (void)nanosleep(&pause, NULL);
    }
    stop_capture(&capture);
    if (job.active) {
        /* Pipe reads and writes are cancellation points. Reclaim the worker
         * before closing its provider or freeing the camera's frame. */
        (void)pthread_cancel(job.thread);
        (void)pthread_join(job.thread, NULL);
    }

    while (images.count) images_step(&images, store, true);

    /* The seconds still open, with anything the last pass staged. */
    for (size_t i = 0u; i < count; i++) {
        if (runs[i].watch != NULL && runs[i].second != 0) {
            stage_pulse(&runs[i], store);
        }
    }
    flush_pulses(runs, count, &pulses);
    stop_pulses(&pulses);
    for (size_t i = 0u; i < count; i++) {
        knvr_watch_stats stats;

        if (runs[i].watch == NULL) continue;
        if (runs[i].event_id != 0) {
            const int64_t ended = (int64_t)time(NULL);
            if (event_write(&runs[i], store, knvr_store_event_close(store, runs[i].event_id, ended)))
                enqueue_clip(&runs[i], store, ended);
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
        /* Stop the segmenter before cutting the final, unrotated segment. */
        knvr_watch_stop(runs[i].watch);
        runs[i].watch = NULL;
        while (runs[i].clipper > 0 || runs[i].clip_queued > 0) {
            clips_step(&runs[i], store, options->verbose, true);
            if (runs[i].clipper > 0)
                (void)nanosleep(&(struct timespec){0, 20000000}, NULL);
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

int knvr_run(knvr_config *config, const knvr_run_options *options)
{
    struct sigaction action = {0}, old_int, old_term;
    action.sa_handler = on_signal;
    sigemptyset(&action.sa_mask);
    stop_requested = 0;
    if (sigaction(SIGINT, &action, &old_int) != 0) return 1;
    if (sigaction(SIGTERM, &action, &old_term) != 0) {
        (void)sigaction(SIGINT, &old_int, NULL);
        return 1;
    }
    int result = run_cameras(config, options);
    (void)sigaction(SIGTERM, &old_term, NULL);
    (void)sigaction(SIGINT, &old_int, NULL);
    return result;
}

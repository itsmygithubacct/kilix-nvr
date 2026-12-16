/*
 * kilix-nvr — a terminal-native network video recorder.
 *
 * What a camera does is its configuration, not an invocation: there is no
 * `record` command and no `detect` command.  `add` onboards one with continuous recording
 * and motion, `set` changes its policy, `cameras` says what each is doing,
 * and `run` honours it.
 */

#include "knvr_clip.h"
#include "knvr_clip_worker.h"
#include "knvr_config.h"
#include "knvr_custom.h"
#include "knvr_detect.h"
#include "knvr_paths.h"
#include "knvr_review.h"
#include "knvr_run.h"
#include "knvr_service.h"
#include "knvr_view.h"
#include "kilix_sound_detect.h"
#include "knvr_track.h"
#include "knvr_zone.h"
#include "knvr_object_mask.h"

#include "soft_raster.h"
#include "knvr_store.h"
#include "knvr_watch.h"

#include "kilix_rtsp.h"

#include <errno.h>
#include <png.h>
#include <stdint.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <dirent.h>
#include <unistd.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>

static bool decimal_argument(const char *text, int64_t min, int64_t max,
                             int64_t *out)
{
    char *end;
    if (*text < '0' || *text > '9') return false;
    errno = 0;
    long long value = strtoll(text, &end, 10);
    if (errno == ERANGE || *end != '\0' || value < min || value > max) return false;
    *out = value;
    return true;
}

static bool open_event_store(knvr_store **store)
{
    char error[256];
    if (knvr_store_open_report(store, NULL, error, sizeof(error))) return true;
    fprintf(stderr, "kilix-nvr: %s\n", error);
    return false;
}

static int usage(FILE *stream)
{
    (void)fprintf(
        stream,
        "usage: kilix-nvr <command> [options]\n"
        "\n"
        "  camera [tui|gui]        manage camera streams and recording policies\n"
        "  camera --help           list scriptable camera-management commands\n"
        "  timelapse [status|set|capture|play|export|install-timer]\n"
        "                          a still per camera each day (default 15:00), played back\n"
        "  export <name> --from T --until T [--speed N] [-o OUT.mp4]\n"
        "                          retained footage between two times as an MP4,\n"
        "                          sped up N times into a timelapse (e.g. 60)\n"
        "  web [user NAME|install-service]  open the authenticated browser interface\n"
        "  notify [check|install-service]  send events to hooks and MQTT\n"
        "                          (docs/integrations.md)\n");
    (void)fprintf(
        stream,
        "  display                 open the live camera wall and recording history in a Kilix tab\n"
        "  backup <new-dir>        copy the recorder home, event history included,\n"
        "                          safely while it records (cameras.conf excluded)\n"
        "  restore [--check] <dir> verify a backup, then put it back where it was taken\n"
        "  train [project]         label frames and train, review and install custom\n"
        "                          detector models (docs/custom-detectors.md)\n"
        "  add <name>              onboard a camera; records continuously with\n"
        "                          audio, kept 14 days, motion enabled\n"
        "  set <name> <k=v>...     change what it does\n"
        "  cameras                 what exists and what each one is doing\n"
        "  check <name> [--seconds N]\n"
        "                          verify fresh video without recording (default 10s)\n"
        "  remove <name>           forget a camera's policy\n"
        "  run [name...] [--seconds N] [--verbose] [--no-publish]\n"
        "                          record every camera at once until stopped,\n"
        "                          publishing frames for a viewer to attach\n"
        "  service [install|remove|status]\n"
        "                          run at login and keep running, with an\n"
        "                          hourly prune so retention actually runs\n"
        "  watch <name> [--seconds N] [--render OUT.ppm]\n"
        "                          one camera in the foreground, saying what\n"
        "                          it sees: the same recorder, out loud\n"
        "  events [--since SECONDS] [--camera NAME] [--min-score S] [--severity alert|detection]\n"
        "         [--zone NAME] [--reviewed|--unreviewed] [--before TIME,ID]\n"
        "                          what happened\n"
        "  reviewed [--clear] <event>...\n"
        "  reviewed --all [--camera NAME] [--severity alert|detection] [--since SECONDS]\n"
        "  reviewed [--clear] --finding <finding>\n"
        "                          mark review items seen (or new again)\n"
        );
    (void)fprintf(
        stream,
        "  objects <event>         the things it was, not the frames\n"
        "  zones <name>            a camera's zones and what they do\n"
        "  zone add <name> <zone> [inertia=N] [preclusive=yes] [loiter=S]\n"
        "           [required=yes] [polygon=x,y,x,y,...]\n"
        "                          polygon is Frigate's normalised notation\n"
        "  zone require <name> <zone> yes|no\n"
        "  zone polygon <name> <zone> x,y,x,y,...\n"
        "  zone remove <name> <zone>\n"
        "  mask-polygon <name> x,y,x,y,... [x,y,...]\n"
        "                          add polygons to the motion mask\n"
        "  object-mask <name> <label|all> x,y,... [x,y,...] | --clear\n"
        "  object-mask paint <name> <label|all>\n"
        "  object-masks <name>     where a class of object is ignored, apart\n"
        "                          from the motion mask\n"
        "  snapshots [name] [--limit N]\n"
        "                          each event's best detection, boxed\n"
        "  snapshot <event>        print that event's snapshot path\n"
        "  zone paint <name>       grab a frame and paint its zones\n");
    (void)fprintf(
        stream,
        "  view [name] [--replay]  watch the cameras: the picture, what the\n"
        "                          models make of it, and motion and sound\n"
        "                          drawn as waveforms under each one.  r on\n"
        "                          an event replays it; l returns to live\n"
        "  review                  browse events with the frame that caused\n"
        "                          them; up/down to select, q to quit\n"
        "  play <event>            print the footage covering an event\n"
        "  clip <event>            cut it out of the segments, no re-encode\n"
        "  reanalyze <event>       run the detector over its still again\n"
        "  detector add|set <name> <detector> [mode=live|motion|sweep]\n"
        "           [min_score=S] [interval=SECONDS] [repeat=SECONDS]\n"
        "           [labels=a,b,...]\n"
        "  detector remove <name> <detector>\n"
        "  detector list [name] [--tsv]\n"
        "                          custom detectors; docs/custom-detectors.md\n"
        "  findings [--camera NAME] [--detector D] [--limit N] [--tsv]\n"
        "                          what custom detectors saw, newest first\n"
        "  verdict <finding> agree|disagree|clear [--label CLASS]\n"
        "                          say whether a finding was right (and what\n"
        "                          it really was), for training the detector\n"
        "  retrain <detector>      ask the training machine to retrain now\n"
        "  label <name> <detector> <class> X,Y,W,H --frame WxH [--at T] < F.png\n"
        "                          a box a person drew on that frame: stored\n"
        "                          as a confirmed finding, for training\n"
        "  sweep [name] [--budget SECONDS] [--verbose]\n"
        "                          run sweep detectors over retained video\n"
        "  --selftest              check this build end to end\n");
    (void)fprintf(
        stream,
        "  prune [--dry-run] [--cap-mb N] [--set-cap-mb N|off]\n"
        "                          apply retention: per-camera days, then\n"
        "                          the saved size cap (or N, this run only)\n"
        "                          over events and continuous segments\n"
        "\n"
        "Capabilities: record=off|stills|clips|continuous|motion, retain_mode=all|motion|active_objects,\n"
        "detect=off|always|on-view, motion=on|off, audio=on|off,\n"
        "sound_events=on|off, strict_decode=on|off, retain_days=N (default 14), snapshot_days=N\n"
        "(default 30), video_days=N (clips mode: keep the full video N days,\n"
        "default 0 = pre-roll only), "
        "min_score=0..1 (default 0.5), threshold=0..1 (default\n"
        "0.7), objects=person,dog,...,\n"
        "car_repeat_seconds=0..3600 (0 = off),\n"
        "mask=PATH, zones=PATH, alert_labels=person,car, alert_zones=, detection_labels=,\n"
        "sound_labels=dog,glass,... (default all), sound_thresholds=dog:0.65,glass:0.3,...\n"
        "\n"
        "Cameras and their URLs come from kilix-rtsp's cameras.conf; this\n"
        "stores only what to do with them.  Data lives under\n"
        "~/.local/gpu_terminal/kilix-nvr, overridable with KILIX_NVR_HOME.\n");
    return 2;
}

/* Whether kilix-rtsp knows this name, so `add` can say when a policy would
 * refer to a camera that does not exist.  Advisory: the config file may
 * legitimately not be readable yet. */
static bool rtsp_knows(const char *name, bool *checked)
{
    krtsp_config *config = NULL;
    char directory[1024];
    char path[1088];
    char error[256];
    bool known = false;

    *checked = false;
    if (!krtsp_paths_dir("config", directory, sizeof(directory))) {
        return false;
    }
    if (snprintf(path, sizeof(path), "%s/cameras.conf", directory) < 0) {
        return false;
    }
    if (!krtsp_config_load(&config, path, error, sizeof(error))) {
        return false;
    }
    *checked = true;
    for (size_t i = 0u; i < krtsp_config_camera_count(config); i++) {
        const krtsp_camera *camera = krtsp_config_camera_at(config, i);

        if (camera != NULL && strcmp(camera->name, name) == 0) {
            known = true;
            break;
        }
    }
    krtsp_config_free(config);
    return known;
}

static volatile sig_atomic_t check_interrupted;

static void check_signal(int signal_number)
{
    check_interrupted = signal_number;
}

static int command_check(int argc, char **argv)
{
    krtsp_config *cameras = NULL;
    krtsp_source *source = NULL;
    krtsp_source_options options;
    krtsp_source_stats stats = {0};
    const krtsp_camera *camera;
    const char *url;
    char error[256];
    long seconds = 10;
    struct timespec started, now;
    struct sigaction action = {0}, old_int, old_term;
    bool fresh = false;
    bool refused = false;
    char tls_error[320];

    if (argc != 1 && argc != 3) {
        return usage(stderr);
    }
    if (argc == 3) {
        char *end;
        errno = 0;
        seconds = strtol(argv[2], &end, 10);
        if (strcmp(argv[1], "--seconds") != 0 || errno != 0 ||
            argv[2][0] < '0' || argv[2][0] > '9' || *end != '\0' || seconds < 1 || seconds > 60) {
            (void)fprintf(stderr, "kilix-nvr: check --seconds must be an integer from 1 to 60\n");
            return 2;
        }
    }
    if (!krtsp_config_load(&cameras, NULL, error, sizeof(error))) {
        (void)fprintf(stderr, "kilix-nvr: camera configuration: %s\n", error);
        return 1;
    }
    camera = krtsp_config_find(cameras, argv[0]);
    url = camera != NULL ? krtsp_camera_url(camera, KRTSP_TIER_SUB) : NULL;
    if (url == NULL) {
        (void)fprintf(stderr, "kilix-nvr: camera name is absent from cameras.conf\n");
        krtsp_config_free(cameras);
        return 1;
    }
    krtsp_source_options_init(&options);
    options.width = 320;
    options.height = 180;
    options.fps_cap = 5;
    options.roles = KRTSP_ROLE_DECODE;
    /* No recorder, detector, event store or diagnostic URL log. A separate
     * short session makes this useful even when the resident recorder failed. */
    check_interrupted = 0;
    action.sa_handler = check_signal;
    sigemptyset(&action.sa_mask);
    if (sigaction(SIGINT, &action, &old_int) != 0) {
        krtsp_config_free(cameras);
        return 1;
    }
    if (sigaction(SIGTERM, &action, &old_term) != 0) {
        (void)sigaction(SIGINT, &old_int, NULL);
        krtsp_config_free(cameras);
        return 1;
    }
    (void)clock_gettime(CLOCK_MONOTONIC, &started);
    if (krtsp_source_start(&source, url, &options)) {
        do {
            int age = 0;
            const uint8_t *frame = krtsp_source_borrow(source, &age);
            krtsp_source_get_stats(source, &stats);
            fresh = frame != NULL && age >= 0 && age < 1000 && stats.frames >= 3;
            if (frame != NULL) {
                krtsp_source_release(source);
            }
            if (fresh || check_interrupted) {
                break;
            }
            (void)nanosleep(&(struct timespec){0, 50000000}, NULL);
            (void)clock_gettime(CLOCK_MONOTONIC, &now);
        } while ((double)(now.tv_sec - started.tv_sec) +
                 (double)(now.tv_nsec - started.tv_nsec) / 1e9 < (double)seconds);
        refused = !fresh && krtsp_source_tls_error(source, tls_error,
                                                   sizeof(tls_error));
    }
    krtsp_source_stop(source);
    (void)sigaction(SIGINT, &old_int, NULL);
    (void)sigaction(SIGTERM, &old_term, NULL);
    krtsp_config_free(cameras);
    if (check_interrupted) {
        return 128 + check_interrupted;
    }
    if (refused) {
        /* The certificate, not the network: say which and why. */
        (void)fprintf(stderr, "kilix-nvr: %s\n"
                      "kilix-nvr: set tls_ca, tls_pin or tls = insecure for "
                      "this camera in cameras.conf (docs/configuration.md)\n",
                      tls_error);
        return 1;
    }
    if (!fresh) {
        (void)fprintf(stderr, "kilix-nvr: no fresh video within %ld seconds; "
                      "check the configured address, LAN route or tunnel, camera account and FFmpeg\n", seconds);
        return 1;
    }
    (void)printf("%s: fresh video received (%llu decoded frames); no recording started\n",
                 argv[0], (unsigned long long)stats.frames);
    return 0;
}

static int command_add(knvr_config *config, int argc, char **argv)
{
    bool checked = false;

    if (argc != 1) {
        return usage(stderr);
    }
    if (!knvr_config_add(config, argv[0])) {
        (void)fprintf(stderr, "kilix-nvr: %s\n",
                      knvr_config_error(config) != NULL
                          ? knvr_config_error(config)
                          : "cannot add that camera");
        return 1;
    }
    if (!rtsp_knows(argv[0], &checked) && checked) {
        /* Said, not refused: the policy is still valid and the URL can be
         * added afterwards.  Silence here would mean a camera that never
         * records and never explains why. */
        (void)fprintf(stderr,
                      "kilix-nvr: note: no camera named '%s' in "
                      "cameras.conf yet\n",
                      argv[0]);
    }
    (void)printf("%s added; recording continuously with motion, kept %d days\n", argv[0], KNVR_DEFAULT_RETAIN_DAYS);
    return 0;
}

static int command_set(knvr_config *config, int argc, char **argv)
{
    knvr_camera camera;

    if (argc < 2) {
        return usage(stderr);
    }
    if (!knvr_config_get(config, argv[0], &camera)) {
        (void)fprintf(stderr, "kilix-nvr: no camera named '%s'\n", argv[0]);
        return 1;
    }
    for (int i = 1; i < argc; i++) {
        const char *reason = NULL;

        if (!knvr_camera_set(&camera, argv[i], &reason)) {
            (void)fprintf(stderr, "kilix-nvr: invalid assignment: %s\n",
                          reason != NULL ? reason : "rejected");
            return 1;
        }
    }
    if (!knvr_config_put(config, &camera)) {
        (void)fprintf(stderr, "kilix-nvr: %s\n",
                      knvr_config_error(config) != NULL
                          ? knvr_config_error(config)
                          : "cannot save");
        return 1;
    }
    return 0;
}

static int command_cameras(knvr_config *config, bool settings)
{
    knvr_camera cameras[KNVR_CAMERA_MAX];
    size_t count = 0u;

    if (!knvr_config_list(config, cameras, KNVR_CAMERA_MAX, &count)) {
        (void)fprintf(stderr, "kilix-nvr: cannot list cameras\n");
        return 1;
    }
    if (settings) {
        for (size_t i = 0; i < count && i < KNVR_CAMERA_MAX; i++) {
            const knvr_camera *c = &cameras[i];
            printf("%s\t%s\t%s\t%s\t%s\t%s\t%d\t%d\t%.2f\t%.2f\t%s\t%d\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%d\n", c->name,
                   knvr_record_mode_name(c->record), knvr_detect_policy_name(c->detect),
                   c->motion ? "on" : "off", c->audio ? "on" : "off",
                   c->sound_events ? "on" : "off", c->retain_days,
                   c->snapshot_days, c->min_score, c->threshold, c->objects,
                   c->video_days, c->retain_mode, c->alert_labels, c->alert_zones, c->detection_labels,
                   c->sound_labels, c->sound_thresholds, c->strict_decode ? "on" : "off",
                   c->car_repeat_seconds);
        }
        return count <= KNVR_CAMERA_MAX ? 0 : 1;
    }
    if (count == 0u) {
        (void)printf("no cameras yet; add one with `kilix-nvr add <name>`\n");
        return 0;
    }
    (void)printf("%-16s %-11s %-8s %-7s %-6s %-7s %-6s %-6s %-6s %-14s %s\n",
                 "CAMERA", "RECORD", "DETECT", "MOTION", "AUDIO", "RETAIN",
                 "VIDEO", "SNAPS", "SCORE", "RETAIN_MODE", "OBJECTS");
    for (size_t i = 0u; i < count && i < KNVR_CAMERA_MAX; i++) {
        const knvr_camera *camera = &cameras[i];
        char retain[16];

        if (camera->retain_days > 0) {
            (void)snprintf(retain, sizeof(retain), "%dd",
                           camera->retain_days);
        } else {
            (void)snprintf(retain, sizeof(retain), "-");
        }
        {
            char snaps[16];
            char video[16];

            /* Full video: continuous keeps it for RETAIN; clips keeps it
             * for video_days, or only the pre-roll buffer. */
            if (camera->record == KNVR_RECORD_CONTINUOUS || camera->record == KNVR_RECORD_MOTION) {
                (void)snprintf(video, sizeof(video), "%s", retain);
            } else if (camera->record == KNVR_RECORD_CLIPS &&
                       camera->video_days > 0) {
                (void)snprintf(video, sizeof(video), "%dd",
                               camera->video_days);
            } else {
                (void)snprintf(video, sizeof(video), "-");
            }

            if (camera->snapshot_days > 0) {
                (void)snprintf(snaps, sizeof(snaps), "%dd",
                               camera->snapshot_days);
            } else {
                (void)snprintf(snaps, sizeof(snaps), "-");
            }
            (void)printf("%-16s %-11s %-8s %-7s %-6s %-7s %-6s %-6s %-6.2f %-14s %s",
                         camera->name, knvr_record_mode_name(camera->record),
                         knvr_detect_policy_name(camera->detect),
                         (camera->motion || camera->record == KNVR_RECORD_MOTION) ? "on" : "off",
                         camera->audio ? "on" : "off", retain, video, snaps,
                         camera->min_score, knvr_camera_retain_mode(camera),
                         camera->objects[0] != '\0' ? camera->objects : "all");
        }
        /* The one place on-view blindness is reported.  A warning on every
         * frame would train people to ignore it. */
        if (knvr_camera_is_blind(camera, false)) {
            (void)printf("   (not watching: detects only while viewed)");
        }
        (void)printf("\n");
    }
    if (count > KNVR_CAMERA_MAX) {
        (void)printf("... and %zu more\n", count - KNVR_CAMERA_MAX);
    }
    return 0;
}

#define QUIET_SECONDS 5

#define TEST(name, condition)                                                 \
    do {                                                                      \
        const bool passed = (condition);                                      \
        (void)printf("%s %s\n", passed ? "ok" : "not ok", (name));            \
        if (!passed) {                                                        \
            return 1;                                                         \
        }                                                                     \
    } while (false)

/*
 * A smoke test of this binary against a throwaway store, so it can be run
 * on a machine that has the program installed but not this source tree.
 */
static int selftest(void)
{
    knvr_config *config = NULL;
    knvr_camera camera;
    const char *reason = NULL;
    char path[KNVR_PATH_MAX];

    TEST("a state path resolves", knvr_paths_state_file(path, sizeof(path),
                                                        "selftest.db"));
    (void)remove(path);
    TEST("the policy store opens", knvr_config_open(&config, path));
    TEST("a camera can be added", knvr_config_add(config, "selftest-cam"));
    TEST("adding it twice is refused",
         !knvr_config_add(config, "selftest-cam"));
    TEST("a name with a slash is refused",
         !knvr_config_add(config, "../escape"));

    TEST("it reads back", knvr_config_get(config, "selftest-cam", &camera));
    TEST("recording continuously with motion and audio, everything else off",
         camera.record == KNVR_RECORD_CONTINUOUS &&
             camera.detect == KNVR_DETECT_OFF && camera.motion &&
             camera.audio && !camera.sound_events &&
             camera.retain_days == KNVR_DEFAULT_RETAIN_DAYS);

    TEST("capabilities parse",
         knvr_camera_set(&camera, "record=continuous", &reason) &&
             knvr_camera_set(&camera, "detect=on-view", &reason) &&
             knvr_camera_set(&camera, "motion=on", &reason) &&
             knvr_camera_set(&camera, "retain_days=14", &reason));
    TEST("nonsense is refused",
         !knvr_camera_set(&camera, "record=sometimes", &reason) &&
             !knvr_camera_set(&camera, "retain_days=-1", &reason) &&
             !knvr_camera_set(&camera, "nosuchkey=1", &reason) &&
             !knvr_camera_set(&camera, "novalue", &reason));
    TEST("and says why", reason != NULL);

    TEST("it saves", knvr_config_put(config, &camera));
    (void)memset(&camera, 0, sizeof(camera));
    TEST("and survives a reopen", knvr_config_get(config, "selftest-cam",
                                                  &camera));
    TEST("with what was set",
         camera.record == KNVR_RECORD_CONTINUOUS &&
             camera.detect == KNVR_DETECT_ON_VIEW && camera.motion &&
             camera.retain_days == 14);
    TEST("on-view reports blindness when nobody is watching",
         knvr_camera_is_blind(&camera, false) &&
             !knvr_camera_is_blind(&camera, true));

    TEST("it can be removed", knvr_config_remove(config, "selftest-cam"));
    TEST("and is gone", !knvr_config_get(config, "selftest-cam", &camera));
    knvr_config_close(config);
    (void)remove(path);

    /* Tracking: the property everything downstream rests on is that the
     * same thing keeps one id. */
    {
        knvr_tracker *tracker = NULL;
        knvr_detection_box seen;
        int64_t first;

        (void)memset(&seen, 0, sizeof(seen));
        seen.class_id = 0;
        seen.score = 0.9f;
        seen.x = 100; seen.y = 100; seen.w = 40; seen.h = 80;
        TEST("a tracker starts", knvr_tracker_create(&tracker, NULL));
        TEST("it takes a detection",
             knvr_tracker_update(tracker, &seen, 1u, 1000));
        first = knvr_tracker_assigned(tracker, 0u);
        seen.x = 112;
        TEST("and the same object keeps its id",
             knvr_tracker_update(tracker, &seen, 1u, 1300) &&
                 knvr_tracker_assigned(tracker, 0u) == first);
        seen.x = 460;
        seen.y = 300;
        TEST("while something elsewhere is a new one",
             knvr_tracker_update(tracker, &seen, 1u, 1600) &&
                 knvr_tracker_assigned(tracker, 0u) != first);
        knvr_tracker_free(tracker);
    }

    /* Zones: define, read back, and remove. */
    {
        knvr_zones *zones = NULL;
        const char *why = NULL;
        uint8_t region = 0u;
        char map[KNVR_PATH_MAX];

        TEST("a zone map path resolves",
             knvr_paths_state_file(map, sizeof(map), "selftest-zones.png"));
        (void)remove(map);
        TEST("a zone can be defined",
             knvr_zones_define(map, "selftest-zone", 640, 360, 2, true, 15,
                               &region, &why));
        TEST("with the first free region", region == 1u);
        TEST("the same name twice is refused",
             !knvr_zones_define(map, "selftest-zone", 0, 0, 1, false, 0,
                                &region, &why) && why != NULL);
        TEST("it reads back", knvr_zones_load(&zones, map, 640, 360));
        TEST("with its policy",
             knvr_zones_find(zones, "selftest-zone") != NULL &&
                 knvr_zones_find(zones, "selftest-zone")->inertia == 2 &&
                 knvr_zones_find(zones, "selftest-zone")->preclusive &&
                 knvr_zone_is_preclusive(zones, 1u));
        knvr_zones_free(zones);
        TEST("and can be removed",
             knvr_zones_undefine(map, "selftest-zone", &why));
        TEST("only once",
             !knvr_zones_undefine(map, "selftest-zone", &why));
        (void)remove(map);
    }

    (void)printf("selftest passed\n");
    return 0;
}

static int command_watch(knvr_config *config, int argc, char **argv);
static int command_run(knvr_config *config, int argc, char **argv);
static int command_events(int argc, char **argv);
static int command_prune(knvr_config *config, int argc, char **argv);
static int command_play(int argc, char **argv);
static int command_clip(int argc, char **argv);
static int command_reanalyze(int argc, char **argv);
static int command_objects(int argc, char **argv);
static bool grab_frame(const char *, const char *, int *, int *);
static int command_zones(knvr_config *config, int argc, char **argv);
static int command_zone(knvr_config *config, int argc, char **argv);
static int command_mask_polygon(knvr_config *config, int argc, char **argv);
static int command_object_mask(knvr_config *config, int argc, char **argv);
static int command_object_masks(knvr_config *config, int argc, char **argv);
static int command_snapshots(int argc, char **argv);
static int command_detector(knvr_config *config, int argc, char **argv);
static int command_findings(int argc, char **argv);
static int command_verdict(int argc, char **argv);
static int command_reviewed(int argc, char **argv);
static int command_retrain(int argc, char **argv);
static int command_label(knvr_config *config, int argc, char **argv);
static int command_sweep(knvr_config *config, int argc, char **argv);

#define ZONE_POLYGON_MAX 64
#define KNVR_MOTION_WIDTH 640
#define KNVR_MOTION_HEIGHT 360
static float polygon_xy[ZONE_POLYGON_MAX * 2];

int main(int argc, char **argv)
{
    knvr_config *config = NULL;
    const char *command;
    int status;

    if (argc < 2) {
        return usage(stderr);
    }
    command = argv[1];
    if (strcmp(command, "--clip-worker") == 0)
        return knvr_clip_worker(argc, argv);
#ifdef __linux__
    knvr_clip_worker_setup("/proc/self/exe", 60);
#endif
    if (strcmp(command, "validate-streams") == 0 && argc == 3) {
        krtsp_config *sources = NULL;
        char problem[256];
        if (!krtsp_config_load(&sources, argv[2], problem, sizeof(problem))) {
            fputs("Camera definitions failed kilix-rtsp validation.\n", stderr);
            return 1;
        }
        krtsp_config_free(sources);
        return 0;
    }
    if (strcmp(command, "relay-worker") == 0 || strcmp(command, "web") == 0 ||
        strcmp(command, "notify") == 0 || strcmp(command, "display") == 0 || strcmp(command, "camera") == 0 ||
        strcmp(command, "train") == 0 || strcmp(command, "timelapse") == 0 ||
        strcmp(command, "backup") == 0 || strcmp(command, "restore") == 0 ||
        strcmp(command, "export") == 0) {
        char binary[KNVR_PATH_MAX], script[KNVR_PATH_MAX];
        ssize_t n = readlink("/proc/self/exe", binary, sizeof(binary) - 1);
        if (n <= 0 || (size_t)n >= sizeof(binary) - 1) return 1;
        binary[n] = 0;
        char *slash = strrchr(binary, '/');
        if (!slash) return 1;
        if (setenv("KILIX_NVR_EXECUTABLE", binary, 1) != 0) return 1;
        /* One module serves both directions; it learns which from here,
         * since argv[1] becomes the script path. */
        if (setenv("KILIX_NVR_COMMAND", command, 1) != 0) return 1;
        /* The wall decodes pictures on a dozen threads; glibc gives each
         * its own arena and keeps freed pictures in all of them, which held
         * ~400 MB on a wall that needs well under half of that. Two arenas
         * cost nothing measurable here. An explicit setting still wins. */
        (void)setenv("MALLOC_ARENA_MAX", "2", 0);
        *slash = 0;
        const char *module = strcmp(command, "relay-worker") == 0 ? "relay.py"
                             : strcmp(command, "camera") == 0  ? "manage.py"
                             : strcmp(command, "train") == 0 ? "train_ui.py"
                             : strcmp(command, "web") == 0 ? "web.py"
                             : strcmp(command, "notify") == 0 ? "notify.py"
                             : strcmp(command, "timelapse") == 0 ? "timelapse.py"
                             : strcmp(command, "backup") == 0 ||
                                       strcmp(command, "restore") == 0 ? "backup.py"
                             : strcmp(command, "export") == 0 ? "fast_export.py"
                                                             : "display.py";
        const char *locations[] = {"display", ".", "../libexec/kilix-nvr"};
        for (size_t i = 0; i < sizeof(locations) / sizeof(locations[0]); i++) {
            int written = snprintf(script, sizeof(script), "%s/%s/%s", binary, locations[i], module);
            if (written < 0 || (size_t)written >= sizeof(script) || access(script, R_OK)) continue;
            argv[0] = "python3";
            argv[1] = script;
            execvp(argv[0], argv);
            perror("kilix-nvr display");
            return 1;
        }
        fprintf(stderr, "kilix-nvr: command module is missing; rebuild or reinstall\n");
        return 1;
    }
    if (strcmp(command, "--help") == 0 || strcmp(command, "-h") == 0 ||
        strcmp(command, "help") == 0) {
        (void)usage(stdout);
        return 0;
    }
    for (int i = 2; i < argc; i++) {
        if (strcmp(argv[i], "--help") == 0 || strcmp(argv[i], "-h") == 0) {
            (void)usage(stdout);
            return 0;
        }
    }
    if (strcmp(command, "--selftest") == 0) {
        return selftest();
    }
    if (strcmp(command, "detector") == 0 && argc == 4 &&
        strcmp(argv[2], "labels") == 0) {
        char labels[KNVR_DETECTOR_LABELS_MAX];
        knvr_custom_probe_labels(argv[3], labels, sizeof(labels));
        if (!labels[0]) return 1;
        for (char *c = labels; *c; c++) if (*c == ',') *c = '\n';
        puts(labels);
        return 0;
    }
    if (strcmp(command, "check") == 0) {
        return command_check(argc - 2, argv + 2);
    }
    if (strcmp(command, "service") == 0) return knvr_service(argc > 2 ? argv[2] : NULL);
    char open_error[256];
    if (!knvr_config_open_report(&config, NULL, open_error, sizeof(open_error))) {
        (void)fprintf(stderr, "kilix-nvr: %s\n", open_error);
        return 1;
    }
    if (strcmp(command, "add") == 0) {
        status = command_add(config, argc - 2, argv + 2);
    } else if (strcmp(command, "set") == 0) {
        if (!knvr_config_begin_edit(config)) {
            (void)fprintf(stderr, "kilix-nvr: %s\n", knvr_config_error(config));
            status = 1;
        } else {
            status = command_set(config, argc - 2, argv + 2);
            if (!knvr_config_finish_edit(config, status == 0) && status == 0) {
                (void)fprintf(stderr, "kilix-nvr: %s\n", knvr_config_error(config));
                status = 1;
            }
            if (status == 0) (void)printf("%s updated\n", argv[2]);
        }
    } else if (strcmp(command, "mask-frame") == 0 && argc == 4) {
        knvr_camera camera;
        int width, height;
        char directory[KNVR_PATH_MAX];
        status = 1;
        if (knvr_config_get(config, argv[2], &camera) &&
            knvr_paths_subdir(directory, sizeof(directory), "masks") &&
            grab_frame(argv[2], argv[3], &width, &height)) {
            (void)printf("%s\n%s\n", directory, camera.mask);
            status = 0;
        }
    } else if (strcmp(command, "cameras") == 0) {
        status = command_cameras(config, argc == 3 && strcmp(argv[2], "--settings") == 0);
    } else if (strcmp(command, "watch") == 0) {
        status = command_watch(config, argc - 2, argv + 2);
    } else if (strcmp(command, "run") == 0) {
        status = command_run(config, argc - 2, argv + 2);

    } else if (strcmp(command, "events") == 0) {
        status = command_events(argc - 2, argv + 2);
    } else if (strcmp(command, "reviewed") == 0) {
        status = command_reviewed(argc - 2, argv + 2);
    } else if (strcmp(command, "view") == 0) {
        knvr_store *store = NULL;
        knvr_view_options view_options;

        knvr_view_options_init(&view_options);
        for (int i = 2; i < argc; i++) {
            if (strcmp(argv[i], "--render") == 0 && i + 1 < argc) {
                view_options.render = argv[++i];
            } else if (strcmp(argv[i], "--seconds") == 0 && i + 1 < argc) {
                view_options.seconds = atoi(argv[++i]);
            } else if (strcmp(argv[i], "--no-detect") == 0) {
                view_options.detect = false;
            } else if (strcmp(argv[i], "--replay") == 0) {
                view_options.replay = true;
            } else if (argv[i][0] != '-') {
                view_options.camera = argv[i];
            } else {
                knvr_config_close(config);
                return usage(stderr);
            }
        }
        if (!open_event_store(&store)) {
            status = 1;
        } else {
            status = knvr_view(config, store, &view_options);
            knvr_store_close(store);
        }
    } else if (strcmp(command, "review") == 0) {
        knvr_store *store = NULL;

        if (!open_event_store(&store)) {
            status = 1;
        } else {
            status = knvr_review(store);
            knvr_store_close(store);
        }
    } else if (strcmp(command, "play") == 0) {
        status = command_play(argc - 2, argv + 2);
    } else if (strcmp(command, "clip") == 0) {
        status = command_clip(argc - 2, argv + 2);
    } else if (strcmp(command, "reanalyze") == 0) {
        status = command_reanalyze(argc - 2, argv + 2);
    } else if (strcmp(command, "objects") == 0) {
        status = command_objects(argc - 2, argv + 2);
    } else if (strcmp(command, "zones") == 0) {
        status = command_zones(config, argc - 2, argv + 2);
    } else if (strcmp(command, "object-mask") == 0) {
        status = command_object_mask(config, argc - 2, argv + 2);
    } else if (strcmp(command, "object-masks") == 0) {
        status = command_object_masks(config, argc - 2, argv + 2);
    } else if (strcmp(command, "mask-polygon") == 0) {
        status = command_mask_polygon(config, argc - 2, argv + 2);
    } else if (strcmp(command, "snapshots") == 0) {
        status = command_snapshots(argc - 2, argv + 2);
    } else if (strcmp(command, "snapshot") == 0 && argc == 3) {
        char *event_argv[] = {(char *)"--event", argv[2]};
        status = command_snapshots(2, event_argv);
    } else if (strcmp(command, "zone") == 0) {
        status = command_zone(config, argc - 2, argv + 2);
    } else if (strcmp(command, "prune") == 0) {
        status = command_prune(config, argc - 2, argv + 2);
    } else if (strcmp(command, "detector") == 0) {
        status = command_detector(config, argc - 2, argv + 2);
    } else if (strcmp(command, "findings") == 0) {
        status = command_findings(argc - 2, argv + 2);
    } else if (strcmp(command, "verdict") == 0) {
        status = command_verdict(argc - 2, argv + 2);
    } else if (strcmp(command, "retrain") == 0) {
        status = command_retrain(argc - 2, argv + 2);
    } else if (strcmp(command, "label") == 0) {
        status = command_label(config, argc - 2, argv + 2);
    } else if (strcmp(command, "sweep") == 0) {
        status = command_sweep(config, argc - 2, argv + 2);
    } else if (strcmp(command, "remove") == 0) {
        status = argc == 3 && knvr_config_remove(config, argv[2]) ? 0 : 1;
        if (status != 0) {
            (void)fprintf(stderr, "kilix-nvr: %s\n", knvr_config_error(config) != NULL
                              ? knvr_config_error(config) : "no such camera");
        }
    } else {
        status = usage(stderr);
    }
    knvr_config_close(config);
    return status;
}

/* ------------------------------ watch ----------------------------------- */

/*
 * Resolve a camera's stream URL from kilix-rtsp's config.
 *
 * Copied into the caller's buffer and never logged: krtsp_url_redact()
 * exists because an RTSP URL carries credentials, and the only way to
 * honour that is for this program never to print one.
 */
static bool resolve_url(const char *name, bool prefer_sub, char *out,
                        size_t size)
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
        (void)fprintf(stderr, "kilix-nvr: %s\n", error);
        return false;
    }
    for (size_t i = 0u; i < krtsp_config_camera_count(config); i++) {
        const krtsp_camera *camera = krtsp_config_camera_at(config, i);

        if (camera == NULL || strcmp(camera->name, name) != 0) {
            continue;
        }
        {
            const char *url = prefer_sub && camera->url_sub[0] != '\0'
                                  ? camera->url_sub : camera->url_main;

            if (url[0] != '\0' && strlen(url) < size) {
                (void)snprintf(out, size, "%s", url);
                found = true;
            }
        }
        break;
    }
    krtsp_config_free(config);
    return found;
}

static int write_ppm(const char *path, const uint8_t *bgra, int width,
                     int height)
{
    FILE *file = fopen(path, "wb");

    if (file == NULL) {
        return 1;
    }
    (void)fprintf(file, "P6\n%d %d\n255\n", width, height);
    for (int i = 0; i < width * height; i++) {
        /* BGRA in, RGB out. */
        (void)fputc(bgra[i * 4 + 2], file);
        (void)fputc(bgra[i * 4 + 1], file);
        (void)fputc(bgra[i * 4 + 0], file);
    }
    return fclose(file) == 0 ? 0 : 1;
}

static int command_watch(knvr_config *config, int argc, char **argv)
{
    knvr_run_options options;
    const char *cameras[1];
    knvr_camera camera;

    if (argc < 1) {
        return usage(stderr);
    }
    knvr_run_options_init(&options);
    /* One camera, in front of a person: say what is happening frame by
     * frame, and do not publish - `watch` is for looking at a camera, and
     * a ring left behind by a ten-second look is a ring a viewer attaches
     * to and then waits on forever. */
    cameras[0] = argv[0];
    options.cameras = cameras;
    options.count = 1u;
    options.verbose = true;
    options.publish = false;
    options.seconds = 10;
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--seconds") == 0 && i + 1 < argc) {
            int64_t duration;
            if (!decimal_argument(argv[++i], 1, 86400, &duration)) return usage(stderr);
            options.seconds = (int)duration;
        } else if (strcmp(argv[i], "--render") == 0 && i + 1 < argc) {
            options.render = argv[++i];
        } else {
            return usage(stderr);
        }
    }
    if (options.seconds <= 0 || options.seconds > 86400) {
        (void)fprintf(stderr, "kilix-nvr: --seconds is 1 to 86400\n");
        return 1;
    }
    /* Checked here so the message names the camera the user typed, rather
     * than the runner reporting that nothing could be started. */
    if (!knvr_config_get(config, cameras[0], &camera)) {
        (void)fprintf(stderr, "kilix-nvr: no policy for '%s'; add it first\n",
                      cameras[0]);
        return 1;
    }
    return knvr_run(config, &options);
}

static int command_run(knvr_config *config, int argc, char **argv)
{
    knvr_run_options options;
    /* Compact positional names into the consumed portion of argv. */
    size_t count = 0u;

    knvr_run_options_init(&options);
    for (int i = 0; i < argc; i++) {
        if (strcmp(argv[i], "--seconds") == 0 && i + 1 < argc) {
            int64_t duration;
            if (!decimal_argument(argv[++i], 0, 86400, &duration)) return usage(stderr);
            options.seconds = (int)duration;
        } else if (strcmp(argv[i], "--verbose") == 0) {
            options.verbose = true;
        } else if (strcmp(argv[i], "--no-publish") == 0) {
            options.publish = false;
        } else if (argv[i][0] == '-') {
            return usage(stderr);
        } else {
            argv[count++] = argv[i];
        }
    }
    if (options.seconds < 0 || options.seconds > 86400) {
        (void)fprintf(stderr, "kilix-nvr: --seconds is 0 to 86400\n");
        return 1;
    }
    if (count > 0u) {
        options.cameras = (const char *const *)argv;
        options.count = count;
    }
    return knvr_run(config, &options);
}

/* ------------------------- events and retention -------------------------- */

static void print_when(int64_t at, char *out, size_t size)
{
    /* Stored UTC, shown local.  The conversion happens here, once: the
     * archive this was measured against is UTC while the machine is
     * UTC-7, and a "night" sample taken by local hour was an afternoon
     * one. */
    const time_t when = (time_t)at;
    struct tm parts;

    if (localtime_r(&when, &parts) == NULL) {
        (void)snprintf(out, size, "?");
        return;
    }
    (void)strftime(out, size, "%Y-%m-%d %H:%M:%S", &parts);
}

static int command_events(int argc, char **argv)
{
    knvr_store *store = NULL;
    knvr_query query;
    enum { page_size = 200 };
    knvr_event events[page_size];
    size_t count = 0u;

    knvr_query_init(&query);
    query.limit = page_size + 1;
    for (int i = 0; i < argc; i++) {
        if (strcmp(argv[i], "--since") == 0 && i + 1 < argc) {
            query.since = (int64_t)time(NULL) - atoll(argv[++i]);
        } else if (strcmp(argv[i], "--camera") == 0 && i + 1 < argc) {
            (void)snprintf(query.camera, sizeof(query.camera), "%s",
                           argv[++i]);
        } else if (strcmp(argv[i], "--severity") == 0 && i + 1 < argc) {
            const char *severity = argv[++i];
            if (strcmp(severity, "alert") && strcmp(severity, "detection")) {
                return usage(stderr);
            }
            strcpy(query.severity, severity);
        } else if (strcmp(argv[i], "--before") == 0 && i + 1 < argc) {
            char *end;
            const char *cursor = argv[++i];
            errno = 0;
            query.before_started = strtoll(cursor, &end, 10);
            if (errno || end == cursor || *end != ',') return usage(stderr);
            cursor = end + 1;
            query.before_id = strtoll(cursor, &end, 10);
            if (errno || *end || query.before_id <= 0) return usage(stderr);
        } else if (strcmp(argv[i], "--min-score") == 0 && i + 1 < argc) {
            query.min_score = atof(argv[++i]);
        } else if (strcmp(argv[i], "--zone") == 0 && i + 1 < argc) {
            (void)snprintf(query.zone, sizeof(query.zone), "%s", argv[++i]);
        } else if (strcmp(argv[i], "--reviewed") == 0) {
            query.reviewed = KNVR_REVIEWED_YES;
        } else if (strcmp(argv[i], "--unreviewed") == 0) {
            query.reviewed = KNVR_REVIEWED_NO;
        } else {
            return usage(stderr);
        }
    }
    if (!open_event_store(&store)) {
        return 1;
    }
    query.review_only = true;
    size_t matches = 0;
    if (!knvr_store_events_counted(store, &query, events, page_size, &count, &matches)) {
        (void)fprintf(stderr, "kilix-nvr: cannot query events\n");
        knvr_store_close(store);
        return 1;
    }
    if (count == 0u) {
        (void)printf("nothing happened\n");
        knvr_store_close(store);
        return 0;
    }
    (void)printf("%-6s %-14s %-20s %-8s %-7s %-10s %-9s %s\n", "ID", "CAMERA", "STARTED",
                 "LASTED", "FRAMES", "SEVERITY", "REVIEWED", "BEST");
    for (size_t i = 0u; i < count && i < page_size; i++) {
        const knvr_event *event = &events[i];
        char started[32];
        char lasted[24];
        char best[48];

        print_when(event->started, started, sizeof(started));
        if (event->ended > 0) {
            (void)snprintf(lasted, sizeof(lasted), "%llds",
                           (long long)(event->ended - event->started));
        } else {
            (void)snprintf(lasted, sizeof(lasted), "open");
        }
        if (event->best_score > 0.0) {
            (void)snprintf(best, sizeof(best), "%s %.2f", event->best_label,
                           event->best_score);
        } else {
            (void)snprintf(best, sizeof(best), "-");
        }
        (void)printf("%-6lld %-14s %-20s %-8s %-7lld %-10s %-9s %s\n",
                     (long long)event->id, event->camera, started, lasted,
                     (long long)event->motion_frames, event->severity,
                     event->reviewed != 0 ? "yes" : "new", best);
    }
    if (matches > count) {
        const knvr_event *last = &events[page_size - 1];
        printf("Next page: repeat with --before %lld,%lld\n",
               (long long)last->started, (long long)last->id);
    }
    knvr_store_close(store);
    return 0;
}

/*
 * Mark review items seen, or new again.  By id, or every one a filter
 * would list - which is what "mark all reviewed" means on a busy day.
 */
static int command_reviewed(int argc, char **argv)
{
    knvr_store *store = NULL;
    knvr_query query;
    bool clear = false;
    bool all = false;
    bool finding = false;
    int64_t ids[256];
    size_t count = 0u;
    const int64_t now = (int64_t)time(NULL);
    int status = 0;

    knvr_query_init(&query);
    for (int i = 0; i < argc; i++) {
        int64_t value;

        if (strcmp(argv[i], "--clear") == 0) {
            clear = true;
        } else if (strcmp(argv[i], "--all") == 0) {
            all = true;
        } else if (strcmp(argv[i], "--finding") == 0) {
            finding = true;
        } else if (strcmp(argv[i], "--camera") == 0 && i + 1 < argc) {
            (void)snprintf(query.camera, sizeof(query.camera), "%s", argv[++i]);
        } else if (strcmp(argv[i], "--severity") == 0 && i + 1 < argc) {
            const char *severity = argv[++i];
            if (strcmp(severity, "alert") != 0 && strcmp(severity, "detection") != 0) {
                return usage(stderr);
            }
            (void)snprintf(query.severity, sizeof(query.severity), "%s", severity);
        } else if (strcmp(argv[i], "--since") == 0 && i + 1 < argc) {
            if (!decimal_argument(argv[++i], 0, INT32_MAX, &value)) return usage(stderr);
            query.since = now - value;
        } else if (decimal_argument(argv[i], 1, INT64_MAX, &value) &&
                   count < sizeof(ids) / sizeof(ids[0])) {
            ids[count++] = value;
        } else {
            return usage(stderr);
        }
    }
    /* Exactly one way of saying which. */
    if (all ? (count != 0u || clear || finding)
            : (count == 0u || query.camera[0] != '\0' || query.severity[0] != '\0' ||
               query.since != 0)) {
        return usage(stderr);
    }
    if (!open_event_store(&store)) {
        return 1;
    }
    if (all) {
        size_t changed = 0u;

        query.review_only = true;
        if (!knvr_store_mark_reviewed(store, &query, now, &changed)) {
            (void)fprintf(stderr, "kilix-nvr: %s\n", knvr_store_error(store));
            knvr_store_close(store);
            return 1;
        }
        (void)printf("marked %zu reviewed\n", changed);
        knvr_store_close(store);
        return 0;
    }
    size_t changed = 0u;
    for (size_t i = 0u; i < count; i++) {
        const bool ok = finding ? knvr_store_set_finding_reviewed(store, ids[i], !clear, now)
                                : knvr_store_set_reviewed(store, ids[i], !clear, now);
        if (ok) {
            changed++;
        } else {
            (void)fprintf(stderr, "kilix-nvr: no %s %lld\n", finding ? "finding" : "event",
                          (long long)ids[i]);
            status = 1;
        }
    }
    (void)printf("marked %zu %s\n", changed, clear ? "unreviewed" : "reviewed");
    knvr_store_close(store);
    return status;
}

static int command_prune(knvr_config *config, int argc, char **argv)
{
    knvr_store *store = NULL;
    knvr_camera *cameras = NULL;
    knvr_prune_result result;
    size_t count = 0u;
    size_t events_removed = 0u;
    size_t segments_removed = 0u;
    size_t snapshots_removed = 0u;
    uint64_t bytes_freed = 0u;
    uint64_t cap_bytes = 0u;
    uint64_t cap_mb = 0u;
    bool cap_given = false;
    bool cap_saving = false;
    uint64_t cap_to_save = 0u;
    bool dry_run = false;
    bool ok = true;

    for (int i = 0; i < argc; i++) {
        if (strcmp(argv[i], "--dry-run") == 0) {
            dry_run = true;
        } else if ((strcmp(argv[i], "--cap-mb") == 0 ||
                    strcmp(argv[i], "--set-cap-mb") == 0) && i + 1 < argc) {
            const bool saving = strcmp(argv[i], "--set-cap-mb") == 0;
            const char *flag = argv[i];
            const char *text = argv[++i];
            char *end = NULL;
            unsigned long long value;

            if (saving && strcmp(text, "off") == 0) {
                cap_saving = true;
                cap_to_save = 0u;
                continue;
            }
            errno = 0;
            if (text[0] < '0' || text[0] > '9') {
                (void)fprintf(stderr,
                              "kilix-nvr: %s must be a positive "
                              "whole number%s\n", flag, saving ? " or off" : "");
                return 2;
            }
            value = strtoull(text, &end, 10);
            if (errno == ERANGE || end == text || *end != '\0' || value == 0u ||
                value > UINT64_MAX / (1024u * 1024u) || value > (uint64_t)INT64_MAX) {
                (void)fprintf(stderr,
                              "kilix-nvr: %s is zero, malformed, or "
                              "too large\n", flag);
                return 2;
            }
            if (saving) {
                cap_saving = true;
                cap_to_save = (uint64_t)value;
            } else {
                cap_given = true;
                cap_mb = (uint64_t)value;
            }
        } else {
            return usage(stderr);
        }
    }
    /* The saved cap is what the hourly job, which passes no arguments,
     * enforces; --cap-mb overrides it for one run only. */
    if (cap_saving && !dry_run) {
        if (!knvr_config_set_size_cap(config, cap_to_save)) {
            (void)fprintf(stderr, "kilix-nvr: cannot save the size cap: %s\n",
                          knvr_config_error(config) ? knvr_config_error(config) : "error");
            return 1;
        }
    }
    if (!cap_given) {
        if (cap_saving) {
            cap_mb = cap_to_save;
        } else if (!knvr_config_size_cap(config, &cap_mb)) {
            (void)fprintf(stderr, "kilix-nvr: cannot read the size cap: %s\n",
                          knvr_config_error(config) ? knvr_config_error(config) : "error");
            return 1;
        }
        if (cap_mb > UINT64_MAX / (1024u * 1024u)) cap_mb = UINT64_MAX / (1024u * 1024u);
    }
    cap_bytes = cap_mb * 1024u * 1024u;
    if (!knvr_config_retention_cameras(config, &cameras, &count)) {
        (void)fprintf(stderr, "kilix-nvr: cannot list cameras\n");
        return 1;
    }
    if (!open_event_store(&store)) {
        free(cameras);
        return 1;
    }
    if (dry_run && !knvr_store_begin_prune_preview(store)) {
        free(cameras);
        knvr_store_close(store);
        return 1;
    }
    /* Decide segment overlap while the supporting evidence is still indexed. */
    (void)memset(&result, 0, sizeof(result));
    if (!knvr_clip_prune_segments_with_store(config, store, (int64_t)time(NULL), dry_run, &result)) {
        (void)fprintf(stderr, "kilix-nvr: cannot prune segments\n");
        free(cameras);
        knvr_store_close(store);
        return 1;
    }
    segments_removed = result.media_removed;
    bytes_freed += result.bytes_freed;
    /* Per-camera age first, the global cap behind it.  A size cap alone
     * silently shortens the retention of whichever camera is busiest. */
    for (size_t i = 0u; i < count; i++) {
        knvr_retention rule;

        if (cameras[i].retain_days <= 0) {
            continue;
        }
        (void)memset(&rule, 0, sizeof(rule));
        rule.days = cameras[i].retain_days;
        (void)snprintf(rule.camera, sizeof(rule.camera), "%.*s",
                       (int)sizeof(rule.camera) - 1, cameras[i].name);
        if (!knvr_store_prune_age(store, &rule, (int64_t)time(NULL), dry_run,
                                 &result)) {
            ok = false;
        }
        events_removed += result.events_removed;
        bytes_freed += result.bytes_freed;
    }
    /* Unjudged automatic findings follow the camera retention policy. */
    if (!dry_run) {
        for (size_t i = 0u; i < count; i++) {
            const knvr_camera *c = &cameras[i];
            int64_t now = (int64_t)time(NULL);
            int pulse_days = c->retain_days > 0 ? c->retain_days : KNVR_DEFAULT_RETAIN_DAYS;
            int64_t keep = knvr_clip_segment_retention(c);
            if (!knvr_store_prune_findings(store, c->name, c->retain_days, now, NULL) ||
                !knvr_store_prune_pulse(store, c->name, now - (int64_t)pulse_days * 86400) ||
                (keep > 0 && !knvr_store_prune_swept_before(store, c->name, now - keep))) {
                fprintf(stderr, "kilix-nvr: cannot prune metadata for %s\n", c->name);
                free(cameras);
                knvr_store_close(store);
                return 1;
            }
        }
    }
    /* Snapshots on their own clock: they outlive the clips on purpose. */
    for (size_t i = 0u; i < count; i++) {
        if (!knvr_store_prune_snapshots(store, cameras[i].name,
                                       cameras[i].snapshot_days,
                                       (int64_t)time(NULL), dry_run,
                                       &result)) {
            ok = false;
        }
        snapshots_removed += result.media_removed;
        bytes_freed += result.bytes_freed;
    }
    /* A removed camera has no policy left to say how long its pictures
     * live, so they get the default rather than forever. */
    {
        char (*owners)[64] = NULL;
        size_t capacity = KNVR_CAMERA_MAX;
        size_t owner_count = 0u;

        for (;;) {
            char (*grown)[64] = realloc(owners, capacity * sizeof(*owners));
            if (!grown) { ok = false; break; }
            owners = grown;
            if (!knvr_store_snapshot_cameras(store, owners, capacity, &owner_count)) { ok = false; break; }
            if (owner_count == capacity) {
                capacity *= 2;
                continue;
            }
            for (size_t o = 0u; o < owner_count; o++) {
                bool configured = false;

                for (size_t i = 0u; i < count; i++) {
                    configured = configured ||
                                 strcmp(cameras[i].name, owners[o]) == 0;
                }
                if (!configured) {
                    if (!knvr_store_prune_snapshots(store, owners[o],
                                               KNVR_DEFAULT_SNAPSHOT_DAYS,
                                               (int64_t)time(NULL), dry_run,
                                               &result)) ok = false;
                    snapshots_removed += result.media_removed;
                    bytes_freed += result.bytes_freed;
                }
            }
            break;
        }
        free(owners);
    }
    /* The cap is over everything recorded: events and the continuous
     * archive together, oldest first.  Only finished segments are
     * candidates; the one being written never is. */
    if (cap_bytes > 0u) {
        knvr_size_files files;
        knvr_prune_result segment_result;

        (void)memset(&segment_result, 0, sizeof(segment_result));
        if (!knvr_clip_segment_files(config, (int64_t)time(NULL), &files) ||
            !knvr_store_prune_size_files(store, cap_bytes, &files, dry_run, &result,
                                         &segment_result)) ok = false;
        knvr_clip_segment_files_free(&files);
        events_removed += result.events_removed;
        bytes_freed += result.bytes_freed;
        segments_removed += segment_result.media_removed;
        bytes_freed += segment_result.bytes_freed;
    }
    /* Sweep progress for numbered segments goes with their files. */
    for (size_t i = 0u; !dry_run && i < count; i++) {
        char directory[KNVR_PATH_MAX];
        size_t present = 0u;
        krtsp_segment *all = knvr_clip_segments(cameras[i].name, directory,
                                                sizeof(directory), &present);
        const char **names = all != NULL
                                 ? malloc((present ? present : 1u) * sizeof(*names))
                                 : NULL;

        if (names != NULL) {
            for (size_t n = 0u; n < present; n++) names[n] = all[n].name;
            if (!knvr_store_prune_swept_missing(store, cameras[i].name, names, present))
                ok = false;
        }
        free(names);
        free(all);
    }
    (void)printf("%s %zu event%s, %zu snapshot%s and %zu segment%s, "
                 "%.1f MB\n",
                 dry_run ? "would remove" : "removed", events_removed,
                 events_removed == 1u ? "" : "s", snapshots_removed,
                 snapshots_removed == 1u ? "" : "s", segments_removed,
                 segments_removed == 1u ? "" : "s",
                 (double)bytes_freed / (1024.0 * 1024.0));
    if (cap_mb > 0u) {
        (void)printf("size cap %llu MB (%s)\n", (unsigned long long)cap_mb,
                     cap_given ? "this run only"
                               : cap_saving && dry_run ? "not saved: dry run" : "saved");
    } else {
        (void)printf("no size cap\n");
    }
    if (!ok) fprintf(stderr, "kilix-nvr: incomplete prune: %s\n",
                     knvr_store_error(store) ? knvr_store_error(store) : "cleanup failed");
    free(cameras);
    knvr_store_close(store);
    return ok ? 0 : 1;
}

/* --------------------- clips, playback and reanalyze --------------------- */

/*
 * The segment covering a moment, or empty.
 *
 * Segments are named by their start time, so the one that contains an
 * event is the newest whose name is not after it.  Reading the directory
 * beats indexing them: the segmenter writes files without telling anyone,
 * and an index that can disagree with the disk is worse than no index.
 */
static int command_play(int argc, char **argv)
{
    knvr_store *store = NULL;
    knvr_event event;
    knvr_media media[8];
    size_t media_count = 0u;
    int64_t wanted;
    char segment[KNVR_PATH_MAX];
    const char *target = NULL;
    bool expired = false;

    if (argc != 1) {
        return usage(stderr);
    }
    char *end;
    errno = 0;
    wanted = strtoll(argv[0], &end, 10);
    if (errno || argv[0][0] < '0' || argv[0][0] > '9' || *end || wanted <= 0) {
        fprintf(stderr, "kilix-nvr: play requires a positive event ID; use view --replay to browse by time\n");
        return 2;
    }
    if (!open_event_store(&store)) {
        return 1;
    }
    if (knvr_store_get_event(store, wanted, &event)) {
        const char *partial = NULL;
        /* A clip belonging to the event wins; otherwise the segment that
         * was recording when it happened. */
        if (knvr_store_media(store, wanted, media, 8u, &media_count)) {
            for (size_t m = 0u; m < media_count && m < 8u; m++) {
                if (!partial && strcmp(media[m].kind, "partial") == 0 &&
                    access(media[m].path, R_OK) == 0)
                    partial = media[m].path;
                if (strcmp(media[m].kind, "clip") == 0 ||
                    strcmp(media[m].kind, "segment") == 0) {
                    int fd;
                    knvr_media_status status = knvr_media_open(&media[m], &fd);
                    if (status == KNVR_MEDIA_READY) {
                        close(fd);
                        target = media[m].path;
                        break;
                    }
                    expired = expired || status == KNVR_MEDIA_EXPIRED;
                }
            }
        }
        if (target == NULL && partial != NULL) {
            fprintf(stderr, "kilix-nvr: playing the first available partial clip\n");
            target = partial;
        }
        if (target == NULL &&
            knvr_clip_segment_covering(event.camera, event.started, segment,
                             sizeof(segment))) {
            target = segment;
        }
    }
    knvr_store_close(store);
    if (target == NULL) {
        (void)fprintf(stderr,
                      expired ? "kilix-nvr: footage expired for event %lld\n" :
                                "kilix-nvr: no footage for event %lld\n",
                      (long long)wanted);
        return 1;
    }
    (void)printf("%s\n", target);
    return 0;
}

/*
 * Cut an event out of the segments it spans, without re-encoding.
 *
 * -c copy, so a clip costs I/O and keeps the camera's own bitstream.  The
 * start is ten seconds before the trigger, which is the pre-roll the
 * design promised and which needs no buffering because the footage was
 * already being written.
 */
static int command_clip(int argc, char **argv)
{
    knvr_store *store = NULL;
    knvr_event event;
    char output[KNVR_PATH_MAX];
    int64_t wanted;
    int status = 1;

    if (argc != 1) {
        return usage(stderr);
    }
    wanted = atoll(argv[0]);
    if (!open_event_store(&store)) {
        return 1;
    }
    if (!knvr_store_get_event(store, wanted, &event)) {
        (void)fprintf(stderr, "kilix-nvr: no event %lld\n", (long long)wanted);
    } else if (knvr_clip_cut(store, &event, output, sizeof(output))) {
        (void)printf("%s\n", output);
        status = 0;
    } else {
        (void)fprintf(stderr, "kilix-nvr: clip for event %lld failed: %s\n", (long long)wanted,
                      knvr_clip_error()[0] ? knvr_clip_error() : "no footage covering it");
    }
    knvr_store_close(store);
    return status;
}

/*
 * Run the detector over an event's stored still again.
 *
 * The reason this exists is a better model arriving after the footage
 * did: re-analysing is how yesterday's events get today's answers,
 * without keeping the original frames in memory for a day.
 */
static int command_reanalyze(int argc, char **argv)
{
    knvr_store *store = NULL;
    kod_detector *detector = NULL;
    kod_options options;
    knvr_media media[8];
    kod_box seen[KOD_BOX_MAX];
    sr_canvas still;
    size_t media_count = 0u;
    size_t detections = 0u;
    int64_t wanted;
    const char *path = NULL;
    uint8_t *bgra = NULL;
    int status = 1;

    if (argc != 1) {
        return usage(stderr);
    }
    wanted = atoll(argv[0]);
    if (!open_event_store(&store)) {
        return 1;
    }
    if (!knvr_store_media(store, wanted, media, 8u, &media_count)) {
        knvr_store_close(store);
        return 1;
    }
    for (size_t i = 0u; i < media_count && i < 8u; i++) {
        if (strcmp(media[i].kind, "still") == 0) {
            path = media[i].path;
            break;
        }
    }
    if (path == NULL || !sr_load_ppm(&still, path)) {
        (void)fprintf(stderr,
                      "kilix-nvr: event %lld has no still to re-read\n",
                      (long long)wanted);
        knvr_store_close(store);
        return 1;
    }
    kod_options_init(&options);
    /* A still has no motion to crop to, so the whole frame is the only
     * honest thing to look at - and it is why this is worth doing at all:
     * yesterday's frames get today's model. */
    options.size = 320;
    if (!kod_open(&detector, &options)) {
        (void)fprintf(stderr, "kilix-nvr: no detector\n");
        sr_canvas_free(&still);
        knvr_store_close(store);
        return 1;
    }
    bgra = malloc((size_t)still.w * (size_t)still.h * 4u);
    if (bgra != NULL) {
        for (int i = 0; i < still.w * still.h; i++) {
            const uint32_t pixel = still.px[i];

            bgra[i * 4 + 0] = (uint8_t)(pixel & 0xFFu);
            bgra[i * 4 + 1] = (uint8_t)((pixel >> 8) & 0xFFu);
            bgra[i * 4 + 2] = (uint8_t)((pixel >> 16) & 0xFFu);
            bgra[i * 4 + 3] = 0xFF;
        }
        if (kod_detect(detector, bgra, still.w, still.h, seen, KOD_BOX_MAX,
                       &detections)) {
            for (size_t d = 0u; d < detections; d++) {
                const knvr_detection_box box = knvr_detect_from(&seen[d]);
                knvr_detection record;

                (void)memset(&record, 0, sizeof(record));
                record.event = wanted;
                record.at = (int64_t)time(NULL);
                (void)snprintf(record.label, sizeof(record.label), "%s",
                               knvr_detect_label(box.class_id));
                record.score = (double)box.score;
                record.x = box.x;
                record.y = box.y;
                record.w = box.w;
                record.h = box.h;
                (void)knvr_store_add_detection(store, &record);
                (void)printf("%s %.2f\n", record.label, record.score);
            }
            if (detections == 0u) {
                (void)printf("nothing found\n");
            }
            status = 0;
        }
        free(bgra);
    }
    kod_close(detector);
    sr_canvas_free(&still);
    knvr_store_close(store);
    return status;
}

/* ------------------------- objects and zones ----------------------------- */

static int command_objects(int argc, char **argv)
{
    knvr_store *store = NULL;
    knvr_object objects[64];
    size_t count = 0u;
    int64_t wanted;

    if (argc != 1) {
        return usage(stderr);
    }
    wanted = atoll(argv[0]);
    if (!open_event_store(&store)) {
        return 1;
    }
    if (!knvr_store_objects(store, wanted, objects, 64u, &count)) {
        knvr_store_close(store);
        return 1;
    }
    if (count == 0u) {
        knvr_event event;
        if (!knvr_store_get_event(store, wanted, &event)) {
            fprintf(stderr, "kilix-nvr: no event %lld or lookup failed\n", (long long)wanted);
            knvr_store_close(store);
            return 1;
        }
        (void)printf("event %lld tracked nothing\n", (long long)wanted);
        knvr_store_close(store);
        return 0;
    }
    (void)printf("%-6s %-10s %-6s %-9s %-8s %s\n", "TRACK", "WHAT", "SCORE",
                 "SECONDS", "MOVED", "ZONES");
    for (size_t i = 0u; i < count && i < 64u; i++) {
        const knvr_object *object = &objects[i];

        (void)printf("%-6lld %-10s %-6.2f %-9lld %-8d %s%s\n",
                     (long long)object->track, object->label, object->score,
                     (long long)(object->last_seen - object->first_seen),
                     object->travelled,
                     object->zone[0] != '\0' ? object->zone : "-",
                     object->stationary ? "  (parked)" : "");
    }
    knvr_store_close(store);
    return 0;
}

/*
 * Where a camera's zone map lives.
 *
 * One map per camera, named after it, so `zone add` needs no path and a
 * map cannot end up attached to the wrong camera.
 */
static bool zone_map_path(const knvr_camera *camera, char *out, size_t size)
{
    char directory[KNVR_PATH_MAX];

    if (!knvr_paths_subdir(directory, sizeof(directory), "zones")) {
        return false;
    }
    const int length = camera->zones[0] != '\0'
                           ? snprintf(out, size, "%s/%s", directory, camera->zones)
                           : snprintf(out, size, "%s/%s.png", directory, camera->name);
    return length > 0 && (size_t)length < size;
}

/*
 * One frame from a camera, for sizing or painting a zone map.
 *
 * `ppm` may be NULL when only the geometry is wanted.  Fifteen seconds:
 * the connection grace alone is ten, and a camera that has not produced a
 * frame by then is not going to during this command.
 */
/*
 * The recorder's latest frame of `camera` from its shared ring, when it is
 * running: no second session to the camera, which many cameras refuse
 * while the recorder holds theirs.  False when there is no ring or no
 * fresh frame in it.
 */
static bool grab_published(const char *camera, const char *ppm, int *width,
                           int *height)
{
    char ring_name[KRTSP_FRAME_NAME_MAX];
    krtsp_frame *ring = NULL;
    const int w = 640, h = 360; /* the recorder's decode size, as watch's */
    bool ok = false;

    if (!knvr_run_ring_name(camera, ring_name, sizeof(ring_name)) ||
        !krtsp_frame_attach(&ring, ring_name)) {
        return false;
    }
    if (krtsp_frame_size(ring) == (size_t)w * (size_t)h * 4u) {
        for (int tries = 0; tries < 30 && !ok; tries++) {
            uint64_t sequence = 0u;
            int age_ms = 0;
            const uint8_t *pixels = krtsp_frame_borrow(ring, &sequence, &age_ms);
            struct timespec pause = {0, 100 * 1000 * 1000};

            if (pixels != NULL) {
                if (age_ms >= 0 && age_ms < 5000) {
                    *width = w;
                    *height = h;
                    ok = ppm == NULL || write_ppm(ppm, pixels, w, h) == 0;
                }
                krtsp_frame_release(ring);
            }
            if (!ok) {
                (void)nanosleep(&pause, NULL);
            }
        }
    }
    krtsp_frame_free(ring);
    return ok;
}

static bool grab_frame(const char *camera, const char *ppm, int *width,
                       int *height)
{
    knvr_watch_options options;
    knvr_watch *watch = NULL;
    char url[KRTSP_URL_MAX];
    char log_path[KNVR_PATH_MAX];
    time_t deadline;
    bool ok = false;

    if (grab_published(camera, ppm, width, height)) {
        return true;
    }
    if (!resolve_url(camera, true, url, sizeof(url))) {
        (void)fprintf(stderr,
                      "kilix-nvr: no stream URL for '%s' in cameras.conf\n",
                      camera);
        return false;
    }
    knvr_watch_options_init(&options);
    if (knvr_paths_state_file(log_path, sizeof(log_path), "ffmpeg.log")) {
        options.log_path = log_path;
    }
    if (!knvr_watch_start(&watch, url, &options)) {
        (void)fprintf(stderr, "kilix-nvr: %s: cannot reach the camera\n",
                      camera);
        knvr_watch_stop(watch);
        return false;
    }
    deadline = time(NULL) + 15;
    while (time(NULL) < deadline) {
        const uint8_t *frame = NULL;
        knvr_box boxes[KNVR_MOTION_BOX_MAX];
        size_t count = 0u;
        struct timespec pause = {0, 100 * 1000 * 1000};

        if (!knvr_watch_step(watch, &frame, boxes, KNVR_MOTION_BOX_MAX,
                             &count)) {
            (void)nanosleep(&pause, NULL);
            continue;
        }
        *width = knvr_watch_width(watch);
        *height = knvr_watch_height(watch);
        ok = ppm == NULL || write_ppm(ppm, frame, *width, *height) == 0;
        break;
    }
    if (!ok) {
        (void)fprintf(stderr, "kilix-nvr: %s: no frame arrived\n", camera);
    }
    knvr_watch_stop(watch);
    return ok;
}

/*
 * Hand the terminal to the mask editor over `frame`, editing `path`.
 *
 * Handing over rather than shelling out: the editor owns the terminal
 * from here, and a wrapper process sitting in the middle of a full-screen
 * graphical program is a wrapper that breaks its input.  Returns only on
 * failure.
 */
static int exec_painter(const char *frame, const char *path)
{
    char binary[KNVR_PATH_MAX];
    const ssize_t length = readlink("/proc/self/exe", binary, sizeof(binary));
    if (length > 0 && (size_t)length < sizeof(binary)) {
        binary[length] = '\0';
        char *slash = strrchr(binary, '/');
        if (slash != NULL) {
            *slash = '\0';
            const char *dirs[] = {"display", "../libexec/kilix-nvr"};
            for (size_t i = 0; i < sizeof(dirs) / sizeof(dirs[0]); i++) {
                char editor[KNVR_PATH_MAX];
                int n = snprintf(editor, sizeof(editor), "%s/%s/kilix-mask", binary, dirs[i]);
                if (n > 0 && (size_t)n < sizeof(editor))
                    (void)execl(editor, "kilix-mask", "--image", frame, path, (char *)NULL);
            }
        }
    }
    (void)execlp("kilix-mask", "kilix-mask", "--image", frame, path,
                 (char *)NULL);
    (void)fprintf(stderr,
                  "kilix-nvr: kilix-mask is not installed; run "
                  "`kilix install kilix-mask`\n");
    return 1;
}

/*
 * Object masks: where one class of object does not count, independent of
 * the motion mask (include/knvr_object_mask.h).
 *
 *   object-mask NAME LABEL x,y,... [x,y,...]   add polygons
 *   object-mask NAME LABEL --clear             remove that class's mask
 *   object-mask paint NAME LABEL               paint it over a fresh frame
 *   object-masks NAME                          list them
 */
static int command_object_mask(knvr_config *config, int argc, char **argv)
{
    knvr_camera camera;
    char directory[KNVR_PATH_MAX];
    char path[KNVR_PATH_MAX];
    const bool paint = argc >= 1 && strcmp(argv[0], "paint") == 0;
    const char *name;
    const char *label;

    if (paint) {
        argc--;
        argv++;
    }
    if (argc < (paint ? 2 : 3) || (paint && argc != 2)) {
        return usage(stderr);
    }
    name = argv[0];
    label = argv[1];
    if (!knvr_config_get(config, name, &camera)) {
        (void)fprintf(stderr, "kilix-nvr: no camera named '%s'\n", name);
        return 1;
    }
    if (!knvr_paths_subdir(directory, sizeof(directory), "object-masks")) {
        return 1;
    }
    if (!knvr_object_mask_path(path, sizeof(path), directory, name, label)) {
        (void)fprintf(stderr, "kilix-nvr: an object mask is for a detector class such "
                              "as person or car, or all\n");
        return 1;
    }
    if (paint) {
        char frame[KNVR_PATH_MAX];
        int width = 0;
        int height = 0;

        if (snprintf(frame, sizeof(frame), "%s/%s-frame.ppm", directory, name) >=
                (int)sizeof(frame) ||
            !grab_frame(name, frame, &width, &height)) {
            return 1;
        }
        (void)printf("painting where %s is ignored on %s over a %dx%d frame; any "
                     "painted region masks it\n", label, name, width, height);
        return exec_painter(frame, path);
    }
    if (argc == 3 && strcmp(argv[2], "--clear") == 0) {
        if (remove(path) != 0 && errno != ENOENT) {
            (void)fprintf(stderr, "kilix-nvr: cannot remove %s: %s\n", path,
                          strerror(errno));
            return 1;
        }
        (void)printf("%s: %s is no longer masked; apply changes to reload a running "
                     "recorder\n", name, label);
        return 0;
    }
    size_t total = 0u;
    for (int i = 2; i < argc; i++) {
        const size_t points = knvr_polygon_parse(argv[i], polygon_xy, ZONE_POLYGON_MAX);
        const char *reason = NULL;
        size_t painted = 0u;

        if (points == 0u) {
            (void)fprintf(stderr, "kilix-nvr: %s: polygon is x,y pairs from 0 to 1\n",
                          argv[i]);
            return 1;
        }
        if (!knvr_mask_paint_polygon(path, 1u, polygon_xy, points, true,
                                     KNVR_MOTION_WIDTH, KNVR_MOTION_HEIGHT, 1,
                                     &painted, &reason)) {
            (void)fprintf(stderr, "kilix-nvr: %s\n",
                          reason != NULL ? reason : "cannot paint the object mask");
            return 1;
        }
        total += painted;
    }
    (void)printf("%s: %s ignored on %zu more pixels of %dx%d; apply changes to "
                 "reload a running recorder\n", name, label, total,
                 KNVR_MOTION_WIDTH, KNVR_MOTION_HEIGHT);
    return 0;
}

static int command_object_masks(knvr_config *config, int argc, char **argv)
{
    knvr_camera camera;
    knvr_object_masks *masks = NULL;
    char directory[KNVR_PATH_MAX];
    char problem[96];

    if (argc != 1) {
        return usage(stderr);
    }
    if (!knvr_config_get(config, argv[0], &camera)) {
        (void)fprintf(stderr, "kilix-nvr: no camera named '%s'\n", argv[0]);
        return 1;
    }
    /* Listing needs no camera: the geometry is the masks' own. */
    if (!knvr_paths_subdir(directory, sizeof(directory), "object-masks") ||
        !knvr_object_masks_load(&masks, directory, argv[0], KNVR_MOTION_WIDTH,
                                KNVR_MOTION_HEIGHT, problem, sizeof(problem))) {
        return 1;
    }
    if (problem[0] != '\0') {
        (void)fprintf(stderr, "kilix-nvr: %s: %s\n", argv[0], problem);
    }
    if (knvr_object_masks_count(masks) == 0u) {
        (void)printf("no object masks for %s; add one with `kilix-nvr object-mask %s "
                     "LABEL x,y,...`\n", argv[0], argv[0]);
    }
    for (size_t i = 0u; i < knvr_object_masks_count(masks); i++) {
        (void)printf("%s\n", knvr_object_masks_label(masks, i));
    }
    knvr_object_masks_free(masks);
    return 0;
}

static int command_zones(knvr_config *config, int argc, char **argv)
{
    knvr_camera camera;
    knvr_zones *zones = NULL;
    char path[KNVR_PATH_MAX];

    if (argc != 1) {
        return usage(stderr);
    }
    if (!knvr_config_get(config, argv[0], &camera)) {
        (void)fprintf(stderr, "kilix-nvr: no camera named '%s'\n", argv[0]);
        return 1;
    }
    if (!zone_map_path(&camera, path, sizeof(path))) {
        return 1;
    }
    /* Listing does not need the camera, so the geometry here is nominal:
     * cells and names are what is being reported, not positions. */
    if (!knvr_zones_load(&zones, path, 1000, 1000)) {
        (void)printf("no zones for %s; make one with `kilix-nvr zone add "
                     "%s <zone>`\n", argv[0], argv[0]);
        return 0;
    }
    if (camera.zones[0] == '\0') {
        (void)printf("note: %s has a zone map but zones= is unset, so "
                     "nothing reads it\n", argv[0]);
    }
    (void)printf("%-3s %-16s %-8s %-11s %-9s %-8s %s\n", "ID", "ZONE",
                 "INERTIA", "PRECLUSIVE", "REQUIRED", "LOITER", "CELLS");
    for (size_t i = 0u; i < knvr_zones_count(zones); i++) {
        const knvr_zone *zone = knvr_zones_at(zones, i);
        char loiter[16];

        if (zone->loiter_seconds > 0) {
            (void)snprintf(loiter, sizeof(loiter), "%ds",
                           zone->loiter_seconds);
        } else {
            (void)snprintf(loiter, sizeof(loiter), "-");
        }
        (void)printf("%-3u %-16s %-8d %-11s %-9s %-8s %zu\n", zone->region,
                     zone->name, zone->inertia,
                     zone->preclusive ? "yes" : "no",
                     zone->required ? "yes" : "no", loiter, zone->cells);
        if (zone->cells == 0u) {
            (void)printf("    nothing painted yet: `kilix-nvr zone paint "
                         "%s`, then press %u\n", argv[0], zone->region);
        }
    }
    knvr_zones_free(zones);
    return 0;
}

static int command_zone(knvr_config *config, int argc, char **argv)
{
    knvr_camera camera;
    char path[KNVR_PATH_MAX];
    const char *action;
    const char *name;

    if (argc < 2) {
        return usage(stderr);
    }
    action = argv[0];
    name = argv[1];
    if (!knvr_config_get(config, name, &camera)) {
        (void)fprintf(stderr, "kilix-nvr: no camera named '%s'\n", name);
        return 1;
    }
    if (!zone_map_path(&camera, path, sizeof(path))) {
        return 1;
    }

    if (strcmp(action, "paint") == 0) {
        char frame[KNVR_PATH_MAX];
        char directory[KNVR_PATH_MAX];
        int width = 0;
        int height = 0;

        if (argc != 2) {
            return usage(stderr);
        }
        if (!knvr_paths_subdir(directory, sizeof(directory), "zones") ||
            snprintf(frame, sizeof(frame), "%s/%s-frame.ppm", directory,
                     name) < 0) {
            return 1;
        }
        if (!grab_frame(name, frame, &width, &height)) {
            return 1;
        }
        (void)printf("painting %s over a %dx%d frame\n", path, width, height);
        return exec_painter(frame, path);
    }

    if (strcmp(action, "remove") == 0) {
        const char *reason = NULL;

        if (argc != 3) {
            return usage(stderr);
        }
        if (!knvr_zones_undefine(path, argv[2], &reason)) {
            (void)fprintf(stderr, "kilix-nvr: %s\n",
                          reason != NULL ? reason : "cannot remove that zone");
            return 1;
        }
        (void)printf("%s: removed zone %s\n", name, argv[2]);
        return 0;
    }

    if (strcmp(action, "add") == 0) {
        const char *reason = NULL;
        uint8_t region = 0u;
        int inertia = 1;
        int loiter = 0;
        bool preclusive = false;
        int width = 0;
        int height = 0;
        struct stat existing;
        bool required = false;
        const char *polygon = NULL;

        if (argc < 3) {
            return usage(stderr);
        }
        for (int i = 3; i < argc; i++) {
            if (strcmp(argv[i], "required=yes") == 0) {
                required = true;
            } else if (strcmp(argv[i], "required=no") == 0) {
                required = false;
            } else if (strncmp(argv[i], "polygon=", 8) == 0) {
                polygon = argv[i] + 8;
            } else if (strncmp(argv[i], "inertia=", 8) == 0) {
                inertia = atoi(argv[i] + 8);
            } else if (strncmp(argv[i], "loiter=", 7) == 0) {
                loiter = atoi(argv[i] + 7);
            } else if (strcmp(argv[i], "preclusive=yes") == 0) {
                preclusive = true;
            } else if (strcmp(argv[i], "preclusive=no") == 0) {
                preclusive = false;
            } else {
                (void)fprintf(stderr, "kilix-nvr: %s: unknown zone setting\n",
                              argv[i]);
                return 1;
            }
        }
        if (polygon != NULL &&
            knvr_polygon_parse(polygon, polygon_xy, ZONE_POLYGON_MAX) == 0u) {
            (void)fprintf(stderr,
                          "kilix-nvr: polygon is x,y pairs from 0 to 1, at "
                          "least three points\n");
            return 1;
        }
        if (inertia < 1 || inertia > 1000 || loiter < 0 || loiter > 86400) {
            (void)fprintf(stderr,
                          "kilix-nvr: inertia is 1 to 1000, loiter 0 to "
                          "86400\n");
            return 1;
        }
        /* A new map has to be the size of what it describes, and only the
         * camera can say what that is. */
        if (stat(path, &existing) != 0) {
            if (polygon != NULL) {
                /* A normalised polygon needs no frame: the map is made at
                 * the motion geometry, which is what it is consulted at,
                 * and no extra stream is opened on a camera that may
                 * refuse one. */
                width = KNVR_MOTION_WIDTH;
                height = KNVR_MOTION_HEIGHT;
            } else if (!grab_frame(name, NULL, &width, &height)) {
                return 1;
            }
        }
        if (!knvr_zones_define(path, argv[2], width, height, inertia,
                               preclusive, loiter, &region, &reason)) {
            (void)fprintf(stderr, "kilix-nvr: %s\n",
                          reason != NULL ? reason : "cannot add that zone");
            return 1;
        }
        /* Attaching it too, because a zone map the camera does not read
         * is the one mistake this command exists to prevent. */
        if (camera.zones[0] == '\0') {
            (void)snprintf(camera.zones, sizeof(camera.zones), "%s.png",
                           name);
            if (!knvr_config_put(config, &camera)) {
                (void)fprintf(stderr,
                              "kilix-nvr: zone added but %s could not be "
                              "pointed at it\n", name);
                return 1;
            }
        }
        if (required && !knvr_zones_set_required(path, argv[2], true, &reason)) {
            (void)fprintf(stderr, "kilix-nvr: %s\n",
                          reason != NULL ? reason : "cannot mark it required");
            return 1;
        }
        if (polygon != NULL) {
            const size_t points =
                knvr_polygon_parse(polygon, polygon_xy, ZONE_POLYGON_MAX);
            size_t painted = 0u;

            if (!knvr_mask_paint_polygon(path, region, polygon_xy, points,
                                         false, 0, 0, 0, &painted, &reason)) {
                (void)fprintf(stderr, "kilix-nvr: %s\n",
                              reason != NULL ? reason : "cannot paint it");
                return 1;
            }
            (void)printf("%s: zone %s is region %u, %zu cells%s\n", name,
                         argv[2], region, painted,
                         required ? ", required" : "");
            return 0;
        }
        (void)printf("%s: zone %s is region %u; paint it with "
                     "`kilix-nvr zone paint %s` and press %u\n", name,
                     argv[2], region, name, region);
        return 0;
    }

    if (strcmp(action, "require") == 0) {
        const char *reason = NULL;

        if (argc != 4 || (strcmp(argv[3], "yes") != 0 &&
                          strcmp(argv[3], "no") != 0)) {
            return usage(stderr);
        }
        if (!knvr_zones_set_required(path, argv[2],
                                     strcmp(argv[3], "yes") == 0, &reason)) {
            (void)fprintf(stderr, "kilix-nvr: %s\n",
                          reason != NULL ? reason : "cannot change that zone");
            return 1;
        }
        (void)printf("%s: zone %s %s required\n", name, argv[2],
                     strcmp(argv[3], "yes") == 0 ? "is" : "is not");
        return 0;
    }

    if (strcmp(action, "polygon") == 0) {
        const char *reason = NULL;
        uint8_t region;
        size_t points;
        size_t painted = 0u;

        if (argc != 4) {
            return usage(stderr);
        }
        region = knvr_zones_region_named(path, argv[2]);
        points = knvr_polygon_parse(argv[3], polygon_xy, ZONE_POLYGON_MAX);
        if (region == 0u || points == 0u) {
            (void)fprintf(stderr, "kilix-nvr: %s\n",
                          region == 0u ? "no zone with that name"
                                       : "polygon is x,y pairs from 0 to 1");
            return 1;
        }
        if (!knvr_mask_paint_polygon(path, region, polygon_xy, points, false,
                                     0, 0, 0, &painted, &reason)) {
            (void)fprintf(stderr, "kilix-nvr: %s\n",
                          reason != NULL ? reason : "cannot paint it");
            return 1;
        }
        (void)printf("%s: painted %zu cells into zone %s\n", name, painted,
                     argv[2]);
        return 0;
    }
    return usage(stderr);
}

/*
 * Frigate-notation polygons into the motion mask.  The mask has to be
 * the motion detector's own frame size exactly - the watch refuses any
 * other - so a new one is made at that size with one cell per pixel.
 */
static int command_mask_polygon(knvr_config *config, int argc, char **argv)
{
    knvr_camera camera;
    char directory[KNVR_PATH_MAX];
    char path[KNVR_PATH_MAX];
    size_t total = 0u;

    if (argc < 2) {
        return usage(stderr);
    }
    if (!knvr_config_get(config, argv[0], &camera)) {
        (void)fprintf(stderr, "kilix-nvr: no camera named '%s'\n", argv[0]);
        return 1;
    }
    if (camera.mask[0] == '\0') {
        (void)snprintf(camera.mask, sizeof(camera.mask), "%s.png", argv[0]);
    }
    if (!knvr_paths_subdir(directory, sizeof(directory), "masks") ||
        snprintf(path, sizeof(path), "%s/%s", directory, camera.mask) >=
            (int)sizeof(path)) {
        return 1;
    }
    for (int i = 1; i < argc; i++) {
        const size_t points =
            knvr_polygon_parse(argv[i], polygon_xy, ZONE_POLYGON_MAX);
        const char *reason = NULL;
        size_t painted = 0u;

        if (points == 0u) {
            (void)fprintf(stderr,
                          "kilix-nvr: %s: polygon is x,y pairs from 0 to 1\n",
                          argv[i]);
            return 1;
        }
        if (!knvr_mask_paint_polygon(path, 1u, polygon_xy, points, true,
                                     KNVR_MOTION_WIDTH, KNVR_MOTION_HEIGHT, 1,
                                     &painted, &reason)) {
            (void)fprintf(stderr, "kilix-nvr: %s\n",
                          reason != NULL ? reason : "cannot paint the mask");
            return 1;
        }
        total += painted;
    }
    if (!knvr_config_put(config, &camera)) {
        (void)fprintf(stderr, "kilix-nvr: mask painted but %s could not be "
                              "pointed at it\n", argv[0]);
        return 1;
    }
    (void)printf("%s: masked %zu pixels of %dx%d in %s\n", argv[0], total,
                 KNVR_MOTION_WIDTH, KNVR_MOTION_HEIGHT, path);
    return 0;
}

static int command_snapshots(int argc, char **argv)
{
    static knvr_snapshot shots[200];
    knvr_store *store = NULL;
    const char *camera = "";
    size_t limit = 20u;
    size_t count = 0u;
    int64_t event = 0;
    bool one = false;

    for (int i = 0; i < argc; i++) {
        if (strcmp(argv[i], "--limit") == 0 && i + 1 < argc) {
            limit = (size_t)strtoul(argv[++i], NULL, 10);
        } else if (strcmp(argv[i], "--event") == 0 && i + 1 < argc) {
            if (!decimal_argument(argv[++i], 1, INT64_MAX, &event)) return usage(stderr);
            one = true;
        } else {
            camera = argv[i];
        }
    }
    if (limit == 0u || limit > sizeof(shots) / sizeof(shots[0])) {
        limit = sizeof(shots) / sizeof(shots[0]);
    }
    if (!open_event_store(&store)) {
        return 1;
    }
    if (!knvr_store_snapshots(store, camera, event, shots, limit, &count)) {
        knvr_store_close(store);
        return 1;
    }
    knvr_store_close(store);
    if (one) {
        if (count == 0u) {
            (void)fprintf(stderr, "kilix-nvr: event %lld has no snapshot\n",
                          (long long)event);
            return 1;
        }
        (void)printf("%s\n", shots[0].path);
        return 0;
    }
    if (count == 0u) {
        (void)printf("no snapshots yet\n");
        return 0;
    }
    (void)printf("%-7s %-14s %-20s %-10s %-6s %s\n", "EVENT", "CAMERA",
                 "AT", "LABEL", "SCORE", "PATH");
    for (size_t i = 0u; i < count; i++) {
        char when[32];
        const time_t at = (time_t)shots[i].at;
        struct tm local;

        (void)localtime_r(&at, &local);
        (void)strftime(when, sizeof(when), "%Y-%m-%d %H:%M:%S", &local);
        (void)printf("%-7lld %-14s %-20s %-10s %-6.2f %s\n",
                     (long long)shots[i].event, shots[i].camera, when,
                     shots[i].label, shots[i].score, shots[i].path);
    }
    return 0;
}

/* ---------------------------- custom detectors --------------------------- */

static void print_detector(const knvr_detector *detector, bool tsv)
{
    if (tsv) {
        (void)printf("%s\t%s\t%s\t%.2f\t%d\t%s\t%d\n", detector->camera,
                     detector->name, knvr_detector_mode_name(detector->mode),
                     detector->min_score, detector->interval,
                     detector->labels, detector->repeat);
        return;
    }
    (void)printf("%-16s %-16s mode=%s min_score=%.2f interval=%d repeat=%d"
                 "%s%s\n",
                 detector->camera, detector->name,
                 knvr_detector_mode_name(detector->mode), detector->min_score,
                 detector->interval, detector->repeat,
                 detector->labels[0] != '\0' ? " labels=" : "",
                 detector->labels);
}

static int command_detector(knvr_config *config, int argc, char **argv)
{
    const char *action = argc > 0 ? argv[0] : "list";

    if (strcmp(action, "list") == 0) {
        knvr_detector all[KNVR_DETECTOR_MAX];
        const char *camera = NULL;
        bool tsv = false;
        size_t total = 0u;

        for (int i = 1; i < argc; i++) {
            if (strcmp(argv[i], "--tsv") == 0) {
                tsv = true;
            } else if (camera == NULL) {
                camera = argv[i];
            } else {
                return usage(stderr);
            }
        }
        if (!knvr_config_detector_list(config, camera, all,
                                       KNVR_DETECTOR_MAX, &total)) {
            (void)fprintf(stderr, "kilix-nvr: cannot list detectors\n");
            return 1;
        }
        for (size_t i = 0u; i < total && i < KNVR_DETECTOR_MAX; i++) {
            print_detector(&all[i], tsv);
        }
        if (total == 0u && !tsv) {
            (void)printf("no custom detectors\n");
        }
        return 0;
    }
    if (argc < 3) {
        return usage(stderr);
    }
    if (strcmp(action, "remove") == 0) {
        if (argc != 3) {
            return usage(stderr);
        }
        if (!knvr_config_detector_remove(config, argv[1], argv[2])) {
            (void)fprintf(stderr, "kilix-nvr: %s\n",
                          knvr_config_error(config) != NULL
                              ? knvr_config_error(config)
                              : "that camera has no such detector");
            return 1;
        }
        (void)printf("%s: %s removed\n", argv[1], argv[2]);
        return 0;
    }
    if (strcmp(action, "add") == 0 || strcmp(action, "set") == 0) {
        const bool adding = strcmp(action, "add") == 0;
        knvr_detector detector;
        knvr_camera camera;
        bool ok;

        if (adding) {
            if (!knvr_detector_init(&detector, argv[1], argv[2])) {
                (void)fprintf(stderr, "kilix-nvr: camera or detector name too long\n");
                return 2;
            }
        } else if (!knvr_config_detector_get(config, argv[1], argv[2],
                                             &detector)) {
            (void)fprintf(stderr,
                          "kilix-nvr: that camera has no such detector\n");
            return 1;
        }
        for (int i = 3; i < argc; i++) {
            const char *reason = NULL;

            if (!knvr_detector_set(&detector, argv[i], &reason)) {
                (void)fprintf(stderr, "kilix-nvr: invalid assignment: %s\n",
                              reason != NULL ? reason : "refused");
                return 2;
            }
        }
        ok = adding ? knvr_config_detector_add(config, &detector)
                    : knvr_config_detector_put(config, &detector);
        if (!ok) {
            (void)fprintf(stderr, "kilix-nvr: %s\n",
                          knvr_config_error(config) != NULL
                              ? knvr_config_error(config)
                              : "cannot save the detector");
            return 1;
        }
        print_detector(&detector, false);
        if (detector.labels[0] == '\0') {
            char named[KNVR_DETECTOR_LABELS_MAX];

            knvr_custom_probe_labels(detector.name, named, sizeof(named));
            if (named[0] != '\0') {
                (void)printf("labels from the detector: %s\n", named);
            } else {
                (void)printf("note: the detector names no classes; they "
                             "show as \"class N\" until labels= is set\n");
            }
        }
        if (knvr_config_get(config, detector.camera, &camera)) {
            if (detector.mode == KNVR_DETECTOR_MOTION && !camera.motion && camera.record != KNVR_RECORD_MOTION) {
                (void)printf("note: %s has motion=off, so a motion "
                             "detector never runs; set motion=on\n",
                             camera.name);
            }
            if (detector.mode == KNVR_DETECTOR_SWEEP &&
                camera.record != KNVR_RECORD_CONTINUOUS && camera.record != KNVR_RECORD_MOTION &&
                !(camera.record == KNVR_RECORD_CLIPS &&
                  camera.video_days > 0)) {
                (void)printf("note: %s keeps no full video to sweep; use "
                             "record=continuous or video_days\n",
                             camera.name);
            }
        }
        return 0;
    }
    return usage(stderr);
}

static int command_findings(int argc, char **argv)
{
    knvr_store *store = NULL;
    knvr_finding *rows;
    const char *camera = "";
    const char *detector = "";
    long limit = 50;
    bool tsv = false;
    size_t total = 0u;

    for (int i = 0; i < argc; i++) {
        if (strcmp(argv[i], "--camera") == 0 && i + 1 < argc) {
            camera = argv[++i];
        } else if (strcmp(argv[i], "--detector") == 0 && i + 1 < argc) {
            detector = argv[++i];
        } else if (strcmp(argv[i], "--limit") == 0 && i + 1 < argc) {
            char *end = NULL;

            limit = strtol(argv[++i], &end, 10);
            if (*end != '\0' || limit < 1 || limit > 100000) {
                (void)fprintf(stderr, "kilix-nvr: --limit is 1 to 100000\n");
                return 2;
            }
        } else if (strcmp(argv[i], "--tsv") == 0) {
            tsv = true;
        } else {
            return usage(stderr);
        }
    }
    rows = calloc((size_t)limit, sizeof(*rows));
    if (rows == NULL) {
        fprintf(stderr, "kilix-nvr: cannot allocate findings\n");
        return 1;
    }
    if (!open_event_store(&store)) {
        free(rows);
        return 1;
    }
    if (!knvr_store_findings(store, camera, detector, rows, (size_t)limit,
                             &total)) {
        (void)fprintf(stderr, "kilix-nvr: cannot read findings\n");
        free(rows);
        knvr_store_close(store);
        return 1;
    }
    for (size_t i = 0u; i < total && i < (size_t)limit; i++) {
        const knvr_finding *row = &rows[i];

        if (tsv) {
            /* id last, so earlier readers of the columns still work */
            (void)printf("%s\t%s\t%lld\t%s\t%.2f\t%s\t%lld\n", row->camera,
                         row->detector, (long long)row->at, row->label,
                         (double)row->score, row->mode, (long long)row->id);
        } else {
            char when[32];
            const time_t at = (time_t)row->at;
            struct tm local;

            (void)strftime(when, sizeof(when), "%Y-%m-%d %H:%M:%S",
                           localtime_r(&at, &local));
            (void)printf("%s  %-16s %-12s %-16s %.2f %-6s #%lld\n", when,
                         row->camera, row->detector, row->label,
                         (double)row->score, row->mode, (long long)row->id);
        }
    }
    if (total == 0u && !tsv) {
        (void)printf("no findings\n");
    }
    free(rows);
    knvr_store_close(store);
    return 0;
}

static int command_verdict(int argc, char **argv)
{
    knvr_store *store = NULL;
    const char *label = "";
    char *end = NULL;
    long long id;
    bool ok;

    if (argc < 2) {
        return usage(stderr);
    }
    id = strtoll(argv[0], &end, 10);
    if (*end != '\0' || id < 1) {
        (void)fprintf(stderr, "kilix-nvr: a finding id is a positive number "
                              "(kilix-nvr findings shows them)\n");
        return 2;
    }
    for (int i = 2; i < argc; i++) {
        if (strcmp(argv[i], "--label") == 0 && i + 1 < argc) {
            label = argv[++i];
        } else {
            return usage(stderr);
        }
    }
    if (strlen(label) >= KNVR_CLASS_NAME_MAX || strpbrk(label, "\t\n") != NULL) {
        (void)fprintf(stderr, "kilix-nvr: that label is not usable\n");
        return 2;
    }
    if (!open_event_store(&store)) {
        return 1;
    }
    ok = knvr_store_set_verdict(store, (int64_t)id, argv[1], label,
                                (int64_t)time(NULL));
    if (!ok) {
        (void)fprintf(stderr, "kilix-nvr: %s\n", knvr_store_error(store));
    }
    knvr_store_close(store);
    if (ok) {
        (void)printf("finding %lld: %s%s%s\n", id, argv[1],
                     label[0] != '\0' ? ", it is " : "", label);
    }
    return ok ? 0 : 1;
}

static int command_retrain(int argc, char **argv)
{
    knvr_store *store = NULL;
    bool ok;

    if (argc != 1 || argv[0][0] == '\0' || strpbrk(argv[0], "/\t\n ") != NULL) {
        return usage(stderr);
    }
    if (!open_event_store(&store)) {
        return 1;
    }
    ok = knvr_store_request_retrain(store, argv[0], (int64_t)time(NULL));
    if (!ok) {
        (void)fprintf(stderr, "kilix-nvr: %s\n", knvr_store_error(store));
    }
    knvr_store_close(store);
    if (ok) {
        (void)printf("asked for %s to be retrained\n", argv[0]);
    }
    return ok ? 0 : 1;
}

/* "A,B,C,D" or "AxB" into ints. */
static bool parse_ints(const char *text, int *out, int count, char separator)
{
    const char *at = text;

    for (int i = 0; i < count; i++) {
        char *end = NULL;
        long value = strtol(at, &end, 10);

        if (end == at || value < 0 || value > 100000 ||
            (i + 1 < count ? *end != separator : *end != '\0')) {
            return false;
        }
        out[i] = (int)value;
        at = end + 1;
    }
    return true;
}

typedef struct label_input {
    const unsigned char *next;
    size_t remaining;
} label_input;

static void read_label_bytes(png_structp png, png_bytep destination, png_size_t size)
{
    label_input *input = png_get_io_ptr(png);
    if (size > input->remaining) png_error(png, "incomplete frame");
    memcpy(destination, input->next, size);
    input->next += size;
    input->remaining -= size;
}

/* Decode through IEND without allocating a second full-size image. */
static bool valid_label_png(const unsigned char *data, size_t length, const int frame[2])
{
    label_input input = {data, length};
    png_structp png = png_create_read_struct(PNG_LIBPNG_VER_STRING, NULL, NULL, NULL);
    if (png == NULL) return false;
    png_infop info = png_create_info_struct(png);
    if (info == NULL || setjmp(png_jmpbuf(png)) != 0) {
        png_destroy_read_struct(&png, &info, NULL);
        return false;
    }
    png_set_read_fn(png, &input, read_label_bytes);
    png_set_crc_action(png, PNG_CRC_ERROR_QUIT, PNG_CRC_ERROR_QUIT);
    png_read_info(png, info);
    bool ok = png_get_image_width(png, info) == (unsigned)frame[0] &&
              png_get_image_height(png, info) == (unsigned)frame[1];
    if (ok) {
        int passes = png_set_interlace_handling(png);
        png_read_update_info(png, info);
        for (int pass = 0; pass < passes; pass++)
            for (int row = 0; row < frame[1]; row++)
                png_read_row(png, NULL, NULL);
        png_read_end(png, info);
        ok = input.remaining == 0;
    }
    png_destroy_read_struct(&png, &info, NULL);
    return ok;
}

static int command_label(knvr_config *config, int argc, char **argv)
{
    knvr_camera camera;
    knvr_finding finding;
    knvr_store *store = NULL;
    char directory[KNVR_PATH_MAX];
    char path[KNVR_PATH_MAX + KNVR_NAME_MAX + 48];
    char partial[sizeof(path) + 8];
    int box[4], frame[2] = {0, 0};
    int64_t at = (int64_t)time(NULL);
    static unsigned char image[32u * 1024u * 1024u];
    size_t length;
    FILE *out;
    bool ok;

    if (argc < 4 || !parse_ints(argv[3], box, 4, ',')) {
        return usage(stderr);
    }
    for (int i = 4; i < argc; i++) {
        if (strcmp(argv[i], "--frame") == 0 && i + 1 < argc &&
            parse_ints(argv[i + 1], frame, 2, 'x')) {
            i++;
        } else if (strcmp(argv[i], "--at") == 0 && i + 1 < argc) {
            /* Unix time, whole or fractional; findings keep whole seconds. */
            char *end = NULL;
            double value = strtod(argv[++i], &end);

            if (end == argv[i] || *end != '\0' || !(value >= 1.0) ||
                value > 9.0e15) {
                (void)fprintf(stderr, "kilix-nvr: --at takes a Unix time in "
                                      "seconds, such as 1764547200 or "
                                      "1764547200.25\n");
                return 2;
            }
            at = (int64_t)value;
        } else {
            return usage(stderr);
        }
    }
    if (!knvr_config_get(config, argv[0], &camera)) {
        (void)fprintf(stderr, "kilix-nvr: no camera named '%s'\n", argv[0]);
        return 2;
    }
    if (frame[0] < 16 || frame[1] < 16 || box[2] < 2 || box[3] < 2 ||
        box[0] + box[2] > frame[0] || box[1] + box[3] > frame[1]) {
        (void)fprintf(stderr, "kilix-nvr: the box must lie inside a --frame "
                              "of at least 16x16\n");
        return 2;
    }
    if (strlen(argv[1]) >= KNVR_STORE_LABEL_MAX ||
        strpbrk(argv[1], "/\t\n ") != NULL || argv[1][0] == '\0' ||
        strlen(argv[2]) >= KNVR_CLASS_NAME_MAX ||
        strpbrk(argv[2], "\t\n") != NULL || argv[2][0] == '\0') {
        (void)fprintf(stderr, "kilix-nvr: that detector or class is not usable\n");
        return 2;
    }
    length = fread(image, 1u, sizeof(image), stdin);
    if (!feof(stdin) || ferror(stdin) || !valid_label_png(image, length, frame)) {
        (void)fprintf(stderr, "kilix-nvr: the frame (a PNG under 32 MB) "
                              "goes on standard input\n");
        return 2;
    }
    /* The very picture the box was drawn on: footage at that second may
     * be a frame off, and a moving animal would leave the box. */
    if (!knvr_paths_subdir(directory, sizeof(directory), "labels")) {
        (void)fprintf(stderr, "kilix-nvr: cannot make the labels folder\n");
        return 1;
    }
    /* One frame per camera and second: a label in a second already taken
     * moves to the next free one rather than replacing that frame. */
    (void)snprintf(partial, sizeof(partial), "%s/.label-XXXXXX", directory);
    int fd = mkstemp(partial);
    if (fd < 0) return 1;
    out = fdopen(fd, "wb");
    if (out == NULL) {
        (void)close(fd);
        (void)unlink(partial);
        return 1;
    }
    ok = fwrite(image, 1u, length, out) == length;
    if (fclose(out) != 0) ok = false;
    bool published = false;
    for (int step = 0; ok && step < 60; step++) {
        (void)snprintf(path, sizeof(path), "%s/%s-%lld.png", directory,
                       argv[0], (long long)(at + step));
        if (link(partial, path) == 0) {
            published = true;
            if (step > 0) (void)fprintf(stderr, "kilix-nvr: a label is already stored "
                                        "at %lld; this one is at %lld\n",
                                        (long long)at, (long long)(at + step));
            at += step;
            break;
        }
        if (errno != EEXIST) break;
    }
    (void)unlink(partial);
    if (!published) {
        (void)fprintf(stderr, "kilix-nvr: cannot reserve a frame in that minute\n");
        return 1;
    }
    (void)memset(&finding, 0, sizeof(finding));
    (void)snprintf(finding.camera, sizeof(finding.camera), "%s", argv[0]);
    (void)snprintf(finding.detector, sizeof(finding.detector), "%s", argv[1]);
    (void)snprintf(finding.label, sizeof(finding.label), "%s", argv[2]);
    (void)snprintf(finding.mode, sizeof(finding.mode), "%s", "manual");
    finding.at = at;
    finding.score = 1.0f;
    finding.x = box[0];
    finding.y = box[1];
    finding.w = box[2];
    finding.h = box[3];
    finding.frame_w = frame[0];
    finding.frame_h = frame[1];
    if (!open_event_store(&store)) {
        (void)unlink(path);
        return 1;
    }
    int64_t id;
    ok = knvr_store_add_manual_finding(store, &finding, &id);
    if (ok) {
        (void)printf("finding %lld: %s, drawn by hand\n", (long long)id, argv[2]);
    } else {
        (void)unlink(path);
        (void)fprintf(stderr, "kilix-nvr: %s\n", knvr_store_error(store));
    }
    knvr_store_close(store);
    return ok ? 0 : 1;
}

static int command_sweep(knvr_config *config, int argc, char **argv)
{
    knvr_store *store = NULL;
    knvr_sweep_stats stats;
    const char *camera = NULL;
    long budget = 0;
    bool verbose = false;
    bool ok;

    for (int i = 0; i < argc; i++) {
        if (strcmp(argv[i], "--budget") == 0 && i + 1 < argc) {
            char *end = NULL;

            budget = strtol(argv[++i], &end, 10);
            if (*end != '\0' || budget < 0 || budget > 86400) {
                (void)fprintf(stderr,
                              "kilix-nvr: --budget is 0 to 86400 seconds\n");
                return 2;
            }
        } else if (strcmp(argv[i], "--verbose") == 0) {
            verbose = true;
        } else if (camera == NULL && argv[i][0] != '-') {
            camera = argv[i];
        } else {
            return usage(stderr);
        }
    }
    if (!open_event_store(&store)) {
        return 1;
    }
    ok = knvr_sweep(config, store, camera, (int)budget, verbose, &stats);
    knvr_store_close(store);
    if (!ok) {
        (void)fprintf(stderr, "kilix-nvr: cannot sweep\n");
        return 1;
    }
    (void)printf("swept %zu segment%s, %zu frame%s, %zu finding%s%s\n",
                 stats.segments, stats.segments == 1u ? "" : "s",
                 stats.frames, stats.frames == 1u ? "" : "s",
                 stats.findings, stats.findings == 1u ? "" : "s",
                 stats.failed > 0u ? ", some segments unreadable" : "");
    return 0;
}

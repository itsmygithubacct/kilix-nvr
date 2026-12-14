#define _POSIX_C_SOURCE 200809L

#include "knvr_config.h"
#include "knvr_custom.h"
#include "knvr_paths.h"
#include "knvr_store.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sqlite3.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <utime.h>
#include <unistd.h>

#define CHECK(condition)                                                      \
    do {                                                                      \
        if (!(condition)) {                                                   \
            (void)fprintf(stderr, "%s:%d: check failed: %s\n",                \
                          __FILE__, __LINE__, #condition);                    \
            return false;                                                     \
        }                                                                     \
    } while (false)

static const char *CONFIG = "build/test-custom-config.db";
static const char *EVENTS = "build/test-custom-events.db";

static bool fresh(knvr_config **config, knvr_store **store)
{
    (void)remove(CONFIG);
    (void)remove(EVENTS);
    return knvr_config_open(config, CONFIG) &&
           (store == NULL || knvr_store_open(store, EVENTS));
}

static bool test_attachments_round_trip(void)
{
    knvr_config *config = NULL;
    knvr_detector detector;
    knvr_detector listed[4];
    size_t count = 0u;

    CHECK(fresh(&config, NULL));
    CHECK(knvr_config_add(config, "porch"));
    CHECK(knvr_config_add(config, "yard"));

    knvr_detector_init(&detector, "porch", "plates");
    CHECK(detector.mode == KNVR_DETECTOR_MOTION);
    CHECK(detector.repeat == KNVR_DEFAULT_DETECTOR_REPEAT);
    CHECK(knvr_detector_set(&detector, "mode=live", NULL));
    CHECK(knvr_detector_set(&detector, "interval=5", NULL));
    CHECK(knvr_detector_set(&detector, "labels=plate,sign", NULL));
    CHECK(knvr_config_detector_add(config, &detector));
    /* Twice is refused, not silently overwritten. */
    CHECK(!knvr_config_detector_add(config, &detector));

    knvr_detector_init(&detector, "yard", "chickens");
    CHECK(knvr_detector_set(&detector, "mode=sweep", NULL));
    CHECK(knvr_config_detector_add(config, &detector));

    /* An unknown camera cannot have a detector. */
    knvr_detector_init(&detector, "nowhere", "plates");
    CHECK(!knvr_config_detector_add(config, &detector));

    CHECK(knvr_config_detector_get(config, "porch", "plates", &detector));
    CHECK(detector.mode == KNVR_DETECTOR_LIVE);
    CHECK(detector.interval == 5);
    CHECK(strcmp(detector.labels, "plate,sign") == 0);

    CHECK(knvr_detector_set(&detector, "min_score=0.8", NULL));
    CHECK(knvr_detector_set(&detector, "repeat=120", NULL));
    CHECK(knvr_config_detector_put(config, &detector));
    CHECK(knvr_config_detector_get(config, "porch", "plates", &detector));
    CHECK(detector.min_score > 0.79 && detector.min_score < 0.81);
    CHECK(detector.repeat == 120);

    CHECK(knvr_config_detector_list(config, NULL, listed, 4u, &count));
    CHECK(count == 2u);
    CHECK(strcmp(listed[0].camera, "porch") == 0);
    CHECK(strcmp(listed[1].name, "chickens") == 0);
    CHECK(knvr_config_detector_list(config, "yard", listed, 4u, &count));
    CHECK(count == 1u);

    /* A removed camera takes its detectors with it. */
    CHECK(knvr_config_remove(config, "yard"));
    CHECK(knvr_config_detector_list(config, NULL, listed, 4u, &count));
    CHECK(count == 1u);

    CHECK(knvr_config_detector_remove(config, "porch", "plates"));
    CHECK(!knvr_config_detector_remove(config, "porch", "plates"));
    knvr_config_close(config);
    return true;
}

static bool test_detector_name_collision(void)
{
    knvr_config *config = NULL;
    knvr_detector detector;
    CHECK(fresh(&config, NULL));
    CHECK(knvr_config_add(config, "cam1"));
    knvr_detector_init(&detector, "cam1", "side-door");
    CHECK(knvr_config_detector_add(config, &detector));
    knvr_detector_init(&detector, "cam1", "side_door");
    CHECK(!knvr_config_detector_add(config, &detector));
    CHECK(strstr(knvr_config_error(config), "override") != NULL);
    knvr_config_close(config);
    return true;
}

static bool test_settings_refuse(void)
{
    knvr_detector detector;
    const char *reason = NULL;
    char label[32];

    knvr_detector_init(&detector, "porch", "plates");
    CHECK(!knvr_detector_set(&detector, "mode=always", &reason));
    CHECK(reason != NULL);
    CHECK(!knvr_detector_set(&detector, "interval=0", NULL));
    CHECK(!knvr_detector_set(&detector, "min_score=2", NULL));
    CHECK(!knvr_detector_set(&detector, "colour=red", NULL));
    CHECK(!knvr_detector_set(&detector, "labels=a\tb", NULL));
    CHECK(!knvr_detector_name_is_safe("Plates"));
    CHECK(!knvr_detector_name_is_safe("a/b"));
    CHECK(!knvr_detector_name_is_safe(""));
    CHECK(knvr_detector_name_is_safe("licence-plates_2"));

    CHECK(knvr_detector_set(&detector, "labels=plate,,sign", NULL));
    knvr_detector_label(&detector, 0, label, sizeof(label));
    CHECK(strcmp(label, "plate") == 0);
    knvr_detector_label(&detector, 1, label, sizeof(label));
    CHECK(strcmp(label, "class 1") == 0);
    knvr_detector_label(&detector, 2, label, sizeof(label));
    CHECK(strcmp(label, "sign") == 0);
    knvr_detector_label(&detector, 7, label, sizeof(label));
    CHECK(strcmp(label, "class 7") == 0);
    return true;
}

static bool test_command_resolution(void)
{
    char storage[256];
    const char *argv[KNVR_CUSTOM_WORDS_MAX];

    CHECK(setenv("KILIX_DETECTOR_LICENCE_PLATES", "python3 x.py --fast", 1) ==
          0);
    CHECK(knvr_custom_command("licence-plates", storage, sizeof(storage),
                              argv, KNVR_CUSTOM_WORDS_MAX));
    CHECK(strcmp(argv[0], "python3") == 0);
    CHECK(strcmp(argv[2], "--fast") == 0);
    CHECK(argv[3] == NULL);
    FILE *tool = fopen("build/test provider", "w");
    CHECK(tool != NULL);
    CHECK(fputs("#!/bin/sh\n"
                "for expected in a b c d e f g h i j k l; do\n"
                "  [ \"$1\" = \"$expected\" ] || exit 1\n  shift\ndone\n"
                "if [ \"$1\" = --labels ]; then echo fixture; exit; fi\n"
                "exec python3 tests/fixture_providers.py object\n", tool) >= 0);
    CHECK(fclose(tool) == 0 && chmod("build/test provider", 0700) == 0);
    const char *command = "'build/test provider' a b c d e f g h i j k l";
    CHECK(setenv("KILIX_DETECTOR_LICENCE_PLATES", command, 1) == 0);
    char labels[64];
    knvr_custom_probe_labels("licence-plates", labels, sizeof(labels));
    CHECK(strcmp(labels, "fixture") == 0);
    CHECK(knvr_custom_command("licence-plates", storage, sizeof(storage), argv, KNVR_CUSTOM_WORDS_MAX));
    kod_options options;
    kod_detector *engine = NULL;
    kod_options_init(&options);
    options.argv = argv;
    CHECK(kod_open(&engine, &options));
    static uint8_t pixels[320 * 320 * 4];
    kod_box boxes[KOD_BOX_MAX];
    size_t seen = 0;
    CHECK(kod_detect(engine, pixels, 320, 320, boxes, KOD_BOX_MAX, &seen));
    CHECK(seen > 0);
    kod_close(engine);
    CHECK(setenv("KILIX_DETECTOR_LICENCE_PLATES", "a b c d e f g h i j k l m n", 1) == 0);
    CHECK(!knvr_custom_command("licence-plates", storage, sizeof(storage), argv, KNVR_CUSTOM_WORDS_MAX));
    CHECK(unsetenv("KILIX_DETECTOR_LICENCE_PLATES") == 0);

    CHECK(knvr_custom_command("licence-plates", storage, sizeof(storage),
                              argv, KNVR_CUSTOM_WORDS_MAX));
    CHECK(strstr(argv[0], "kilix-detect-licence-plates") != NULL);
    CHECK(argv[1] == NULL);
    CHECK(!knvr_custom_command("../x", storage, sizeof(storage), argv,
                               KNVR_CUSTOM_WORDS_MAX));
    return true;
}

static bool test_class_names(void)
{
    knvr_config *config = NULL;
    knvr_store *store = NULL;
    knvr_detector detector;
    knvr_finding rows[2];
    kod_box boxes[2] = {{.score = 1}, {.score = 1, .class_id = 1}};
    size_t count = 0;
    CHECK(fresh(&config, &store));
    knvr_detector_init(&detector, "cam1", "fixture");
    detector.mode = KNVR_DETECTOR_SWEEP;
    CHECK(knvr_detector_set(&detector,
        "labels=abcdefghijklmnopqrstuvwxyz01234X,abcdefghijklmnopqrstuvwxyz01234Y", NULL));
    CHECK(knvr_custom_record(store, &detector, boxes, 2, 100, 32, 32, NULL, NULL) == 2);
    CHECK(knvr_store_findings(store, "cam1", "fixture", rows, 2, &count));
    CHECK(count == 2 && strcmp(rows[0].label, rows[1].label) != 0);
    CHECK(setenv("KILIX_DETECTOR_FIXTURE", "python3 tools/kilix-coral-detect", 1) == 0);
    knvr_custom_probe_labels("fixture", detector.labels, sizeof(detector.labels));
    char last[32];
    knvr_detector_label(&detector, 79, last, sizeof(last));
    CHECK(strcmp(last, "toothbrush") == 0);
    CHECK(unsetenv("KILIX_DETECTOR_FIXTURE") == 0);
    knvr_store_close(store);
    knvr_config_close(config);
    return true;
}

static bool test_findings_store(void)
{
    knvr_config *config = NULL;
    knvr_store *store = NULL;
    knvr_detector detector;
    knvr_finding rows[8];
    kod_box boxes[2];
    size_t count = 0u;
    bool done = true;
    const int64_t now = (int64_t)time(NULL);

    CHECK(fresh(&config, &store));
    knvr_detector_init(&detector, "porch", "plates");
    CHECK(knvr_detector_set(&detector, "labels=plate", NULL));
    (void)memset(boxes, 0, sizeof(boxes));
    boxes[0].class_id = 0;
    boxes[0].score = 0.9f;
    boxes[0].at.w = 10;
    boxes[1].class_id = 3;
    boxes[1].score = 0.2f;   /* below min_score */

    CHECK(knvr_custom_record(store, &detector, boxes, 2u, now - 100, 640, 360,
                             NULL, NULL) == 1u);
    /* The same label inside the repeat window is not stored again. */
    CHECK(knvr_custom_record(store, &detector, boxes, 1u, now - 90, 640, 360,
                             NULL, NULL) == 0u);
    CHECK(knvr_custom_record(store, &detector, boxes, 1u, now, 640, 360, NULL, NULL) ==
          1u);

    CHECK(knvr_store_findings(store, "porch", "", rows, 8u, &count));
    CHECK(count == 2u);
    CHECK(rows[0].at == now);
    CHECK(strcmp(rows[0].label, "plate") == 0);
    CHECK(strcmp(rows[0].mode, "motion") == 0);
    CHECK(rows[0].w == 10);
    CHECK(rows[0].frame_w == 640 && rows[0].frame_h == 360);
    CHECK(rows[0].id > 0 && rows[1].id > 0 && rows[0].id != rows[1].id);
    /* A person's verdict on a finding. */
    CHECK(knvr_store_set_verdict(store, rows[0].id, "disagree", "cat", now));
    CHECK(knvr_store_set_verdict(store, rows[0].id, "agree", "", now));
    CHECK(knvr_store_set_verdict(store, rows[1].id, "agree", "", now));
    CHECK(knvr_store_set_verdict(store, rows[1].id, "clear", "", now));
    CHECK(!knvr_store_set_verdict(store, rows[0].id, "maybe", "", now));
    CHECK(!knvr_store_set_verdict(store, 999999, "agree", "", now));
    /* Another process mid-write (the recorder, for a command-line
     * verdict) is waited for rather than failed on. */
    {
        int ready[2];
        pid_t holder;
        char byte = 0;

        CHECK(pipe(ready) == 0);
        holder = fork();
        CHECK(holder >= 0);
        if (holder == 0) {
            sqlite3 *db = NULL;

            (void)close(ready[0]);
            if (sqlite3_open(EVENTS, &db) != SQLITE_OK ||
                sqlite3_exec(db, "BEGIN IMMEDIATE;", NULL, NULL, NULL) !=
                    SQLITE_OK) {
                _exit(1);
            }
            (void)write(ready[1], "x", 1);
            (void)usleep(300000);
            (void)sqlite3_exec(db, "COMMIT;", NULL, NULL, NULL);
            sqlite3_close(db);
            _exit(0);
        }
        (void)close(ready[1]);
        CHECK(read(ready[0], &byte, 1) == 1);
        (void)close(ready[0]);
        CHECK(knvr_store_set_verdict(store, rows[1].id, "disagree", "", now));
        {
            int status = 0;

            CHECK(waitpid(holder, &status, 0) == holder && WIFEXITED(status) &&
                  WEXITSTATUS(status) == 0);
        }
        CHECK(knvr_store_set_verdict(store, rows[1].id, "clear", "", now));
    }
    CHECK(knvr_store_findings(store, "", "other", rows, 8u, &count));
    CHECK(count == 0u);

    /* The window is the attachment's own; 0 keeps every one. */
    CHECK(knvr_detector_set(&detector, "repeat=0", NULL));
    CHECK(knvr_custom_record(store, &detector, boxes, 1u, now, 640, 360, NULL, NULL) ==
          1u);
    CHECK(knvr_detector_set(&detector, "repeat=500", NULL));
    CHECK(knvr_custom_record(store, &detector, boxes, 1u, now - 400, 640, 360,
                             NULL, NULL) == 0u);
    CHECK(!knvr_detector_set(&detector, "repeat=-1", NULL));
    CHECK(knvr_store_findings(store, "porch", "", rows, 8u, &count));
    CHECK(count == 3u);
    CHECK(knvr_store_prune_findings(store, "porch", 1, now + 86400 - 50,
                                    &count));
    CHECK(count == 1u);
    CHECK(knvr_store_findings(store, "porch", "", rows, 8u, &count));
    CHECK(count == 2u);
    /* The agreed finding outlives unjudged automatic detections. */
    CHECK(knvr_store_prune_findings(store, "porch", 1, now + 86400 + 5,
                                    &count));
    CHECK(count == 1u);
    CHECK(knvr_store_findings(store, "porch", "", rows, 8u, &count));
    CHECK(count == 1u);
    CHECK(knvr_store_set_verdict(store, rows[0].id, "clear", "", now));
    CHECK(knvr_store_prune_findings(store, "porch", 1, now + 86400 + 5, &count));
    CHECK(count == 1u);

    CHECK(knvr_store_swept(store, "porch", "plates", "a.mkv", &done));
    CHECK(!done);
    CHECK(knvr_store_mark_swept(store, "porch", "plates", "a.mkv"));
    CHECK(knvr_store_mark_swept(store, "porch", "plates", "a.mkv"));
    CHECK(knvr_store_swept(store, "porch", "plates", "a.mkv", &done));
    CHECK(done);
    CHECK(knvr_store_swept(store, "porch", "other", "a.mkv", &done));
    CHECK(!done);

    knvr_store_close(store);
    knvr_config_close(config);
    return true;
}

static bool use_fake_detector(void)
{
    char here[900];
    char command[1024];

    if (getcwd(here, sizeof(here)) == NULL) {
        return false;
    }
    (void)snprintf(command, sizeof(command), "python3 %s/tests/fake_detect.py",
                   here);
    return setenv("KILIX_DETECTOR_FAKE", command, 1) == 0 &&
           setenv("FAKE_DETECT_CLASS", "1", 1) == 0;
}

static void mark_event(void *context, knvr_finding *finding)
{
    ++*(int *)context;
    finding->event = 77;
}

/* The live path: a frame in, a finding out, with no camera involved. */
static bool test_live_frame_to_finding(void)
{
    knvr_config *config = NULL;
    knvr_store *store = NULL;
    knvr_custom *custom = NULL;
    knvr_detector detector;
    knvr_finding rows[4];
    const char *cameras[] = {"porch", "yard"};
    const int width = 64, height = 48;
    uint8_t *frame = calloc((size_t)width * (size_t)height * 4u, 1u);
    size_t count = 0u;
    int sunk = 0;
    const int64_t now = (int64_t)time(NULL);
    const char *notified = "build/test-custom-notified";
    char hook[200];

    CHECK(frame != NULL);
    (void)remove(notified);
    {
        FILE *script = fopen("build/test-custom-notify.sh", "w");

        CHECK(script != NULL);
        (void)fprintf(script, "#!/bin/sh\necho \"$KNVR_CAMERA $KNVR_DETECTOR "
                              "$KNVR_LABEL $KNVR_MODE\" >%s.part && "
                              "mv %s.part %s\n", notified, notified, notified);
        (void)fclose(script);
        CHECK(chmod("build/test-custom-notify.sh", 0700) == 0);
        CHECK(getcwd(hook, sizeof(hook) - 40u) != NULL);
        (void)strncat(hook, "/build/test-custom-notify.sh",
                      sizeof(hook) - strlen(hook) - 1u);
        CHECK(setenv("KILIX_NVR_NOTIFY", hook, 1) == 0);
    }
    CHECK(use_fake_detector());
    CHECK(fresh(&config, &store));
    CHECK(knvr_config_add(config, "porch"));
    CHECK(knvr_config_add(config, "yard"));
    knvr_detector_init(&detector, "porch", "fake");
    CHECK(knvr_detector_set(&detector, "mode=live", NULL));
    /* No labels here: they come from the detector's --labels. */
    CHECK(setenv("FAKE_DETECT_LABELS", "nothing,package", 1) == 0);
    CHECK(knvr_config_detector_add(config, &detector));
    knvr_detector_init(&detector, "yard", "fake");
    CHECK(knvr_detector_set(&detector, "mode=sweep", NULL));
    CHECK(knvr_config_detector_add(config, &detector));

    CHECK(knvr_custom_open(&custom, config, cameras, 2u, 32, NULL));
    CHECK(custom != NULL);
    /* The sweep attachment is not a run-time one. */
    CHECK(knvr_custom_count(custom) == 1u);

    /* Not this camera's detector. */
    knvr_custom_frame(custom, "yard", frame, width, height, NULL, 0u, now);
    knvr_custom_frame(custom, "porch", frame, width, height, NULL, 0u, now);
    for (int tries = 0; tries < 500; tries++) {
        struct timespec pause = {0, 20 * 1000 * 1000};

        knvr_custom_poll(custom, store, false, mark_event, &sunk);
        CHECK(knvr_store_findings(store, "", "", rows, 4u, &count));
        if (count > 0u) {
            break;
        }
        (void)nanosleep(&pause, NULL);
    }
    CHECK(count == 1u);
    CHECK(strcmp(rows[0].camera, "porch") == 0);
    CHECK(strcmp(rows[0].label, "package") == 0);
    CHECK(strcmp(rows[0].mode, "live") == 0);
    /* The sink saw it first and its event id was stored with it. */
    CHECK(sunk == 1);
    CHECK(rows[0].event == 77);
    /* And the notify hook was told. */
    for (int tries = 0; tries < 250 && access(notified, F_OK) != 0;
         tries++) {
        struct timespec pause = {0, 20 * 1000 * 1000};

        (void)nanosleep(&pause, NULL);
    }
    {
        char said[128] = "";
        FILE *file = fopen(notified, "r");

        CHECK(file != NULL);
        CHECK(fgets(said, sizeof(said), file) != NULL);
        (void)fclose(file);
        CHECK(strcmp(said, "porch fake package live\n") == 0);
    }
    CHECK(unsetenv("KILIX_NVR_NOTIFY") == 0);
    CHECK(unsetenv("FAKE_DETECT_LABELS") == 0);

    knvr_custom_close(custom);
    knvr_store_close(store);
    knvr_config_close(config);
    free(frame);
    return true;
}

static bool answered(knvr_custom *custom, knvr_store *store, size_t want)
{
    knvr_finding rows[8];
    size_t count = 0u;

    for (int tries = 0; tries < 500; tries++) {
        struct timespec pause = {0, 20 * 1000 * 1000};

        knvr_custom_poll(custom, store, false, NULL, NULL);
        if (knvr_store_findings(store, "", "", rows, 8u, &count) &&
            count >= want) {
            return true;
        }
        (void)nanosleep(&pause, NULL);
    }
    return false;
}

/* A shared detector goes to the camera that has waited longest, not to
 * whichever camera happens to be stepped first. */
static bool test_provider_recovers(void)
{
    const char *failures[] = {"build/missing-provider", "/bin/false",
                              "python3 -c \"__import__('sys').stdin.buffer.read(4096)\""};
    const char *names[] = {"cam1"};
    uint8_t frame[32 * 32 * 4] = {0};
    for (size_t i = 0; i < 3; ++i) {
        knvr_config *config = NULL;
        knvr_store *store = NULL;
        knvr_detector policy;
        knvr_custom *custom = NULL;
        CHECK(fresh(&config, &store));
        CHECK(knvr_config_add(config, names[0]));
        knvr_detector_init(&policy, names[0], "fake");
        CHECK(knvr_detector_set(&policy, "mode=live", NULL));
        CHECK(knvr_config_detector_add(config, &policy));
        CHECK(setenv("KILIX_DETECTOR_FAKE", failures[i], 1) == 0);
        CHECK(knvr_custom_open(&custom, config, names, 1, 32, NULL));
        usleep(100000);
        knvr_custom_frame(custom, names[0], frame, 32, 32, NULL, 0, 100);
        usleep(100000);
        knvr_custom_poll(custom, store, false, NULL, NULL);
        CHECK(use_fake_detector());
        bool recovered = false;
        for (int j = 0; j < 100 && !recovered; ++j) {
            knvr_finding row;
            size_t count = 0;
            knvr_custom_frame(custom, names[0], frame, 32, 32, NULL, 0, 200+j);
            knvr_custom_poll(custom, store, false, NULL, NULL);
            CHECK(knvr_store_findings(store, names[0], "fake", &row, 1, &count));
            recovered = count == 1;
            usleep(30000);
        }
        CHECK(recovered);
        knvr_custom_close(custom);
        knvr_store_close(store);
        knvr_config_close(config);
    }
    return true;
}

static bool test_shared_detector_takes_turns(void)
{
    knvr_config *config = NULL;
    knvr_store *store = NULL;
    knvr_custom *custom = NULL;
    knvr_detector detector;
    knvr_finding rows[8];
    const char *cameras[] = {"porch", "yard"};
    const int width = 64, height = 48;
    uint8_t *frame = calloc((size_t)width * (size_t)height * 4u, 1u);
    size_t count = 0u;
    const int64_t now = (int64_t)time(NULL);

    CHECK(frame != NULL);
    CHECK(use_fake_detector());
    CHECK(fresh(&config, &store));
    for (size_t c = 0u; c < 2u; c++) {
        CHECK(knvr_config_add(config, cameras[c]));
        knvr_detector_init(&detector, cameras[c], "fake");
        CHECK(knvr_detector_set(&detector, "mode=live", NULL));
        CHECK(knvr_detector_set(&detector, "interval=1", NULL));
        CHECK(knvr_detector_set(&detector, "repeat=0", NULL));
        CHECK(knvr_config_detector_add(config, &detector));
    }
    CHECK(knvr_custom_open(&custom, config, cameras, 2u, 32, NULL));
    CHECK(custom != NULL);

    /* porch gets it; yard finds it busy and queues. */
    knvr_custom_frame(custom, "porch", frame, width, height, NULL, 0u, now);
    knvr_custom_frame(custom, "yard", frame, width, height, NULL, 0u, now);
    CHECK(answered(custom, store, 1u));
    /* porch is stepped first again, but yard has been waiting. */
    knvr_custom_frame(custom, "porch", frame, width, height, NULL, 0u,
                      now + 2);
    knvr_custom_frame(custom, "yard", frame, width, height, NULL, 0u,
                      now + 2);
    CHECK(answered(custom, store, 2u));
    CHECK(knvr_store_findings(store, "", "", rows, 8u, &count));
    CHECK(count == 2u);
    CHECK(strcmp(rows[0].camera, "yard") == 0);
    CHECK(strcmp(rows[1].camera, "porch") == 0);

    knvr_custom_close(custom);
    knvr_store_close(store);
    knvr_config_close(config);
    free(frame);
    return true;
}

/* Sweep: a real segment, decoded by ffmpeg, through the fake detector. */
static bool test_sweep_segments(void)
{
    knvr_config *config = NULL;
    knvr_store *store = NULL;
    knvr_detector detector;
    knvr_sweep_stats stats;
    knvr_finding rows[8];
    char home[900];
    char directory[1024];
    char segment[1100];
    char make[1400];
    struct utimbuf old;
    size_t count = 0u;

    if (system("command -v ffmpeg >/dev/null 2>&1") != 0) {
        (void)printf("# ffmpeg missing; sweep skipped\n");
        return true;
    }
    CHECK(use_fake_detector());
    CHECK(getcwd(home, sizeof(home)) != NULL);
    (void)snprintf(directory, sizeof(directory),
                   "%s/build/test-custom-home", home);
    (void)snprintf(make, sizeof(make), "rm -rf '%s'", directory);
    CHECK(system(make) == 0);
    CHECK(setenv("KILIX_NVR_HOME", directory, 1) == 0);
    CHECK(knvr_paths_subdir(directory, sizeof(directory), "segments"));
    (void)strncat(directory, "/yard", sizeof(directory) - strlen(directory) - 1u);
    CHECK(mkdir(directory, 0700) == 0);
    (void)snprintf(segment, sizeof(segment), "%s/2026-01-02_03.04.05.mkv",
                   directory);
    (void)snprintf(make, sizeof(make),
                   "ffmpeg -nostdin -loglevel error -f lavfi -i "
                   "testsrc=size=320x240:rate=5:duration=6 -c:v mpeg4 -y '%s'",
                   segment);
    CHECK(system(make) == 0);
    old.actime = old.modtime = time(NULL) - 600;
    CHECK(utime(segment, &old) == 0);

    CHECK(fresh(&config, &store));
    CHECK(knvr_config_add(config, "yard"));
    knvr_detector_init(&detector, "yard", "fake");
    CHECK(knvr_detector_set(&detector, "mode=sweep", NULL));
    CHECK(knvr_detector_set(&detector, "interval=2", NULL));
    CHECK(knvr_config_detector_add(config, &detector));

    /* A decoder that cannot start leaves the segment for the next run. */
    {
        char shim[1024];
        char path[4096];
        const char *was = getenv("PATH");
        char saved[3000];
        char script[4000];

        (void)snprintf(saved, sizeof(saved), "%s", was != NULL ? was : "");
        (void)snprintf(shim, sizeof(shim), "%s/build/test-custom-noffmpeg", home);
        (void)snprintf(script, sizeof(script),
                       "mkdir -p '%s' && printf '#!/bin/sh\\nexit 127\\n' > "
                       "'%s/ffmpeg' && chmod +x '%s/ffmpeg'", shim, shim, shim);
        CHECK(system(script) == 0);
        (void)snprintf(path, sizeof(path), "%s:%s", shim, saved);
        CHECK(setenv("PATH", path, 1) == 0);
        (void)knvr_sweep(config, store, NULL, 0, false, &stats);
        CHECK(setenv("PATH", saved, 1) == 0);
        CHECK(stats.segments == 0u);
    }

    CHECK(knvr_sweep(config, store, NULL, 0, false, &stats));
    CHECK(stats.segments == 1u);
    CHECK(stats.frames >= 2u);
    CHECK(stats.findings >= 1u);
    CHECK(knvr_store_findings(store, "yard", "fake", rows, 8u, &count));
    CHECK(count >= 1u);
    CHECK(strcmp(rows[0].mode, "sweep") == 0);
    {
        struct tm start;

        (void)memset(&start, 0, sizeof(start));
        start.tm_year = 126;
        start.tm_mon = 0;
        start.tm_mday = 2;
        start.tm_hour = 3;
        start.tm_min = 4;
        start.tm_sec = 5;
        start.tm_isdst = -1;
        /* Stamped from the segment's name plus the frame offset. */
        CHECK(rows[count - 1u].at == (int64_t)mktime(&start));
    }

    /* Each segment once. */
    CHECK(knvr_sweep(config, store, NULL, 0, false, &stats));
    CHECK(stats.segments == 0u);
    CHECK(stats.frames == 0u);

    knvr_store_close(store);
    knvr_config_close(config);
    return true;
}

/* Without a Frigate URL - unset, empty or blank - nothing is sent. */
static bool test_no_frigate_no_announcement(void)
{
    char directory[] = "/tmp/knvr-no-frigate-XXXXXX";
    char program[128], result[160];
    char *saved = strdup(getenv("PATH"));
    knvr_finding finding = {.camera = "cam1", .label = "parcel",
                            .detector = "fixture", .score = 0.75f};
    const char *values[] = {NULL, "", "  \t"};
    FILE *file;

    CHECK(saved != NULL && mkdtemp(directory) != NULL);
    snprintf(program, sizeof(program), "%s/curl", directory);
    snprintf(result, sizeof(result), "%s.out", program);
    file = fopen(program, "w");
    CHECK(file != NULL);
    fputs("#!/bin/sh\necho \"$*\" > \"$0.out\"\n", file);
    CHECK(fclose(file) == 0 && chmod(program, 0700) == 0);
    CHECK(setenv("PATH", directory, 1) == 0);
    for (size_t i = 0u; i < sizeof(values) / sizeof(values[0]); i++) {
        CHECK(values[i] == NULL ? unsetenv("KILIX_NVR_FRIGATE_URL") == 0
                                : setenv("KILIX_NVR_FRIGATE_URL", values[i], 1) == 0);
        knvr_custom_announce(&finding);
    }
    CHECK(setenv("PATH", saved, 1) == 0 && unsetenv("KILIX_NVR_FRIGATE_URL") == 0);
    free(saved);
    struct timespec delay = {0, 300000000};
    nanosleep(&delay, NULL);
    CHECK(access(result, F_OK) != 0);
    unlink(program);
    rmdir(directory);
    return true;
}

static bool test_private_announcement(void)
{
    char directory[] = "/tmp/knvr-announce-XXXXXX";
    char program[128], result[160], line[2048];
    char *saved = strdup(getenv("PATH"));
    knvr_finding finding = {.camera = "cam1", .label = "parcel",
                            .detector = "fixture", .score = 0.75f};
    FILE *file;

    CHECK(saved != NULL && mkdtemp(directory) != NULL);
    snprintf(program, sizeof(program), "%s/curl", directory);
    snprintf(result, sizeof(result), "%s.out", program);
    file = fopen(program, "w");
    CHECK(file != NULL);
    fputs("#!/bin/sh\n{ echo \"$*\"; /bin/cat; } > \"$0.part\"\n"
          "/bin/mv \"$0.part\" \"$0.out\"\n", file);
    CHECK(fclose(file) == 0 && chmod(program, 0700) == 0);
    CHECK(setenv("KILIX_NVR_FRIGATE_URL", "https://example.invalid", 1) == 0);
    CHECK(setenv("PATH", directory, 1) == 0);
    knvr_custom_announce(&finding);
    CHECK(setenv("PATH", saved, 1) == 0 && unsetenv("KILIX_NVR_FRIGATE_URL") == 0);
    free(saved);
    for (int i = 0; i < 200 && access(result, R_OK) != 0; i++) {
        struct timespec delay = {0, 10000000};
        nanosleep(&delay, NULL);
    }
    file = fopen(result, "r");
    CHECK(file != NULL && fgets(line, sizeof(line), file) != NULL);
    CHECK(strstr(line, "cam1") == NULL && strstr(line, "fixture") == NULL);
    CHECK(fgets(line, sizeof(line), file) && strstr(line, "/api/events/cam1/parcel/create"));
    CHECK(fgets(line, sizeof(line), file) && strstr(line, "fixture") && strstr(line, "0.75"));
    fclose(file);
    unlink(program);
    unlink(result);
    rmdir(directory);
    return true;
}

typedef bool (*test_function)(void);

typedef struct test_case {
    const char *name;
    test_function function;
} test_case;

int main(void)
{
    static const test_case tests[] = {
        {"private Frigate announcement", test_private_announcement},
        {"no Frigate, no announcement", test_no_frigate_no_announcement},
        {"attachments round trip", test_attachments_round_trip},
        {"detector override collision", test_detector_name_collision},
        {"settings refuse", test_settings_refuse},
        {"command resolution", test_command_resolution},
        {"class names", test_class_names},
        {"findings store", test_findings_store},
        {"live frame to finding", test_live_frame_to_finding},
        {"provider recovers", test_provider_recovers},
        {"shared detector takes turns", test_shared_detector_takes_turns},
        {"sweep segments", test_sweep_segments},
    };

    for (size_t index = 0u; index < sizeof(tests) / sizeof(tests[0]);
         ++index) {
        const bool ok = tests[index].function();

        (void)printf("%s %s\n", ok ? "ok" : "not ok", tests[index].name);
        if (!ok) {
            return 1;
        }
    }
    return 0;
}

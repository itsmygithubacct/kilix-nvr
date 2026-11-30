/*
 * Custom detectors: models other than the shared COCO detector, attached
 * per camera, running on the live stream, on motion, or as a sweep over
 * retained segments.  docs/custom-detectors.md has the reasons.
 *
 * Same pipe contract as the main detector and the same kod_ machinery,
 * opened with any_class because the classes are the model's own.
 */

#define _POSIX_C_SOURCE 200809L
#define _XOPEN_SOURCE 700

#include "knvr_custom.h"
#include "knvr_paths.h"

#include <ctype.h>
#include <dirent.h>
#include <errno.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

/* Distinct detector names one process may hold open at once. */
#define ENGINE_MAX 16
/* A segment younger than this may still be being written. */
#define SEGMENT_SETTLE_SECONDS 65
/* The sweep's frame: the substream geometry in use, letterboxed. */
#define SWEEP_WIDTH 640
#define SWEEP_HEIGHT 360
#define SWEEP_SEGMENT_MAX 4096

/* -------------------------------- commands ------------------------------- */

bool knvr_custom_command(const char *name, char *storage, size_t size,
                         const char **argv, size_t capacity)
{
    char variable[KNVR_DETECTOR_NAME_MAX + 32];
    const char *words;
    size_t count = 0u;
    size_t at;

    if (!knvr_detector_name_is_safe(name) || storage == NULL || size == 0u ||
        argv == NULL || capacity < 2u) {
        return false;
    }
    at = (size_t)snprintf(variable, sizeof(variable), "KILIX_DETECTOR_");
    for (const char *c = name; *c != '\0' && at + 1u < sizeof(variable);
         c++) {
        variable[at++] = *c == '-' ? '_' : (char)toupper((unsigned char)*c);
    }
    variable[at] = '\0';
    words = getenv(variable);
    if (words != NULL && words[0] != '\0') {
        char *save = NULL;

        /* Split on spaces with no quoting, as KILIX_OBJECT_DETECTOR is. */
        if (strlen(words) >= size) {
            return false;
        }
        (void)snprintf(storage, size, "%s", words);
        for (char *word = strtok_r(storage, " ", &save); word != NULL;
             word = strtok_r(NULL, " ", &save)) {
            if (count + 1u >= capacity) {
                return false;
            }
            argv[count++] = word;
        }
        argv[count] = NULL;
        return count > 0u;
    }
    {
        char tool[KNVR_DETECTOR_NAME_MAX + 16];

        (void)snprintf(tool, sizeof(tool), "kilix-detect-%s", name);
        kod_bundled_tool(tool, storage, size);
    }
    argv[0] = storage;
    argv[1] = NULL;
    return true;
}

static bool engine_open(kod_detector **out, const char *name, int size,
                        const char *log_path)
{
    char storage[1024];
    const char *argv[KNVR_CUSTOM_WORDS_MAX];
    kod_options options;

    *out = NULL;
    if (!knvr_custom_command(name, storage, sizeof(storage), argv,
                             KNVR_CUSTOM_WORDS_MAX)) {
        return false;
    }
    kod_options_init(&options);
    options.argv = argv;
    options.size = size;
    options.any_class = true;
    options.log_path = log_path;
    /* kod_open copies the argv it spawns, so storage may go. */
    return kod_open(out, &options);
}

size_t knvr_custom_record(knvr_store *store, const knvr_detector *detector,
                          const kod_box *boxes, size_t count, int64_t at)
{
    size_t stored_count = 0u;

    if (store == NULL || detector == NULL || boxes == NULL) {
        return 0u;
    }
    for (size_t i = 0u; i < count; i++) {
        knvr_finding finding;
        bool stored = false;

        if ((double)boxes[i].score < detector->min_score) {
            continue;
        }
        (void)memset(&finding, 0, sizeof(finding));
        (void)snprintf(finding.camera, sizeof(finding.camera), "%s",
                       detector->camera);
        (void)snprintf(finding.detector, sizeof(finding.detector), "%s",
                       detector->name);
        knvr_detector_label(detector, boxes[i].class_id, finding.label,
                            sizeof(finding.label));
        (void)snprintf(finding.mode, sizeof(finding.mode), "%s",
                       knvr_detector_mode_name(detector->mode));
        finding.at = at;
        finding.score = boxes[i].score;
        finding.x = boxes[i].at.x;
        finding.y = boxes[i].at.y;
        finding.w = boxes[i].at.w;
        finding.h = boxes[i].at.h;
        if (knvr_store_add_finding(store, &finding, &stored) && stored) {
            stored_count++;
        }
    }
    return stored_count;
}

/* ------------------------------ live, motion ----------------------------- */

typedef struct engine {
    char name[KNVR_DETECTOR_NAME_MAX];
    kod_detector *detector;
    size_t waiting;          /* attachment index, valid while busy */
    int64_t offered_at;
} engine;

typedef struct attachment {
    knvr_detector policy;
    size_t engine;
    int64_t last_offer;
} attachment;

struct knvr_custom {
    engine engines[ENGINE_MAX];
    size_t engine_count;
    attachment attachments[KNVR_DETECTOR_MAX];
    size_t attachment_count;
    int size;
};

size_t knvr_custom_count(const knvr_custom *custom)
{
    return custom != NULL ? custom->attachment_count : 0u;
}

bool knvr_custom_open(knvr_custom **out, const knvr_config *config,
                      const char *const *cameras, size_t camera_count,
                      int size, const char *log_path)
{
    knvr_detector all[KNVR_DETECTOR_MAX];
    size_t total = 0u;
    knvr_custom *custom;

    if (out == NULL) {
        return false;
    }
    *out = NULL;
    if (!knvr_config_detector_list(config, NULL, all, KNVR_DETECTOR_MAX,
                                   &total)) {
        return false;
    }
    custom = calloc(1u, sizeof(*custom));
    if (custom == NULL) {
        return false;
    }
    custom->size = size;
    for (size_t i = 0u; i < total && i < KNVR_DETECTOR_MAX; i++) {
        bool wanted = false;
        size_t e;

        if (all[i].mode == KNVR_DETECTOR_SWEEP) {
            continue;
        }
        for (size_t c = 0u; c < camera_count && !wanted; c++) {
            wanted = strcmp(cameras[c], all[i].camera) == 0;
        }
        if (!wanted) {
            continue;
        }
        for (e = 0u; e < custom->engine_count; e++) {
            if (strcmp(custom->engines[e].name, all[i].name) == 0) {
                break;
            }
        }
        if (e == custom->engine_count) {
            engine *fresh;

            if (e == ENGINE_MAX) {
                (void)fprintf(stderr, "kilix-nvr: too many custom detectors; "
                                      "%s skipped\n", all[i].name);
                continue;
            }
            fresh = &custom->engines[e];
            (void)snprintf(fresh->name, sizeof(fresh->name), "%s",
                           all[i].name);
            if (!engine_open(&fresh->detector, all[i].name, size, log_path)) {
                /* A degradation like the main detector's: the camera
                 * records whatever the rest of its policy says. */
                (void)fprintf(stderr, "kilix-nvr: detector %s will not "
                                      "start\n", all[i].name);
                fresh->detector = NULL;
            }
            custom->engine_count++;
        }
        custom->attachments[custom->attachment_count].policy = all[i];
        custom->attachments[custom->attachment_count].engine = e;
        custom->attachment_count++;
    }
    if (custom->attachment_count == 0u) {
        free(custom);
        return true;
    }
    *out = custom;
    return true;
}

void knvr_custom_close(knvr_custom *custom)
{
    if (custom == NULL) {
        return;
    }
    for (size_t e = 0u; e < custom->engine_count; e++) {
        kod_close(custom->engines[e].detector);
    }
    free(custom);
}

void knvr_custom_frame(knvr_custom *custom, const char *camera,
                       const uint8_t *bgra, int width, int height,
                       const kod_rect *moved, size_t moved_count,
                       int64_t now)
{
    if (custom == NULL || camera == NULL || bgra == NULL) {
        return;
    }
    for (size_t a = 0u; a < custom->attachment_count; a++) {
        attachment *item = &custom->attachments[a];
        engine *owner = &custom->engines[item->engine];
        kod_rect regions[KOD_REGION_MAX];
        size_t region_count = 0u;

        if (strcmp(item->policy.camera, camera) != 0 ||
            owner->detector == NULL || kod_busy(owner->detector)) {
            continue;
        }
        if (item->policy.mode == KNVR_DETECTOR_LIVE) {
            if (now - item->last_offer < item->policy.interval) {
                continue;
            }
            regions[0].x = 0;
            regions[0].y = 0;
            regions[0].w = width;
            regions[0].h = height;
            region_count = 1u;
        } else if (moved_count > 0u && moved != NULL) {
            region_count = kod_regions(moved, moved_count, width, height,
                                       custom->size, regions, KOD_REGION_MAX,
                                       NULL);
        }
        if (region_count == 0u) {
            continue;
        }
        if (kod_offer(owner->detector, bgra, width, height, regions,
                      region_count)) {
            owner->waiting = a;
            owner->offered_at = now;
            item->last_offer = now;
        }
    }
}

void knvr_custom_poll(knvr_custom *custom, knvr_store *store, bool verbose)
{
    if (custom == NULL) {
        return;
    }
    for (size_t e = 0u; e < custom->engine_count; e++) {
        engine *owner = &custom->engines[e];
        kod_box seen[KOD_BOX_MAX];
        size_t count = 0u;
        bool done = false;
        const knvr_detector *policy;

        if (owner->detector == NULL || !kod_busy(owner->detector)) {
            continue;
        }
        policy = &custom->attachments[owner->waiting].policy;
        if (!kod_take(owner->detector, seen, KOD_BOX_MAX, &count, &done)) {
            (void)fprintf(stderr, "kilix-nvr: detector %s: %s; stopped\n",
                          owner->name,
                          kod_error(owner->detector) != NULL
                              ? kod_error(owner->detector)
                              : "it failed");
            kod_close(owner->detector);
            owner->detector = NULL;
            continue;
        }
        if (done) {
            const size_t stored = knvr_custom_record(store, policy, seen,
                                                     count,
                                                     owner->offered_at);

            if (verbose && stored > 0u) {
                (void)printf("  %s: %s found %zu\n", policy->camera,
                             policy->name, stored);
            }
        }
    }
}

/* --------------------------------- sweep --------------------------------- */

static int compare_names(const void *left, const void *right)
{
    return strcmp((const char *)left, (const char *)right);
}

/* Segment names are local start times, as the segmenter writes them. */
static int64_t segment_start(const char *file, const struct stat *info)
{
    struct tm when;
    const char *end;

    (void)memset(&when, 0, sizeof(when));
    end = strptime(file, "%Y-%m-%d_%H.%M.%S", &when);
    if (end != NULL && strcmp(end, ".mkv") == 0) {
        when.tm_isdst = -1;
        return (int64_t)mktime(&when);
    }
    return (int64_t)info->st_mtime - 60;
}

static pid_t spawn_decoder(const char *path, int interval, int *read_end)
{
    int fds[2];
    char filter[160];
    pid_t child;

    (void)snprintf(filter, sizeof(filter),
                   "fps=1/%d,scale=%d:%d:force_original_aspect_ratio="
                   "decrease,pad=%d:%d:(ow-iw)/2:(oh-ih)/2",
                   interval, SWEEP_WIDTH, SWEEP_HEIGHT, SWEEP_WIDTH,
                   SWEEP_HEIGHT);
    if (pipe(fds) != 0) {
        return -1;
    }
    child = fork();
    if (child < 0) {
        (void)close(fds[0]);
        (void)close(fds[1]);
        return -1;
    }
    if (child == 0) {
        (void)dup2(fds[1], STDOUT_FILENO);
        (void)close(fds[0]);
        (void)close(fds[1]);
        (void)execlp("ffmpeg", "ffmpeg", "-hide_banner", "-loglevel", "error",
                     "-nostdin", "-i", path, "-an", "-vf", filter,
                     "-pix_fmt", "bgra", "-f", "rawvideo", "pipe:1",
                     (char *)NULL);
        _exit(127);
    }
    (void)close(fds[1]);
    *read_end = fds[0];
    return child;
}

static bool read_frame(int fd, uint8_t *frame, size_t size, bool *ended)
{
    size_t have = 0u;

    *ended = false;
    while (have < size) {
        const ssize_t got = read(fd, frame + have, size - have);

        if (got < 0 && errno == EINTR) {
            continue;
        }
        if (got <= 0) {
            *ended = have == 0u && got == 0;
            return false;
        }
        have += (size_t)got;
    }
    return true;
}

/* One segment through one detector.  True when it reached the end. */
static bool sweep_segment(knvr_store *store, const knvr_detector *policy,
                          kod_detector *detector, const char *path,
                          int64_t start, uint8_t *frame,
                          knvr_sweep_stats *stats, bool *detector_failed)
{
    const size_t size = (size_t)SWEEP_WIDTH * SWEEP_HEIGHT * 4u;
    int fd = -1;
    int status = 0;
    bool ended = false;
    bool clean = true;
    const pid_t child = spawn_decoder(path, policy->interval, &fd);

    *detector_failed = false;
    if (child < 0) {
        return false;
    }
    for (int64_t index = 0; read_frame(fd, frame, size, &ended); index++) {
        kod_box seen[KOD_BOX_MAX];
        size_t count = 0u;

        stats->frames++;
        if (!kod_detect(detector, frame, SWEEP_WIDTH, SWEEP_HEIGHT, seen,
                        KOD_BOX_MAX, &count)) {
            *detector_failed = true;
            clean = false;
            break;
        }
        stats->findings += knvr_custom_record(
            store, policy, seen, count, start + index * policy->interval);
    }
    if (!clean) {
        (void)kill(child, SIGTERM);
    }
    (void)close(fd);
    (void)waitpid(child, &status, 0);
    return clean && ended && WIFEXITED(status) && WEXITSTATUS(status) == 0;
}

bool knvr_sweep(const knvr_config *config, knvr_store *store,
                const char *camera, int budget_seconds, bool verbose,
                knvr_sweep_stats *stats)
{
    knvr_detector all[KNVR_DETECTOR_MAX];
    knvr_sweep_stats local;
    char root[KNVR_PATH_MAX];
    char (*names)[64] = NULL;
    uint8_t *frame = NULL;
    size_t total = 0u;
    const time_t began = time(NULL);
    bool out_of_time = false;

    if (stats == NULL) {
        stats = &local;
    }
    (void)memset(stats, 0, sizeof(*stats));
    if (config == NULL || store == NULL ||
        !knvr_config_detector_list(config, camera, all, KNVR_DETECTOR_MAX,
                                   &total) ||
        !knvr_paths_subdir(root, sizeof(root), "segments")) {
        return false;
    }
    names = calloc(SWEEP_SEGMENT_MAX, sizeof(*names));
    frame = malloc((size_t)SWEEP_WIDTH * SWEEP_HEIGHT * 4u);
    if (names == NULL || frame == NULL) {
        free(names);
        free(frame);
        return false;
    }
    for (size_t i = 0u; i < total && i < KNVR_DETECTOR_MAX && !out_of_time;
         i++) {
        const knvr_detector *policy = &all[i];
        kod_detector *detector = NULL;
        char directory[KNVR_PATH_MAX + KNVR_NAME_MAX];
        size_t found = 0u;
        DIR *listing;
        struct dirent *entry;

        if (policy->mode != KNVR_DETECTOR_SWEEP) {
            continue;
        }
        if (snprintf(directory, sizeof(directory), "%s/%s", root,
                     policy->camera) >= (int)sizeof(directory)) {
            continue;
        }
        listing = opendir(directory);
        if (listing == NULL) {
            continue;   /* nothing retained for this camera */
        }
        while ((entry = readdir(listing)) != NULL &&
               found < SWEEP_SEGMENT_MAX) {
            const size_t length = strlen(entry->d_name);

            if (length > 4u && length < sizeof(names[0]) &&
                strcmp(entry->d_name + length - 4u, ".mkv") == 0) {
                (void)snprintf(names[found++], sizeof(names[0]), "%s",
                               entry->d_name);
            }
        }
        (void)closedir(listing);
        qsort(names, found, sizeof(names[0]), compare_names);
        for (size_t s = 0u; s < found; s++) {
            char path[sizeof(directory) + 72];
            struct stat info;
            bool done = false;
            bool failed = false;

            if (budget_seconds > 0 && time(NULL) - began >= budget_seconds) {
                out_of_time = true;
                break;
            }
            if (!knvr_store_swept(store, policy->camera, policy->name,
                                  names[s], &done) || done) {
                continue;
            }
            if (snprintf(path, sizeof(path), "%s/%s", directory, names[s]) >=
                (int)sizeof(path)) {
                continue;
            }
            if (stat(path, &info) != 0 || info.st_size == 0 ||
                time(NULL) - info.st_mtime < SEGMENT_SETTLE_SECONDS) {
                continue;
            }
            if (detector == NULL &&
                !engine_open(&detector, policy->name, 320, NULL)) {
                (void)fprintf(stderr, "kilix-nvr: detector %s will not "
                                      "start\n", policy->name);
                break;
            }
            if (sweep_segment(store, policy, detector, path,
                              segment_start(names[s], &info), frame, stats,
                              &failed)) {
                (void)knvr_store_mark_swept(store, policy->camera,
                                            policy->name, names[s]);
                stats->segments++;
                if (verbose) {
                    (void)printf("  %s: %s swept %s\n", policy->camera,
                                 policy->name, names[s]);
                }
            } else {
                stats->failed++;
                if (failed) {
                    (void)fprintf(stderr, "kilix-nvr: detector %s: %s\n",
                                  policy->name,
                                  kod_error(detector) != NULL
                                      ? kod_error(detector)
                                      : "it failed");
                    break;
                }
                /* A segment ffmpeg cannot read now will not read later;
                 * it is marked so one bad file does not cost every run. */
                (void)knvr_store_mark_swept(store, policy->camera,
                                            policy->name, names[s]);
            }
        }
        kod_close(detector);
    }
    free(names);
    free(frame);
    return true;
}

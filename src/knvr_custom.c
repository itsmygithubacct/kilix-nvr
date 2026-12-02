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
#include <fcntl.h>
#include <poll.h>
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
/* The sweep decodes at the segment's own aspect, no larger than this,
 * and looks at it in square tiles so a main-stream recording keeps its
 * detail; the fallback when ffprobe cannot say is the substream size. */
#define SWEEP_MAX_WIDTH 1280
#define SWEEP_MAX_HEIGHT 720
#define SWEEP_FALLBACK_WIDTH 640
#define SWEEP_FALLBACK_HEIGHT 360
#define SWEEP_SEGMENT_MAX 4096
/* An attachment that wanted the detector longer ago than this has moved
 * on; it no longer holds its place in the queue. */
#define WANT_STALE_MS 3000
#define LABEL_PROBE_SECONDS 10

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

static int64_t monotonic_ms(void)
{
    struct timespec now;

    if (clock_gettime(CLOCK_MONOTONIC, &now) != 0) {
        return (int64_t)time(NULL) * 1000;
    }
    return (int64_t)now.tv_sec * 1000 + now.tv_nsec / 1000000;
}

/* Run `argv` with stdin from /dev/null and stderr discarded; returns the
 * child, with its stdout on *read_end. */
static pid_t spawn_reader(const char *const *argv, int *read_end)
{
    int fds[2];
    pid_t child;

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
        const int quiet = open("/dev/null", O_RDWR);

        if (quiet >= 0) {
            (void)dup2(quiet, STDIN_FILENO);
            (void)dup2(quiet, STDERR_FILENO);
        }
        (void)dup2(fds[1], STDOUT_FILENO);
        (void)close(fds[0]);
        (void)close(fds[1]);
        (void)execvp(argv[0], (char *const *)argv);
        _exit(127);
    }
    (void)close(fds[1]);
    *read_end = fds[0];
    return child;
}

/* Everything a child prints within `seconds`, then it is stopped. */
static size_t read_child(pid_t child, int fd, char *out, size_t size,
                         int seconds)
{
    const int64_t deadline = monotonic_ms() + (int64_t)seconds * 1000;
    size_t have = 0u;
    int status = 0;

    while (have + 1u < size) {
        struct pollfd ready = {fd, POLLIN, 0};
        const int64_t left = deadline - monotonic_ms();
        ssize_t got;

        if (left <= 0 || poll(&ready, 1, (int)left) <= 0) {
            break;
        }
        got = read(fd, out + have, size - 1u - have);
        if (got < 0 && errno == EINTR) {
            continue;
        }
        if (got <= 0) {
            break;
        }
        have += (size_t)got;
    }
    out[have] = '\0';
    (void)close(fd);
    if (waitpid(child, &status, WNOHANG) == 0) {
        (void)kill(child, SIGKILL);
        (void)waitpid(child, &status, 0);
    }
    return have;
}

void knvr_custom_probe_labels(const char *name, char *out, size_t size)
{
    char storage[1024];
    const char *argv[KNVR_CUSTOM_WORDS_MAX + 1];
    char text[4096];
    size_t words = 0u;
    size_t at = 0u;
    int fd = -1;
    pid_t child;

    if (out == NULL || size == 0u) {
        return;
    }
    out[0] = '\0';
    if (!knvr_custom_command(name, storage, sizeof(storage), argv,
                             KNVR_CUSTOM_WORDS_MAX)) {
        return;
    }
    while (argv[words] != NULL) {
        words++;
    }
    argv[words] = "--labels";
    argv[words + 1u] = NULL;
    child = spawn_reader(argv, &fd);
    if (child < 0) {
        return;
    }
    (void)read_child(child, fd, text, sizeof(text), LABEL_PROBE_SECONDS);
    for (char *line = text; *line != '\0';) {
        char *end = strchr(line, '\n');
        size_t kept = 0u;

        if (end != NULL) {
            *end = '\0';
        }
        if (at > 0u && at + 1u < size) {
            out[at++] = ',';
        }
        for (const char *c = line; *c != '\0' && at + 1u < size; c++) {
            if ((unsigned char)*c >= 0x20 && *c != ',') {
                out[at++] = *c;
                kept++;
            }
        }
        /* Trailing spaces from a hand-written labels file. */
        while (kept > 0u && out[at - 1u] == ' ') {
            at--;
            kept--;
        }
        if (end == NULL) {
            break;
        }
        line = end + 1;
    }
    out[at] = '\0';
    /* A trailing empty line is not a class. */
    while (at > 0u && out[at - 1u] == ',') {
        out[--at] = '\0';
    }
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
                          const kod_box *boxes, size_t count, int64_t at,
                          int frame_w, int frame_h,
                          knvr_finding_sink sink, void *context)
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
        finding.frame_w = frame_w;
        finding.frame_h = frame_h;
        {
            bool repeats = false;

            if (!knvr_store_finding_repeats(store, &finding, detector->repeat,
                                            &repeats) ||
                repeats) {
                continue;
            }
        }
        if (sink != NULL) {
            sink(context, &finding);
        }
        if (knvr_store_add_finding(store, &finding, detector->repeat,
                                   &stored) &&
            stored) {
            stored_count++;
            /* Sweep findings are hours old: worth keeping, not worth a
             * notification. */
            if (detector->mode != KNVR_DETECTOR_SWEEP) {
                knvr_custom_announce(&finding);
            }
        }
    }
    return stored_count;
}

/* Detached: the grandchild is reparented, so nothing waits on it. */
static void spawn_detached(const char *const *argv,
                           const char *const *environment, int input)
{
    pid_t child = fork();

    if (child < 0) {
        return;
    }
    if (child == 0) {
        if (fork() == 0) {
            const int quiet = open("/dev/null", O_RDWR);

            if (quiet < 0) {
                _exit(127);
            }
            if (dup2(input >= 0 ? input : quiet, STDIN_FILENO) < 0 ||
                dup2(quiet, STDOUT_FILENO) < 0 || dup2(quiet, STDERR_FILENO) < 0) {
                _exit(127);
            }
            if (quiet > STDERR_FILENO) close(quiet);
            if (input > STDERR_FILENO) close(input);
            for (size_t i = 0u; environment != NULL &&
                                environment[i] != NULL;
                 i += 2u) {
                (void)setenv(environment[i], environment[i + 1u], 1);
            }
            (void)execvp(argv[0], (char *const *)argv);
            _exit(127);
        }
        _exit(0);
    }
    (void)waitpid(child, NULL, 0);
}

/* text as the inside of a JSON string, cut short rather than overrun. */
static void json_escape(const char *text, char *out, size_t size)
{
    static const char hex[] = "0123456789abcdef";
    size_t at = 0u;

    for (const unsigned char *c = (const unsigned char *)text;
         *c != '\0' && at + 7u < size; c++) {
        if (*c == '"' || *c == '\\') {
            out[at++] = '\\';
            out[at++] = (char)*c;
        } else if (*c < 0x20u) {
            out[at++] = '\\';
            out[at++] = 'u';
            out[at++] = '0';
            out[at++] = '0';
            out[at++] = hex[*c >> 4];
            out[at++] = hex[*c & 15];
        } else {
            out[at++] = (char)*c;
        }
    }
    out[at] = '\0';
}

static void url_encode(const char *text, char *out, size_t size)
{
    static const char hex[] = "0123456789ABCDEF";
    size_t at = 0u;

    for (const unsigned char *c = (const unsigned char *)text;
         *c != '\0' && at + 4u < size; c++) {
        if (isalnum(*c) || *c == '-' || *c == '_' || *c == '.') {
            out[at++] = (char)*c;
        } else {
            out[at++] = '%';
            out[at++] = hex[*c >> 4];
            out[at++] = hex[*c & 15];
        }
    }
    out[at] = '\0';
}

/* curl --config reads double-quoted values with backslash escapes. */
static bool write_curl_field(FILE *file, const char *key, const char *value)
{
    if (fprintf(file, "%s = \"", key) < 0) return false;
    for (const unsigned char *p = (const unsigned char *)value; *p; p++) {
        if (*p < 32 || *p == 127) return false;
        if ((*p == '"' || *p == '\\') && fputc('\\', file) == EOF) return false;
        if (fputc(*p, file) == EOF) return false;
    }
    return fputs("\"\n", file) >= 0;
}

void knvr_custom_announce(const knvr_finding *finding)
{
    const char *notify = getenv("KILIX_NVR_NOTIFY");
    const char *frigate = getenv("KILIX_NVR_FRIGATE_URL");
    char score[16];
    char at[32];

    if (finding == NULL) {
        return;
    }
    (void)snprintf(score, sizeof(score), "%.2f", (double)finding->score);
    (void)snprintf(at, sizeof(at), "%lld", (long long)finding->at);
    if (notify != NULL && notify[0] != '\0') {
        char storage[1024];
        const char *argv[KNVR_CUSTOM_WORDS_MAX];
        const char *environment[] = {
            "KNVR_CAMERA", finding->camera, "KNVR_DETECTOR", finding->detector,
            "KNVR_LABEL", finding->label, "KNVR_SCORE", score,
            "KNVR_AT", at, "KNVR_MODE", finding->mode, NULL};
        size_t count = 0u;
        char *save = NULL;

        if (strlen(notify) < sizeof(storage)) {
            (void)snprintf(storage, sizeof(storage), "%s", notify);
            for (char *word = strtok_r(storage, " ", &save);
                 word != NULL && count + 1u < KNVR_CUSTOM_WORDS_MAX;
                 word = strtok_r(NULL, " ", &save)) {
                argv[count++] = word;
            }
            argv[count] = NULL;
            if (count > 0u) {
                spawn_detached(argv, environment, -1);
            }
        }
    }
    if (frigate != NULL && frigate[0] != '\0') {
        char label[KNVR_STORE_LABEL_MAX * 3];
        char detector[KNVR_STORE_LABEL_MAX * 6];
        char camera[KNVR_STORE_NAME_MAX * 3];
        char url[1024];
        char body[512];
        const size_t base = strlen(frigate);
        const char *argv[] = {"curl", "-fsS", "-m", "5", "-X", "POST",
                              "-H", "Content-Type: application/json",
                              "--config", "-", NULL};

        url_encode(finding->label, label, sizeof(label));
        url_encode(finding->camera, camera, sizeof(camera));
        json_escape(finding->detector, detector, sizeof(detector));
        /* Frigate's manual event API; the sub label says which detector,
         * and the recording is kept as it would be for its own events. */
        if (snprintf(url, sizeof(url), "%.*s/api/events/%s/%s/create",
                     (int)(base > 0u && frigate[base - 1u] == '/' ? base - 1u
                                                                  : base),
                     frigate, camera, label) < (int)sizeof(url) &&
            snprintf(body, sizeof(body),
                     "{\"sub_label\":\"%s\",\"score\":%s,"
                     "\"duration\":30,\"include_recording\":true}",
                     detector, score) < (int)sizeof(body)) {
            FILE *input = tmpfile();
            if (input != NULL) {
                if (write_curl_field(input, "url", url) &&
                    write_curl_field(input, "data", body) &&
                    fflush(input) == 0 && fseek(input, 0, SEEK_SET) == 0) {
                    spawn_detached(argv, NULL, fileno(input));
                }
                fclose(input);
            }
        }
    }
}

/* ------------------------------ live, motion ----------------------------- */

typedef struct engine {
    char name[KNVR_DETECTOR_NAME_MAX];
    char labels[192];        /* what `--labels` said, for attachments
                              * that name none themselves */
    kod_detector *detector;
    size_t waiting;          /* attachment index, valid while busy */
    int64_t offered_at;
    int offered_w, offered_h; /* the frame on offer, for its findings */
} engine;

typedef struct attachment {
    knvr_detector policy;
    size_t engine;
    int64_t last_offer;
    int64_t wanting_ms;      /* when it first found the detector busy */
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
            knvr_custom_probe_labels(all[i].name, fresh->labels,
                                     sizeof(fresh->labels));
            if (!engine_open(&fresh->detector, all[i].name, size, log_path)) {
                /* A degradation like the main detector's: the camera
                 * records whatever the rest of its policy says. */
                (void)fprintf(stderr, "kilix-nvr: detector %s will not "
                                      "start\n", all[i].name);
                fresh->detector = NULL;
            }
            custom->engine_count++;
        }
        if (all[i].labels[0] == '\0') {
            (void)snprintf(all[i].labels, sizeof(all[i].labels), "%s",
                           custom->engines[e].labels);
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
            owner->detector == NULL) {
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
        /*
         * Fair turns, as the main detector takes them: a camera that
         * wants a shared detector and finds it busy queues by when it
         * first asked, and the longest-waiting camera goes next.  Without
         * this the camera stepped first after every answer wins every
         * time, and a busy driveway starves a quiet doorway.
         */
        {
            const int64_t clock = monotonic_ms();
            bool behind = false;

            if (item->wanting_ms == 0) {
                item->wanting_ms = clock;
            }
            for (size_t o = 0u; o < custom->attachment_count && !behind;
                 o++) {
                const attachment *other = &custom->attachments[o];

                if (o == a || other->engine != item->engine ||
                    other->wanting_ms == 0) {
                    continue;
                }
                if (clock - other->wanting_ms > WANT_STALE_MS) {
                    custom->attachments[o].wanting_ms = 0;
                    continue;
                }
                behind = other->wanting_ms < item->wanting_ms;
            }
            if (behind || kod_busy(owner->detector)) {
                continue;
            }
        }
        if (kod_offer(owner->detector, bgra, width, height, regions,
                      region_count)) {
            owner->waiting = a;
            owner->offered_at = now;
            owner->offered_w = width;
            owner->offered_h = height;
            item->last_offer = now;
            item->wanting_ms = 0;
        }
    }
}

void knvr_custom_poll(knvr_custom *custom, knvr_store *store, bool verbose,
                      knvr_finding_sink sink, void *context)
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
            const size_t stored = knvr_custom_record(
                store, policy, seen, count, owner->offered_at,
                owner->offered_w, owner->offered_h, sink, context);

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

typedef struct sweep_geometry {
    int width;
    int height;
    bool letterbox;       /* only for the fallback size */
} sweep_geometry;

/* The segment's own size, scaled down to fit SWEEP_MAX_*. */
static sweep_geometry probe_geometry(const char *path)
{
    const char *argv[] = {"ffprobe", "-v", "error", "-select_streams", "v:0",
                          "-show_entries", "stream=width,height", "-of",
                          "csv=p=0:s=x", path, NULL};
    sweep_geometry geometry = {SWEEP_FALLBACK_WIDTH, SWEEP_FALLBACK_HEIGHT,
                               true};
    char text[64];
    int fd = -1;
    int width = 0;
    int height = 0;
    const pid_t child = spawn_reader(argv, &fd);

    if (child < 0) {
        return geometry;
    }
    (void)read_child(child, fd, text, sizeof(text), 10);
    if (sscanf(text, "%dx%d", &width, &height) == 2 && width >= 16 &&
        height >= 16 && width <= 16384 && height <= 16384) {
        double scale = 1.0;

        if (width > SWEEP_MAX_WIDTH) {
            scale = (double)SWEEP_MAX_WIDTH / width;
        }
        if (height * scale > SWEEP_MAX_HEIGHT) {
            scale = (double)SWEEP_MAX_HEIGHT / height;
        }
        geometry.width = ((int)(width * scale)) & ~1;
        geometry.height = ((int)(height * scale)) & ~1;
        geometry.letterbox = false;
    }
    return geometry;
}

/*
 * Where to look: the whole frame for anything large, plus overlapping
 * squares across the long side so a small subject is seen at close to
 * the model's own resolution.  kod_detect_regions merges what two tiles
 * both saw.
 */
static size_t sweep_regions(const sweep_geometry *geometry, kod_rect *out,
                            size_t capacity)
{
    const int width = geometry->width;
    const int height = geometry->height;
    const bool wide = width >= height;
    const int side = wide ? height : width;
    const int length = wide ? width : height;
    size_t count = 0u;
    int tiles;

    out[count++] = (kod_rect){0, 0, width, height};
    if (side <= 0 || length - side < side / 4) {
        return count;     /* close enough to square: one look will do */
    }
    tiles = (length + side - 1) / side + 1;   /* one extra, for overlap */
    if ((size_t)tiles > capacity - 1u) {
        tiles = (int)capacity - 1;
    }
    for (int i = 0; i < tiles; i++) {
        const int offset = tiles > 1 ? i * (length - side) / (tiles - 1) : 0;

        out[count++] = wide ? (kod_rect){offset, 0, side, side}
                            : (kod_rect){0, offset, side, side};
    }
    return count;
}

static pid_t spawn_decoder(const char *path, int interval,
                           const sweep_geometry *geometry, int *read_end)
{
    int fds[2];
    char filter[200];
    pid_t child;

    if (geometry->letterbox) {
        (void)snprintf(filter, sizeof(filter),
                       "fps=1/%d,scale=%d:%d:force_original_aspect_ratio="
                       "decrease,pad=%d:%d:(ow-iw)/2:(oh-ih)/2",
                       interval, geometry->width, geometry->height,
                       geometry->width, geometry->height);
    } else {
        (void)snprintf(filter, sizeof(filter), "fps=1/%d,scale=%d:%d",
                       interval, geometry->width, geometry->height);
    }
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

/* One segment through one detector.  True when it reached the end.
 * On false, *could_not_start says the segment was never tried (no
 * memory, no process, or no ffmpeg), so it must not be marked swept. */
static bool sweep_segment(knvr_store *store, const knvr_detector *policy,
                          kod_detector *detector, const char *path,
                          int64_t start, knvr_sweep_stats *stats,
                          bool *detector_failed, bool *could_not_start)
{
    const sweep_geometry geometry = probe_geometry(path);
    const size_t size = (size_t)geometry.width * (size_t)geometry.height * 4u;
    kod_rect regions[KOD_REGION_MAX];
    const size_t region_count = sweep_regions(&geometry, regions,
                                              KOD_REGION_MAX);
    uint8_t *frame = malloc(size);
    int fd = -1;
    int status = 0;
    bool ended = false;
    bool clean = true;
    pid_t child;

    *detector_failed = false;
    *could_not_start = false;
    if (frame == NULL) {
        *could_not_start = true;
        return false;
    }
    child = spawn_decoder(path, policy->interval, &geometry, &fd);
    if (child < 0) {
        free(frame);
        *could_not_start = true;
        return false;
    }
    for (int64_t index = 0; read_frame(fd, frame, size, &ended); index++) {
        kod_box seen[KOD_BOX_MAX];
        size_t count = 0u;

        stats->frames++;
        if (!kod_detect_regions(detector, frame, geometry.width,
                                geometry.height, regions, region_count, seen,
                                KOD_BOX_MAX, &count)) {
            *detector_failed = true;
            clean = false;
            break;
        }
        stats->findings += knvr_custom_record(
            store, policy, seen, count, start + index * policy->interval,
            geometry.width, geometry.height, NULL, NULL);
    }
    if (!clean) {
        (void)kill(child, SIGTERM);
    }
    (void)close(fd);
    (void)waitpid(child, &status, 0);
    free(frame);
    if ((WIFEXITED(status) && WEXITSTATUS(status) == 127) ||
        (clean && WIFSIGNALED(status))) {
        /* ffmpeg never ran, or something (the OOM killer) killed it: the
         * file was not judged, so it is tried again next run. */
        *could_not_start = true;
    }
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
    if (names == NULL) {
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
            bool not_started = false;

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
            if (detector == NULL) {
                knvr_detector *named = &all[i];

                /* Labels the attachment does not give, asked of the
                 * detector once per run. */
                if (named->labels[0] == '\0') {
                    knvr_custom_probe_labels(named->name, named->labels,
                                             sizeof(named->labels));
                }
            }
            if (detector == NULL &&
                !engine_open(&detector, policy->name, 320, NULL)) {
                (void)fprintf(stderr, "kilix-nvr: detector %s will not "
                                      "start\n", policy->name);
                break;
            }
            if (sweep_segment(store, policy, detector, path,
                              segment_start(names[s], &info), stats,
                              &failed, &not_started)) {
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
                if (not_started) {
                    /* Nothing was read; the next run tries it again. */
                    (void)fprintf(stderr, "kilix-nvr: could not start "
                                          "decoding %s\n", names[s]);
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
    return true;
}

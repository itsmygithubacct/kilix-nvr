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

#include "kilix_rtsp.h"

#include <ctype.h>
#include <fcntl.h>
#include <poll.h>
#include <dirent.h>
#include <limits.h>
#include <math.h>
#include <sys/file.h>
#include <sys/socket.h>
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
/* An attachment that wanted the detector longer ago than this has moved
 * on; it no longer holds its place in the queue. */
#define WANT_STALE_MS 3000
#define NOTIFY_ARGV_CAPACITY 16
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
        char *dst = storage;
        if (strlen(words) >= size) return false;
        while (*words) {
            while (isspace((unsigned char)*words)) words++;
            if (!*words) break;
            if (count >= KOD_ARGV_MAX || count + 1 >= capacity) return false;
            argv[count++] = dst;
            char quote = 0;
            while (*words && (quote || !isspace((unsigned char)*words))) {
                char c = *words++;
                if (quote && c == quote) {
                    quote = 0;
                } else if (!quote && (c == '\'' || c == '"')) {
                    quote = c;
                } else if (c == '\\' && quote != '\'') {
                    if (!*words) return false;
                    if (!quote || *words == '"' || *words == '\\') c = *words++;
                    *dst++ = c;
                } else {
                    *dst++ = c;
                }
            }
            if (quote) return false;
            *dst++ = '\0';
        }
        argv[count] = NULL;
        return count > 0u && argv[0][0] != '\0';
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
    char text[KNVR_DETECTOR_LABELS_MAX + 1];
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
    size_t length = read_child(child, fd, text, sizeof(text), LABEL_PROBE_SECONDS);
    if (length >= sizeof(text) - 1) {
        fprintf(stderr, "kilix-nvr: detector class list exceeds available space\n");
        return;
    }
    for (char *line = text; *line != '\0';) {
        char *end = strchr(line, '\n');
        size_t kept = 0u;

        if (end != NULL) {
            *end = '\0';
        }
        if (strlen(line) >= KNVR_CLASS_NAME_MAX ||
            strlen(line) + (at != 0) >= size - at) {
            fprintf(stderr, "kilix-nvr: detector class name or list is too long\n");
            out[0] = '\0';
            return;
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
    options.min_score = 0.0f;  /* Each attachment applies its own score policy. */
    options.log_path = log_path;
    /* kod_open copies the argv it spawns, so storage may go. */
    return kod_open(out, &options);
}

static bool make_finding(knvr_finding *finding, const knvr_detector *detector,
                         const kod_box *box, int64_t at, int frame_w, int frame_h)
{
    if ((double)box->score < detector->min_score) { return false; }
    (void)memset(finding, 0, sizeof(*finding));
    (void)snprintf(finding->camera, sizeof(finding->camera), "%s",
                   detector->camera);
    (void)snprintf(finding->detector, sizeof(finding->detector), "%s",
                   detector->name);
    knvr_detector_label(detector, box->class_id, finding->label,
                        sizeof(finding->label));
    (void)snprintf(finding->mode, sizeof(finding->mode), "%s",
                   knvr_detector_mode_name(detector->mode));
    finding->at = at;
    finding->score = box->score;
    finding->x = box->at.x;
    finding->y = box->at.y;
    finding->w = box->at.w;
    finding->h = box->at.h;
    finding->frame_w = frame_w;
    finding->frame_h = frame_h;
    return true;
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

        if (!make_finding(&finding, detector, &boxes[i], at, frame_w, frame_h)) {
            continue;
        }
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
        const char *argv[NOTIFY_ARGV_CAPACITY];
        const char *environment[] = {
            "KNVR_CAMERA", finding->camera, "KNVR_DETECTOR", finding->detector,
            "KNVR_LABEL", finding->label, "KNVR_SCORE", score,
            "KNVR_AT", at, "KNVR_MODE", finding->mode, NULL};
        size_t count = 0u;
        char *save = NULL;

        if (strlen(notify) < sizeof(storage)) {
            (void)snprintf(storage, sizeof(storage), "%s", notify);
            for (char *word = strtok_r(storage, " ", &save);
                 word != NULL && count + 1u < NOTIFY_ARGV_CAPACITY;
                 word = strtok_r(NULL, " ", &save)) {
                argv[count++] = word;
            }
            argv[count] = NULL;
            if (count > 0u) {
                spawn_detached(argv, environment, -1);
            }
        }
    }
    /* Frigate is optional: unset, empty or blank means none is contacted. */
    if (frigate != NULL) frigate += strspn(frigate, " \t\r\n");
    if (frigate != NULL && frigate[0] != '\0') {
        char label[KNVR_CLASS_NAME_MAX * 3];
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
    char labels[KNVR_DETECTOR_LABELS_MAX];        /* what `--labels` said, for attachments
                              * that name none themselves */
    kod_detector *detector;
    int64_t retry_at;
    int backoff_ms;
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
    char *log_path;
};

size_t knvr_custom_count(const knvr_custom *custom)
{
    return custom != NULL ? custom->attachment_count : 0u;
}

static void retry_engine(engine *owner)
{
    const char *error = owner->detector ? kod_error(owner->detector) : NULL;
    fprintf(stderr, "kilix-nvr: detector %s: %s, retrying\n",
            owner->name, error ? error : "could not start");
    kod_close(owner->detector);
    owner->detector = NULL;
    owner->backoff_ms = owner->backoff_ms ? owner->backoff_ms * 2 : 500;
    if (owner->backoff_ms > 30000) { owner->backoff_ms = 30000; }
    owner->retry_at = monotonic_ms() + owner->backoff_ms;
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
    if (log_path && !(custom->log_path = strdup(log_path))) {
        free(custom);
        return false;
    }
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
                retry_engine(fresh);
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
        free(custom->log_path);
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
    free(custom->log_path);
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

        if (strcmp(item->policy.camera, camera) != 0) {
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
        if (!owner->detector) {
            if (monotonic_ms() < owner->retry_at) { continue; }
            if (!engine_open(&owner->detector, owner->name, custom->size, custom->log_path)) {
                retry_engine(owner);
                continue;
            }
            if (!owner->labels[0]) {
                knvr_custom_probe_labels(owner->name, owner->labels, sizeof(owner->labels));
            }
        }
        if (!item->policy.labels[0] && owner->labels[0]) {
            snprintf(item->policy.labels, sizeof(item->policy.labels), "%s", owner->labels);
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
        } else {
            retry_engine(owner);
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
            retry_engine(owner);
            continue;
        }
        if (done) {
            owner->backoff_ms = 0;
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

/* Old segment names are local start times, as the segmenter wrote them. */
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

static pid_t spawn_decoder(const char *path, int interval, int64_t skip_seconds,
                           const sweep_geometry *geometry, int *read_end, FILE **stamps)
{
    int fds[2], metadata[2];
    char filter[512], scale[160], offset[32];
    snprintf(offset, sizeof(offset), "%lld", (long long)skip_seconds);
    pid_t child;

    if (geometry->letterbox) {
        snprintf(scale, sizeof(scale), "scale=%d:%d:force_original_aspect_ratio="
                 "decrease,pad=%d:%d:(ow-iw)/2:(oh-ih)/2", geometry->width,
                 geometry->height, geometry->width, geometry->height);
    } else {
        snprintf(scale, sizeof(scale), "scale=%d:%d", geometry->width, geometry->height);
    }
    if (pipe(metadata) != 0) { return -1; }
    *stamps = fdopen(metadata[0], "r");
    if (!*stamps || pipe(fds) != 0) {
        if (*stamps) { fclose(*stamps); } else { close(metadata[0]); }
        close(metadata[1]);
        return -1;
    }
    /* Export the selected input PTS before scaling, in lockstep with each
     * raw frame. A VFR gap can put the actual observation several slots late. */
    snprintf(filter, sizeof(filter),
             "select='isnan(prev_selected_t)+gt(floor(t/%d),floor(prev_selected_t/%d))',"
             "metadata=mode=add:key=kilix_sample:value=1,"
             "metadata=mode=print:key=kilix_sample:file=/dev/fd/%d:direct=1,%s",
             interval, interval, metadata[1], scale);
    child = fork();
    if (child < 0) {
        fclose(*stamps);
        close(metadata[1]);
        (void)close(fds[0]);
        (void)close(fds[1]);
        return -1;
    }
    if (child == 0) {
        close(metadata[0]);
        (void)dup2(fds[1], STDOUT_FILENO);
        (void)close(fds[0]);
        (void)close(fds[1]);
        (void)execlp("ffmpeg", "ffmpeg", "-hide_banner", "-loglevel", "error",
                     "-nostdin", "-ss", offset, "-i", path, "-an", "-vf", filter,
                     "-fps_mode", "passthrough", "-pix_fmt", "bgra", "-f", "rawvideo", "pipe:1",
                     (char *)NULL);
        _exit(127);
    }
    close(metadata[1]);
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

typedef struct sweep_job {
    size_t policy;
    char file[64];
    int64_t start, next, visited, phase;
} sweep_job;

typedef struct sweep_queue {
    sweep_job *jobs;
    size_t count, capacity;
} sweep_queue;

static int by_name(const void *left, const void *right)
{
    return strcmp(((const krtsp_segment *)left)->name,
                  ((const krtsp_segment *)right)->name);
}

static int job_order(const void *left, const void *right)
{
    const sweep_job *a = left, *b = right;
    if (a->visited != b->visited) { return a->visited < b->visited ? -1 : 1; }
    if (a->policy != b->policy) { return a->policy < b->policy ? -1 : 1; }
    return strcmp(a->file, b->file);
}

static bool collect_jobs(knvr_store *store, const char *root,
                         const knvr_detector *policy, size_t index,
                         sweep_queue *queue)
{
    char directory[KNVR_PATH_MAX + KNVR_NAME_MAX];
    struct dirent *entry;
    snprintf(directory, sizeof(directory), "%s/%.*s", root, KNVR_NAME_MAX - 1, policy->camera);
    DIR *dir = opendir(directory);
    if (dir == NULL) { return errno == ENOENT; }
    /* The recorder's index: when each segment began, and whether its
     * writer has closed it.  Numbered names say neither. */
    size_t indexed = 0u;
    krtsp_segment *inventory = krtsp_segments_list(directory, &indexed);
    if (inventory == NULL) { closedir(dir); return false; }
    qsort(inventory, indexed, sizeof(*inventory), by_name);
    const size_t first = queue->count;
    int64_t origin = INT64_MAX;
    bool ok = true;
    while ((entry = readdir(dir)) != NULL) {
        const size_t n = strlen(entry->d_name);
        sweep_job job = {.policy = index};
        struct stat info;
        if (n <= 4 || n >= sizeof(job.file) || strcmp(entry->d_name + n - 4, ".mkv")) {
            continue;
        }
        if (!knvr_store_sweep_cursor(store, policy->camera, policy->name,
                                     entry->d_name, &job.next, &job.visited)) {
            ok = false;
            break;
        }
        krtsp_segment key;
        (void)snprintf(key.name, sizeof(key.name), "%s", entry->d_name);
        const krtsp_segment *known = bsearch(&key, inventory, indexed,
                                             sizeof(*inventory), by_name);
        if (job.next < 0 || fstatat(dirfd(dir), entry->d_name, &info, 0) != 0 ||
            !S_ISREG(info.st_mode) || info.st_size == 0) { continue; }
        /* A numbered segment is ready when its writer has closed it; for
         * anything else, a quiet spell is the only sign there is. */
        if (known != NULL && !known->legacy ? !known->finalized
                                            : time(NULL) - info.st_mtime <
                                                  SEGMENT_SETTLE_SECONDS) { continue; }
        if (queue->count == queue->capacity) {
            size_t capacity = queue->capacity ? queue->capacity * 2 : 128;
            if (capacity < queue->capacity || capacity > SIZE_MAX / sizeof(job)) {
                ok = false;
                break;
            }
            sweep_job *more = realloc(queue->jobs, capacity * sizeof(job));
            if (more == NULL) { ok = false; break; }
            queue->jobs = more;
            queue->capacity = capacity;
        }
        memcpy(job.file, entry->d_name, n + 1);
        job.start = known != NULL ? (int64_t)known->start
                                  : segment_start(job.file, &info);
        if (job.start < origin) { origin = job.start; }
        queue->jobs[queue->count++] = job;
    }
    closedir(dir);
    free(inventory);
    if (ok && first < queue->count) {
        ok = knvr_store_sweep_origin(store, policy->camera, policy->name, &origin);
        for (size_t i = first; ok && i < queue->count; ++i) {
            int64_t phase = (origin - queue->jobs[i].start) % policy->interval;
            queue->jobs[i].phase = phase < 0 ? phase + policy->interval : phase;
        }
    }
    return ok;
}

/* The worker owns the blocking decoder and inference pipes. Only the parent
 * uses SQLite. Packet boundaries keep a frame and its cursor together. */
enum sweep_state { START, FRAME, COMPLETE, BAD_MEDIA, RETRY };
typedef struct sweep_reply {
    size_t job, count;
    enum sweep_state state;
    int64_t index, at;
    int width, height;
    kod_box boxes[KOD_BOX_MAX];
    char labels[sizeof(((knvr_detector *)0)->labels)];
} sweep_reply;

static void reply_to_parent(int fd, const sweep_reply *reply)
{
    ssize_t n;
    do { n = send(fd, reply, sizeof(*reply), MSG_NOSIGNAL); } while (n < 0 && errno == EINTR);
    if (n != (ssize_t)sizeof(*reply)) { _exit(1); }
}

static enum sweep_state inspect_segment(int socket_fd, const char *path,
                                        const sweep_job *job, int interval,
                                        kod_detector *detector, sweep_reply *reply)
{
    const sweep_geometry geometry = probe_geometry(path);
    const size_t size = (size_t)geometry.width * (size_t)geometry.height * 4u;
    kod_rect regions[KOD_REGION_MAX];
    const size_t regions_count = sweep_regions(&geometry, regions, KOD_REGION_MAX);
    uint8_t *frame = malloc(size);
    if (!frame || size == 0) { free(frame); return RETRY; }
    int fd = -1, status = 0;
    FILE *stamps = NULL;
    const int64_t offset = job->phase + job->next * interval;
    pid_t child = spawn_decoder(path, interval, offset, &geometry, &fd, &stamps);
    if (child < 0) { free(frame); return RETRY; }
    bool ended = false, failed = false;
    reply->width = geometry.width;
    reply->height = geometry.height;
    reply->state = FRAME;
    char line[160];
    while (fgets(line, sizeof(line), stamps)) {
        double seconds = 0;
        char *pts = strstr(line, "pts_time:");
        if (!pts || sscanf(pts, "pts_time:%lf", &seconds) != 1 ||
            !isfinite(seconds) || seconds < 0 || seconds > INT_MAX ||
            !fgets(line, sizeof(line), stamps) || strcmp(line, "kilix_sample=1\n") ||
            !read_frame(fd, frame, size, &ended)) {
            failed = true;
            break;
        }
        if (!kod_detect_regions(detector, frame, geometry.width, geometry.height,
                                regions, regions_count, reply->boxes, KOD_BOX_MAX,
                                &reply->count)) {
            failed = true;
            break;
        }
        reply->index = job->next + (int64_t)seconds / interval;
        reply->at = job->start + offset + (int64_t)seconds;
        reply_to_parent(socket_fd, reply);
    }
    ended = feof(stamps) && !failed;
    fclose(stamps);
    free(frame);
    close(fd);
    if (failed) { kill(child, SIGTERM); }
    pid_t reaped;
    do { reaped = waitpid(child, &status, 0); } while (reaped < 0 && errno == EINTR);
    if (failed || reaped < 0 || !WIFEXITED(status) || WEXITSTATUS(status) == 127) {
        return RETRY;
    }
    return ended && WEXITSTATUS(status) == 0 ? COMPLETE : BAD_MEDIA;
}

static void sweep_worker(int fd, const char *root, const sweep_queue *queue,
                         knvr_detector *policies)
{
    kod_detector *detector = NULL;
    size_t current = SIZE_MAX;
    for (size_t i = 0; i < queue->count; ++i) {
        const sweep_job *job = &queue->jobs[i];
        knvr_detector *policy = &policies[job->policy];
        sweep_reply reply = {.state = START, .job = i};
        reply_to_parent(fd, &reply);
        if (current != job->policy) {
            kod_close(detector);
            detector = NULL;
            current = job->policy;
            if (!policy->labels[0]) {
                knvr_custom_probe_labels(policy->name, policy->labels, sizeof(policy->labels));
            }
            (void)engine_open(&detector, policy->name, 320, NULL);
        }
        memcpy(reply.labels, policy->labels, sizeof(reply.labels));
        if (detector) {
            char path[KNVR_PATH_MAX + KNVR_NAME_MAX + sizeof(job->file) + 2];
            snprintf(path, sizeof(path), "%s/%s/%s", root, policy->camera, job->file);
            reply.state = inspect_segment(fd, path, job, policy->interval, detector, &reply);
        } else {
            reply.state = RETRY;
        }
        reply_to_parent(fd, &reply);
        if (reply.state == RETRY) { current = SIZE_MAX; }
    }
    kod_close(detector);
}

static bool sweep_results(int fd, const sweep_queue *queue, knvr_detector *all,
                          knvr_store *store, int64_t deadline, bool verbose,
                          knvr_sweep_stats *stats, bool *finished)
{
    *finished = false;
    size_t ended = 0;
    while (ended < queue->count) {
        int64_t left = deadline ? deadline - monotonic_ms() : -1;
        if (deadline && left <= 0) { return true; }
        struct pollfd ready = {fd, POLLIN, 0};
        int rc = poll(&ready, 1, left > INT_MAX ? INT_MAX : (int)left);
        if (rc < 0 && errno == EINTR) { continue; }
        if (rc <= 0) { return rc == 0; }
        sweep_reply reply;
        ssize_t n = recv(fd, &reply, sizeof(reply), 0);
        if (n < 0 && errno == EINTR) { continue; }
        if (n != (ssize_t)sizeof(reply) || reply.job != ended) { return false; }
        const sweep_job *job = &queue->jobs[reply.job];
        knvr_detector *policy = &all[job->policy];
        int64_t next = job->next;
        switch (reply.state) {
        case START:
            break;
        case FRAME: {
            knvr_finding findings[KOD_BOX_MAX];
            size_t count = 0, stored = 0;
            memcpy(policy->labels, reply.labels, sizeof(policy->labels));
            for (size_t i = 0; i < reply.count; ++i) {
                if (make_finding(&findings[count], policy, &reply.boxes[i], reply.at,
                                 reply.width, reply.height)) { ++count; }
            }
            if (!knvr_store_add_sweep_frame(store, policy->camera, policy->name, job->file,
                                            reply.index + 1, findings, count, policy->repeat,
                                            &stored)) { return false; }
            stats->findings += stored;
            stats->frames++;
            continue;
        }
        case BAD_MEDIA:
        case COMPLETE:
            if (!knvr_store_mark_swept(store, policy->camera, policy->name, job->file)) {
                return false;
            }
            if (reply.state == COMPLETE) {
                stats->segments++;
                if (verbose) { printf("  %s: %s swept %s\n", policy->camera, policy->name, job->file); }
            } else { stats->failed++; }
            ended++;
            continue;
        case RETRY:
            fprintf(stderr, "kilix-nvr: could not sweep %s with %s\n", job->file, policy->name);
            stats->failed++;
            ended++;
            continue;
        }
        if (!knvr_store_set_sweep_cursor(store, policy->camera, policy->name, job->file, next)) {
            return false;
        }
    }
    *finished = true;
    return true;
}

bool knvr_sweep(const knvr_config *config, knvr_store *store,
                const char *camera, int budget_seconds, bool verbose,
                knvr_sweep_stats *stats)
{
    knvr_detector all[KNVR_DETECTOR_MAX];
    size_t total = 0;
    char root[KNVR_PATH_MAX];
    knvr_sweep_stats local;
    const int64_t deadline = budget_seconds > 0 ?
        monotonic_ms() + (int64_t)budget_seconds * 1000 : 0;
    if (stats == NULL) { stats = &local; }
    memset(stats, 0, sizeof(*stats));
    if (!store || !knvr_config_detector_list(config, camera, all, KNVR_DETECTOR_MAX, &total) ||
        !knvr_paths_subdir(root, sizeof(root), "segments")) { return false; }
    int lock = open(root, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (lock < 0) { return false; }
    if (flock(lock, LOCK_EX | LOCK_NB) < 0) {
        bool busy = errno == EWOULDBLOCK;
        close(lock);
        return busy;
    }
    bool ok = true;
    sweep_queue queue = {0};
    for (size_t i = 0; ok && i < total && i < KNVR_DETECTOR_MAX; ++i) {
        if (all[i].mode == KNVR_DETECTOR_SWEEP) {
            ok = collect_jobs(store, root, &all[i], i, &queue);
        }
    }
    if (ok && queue.count > 0) {
        int pair[2];
        qsort(queue.jobs, queue.count, sizeof(*queue.jobs), job_order);
        ok = socketpair(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0, pair) == 0;
        if (ok) {
            pid_t child = fork();
            if (child == 0) {
                close(lock);
                close(pair[0]);
                if (setpgid(0, 0) != 0) { _exit(1); }
                sweep_worker(pair[1], root, &queue, all);
                _exit(0);
            }
            close(pair[1]);
            ok = child > 0;
            if (ok) {
                bool finished = false;
                (void)setpgid(child, child);
                ok = sweep_results(pair[0], &queue, all, store, deadline, verbose, stats, &finished);
                if (!finished) { (void)kill(-child, SIGKILL); }
                int status = 0;
                pid_t reaped;
                do { reaped = waitpid(child, &status, 0); } while (reaped < 0 && errno == EINTR);
                ok = ok && reaped == child && (!finished || (WIFEXITED(status) && WEXITSTATUS(status) == 0));
            }
            close(pair[0]);
        }
    }
    free(queue.jobs);
    close(lock);
    return ok;
}

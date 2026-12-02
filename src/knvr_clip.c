/*
 * Events cut out of the segments they span, and the segments swept after.
 */

/* strptime is XSI, and the build asks only for POSIX.  Declared here
 * rather than widening the whole module's feature set. */
#ifndef _XOPEN_SOURCE
#define _XOPEN_SOURCE 700
#endif

#include "knvr_clip.h"

#include "knvr_paths.h"

#include "kilix_rtsp.h"

#include <dirent.h>
#include <errno.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

/*
 * How long a `clips` camera keeps the segments it cuts from.
 *
 * Long enough to cover a cut that failed and a machine that was asleep
 * when the event closed; short enough that "clips" does not quietly mean
 * "continuous plus clips".  An hour of substream segments is tens of
 * megabytes; a day of them is the thing this mode exists to avoid.
 */
#define CLIP_SEGMENT_KEEP_SECONDS (2 * 60 * 60)

/* Pre-roll, in seconds.  The ten seconds before somebody enters frame is
 * the part worth having, and the only way to have it is to have been
 * recording already. */
#define PREROLL_SECONDS 10

/*
 * When a segment starts, from its name.
 *
 * The name is the answer and the mtime is not: ffmpeg's -strftime writes
 * the file when it OPENS it, so the name is the start and the mtime is
 * the close, a whole segment later.  Picking by mtime - which this did -
 * selects the segment after the one containing the event about as often
 * as not, and makes the pre-roll offset negative, which clamps to zero
 * and quietly turns "ten seconds before" into "wherever this file began".
 */
bool knvr_clip_segment_started(const char *name, time_t *out)
{
    struct tm parts;
    const char *rest;

    (void)memset(&parts, 0, sizeof(parts));
    rest = strptime(name, "%Y-%m-%d_%H.%M.%S", &parts);
    if (rest == NULL || strcmp(rest, ".mkv") != 0) {
        return false;
    }
    /* Written in local time by strftime, so read back the same way. */
    parts.tm_isdst = -1;
    *out = mktime(&parts);
    return *out != (time_t)-1;
}

/*
 * A camera's segments, oldest start first, from the recorder's index:
 * the start of a numbered segment is not in its name, and only the index
 * says which segment is still being written.  `directory` receives where
 * they are.  NULL when the directory cannot be read.
 */
krtsp_segment *knvr_clip_segments(const char *camera, char *directory,
                                  size_t size, size_t *count)
{
    char segments[KNVR_PATH_MAX];
    int length;

    *count = 0u;
    if (camera == NULL || !knvr_paths_subdir(segments, sizeof(segments), "segments")) {
        return NULL;
    }
    length = snprintf(directory, size, "%s/%s", segments, camera);
    if (length < 0 || (size_t)length >= size) {
        return NULL;
    }
    return krtsp_segments_list(directory, count);
}

/* The last segment that had already begun at `at`, and when it began.
 * The one still being written is a legitimate answer - an event that just
 * closed is usually inside it - and copying from a growing file is fine,
 * because -c copy reads what is there. */
static bool segment_preceding(const char *camera, int64_t at, char *out,
                              size_t size, int64_t *start)
{
    char directory[KNVR_PATH_MAX];
    size_t count = 0u;
    krtsp_segment *all;
    const krtsp_segment *best = NULL;

    if (camera == NULL || out == NULL) {
        return false;
    }
    all = knvr_clip_segments(camera, directory, sizeof(directory), &count);
    if (all == NULL) {
        return false;
    }
    for (size_t i = 0u; i < count; i++) {
        if ((int64_t)all[i].start <= at) {
            best = &all[i];
        }
    }
    bool found = best != NULL &&
                 snprintf(out, size, "%s/%s", directory, best->name) > 0;
    if (found && start != NULL) {
        *start = (int64_t)best->start;
    }
    free(all);
    return found;
}

/* Determine the end of the video stream itself. A container can have
 * trailing audio and can lack a duration in its header. */
static double video_seconds(const char *path)
{
    int pipefd[2];
    if (pipe(pipefd) < 0) return 0;
    pid_t pid = fork();
    if (pid == 0) {
        close(pipefd[0]);
        if (dup2(pipefd[1], STDOUT_FILENO) < 0) _exit(1);
        close(pipefd[1]);
        execlp("ffprobe", "ffprobe", "-v", "error", "-select_streams", "v:0",
               "-show_entries", "packet=pts_time,duration_time", "-of", "csv=p=0",
               path, (char *)NULL);
        _exit(127);
    }
    close(pipefd[1]);
    FILE *output = fdopen(pipefd[0], "r");
    double end = 0;
    if (output) {
        char line[160];
        while (fgets(line, sizeof(line), output)) {
            double pts, length = 0;
            if (sscanf(line, "%lf,%lf", &pts, &length) >= 1 &&
                isfinite(pts) && isfinite(length) && pts + length > end)
                end = pts + length;
        }
        fclose(output);
    } else {
        close(pipefd[0]);
    }
    int status;
    if (pid <= 0) return 0;
    while (waitpid(pid, &status, 0) < 0)
        if (errno != EINTR) return 0;
    return WIFEXITED(status) && WEXITSTATUS(status) == 0 ? end : 0;
}

bool knvr_clip_segment_at(const char *camera, int64_t at, char *out,
                          size_t size, int64_t *start)
{
    int64_t began = 0;

    if (!segment_preceding(camera, at, out, size, &began)) return false;
    if (start != NULL) *start = began;
    return (double)(at - began) < video_seconds(out);
}

bool knvr_clip_segment_covering(const char *camera, int64_t at, char *out, size_t size)
{
    return knvr_clip_segment_at(camera, at, out, size, NULL);
}

bool knvr_clip_ready(const knvr_event *event, int64_t now, int patience)
{
    char directory[KNVR_PATH_MAX];
    const int64_t ended = event != NULL && event->ended > 0 ? event->ended
                                                            : 0;
    const krtsp_segment *holding = NULL;
    bool later = false;
    size_t count = 0u;
    krtsp_segment *all;

    if (event == NULL) {
        return false;
    }
    if (ended > 0 && now - ended >= (int64_t)patience) {
        return true;
    }
    all = knvr_clip_segments(event->camera, directory, sizeof(directory), &count);
    if (all == NULL) {
        return true;   /* nothing to wait for */
    }
    for (size_t i = 0u; i < count; i++) {
        if ((int64_t)all[i].start <= ended) {
            holding = &all[i];
        } else {
            later = true;
        }
    }
    /* Ready once the writer has closed the segment holding the end of the
     * event, which its index says outright; or when nothing holds it and
     * footage after it exists, so nothing ever will. */
    bool ready = holding != NULL ? holding->finalized : later;
    free(all);
    return ready;
}

/* Where the clip goes, and how far into the segment it starts. */
static bool plan_cut(const knvr_event *event, char *segment, size_t segment_size,
                     char *output, size_t output_size, long *offset,
                     long long *duration, int64_t *first)
{
    char clips[KNVR_PATH_MAX];

    if (event == NULL ||
        (!segment_preceding(event->camera, event->started - PREROLL_SECONDS,
                            segment, segment_size, first) &&
         !segment_preceding(event->camera, event->started, segment,
                            segment_size, first))) {
        return false;
    }
    if (!knvr_paths_subdir(clips, sizeof(clips), "clips") ||
        snprintf(output, output_size, "%s/%s-%lld.mkv", clips, event->camera,
                 (long long)event->id) < 0) {
        return false;
    }
    int64_t from = event->started - PREROLL_SECONDS;
    if (from < *first) from = *first;
    *offset = (long)(from - *first);
    *duration = (event->ended > event->started ? event->ended :
                 event->started + PREROLL_SECONDS) - from;
    return true;
}

/* The concat demuxer resolves each source explicitly, including the first
 * segment's keyframe-aligned seek. Its manifest is private to the encoder.
 * Segments follow in order of their recorded start, from the index. */
static bool clip_manifest(FILE *list, const char *camera, const char *first,
                          long offset, int64_t trigger, int64_t end)
{
    char directory[KNVR_PATH_MAX];
    const char *slash = strrchr(first, '/');
    size_t count = 0u;
    krtsp_segment *all;

    if (slash == NULL || strchr(first, '\n') || strchr(first, '\r')) return false;
    all = knvr_clip_segments(camera, directory, sizeof(directory), &count);
    if (all == NULL) return false;
    bool started = false, gap = false, wrote = false;
    double covered = 0;
    for (size_t i = 0u; i < count; i++) {
        const char *name = all[i].name;
        const int64_t at = (int64_t)all[i].start;
        if (strcmp(name, slash + 1) == 0) started = true;
        if (started && at < end && !strchr(name, '\n') && !strchr(name, '\r')) {
            char path[KNVR_PATH_MAX];
            int n = snprintf(path, sizeof(path), "%s/%s", directory, name);
            double stop = (n >= 0 && (size_t)n < sizeof(path))
                              ? (double)at + video_seconds(path) : (double)at;
            bool first_file = strcmp(name, slash + 1) == 0;
            long seek = first_file ? offset : 0;
            if (stop > (double)at + (double)seek) {
                if ((double)at > covered && (double)at > (double)trigger) gap = true;
                if (stop > covered) covered = stop;
                wrote = true;
                fputs("file 'file:", list);
                for (const char *c = path; *c; c++) {
                    if (*c == '\'') fputs("'\\''", list);
                    else fputc(*c, list);
                }
                fputs("'\n", list);
                if (first_file && offset > 0)
                    fprintf(list, "inpoint %ld\n", offset);
                if (stop > (double)end)
                    fprintf(list, "outpoint %lld\n", (long long)(end - at));
            }
        }
    }
    free(all);
    return wrote && !gap && covered >= (double)end && !ferror(list) && fseek(list, 0, SEEK_SET) == 0;
}

/* Fast input seeking may start a stream copy at an earlier keyframe.
 * Preserve a reference video packet and its wall-clock time, so readers
 * can recover the clip timeline even after the source segment expires.
 * Failure to probe must never prevent recording the event. */
static void clip_anchor(const char *segment, int64_t epoch, int64_t event_at,
                        char *tag, size_t size)
{
    char interval[64], response[256], hash[65];
    double pts, origin;
    int p[2], status = 0;
    pid_t probe, waited;

    if (pipe(p) != 0) {
        return;
    }
    (void)snprintf(interval, sizeof(interval), "%lld%%+#1", (long long)(event_at - epoch));
    probe = fork();
    if (probe == 0) {
        (void)close(p[0]);
        if (dup2(p[1], STDOUT_FILENO) < 0) {
            _exit(127);
        }
        (void)close(p[1]);
        (void)execlp("ffprobe", "ffprobe", "-v", "quiet", "-select_streams", "v:0",
                     "-read_intervals", interval, "-show_data_hash", "sha256",
                     "-show_entries", "packet=pts_time,data_hash:format=start_time",
                     "-of", "default=nk=1:nw=1", segment, (char *)NULL);
        _exit(127);
    }
    (void)close(p[1]);
    FILE *stream = fdopen(p[0], "r");
    size_t used = 0;
    if (stream != NULL) {
        used = fread(response, 1, sizeof(response) - 1, stream);
        (void)fclose(stream);
    } else {
        (void)close(p[0]);
    }
    if (probe < 0) {
        return;
    }
    do {
        waited = waitpid(probe, &status, 0);
    } while (waited < 0 && errno == EINTR);
    response[used] = '\0';
    if (waited == probe && WIFEXITED(status) && WEXITSTATUS(status) == 0 &&
        sscanf(response, "%lf SHA256:%64[0-9a-f] %lf", &pts, hash, &origin) == 3 &&
        strlen(hash) == 64 && isfinite(pts) && isfinite(origin)) {
        (void)snprintf(tag, size, "kilix_anchor=%.6f|SHA256:%s",
                       (double)epoch + pts - origin, hash);
    }
}

pid_t knvr_clip_start(const knvr_event *event, char *out, size_t size)
{
    char segment[KNVR_PATH_MAX];
    char output[KNVR_PATH_MAX];
    char duration[32];
    long offset = 0;
    long long seconds = 0;
    int64_t first = 0;
    pid_t child;

    if (!plan_cut(event, segment, sizeof(segment), output, sizeof(output),
                  &offset, &seconds, &first)) {
        return -1;
    }
    (void)snprintf(duration, sizeof(duration), "%lld", seconds);
    child = fork();
    if (child < 0) {
        return -1;
    }
    if (child == 0) {
        char tag[160] = "kilix_anchor=";
        clip_anchor(segment, first, event->started, tag, sizeof(tag));
        /* -ss before -i, so ffmpeg seeks by keyframe instead of decoding
         * and discarding everything up to the offset. */
        char temporary[KNVR_PATH_MAX];
        int n = snprintf(temporary, sizeof(temporary), "%s.part.XXXXXX", output);
        if (n < 0 || (size_t)n >= sizeof(temporary)) _exit(1);
        int fd = mkstemp(temporary);
        if (fd < 0) _exit(1);
        close(fd);
        pid_t encoder = fork();
        if (encoder == 0) {
            FILE *list = tmpfile();
            int64_t end = event->ended > event->started ? event->ended :
                          event->started + PREROLL_SECONDS;
            if (list == NULL ||
                !clip_manifest(list, event->camera, segment, offset, event->started, end) ||
                dup2(fileno(list), STDIN_FILENO) < 0) _exit(1);
            (void)execlp("ffmpeg", "ffmpeg", "-hide_banner", "-loglevel", "error",
                         "-nostdin", "-f", "concat", "-safe", "0", "-protocol_whitelist",
                         "file,pipe", "-i", "pipe:0",
                         /* No -t: the manifest's outpoint ends the clip. A stream
                          * copy starts at the keyframe before the inpoint, so a
                          * duration would end it that much early. */
                         "-c", "copy", "-metadata", tag, "-f", "matroska", "-y", temporary,
                         (char *)NULL);
            _exit(127);
        }
        int status;
        pid_t waited = -1;
        if (encoder > 0) {
            do {
                waited = waitpid(encoder, &status, 0);
            } while (waited < 0 && errno == EINTR);
        }
        if (waited > 0 && WIFEXITED(status) && WEXITSTATUS(status) == 0 &&
            rename(temporary, output) == 0) _exit(0);
        unlink(temporary);
        _exit(1);
    }
    if (out != NULL) {
        (void)snprintf(out, size, "%s", output);
    }
    return child;
}

bool knvr_clip_finish(knvr_store *store, pid_t child, int64_t event_id,
                      const char *path, bool *ok)
{
    int status = 0;
    pid_t done;

    if (ok != NULL) {
        *ok = false;
    }
    if (child <= 0) {
        return true;
    }
    done = waitpid(child, &status, WNOHANG);
    if (done == 0) {
        return false;   /* still cutting */
    }
    if (done != child) {
        return true;    /* gone, and not ours to mourn */
    }
    if (WIFEXITED(status) && WEXITSTATUS(status) == 0 && path != NULL) {
        bool registered = knvr_store_add_media(store, event_id, "clip", path);
        if (!registered) {
            fprintf(stderr, "kilix-nvr: clip saved at %s, registration failed: %s\n",
                    path, knvr_store_error(store) ? knvr_store_error(store) : "store unavailable");
        }
        if (ok != NULL) *ok = registered;
    }
    return true;
}

bool knvr_clip_cut(knvr_store *store, const knvr_event *event, char *out,
                   size_t size)
{
    char path[KNVR_PATH_MAX];
    pid_t child = knvr_clip_start(event, path, sizeof(path));
    bool ok = false;

    if (child < 0) {
        return false;
    }
    /* The blocking form is the same child, waited for.  One
     * implementation, so a clip cut by the recorder and a clip cut by
     * hand cannot differ. */
    while (!knvr_clip_finish(store, child, event->id, path, &ok)) {
        struct timespec pause = {0, 20 * 1000 * 1000};

        (void)nanosleep(&pause, NULL);
    }
    if (ok && out != NULL) {
        (void)snprintf(out, size, "%s", path);
    }
    return ok;
}

/* ------------------------------ the segments ----------------------------- */

int64_t knvr_clip_segment_retention(const knvr_camera *camera)
{
    if (camera->record == KNVR_RECORD_CLIPS) {
        int64_t seconds = (int64_t)camera->video_days * 86400;
        return seconds > CLIP_SEGMENT_KEEP_SECONDS ? seconds : CLIP_SEGMENT_KEEP_SECONDS;
    }
    return camera->record == KNVR_RECORD_CONTINUOUS ? (int64_t)camera->retain_days * 86400 : 0;
}

static bool sweep_camera(const knvr_camera *camera, int64_t now, bool dry_run,
                         knvr_prune_result *result)
{
    char segments[KNVR_PATH_MAX];
    char directory[KNVR_PATH_MAX];
    DIR *handle;
    struct dirent *entry;
    bool ok = true;
    int64_t keep_seconds = knvr_clip_segment_retention(camera);
    if (keep_seconds <= 0) return true;
    if (!knvr_paths_subdir(segments, sizeof(segments), "segments") ||
        snprintf(directory, sizeof(directory), "%s/%s", segments,
                 camera->name) < 0) {
        return false;
    }
    handle = opendir(directory);
    if (handle == NULL) {
        return errno == ENOENT;
    }
    while ((entry = readdir(handle)) != NULL) {
        char path[KNVR_PATH_MAX];
        struct stat info;

        if (entry->d_name[0] == '.') {
            continue;
        }
        if (snprintf(path, sizeof(path), "%s/%s", directory,
                     entry->d_name) < 0) {
            continue;
        }
        if (stat(path, &info) != 0 || !S_ISREG(info.st_mode)) {
            continue;
        }
        if ((int64_t)info.st_mtime > now - keep_seconds) {
            continue;
        }
        /* The one being written has the newest mtime and is therefore
         * never old enough to reach here - but it is worth saying why
         * that is safe rather than leaving it to arithmetic. */
        if (!dry_run && unlink(path) != 0) {
            if (errno != ENOENT) {
                fprintf(stderr, "kilix-nvr: cannot remove %s: %s\n", path, strerror(errno));
                ok = false;
            }
            continue;
        }
        if (result != NULL) {
            result->media_removed++;
            result->bytes_freed += (uint64_t)info.st_size;
        }

    }
    (void)closedir(handle);
    return ok;
}

bool knvr_clip_prune_segments(knvr_config *config, int64_t now, bool dry_run,
                              knvr_prune_result *result)
{
    knvr_camera *cameras = NULL;
    size_t count = 0u;

    if (config == NULL) {
        return false;
    }
    if (!knvr_config_retention_cameras(config, &cameras, &count)) {
        return false;
    }
    for (size_t i = 0u; i < count; i++) {
        if (!sweep_camera(&cameras[i], now, dry_run, result)) {
            free(cameras);
            return false;
        }
    }
    free(cameras);
    return true;
}

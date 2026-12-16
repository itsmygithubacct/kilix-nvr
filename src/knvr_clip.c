/*
 * Events cut out of the segments they span, and the segments swept after.
 */

/* strptime is XSI, and the build asks only for POSIX.  Declared here
 * rather than widening the whole module's feature set. */
#ifndef _XOPEN_SOURCE
#define _XOPEN_SOURCE 700
#endif

#include "knvr_clip.h"
#include "knvr_clip_worker.h"
#include <signal.h>

#include "knvr_paths.h"

#include "kilix_rtsp.h"

#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <math.h>
#include <stdarg.h>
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

/* ------------------------------ why it failed ----------------------------- */

static _Thread_local char clip_error[320];

const char *knvr_clip_error(void)
{
    return clip_error;
}

static void fail(const char *format, ...) __attribute__((format(printf, 1, 2)));
static void fail(const char *format, ...)
{
    va_list args;

    va_start(args, format);
    (void)vsnprintf(clip_error, sizeof(clip_error), format, args);
    va_end(args);
}

/*
 * A cut runs in a child, so its reason comes back through a pipe kept
 * with the child's pid until the child is collected.  One slot per cut in
 * flight; the recorder has one per camera.
 */
#define REASON_SLOTS 128
static struct {
    pid_t pid;
    int fd;
    time_t deadline;
} reasons[REASON_SLOTS];

static const char *worker_executable;
static int worker_timeout;

void knvr_clip_worker_setup(const char *executable, int timeout_seconds)
{
    worker_executable = executable;
    worker_timeout = timeout_seconds;
}

static time_t clock_seconds(void)
{
    struct timespec now;
    return clock_gettime(CLOCK_MONOTONIC, &now) == 0 ? now.tv_sec : 0;
}

static void reason_keep(pid_t pid, int fd, int timeout)
{
    for (size_t i = 0u; i < REASON_SLOTS; i++) {
        if (reasons[i].pid == 0) {
            reasons[i].pid = pid;
            reasons[i].fd = fd;
            reasons[i].deadline = timeout > 0 ? clock_seconds() + timeout : 0;
            return;
        }
    }
    (void)close(fd);   /* no room: the cut still runs, its reason is lost */
}

/* The child's words, if it left any; the slot is freed either way. */
static bool reason_take(pid_t pid, char *out, size_t size)
{
    out[0] = '\0';
    for (size_t i = 0u; i < REASON_SLOTS; i++) {
        if (reasons[i].pid != pid || pid == 0) continue;
        if (reasons[i].deadline < 0) {
            snprintf(out, size, "clip worker timed out");
            close(reasons[i].fd);
            reasons[i].pid = 0;
            return true;
        }
        size_t used = 0u;
        ssize_t got;
        while (used + 1u < size &&
               ((got = read(reasons[i].fd, out + used, size - 1u - used)) > 0 ||
                (got < 0 && errno == EINTR))) {
            if (got > 0) used += (size_t)got;
        }
        out[used] = '\0';
        (void)close(reasons[i].fd);
        reasons[i].pid = 0;
        return used > 0u;
    }
    return false;
}

/* The worker reports an error or the number of saved parts in one write. */
static void tell(int fd, const char *format, ...) __attribute__((format(printf, 2, 3)));
static void tell(int fd, const char *format, ...)
{
    char line[320];
    va_list args;

    if (fd < 0) return;
    va_start(args, format);
    int length = vsnprintf(line, sizeof(line), format, args);
    va_end(args);
    if (length > 0) {
        size_t size = (size_t)length < sizeof(line) ? (size_t)length : sizeof(line) - 1u;
        (void)!write(fd, line, size);
    }
}

static void clock_text(double at, char *out, size_t size)
{
    time_t seconds = (time_t)at;
    struct tm local;

    if (localtime_r(&seconds, &local) == NULL ||
        strftime(out, size, "%Y-%m-%d %H:%M:%S", &local) == 0u) {
        (void)snprintf(out, size, "%.0f", at);
    }
}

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

/* A camera can skip several seconds and resume in the same file while
 * audio continues. Count only video before the exclusive outpoint.
 * Probe the whole stream because packets can arrive out of PTS order. */
static double video_seconds(const char *path, double outpoint, bool *trim)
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
            if (sscanf(line, "%lf,%lf", &pts, &length) < 1 ||
                !isfinite(pts) || !isfinite(length) || !isfinite(pts + length)) continue;
            if (trim && (pts >= outpoint || pts + length > outpoint)) *trim = true;
            if (pts < outpoint && pts + length > end) end = pts + length;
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
    /* A later packet in this file does not prove the requested second
     * contains a picture. */
    const double offset = (double)at - (double)began;
    return offset < video_seconds(out, offset + 1, NULL);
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

static bool clip_output(const knvr_event *event, char *output, size_t size)
{
    char clips[KNVR_PATH_MAX];
    if (!knvr_paths_subdir(clips, sizeof(clips), "clips")) return false;
    int n = snprintf(output, size, "%s/%s-%lld.mkv", clips, event->camera,
                     (long long)event->id);
    return n > 0 && (size_t)n < size;
}

/* Where the clip goes, and how far into the segment it starts. */
static bool plan_cut(const knvr_event *event, char *segment, size_t segment_size,
                     char *output, size_t output_size, long *offset,
                     long long *duration, int64_t *first)
{
    if (event == NULL ||
        (!segment_preceding(event->camera, event->started - PREROLL_SECONDS,
                            segment, segment_size, first) &&
         !segment_preceding(event->camera, event->started, segment,
                            segment_size, first))) {
        return false;
    }
    if (!clip_output(event, output, output_size)) return false;
    int64_t from = event->started - PREROLL_SECONDS;
    if (from < *first) from = *first;
    *offset = (long)(from - *first);
    *duration = (event->ended > event->started ? event->ended :
                 event->started + PREROLL_SECONDS) - from;
    return true;
}

/*
 * How far wall-clock and media time may disagree where footage from two
 * writers meets.  A segment's start in the index is when the muxer created
 * the file; its length is the camera's media time.  The two drift apart by
 * network jitter and clock skew - tens of milliseconds - never by the
 * seconds a real outage leaves.
 */
#define JOIN_TOLERANCE_SECONDS 1.0

/* Whether `next` is the segment its session wrote straight after `previous`.
 * One ffmpeg writes a session's segments back to back, so nothing is
 * missing between them, whatever their recorded times say. */
static bool session_successor(const krtsp_segment *previous, const krtsp_segment *next)
{
    const size_t id = KRTSP_SESSION_ID_LENGTH;

    if (previous == NULL || previous->legacy || next->legacy ||
        strlen(previous->name) <= id + 1u || strlen(next->name) <= id + 1u ||
        strncmp(previous->name, next->name, id + 1u) != 0) {
        return false;
    }
    return strtol(next->name + id + 1u, NULL, 10) ==
           strtol(previous->name + id + 1u, NULL, 10) + 1;
}

/* Consecutive parts of one event have independent clocks. The cut
 * worker returns a count so the recorder can register the files together. */
typedef struct cut_output {
    const char *path;
    int64_t trigger;
    size_t saved;
} cut_output;

static bool write_part(cut_output *out, FILE *list, const char *opening,
                       double opening_start, bool partial);

/* Use the index's full precision when comparing sessions. Whole seconds
 * can create a spurious hole at a normal rotation. Discard pre-roll before
 * a hole at the trigger. For a later interruption the automatic recorder
 * closes one part and starts another. A manual cut requires one span. */
static bool cut_segments(cut_output *out, FILE *list, const char *camera,
                         const char *first, long offset, int64_t end, bool salvage)
{
    char opening[KNVR_PATH_MAX];
    double opening_start = 0;
    int64_t trigger = out->trigger;
    char directory[KNVR_PATH_MAX];
    const char *slash = strrchr(first, '/');
    size_t count = 0u;
    krtsp_segment *all;

    if (slash == NULL || strchr(first, '\n') || strchr(first, '\r')) {
        fail("unusable segment name %s", first);
        return false;
    }
    all = knvr_clip_segments(camera, directory, sizeof(directory), &count);
    if (all == NULL) {
        fail("cannot list the camera's segments: %s", strerror(errno));
        return false;
    }
    bool started = false, wrote = false;
    const krtsp_segment *previous = NULL;
    double covered = 0;
    for (size_t i = 0u; i < count; i++) {
        const char *name = all[i].name;
        const double at = (double)all[i].start_ns / 1e9;
        if (strcmp(name, slash + 1) == 0) started = true;
        if (started && at < (double)end && !strchr(name, '\n') && !strchr(name, '\r')) {
            char path[KNVR_PATH_MAX];
            int n = snprintf(path, sizeof(path), "%s/%s", directory, name);
            /* The manifest uses microseconds. Round the exclusive end up
             * so a packet just before it survives, including at a whole
             * millisecond. Subtract whole seconds before scaling. */
            const double seconds = (double)end - (double)all[i].start;
            const int64_t fraction_us = all[i].start_ns % 1000000000LL / 1000;
            const double outpoint = (seconds * 1e6 - (double)fraction_us) / 1e6;
            bool trim = false;
            double stop = (n >= 0 && (size_t)n < sizeof(path))
                              ? at + video_seconds(path, outpoint, &trim) : at;
            bool first_file = strcmp(name, slash + 1) == 0;
            /* In the file's own media time, as the inpoint is. */
            double seek = first_file ? (double)offset : 0;
            if (stop > at + seek) {
                /* A burst of buffered packets can advance media time past
                 * the old writer's final write. It cannot cover downtime
                 * between that writer and the next session. */
                double prior_end = covered;
                if (previous && !previous->legacy && previous->end_ns > previous->start_ns &&
                    (double)previous->end_ns / 1e9 < prior_end)
                    prior_end = (double)previous->end_ns / 1e9;
                if (previous && !session_successor(previous, &all[i]) &&
                    at > prior_end + JOIN_TOLERANCE_SECONDS) {
                    if (prior_end > (double)trigger) {
                        if (!salvage) {
                            char from[32], to[32];
                            clock_text(prior_end, from, sizeof(from));
                            clock_text(at, to, sizeof(to));
                            fail("footage is missing from %s to %s (%.1f s), inside the event",
                                 from, to, at - prior_end);
                            free(all);
                            return false;
                        }
                        if (!write_part(out, list, opening, opening_start, true)) {
                            free(all);
                            return false;
                        }
                    }
                    /* The next manifest begins at its own first frame.
                     * Nothing before the event on its own earns a clip. */
                    if (fflush(list) != 0 || ftruncate(fileno(list), 0) != 0 ||
                        fseek(list, 0, SEEK_SET) != 0) {
                        fail("cannot reset the cut's segment list: %s", strerror(errno));
                        free(all);
                        return false;
                    }
                    wrote = false;
                    covered = 0;
                }
                if (!wrote) {
                    (void)snprintf(opening, sizeof(opening), "%s", path);
                    opening_start = at;
                }
                if (stop > covered) covered = stop;
                previous = &all[i];
                wrote = true;
                fputs("file 'file:", list);
                for (const char *c = path; *c; c++) {
                    if (*c == '\'') fputs("'\\''", list);
                    else fputc(*c, list);
                }
                fputs("'\n", list);
                if (first_file && offset > 0)
                    fprintf(list, "inpoint %ld\n", offset);
                if (trim) fprintf(list, "outpoint %.6f\n", outpoint);
            }
        }
    }
    free(all);
    const bool short_tail = covered + JOIN_TOLERANCE_SECONDS < (double)end;
    if (!wrote) {
        fail("%s has no footage past the clip's start (%ld s in)", slash + 1, offset);
        return false;
    }
    if (covered <= (double)trigger || (short_tail && !salvage)) {
        char from[32];
        clock_text(covered, from, sizeof(from));
        fail("footage ends at %s, %.1f s before the event does", from,
             (double)end - covered);
        return false;
    }
    return write_part(out, list, opening, opening_start, short_tail || out->saved != 0);
}

/* Fast input seeking may start a stream copy at an earlier keyframe.
 * Preserve a reference video packet and its wall-clock time, so readers
 * can recover the clip timeline even after the source segment expires.
 * Failure to probe must never prevent recording the event. */
static void clip_anchor(const char *segment, double epoch, int64_t event_at,
                        char *tag, size_t size)
{
    char interval[64], response[256], hash[65];
    double pts, origin;
    int p[2], status = 0;
    pid_t probe, waited;

    if (pipe(p) != 0) {
        return;
    }
    const int64_t seek = event_at > (int64_t)epoch ? event_at - (int64_t)epoch : 0;
    (void)snprintf(interval, sizeof(interval), "%lld%%+#1", (long long)seek);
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
                       epoch + pts - origin, hash);
    }
}

/* FFmpeg's first error line, for the reason: it names the cause, and the
 * lines after it are consequences. */
static void first_line(int fd, char *out, size_t size)
{
    ssize_t got = fd >= 0 ? pread(fd, out, size - 1u, 0) : -1;

    out[got > 0 ? (size_t)got : 0u] = '\0';
    char *line = out + strspn(out, " \t\r\n");
    line[strcspn(line, "\r\n")] = '\0';
    memmove(out, line, strlen(line) + 1u);
}

enum { CUT_PARTIAL = 2 };

static bool partial_path(const char *path, size_t number, char *out, size_t size)
{
    const size_t n = strlen(path);
    if (n < 4 || strcmp(path + n - 4, ".mkv") != 0 || n - 4 >= size)
        return false;
    memcpy(out, path, n - 4);
    size_t left = size - (n - 4);
    int written = number == 1 ? snprintf(out + n - 4, left, ".partial.mkv")
                              : snprintf(out + n - 4, left, ".%zu.partial.mkv", number);
    return written > 0 && (size_t)written < left;
}

static bool write_part(cut_output *out, FILE *list, const char *opening,
                       double opening_start, bool partial)
{
    if (ferror(list) || fseek(list, 0, SEEK_SET) != 0) {
        fail("cannot rewind the cut's segment list: %s", strerror(errno));
        return false;
    }
    const char *output = out->path;
    char tag[160] = "kilix_anchor=";
    clip_anchor(opening, opening_start, out->trigger, tag, sizeof(tag));
    char temporary[KNVR_PATH_MAX];
    int n = snprintf(temporary, sizeof(temporary), "%s.part.XXXXXX", output);
    if (n < 0 || (size_t)n >= sizeof(temporary)) {
        fail("clip path too long");
        return false;
    }
    int fd = mkstemp(temporary);
    if (fd < 0) {
        fail("cannot create %s: %s", temporary, strerror(errno));
        return false;
    }
    close(fd);
    /* FFmpeg's complaints, kept for the reason. */
    FILE *complaints = tmpfile();
    int errors = complaints != NULL ? fileno(complaints) : -1;
    pid_t encoder = fork();
    if (encoder == 0) {
        if (dup2(fileno(list), STDIN_FILENO) < 0 ||
            (errors >= 0 && dup2(errors, STDERR_FILENO) < 0)) _exit(1);
        (void)execlp("ffmpeg", "ffmpeg", "-hide_banner", "-loglevel", "error",
                     "-nostdin", "-f", "concat", "-safe", "0", "-protocol_whitelist",
                     "file,pipe", "-i", "pipe:0",
                     /* No -t: the manifest's outpoint ends the clip. A stream
                      * copy starts at the keyframe before the inpoint, so a
                      * duration would end it that much early. */
                     /* RTP audio packets can all lack the key flag.
                      * Keep them from the start, as the segment writer
                      * does. Video still waits for its first keyframe. */
                     "-c", "copy", "-copyinkf:a", "-metadata", tag,
                     "-f", "matroska", "-y", temporary,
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
    if (waited > 0 && WIFEXITED(status) && WEXITSTATUS(status) == 0) {
        char short_path[KNVR_PATH_MAX];
        if (partial && (!partial_path(output, out->saved + 1, short_path, sizeof(short_path)) ||
                        video_seconds(temporary, INFINITY, NULL) <= 0)) {
            unlink(temporary);
            if (complaints) fclose(complaints);
            fail("cannot save a playable partial clip");
            return false;
        }
        if (rename(temporary, partial ? short_path : output) == 0) {
            if (complaints) fclose(complaints);
            if (partial) out->saved++;
            return true;
        }
        fail("cannot move the cut to %s: %s", output, strerror(errno));
    } else if (encoder < 0 || waited < 0) {
        fail("cannot run ffmpeg: %s", strerror(errno));
    } else {
        char said[200];
        first_line(errors, said, sizeof(said));
        if (WIFSIGNALED(status)) {
            fail("ffmpeg was killed by signal %d%s%s", WTERMSIG(status),
                 said[0] ? ": " : "", said);
        } else if (WEXITSTATUS(status) == 127) {
            fail("ffmpeg could not be run");
        } else {
            fail("ffmpeg exited with status %d%s%s", WEXITSTATUS(status),
                 said[0] ? ": " : "", said);
        }
    }
    if (complaints) fclose(complaints);
    unlink(temporary);
    return false;
}

static _Noreturn void execute_cut(const knvr_event *event, const char *segment,
                                  const char *output, long offset, bool salvage, int why)
{
    FILE *list = tmpfile();
    if (list == NULL) {
        tell(why, "cannot make the cut's segment list: %s", strerror(errno));
        _exit(1);
    }
    const int64_t end = event->ended > event->started ? event->ended :
                        event->started + PREROLL_SECONDS;
    cut_output out = { .path = output, .trigger = event->started };
    bool ok = cut_segments(&out, list, event->camera, segment, offset, end, salvage);
    fclose(list);
    if (out.saved) {
        /* An error in a later part must leave earlier ones playable. */
        if (!ok)
            fprintf(stderr, "kilix-nvr: event %lld: stopped after %zu parts: %s\n",
                    (long long)event->id, out.saved, clip_error);
        tell(why, "%zu", out.saved);
        _exit(CUT_PARTIAL);
    }
    if (!ok) tell(why, "%s", clip_error);
    _exit(ok ? 0 : 1);
}

int knvr_clip_worker(int argc, char **argv)
{
    knvr_event event = {0};
    char segment[KNVR_PATH_MAX], output[KNVR_PATH_MAX];
    long offset;
    long long seconds;
    int64_t first;
    if (argc != 6 || !argv[2][0] || strchr(argv[2], '/') ||
        strlen(argv[2]) >= sizeof(event.camera) || !strcmp(argv[2], "..") ||
        !strcmp(argv[2], ".")) return 2;
    strcpy(event.camera, argv[2]);
    event.id = atoll(argv[3]);
    event.started = atoll(argv[4]);
    event.ended = atoll(argv[5]);
    if (event.id <= 0 || event.started <= 0 || event.ended < event.started) return 2;
    (void)fcntl(STDOUT_FILENO, F_SETFD, FD_CLOEXEC);
    if (!plan_cut(&event, segment, sizeof(segment), output, sizeof(output),
                  &offset, &seconds, &first)) {
        tell(STDOUT_FILENO, "no retained segment holds the event's start");
        return 1;
    }
    execute_cut(&event, segment, output, offset, true, STDOUT_FILENO);
}

static pid_t start_cut(const knvr_event *event, char *out, size_t size, bool salvage)
{
    char segment[KNVR_PATH_MAX];
    char output[KNVR_PATH_MAX];
    char id[32], started[32], ended[32];
    long offset = 0;
    long long seconds = 0;
    int64_t first = 0;
    int words[2];
    pid_t child;

    clip_error[0] = '\0';
    if (event == NULL) {
        fail("no event");
        return -1;
    }
    if (event->started <= 0) {
        fail("event %lld has no start time", (long long)event->id);
        return -1;
    }
    bool supervised = salvage && worker_executable != NULL;
    if (supervised) {
        if (!clip_output(event, output, sizeof(output))) {
            fail("cannot prepare clip path");
            return -1;
        }
        snprintf(id, sizeof(id), "%lld", (long long)event->id);
        snprintf(started, sizeof(started), "%lld", (long long)event->started);
        snprintf(ended, sizeof(ended), "%lld", (long long)event->ended);
    } else if (!plan_cut(event, segment, sizeof(segment), output, sizeof(output),
                         &offset, &seconds, &first)) {
        fail("no retained segment holds the event's start");
        return -1;
    }
    if (pipe(words) != 0) {
        fail("cannot create clip pipe: %s", strerror(errno));
        return -1;
    } else {
        /* Do not block the frame loop on a stray inherited writer. */
        (void)fcntl(words[0], F_SETFL, O_NONBLOCK);
        /* Not into ffmpeg, or anything else the recorder runs. */
        (void)fcntl(words[0], F_SETFD, FD_CLOEXEC);
        (void)fcntl(words[1], F_SETFD, FD_CLOEXEC);
    }
    child = fork();
    if (child < 0) {
        fail("cannot start the cut: %s", strerror(errno));
        (void)close(words[0]);
        (void)close(words[1]);
        return -1;
    }
    if (child == 0) {
        const int why = words[1];
        (void)close(words[0]);
        if (supervised) {
            /* The recorder has other threads. After fork even tmpfile or
             * localtime can wait forever for a lock held by a vanished thread.
             * Only async-signal-safe operations precede the fresh image. */
            if (setpgid(0, 0) < 0 || dup2(why, STDOUT_FILENO) < 0 ||
                fcntl(STDOUT_FILENO, F_SETFD, 0) < 0) _exit(126);
            execl(worker_executable, "kilix-nvr", "--clip-worker", event->camera,
                  id, started, ended, (char *)NULL);
            _exit(127);
        }
        execute_cut(event, segment, output, offset, salvage, why);
    }
    (void)close(words[1]);
    /* A long motion event may span dozens of files to probe and mux. */
    int64_t minutes = event->ended > event->started ? (event->ended - event->started) / 60 : 0;
    int extra = minutes <= 0 ? 0 : minutes > 300 ? 600 : (int)minutes * 2;
    reason_keep(child, words[0], supervised ? worker_timeout + extra : 0);
    if (out != NULL) {
        (void)snprintf(out, size, "%s", output);
    }
    return child;
}

pid_t knvr_clip_start(const knvr_event *event, char *out, size_t size)
{
    return start_cut(event, out, size, false);
}

pid_t knvr_clip_record_start(const knvr_event *event, char *out, size_t size)
{
    return start_cut(event, out, size, true);
}

static bool register_parts(knvr_store *store, int64_t event_id, const char *path,
                           const char *reply)
{
    size_t count = 0;
    char extra;
    if (sscanf(reply, "%zu%c", &count, &extra) != 1 || count == 0) {
        fail("missing partial clip count");
        return false;
    }
    char **files = calloc(count, sizeof(*files));
    if (!files) {
        fail("cannot allocate partial clip paths");
        return false;
    }
    size_t made = 0;
    char name[KNVR_PATH_MAX];
    for (; made < count; made++) {
        if (!partial_path(path, made + 1, name, sizeof(name)) ||
            !(files[made] = strdup(name))) break;
    }
    bool ok = false;
    if (made < count) {
        fail("cannot name partial clip");
    } else {
        ok = knvr_store_add_media_group(store, event_id, "partial",
                                        (const char *const *)files, count);
        if (!ok) {
            const char *problem = knvr_store_error(store);
            fail("cannot register %zu partial clips: %s", count,
                 problem ? problem : "store unavailable");
        } else {
            fprintf(stderr, "kilix-nvr: event %lld: saved %zu partial clip%s starting at %s\n",
                    (long long)event_id, count, count == 1 ? "" : "s", files[0]);
        }
    }
    for (size_t i = 0; i < made; i++) free(files[i]);
    free(files);
    return ok;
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
    if (done < 0 && errno == EINTR) return false;
    if (done == 0) {
        for (size_t i = 0; i < REASON_SLOTS; i++) {
            if (reasons[i].pid != child || reasons[i].deadline <= 0) continue;
            if (clock_seconds() >= reasons[i].deadline) {
                /* Include a wedged ffmpeg or ffprobe. The leader has not
                 * been reaped, so its pid cannot have been recycled. */
                if (kill(-child, SIGKILL) < 0) (void)kill(child, SIGKILL);
                reasons[i].deadline = -1;
            }
            break;
        }
        return false;   /* still cutting */
    }
    char said[sizeof(clip_error)];
    bool explained = reason_take(child, said, sizeof(said));
    if (done != child) {
        fail("the cut's process was lost: %s", done < 0 ? strerror(errno) : "not ours");
        return true;    /* gone, and not ours to mourn */
    }
    if (WIFEXITED(status) && WEXITSTATUS(status) == CUT_PARTIAL && path != NULL) {
        bool registered = register_parts(store, event_id, path, said);
        if (registered) clip_error[0] = '\0';
        if (ok != NULL) *ok = registered;
    } else if (WIFEXITED(status) && WEXITSTATUS(status) == 0 && path != NULL) {
        bool registered = knvr_store_add_media(store, event_id, "clip", path);
        if (!registered) {
            const char *problem = knvr_store_error(store) ? knvr_store_error(store)
                                                          : "store unavailable";
            fprintf(stderr, "kilix-nvr: clip saved at %s, registration failed: %s\n",
                    path, problem);
            fail("saved at %s but not registered: %s", path, problem);
        } else {
            clip_error[0] = '\0';
        }
        if (ok != NULL) *ok = registered;
    } else if (explained) {
        (void)snprintf(clip_error, sizeof(clip_error), "%s", said);
    } else if (WIFSIGNALED(status)) {
        fail("the cut was killed by signal %d", WTERMSIG(status));
    } else {
        fail("the cut exited with status %d", WIFEXITED(status) ? WEXITSTATUS(status) : -1);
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
    return camera->record == KNVR_RECORD_CONTINUOUS || camera->record == KNVR_RECORD_MOTION
               ? (int64_t)camera->retain_days * 86400
               : 0;
}

/* Whether the age rule takes this segment: finished, and ended before the
 * camera's horizon.  The end, not the start, so footage reaching into the
 * window stays; and the writer's index, not the clock or the name order,
 * says it is finished. */
static bool aged_out(const knvr_camera *camera, const krtsp_segment *segment,
                     int64_t now)
{
    int64_t keep_seconds = knvr_clip_segment_retention(camera);

    return keep_seconds > 0 && segment->finalized &&
           segment->end_ns / 1000000000LL <= now - keep_seconds;
}

static bool sweep_camera(knvr_store *store, const knvr_camera *camera, int64_t now, bool dry_run,
                         knvr_prune_result *result)
{
    char directory[KNVR_PATH_MAX];
    size_t count = 0u;
    krtsp_segment *all;
    bool ok = true;
    const char *mode = knvr_camera_retain_mode(camera);
    /* Room for rotation and late detector results before activity is
     * judged; clips mode keeps the full video until its clips are cut. */
    const int64_t settle = camera->record == KNVR_RECORD_CLIPS ? CLIP_SEGMENT_KEEP_SECONDS : 120;

    if (camera->record != KNVR_RECORD_CLIPS && camera->record != KNVR_RECORD_CONTINUOUS &&
        camera->record != KNVR_RECORD_MOTION) {
        /* Not recording video: anything left is from an earlier mode, and
         * deleting it because the setting changed is not this decision. */
        return true;
    }
    all = knvr_clip_segments(camera->name, directory, sizeof(directory), &count);
    if (all == NULL) {
        return false;
    }
    for (size_t i = 0u; i < count; i++) {
        const krtsp_segment *segment = &all[i];
        const int64_t start = segment->start_ns / 1000000000LL;
        const int64_t end = segment->end_ns / 1000000000LL;

        /* Only what its writer has finished is ever a candidate. */
        if (!segment->finalized) {
            continue;
        }
        if (!aged_out(camera, segment, now)) {
            bool keep = true;

            /* Inside the age window, the retain mode decides: "all"
             * keeps everything, "motion" and "active_objects" keep a
             * segment only if that happened while it was recording. */
            if (store == NULL || strcmp(mode, "all") == 0 || end > now - settle ||
                start > end) {
                continue;
            }
            if (!knvr_store_segment_activity(store, camera->name, start - PREROLL_SECONDS,
                                             end + PREROLL_SECONDS,
                                             strcmp(mode, "active_objects") == 0, &keep)) {
                ok = false;
                break;
            }
            if (keep) {
                continue;
            }
        }
        if (!dry_run && !krtsp_segments_remove(directory, segment)) {
            if (errno != ENOENT) {
                fprintf(stderr, "kilix-nvr: cannot remove %s/%s: %s\n", directory,
                        segment->name, strerror(errno));
                ok = false;
            }
            continue;
        }
        if (result != NULL) {
            result->media_removed++;
            result->bytes_freed += segment->bytes;
        }
    }
    free(all);
    return ok;
}

/* ------------------------- segments under the cap ------------------------- */

typedef struct segment_inventory {
    knvr_camera *cameras;
    size_t camera_count;
    int64_t now;
    char (*directories)[KNVR_PATH_MAX];
    krtsp_segment *segments;
    size_t *owners;
    size_t count;
} segment_inventory;

static int by_start(const void *left, const void *right)
{
    const knvr_size_file *a = left, *b = right;

    if (a->at != b->at) return a->at < b->at ? -1 : 1;
    return strcmp(a->path, b->path);
}

/* Every finished segment of every camera with a policy that the age rule
 * does not already take.  Called under the store's lock. */
static bool inventory_list(void *context, knvr_size_file **out, size_t *count)
{
    segment_inventory *inventory = context;
    knvr_size_file *files = NULL;

    *out = NULL;
    *count = 0u;
    free(inventory->segments);
    free(inventory->owners);
    free(inventory->directories);
    inventory->segments = NULL;
    inventory->owners = NULL;
    inventory->count = 0u;
    inventory->directories = calloc(inventory->camera_count ? inventory->camera_count : 1u,
                                    sizeof(*inventory->directories));
    if (inventory->directories == NULL) return false;
    for (size_t c = 0u; c < inventory->camera_count; c++) {
        const knvr_camera *camera = &inventory->cameras[c];
        size_t found = 0u;
        krtsp_segment *all = knvr_clip_segments(camera->name, inventory->directories[c],
                                                sizeof(inventory->directories[c]), &found);
        if (all == NULL) {
            return false;
        }
        size_t room = inventory->count + found;
        krtsp_segment *segments = realloc(inventory->segments,
                                          (room ? room : 1u) * sizeof(*segments));
        size_t *owners = segments != NULL
                             ? realloc(inventory->owners, (room ? room : 1u) * sizeof(*owners))
                             : NULL;
        if (segments != NULL) inventory->segments = segments;
        if (owners != NULL) inventory->owners = owners;
        if (segments == NULL || owners == NULL) {
            free(all);
            return false;
        }
        for (size_t i = 0u; i < found; i++) {
            if (!all[i].finalized || aged_out(camera, &all[i], inventory->now)) {
                continue;
            }
            inventory->segments[inventory->count] = all[i];
            inventory->owners[inventory->count++] = c;
        }
        free(all);
    }
    files = calloc(inventory->count ? inventory->count : 1u, sizeof(*files));
    if (files == NULL) return false;
    for (size_t i = 0u; i < inventory->count; i++) {
        const krtsp_segment *segment = &inventory->segments[i];

        (void)snprintf(files[i].path, sizeof(files[i].path), "%s/%s",
                       inventory->directories[inventory->owners[i]], segment->name);
        files[i].at = (int64_t)segment->start;
        files[i].bytes = segment->bytes;
        files[i].tag = i;
    }
    qsort(files, inventory->count, sizeof(*files), by_start);
    *out = files;
    *count = inventory->count;
    return true;
}

static bool inventory_remove(void *context, const knvr_size_file *file)
{
    segment_inventory *inventory = context;

    if (file->tag >= inventory->count) {
        errno = EINVAL;
        return false;
    }
    return krtsp_segments_remove(inventory->directories[inventory->owners[file->tag]],
                                 &inventory->segments[file->tag]);
}

bool knvr_clip_segment_files(knvr_config *config, int64_t now, knvr_size_files *out)
{
    segment_inventory *inventory;

    if (config == NULL || out == NULL) return false;
    (void)memset(out, 0, sizeof(*out));
    inventory = calloc(1u, sizeof(*inventory));
    if (inventory == NULL) return false;
    if (!knvr_config_retention_cameras(config, &inventory->cameras,
                                       &inventory->camera_count)) {
        free(inventory);
        return false;
    }
    inventory->now = now;
    out->list = inventory_list;
    out->remove = inventory_remove;
    out->context = inventory;
    return true;
}

void knvr_clip_segment_files_free(knvr_size_files *files)
{
    segment_inventory *inventory = files != NULL ? files->context : NULL;

    if (inventory != NULL) {
        free(inventory->cameras);
        free(inventory->directories);
        free(inventory->segments);
        free(inventory->owners);
        free(inventory);
        files->context = NULL;
    }
}

bool knvr_clip_prune_segments_with_store(knvr_config *config, knvr_store *store,
                                         int64_t now, bool dry_run, knvr_prune_result *result)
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
        if (!sweep_camera(store, &cameras[i], now, dry_run, result)) {
            free(cameras);
            return false;
        }
    }
    free(cameras);
    return true;
}

bool knvr_clip_prune_segments(knvr_config *config, int64_t now, bool dry_run,
                              knvr_prune_result *result)
{
    knvr_store *store = NULL;
    if (config == NULL || !knvr_store_open(&store, NULL)) {
        return false;
    }
    bool ok = knvr_clip_prune_segments_with_store(config, store, now, dry_run, result);
    knvr_store_close(store);
    return ok;
}

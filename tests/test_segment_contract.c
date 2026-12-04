/*
 * The segment files and their index are a public contract.
 *
 * Programs outside this repository read segments/<camera>/ directly: the
 * names <session>-NNNNNN.mkv and the `done <n> <start-ns> <end-ns>` lines of
 * the hidden .<session>.kseg beside them (docs/segments.md).  Those bytes
 * are written by the vendored kilix-rtsp, so a change there would reach
 * them silently.  This test pins them exactly: the ffmpeg output pattern,
 * the session name, every line the writer appends, and what crash recovery
 * adds.  If it fails, the format changed - do not update the expectations
 * without versioning the format and the document.
 */

#include "kilix_rtsp.h"
/* The writer's half is internal to kilix-rtsp; the contract is about what
 * it writes, so the test drives it directly. */
#include "../third_party/kilix-rtsp/src/krtsp_segments_internal.h"

#include <errno.h>
#include <fcntl.h>
#include <regex.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#define CHECK(condition)                                                      \
    do {                                                                      \
        if (!(condition)) {                                                   \
            (void)fprintf(stderr, "%s:%d: check failed: %s\n",                \
                          __FILE__, __LINE__, #condition);                    \
            return false;                                                     \
        }                                                                     \
    } while (false)

#define NS 1000000000LL
/* 2026-12-02 10:15:00 UTC, plus fractions a real clock has. */
static const int64_t T0 = 1796206500LL * NS + 123456789LL;
static const char *DIR_PATH = "build/test-segment-contract";

static bool matches(const char *pattern, const char *text)
{
    regex_t re;
    bool ok;

    if (regcomp(&re, pattern, REG_EXTENDED | REG_NOSUB) != 0) {
        return false;
    }
    ok = regexec(&re, text, 0, NULL, 0) == 0;
    regfree(&re);
    return ok;
}

static bool slurp(const char *path, char *out, size_t size)
{
    FILE *file = fopen(path, "r");
    size_t used;

    if (file == NULL) {
        return false;
    }
    used = fread(out, 1u, size - 1u, file);
    out[used] = '\0';
    return fclose(file) == 0 && used < size - 1u;
}

static bool touch(const char *session, long number, int64_t mtime_ns)
{
    char path[256];
    int fd;

    (void)snprintf(path, sizeof(path), "%s/%s-%06ld.mkv", DIR_PATH, session, number);
    fd = open(path, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0600);
    if (fd < 0) {
        return false;
    }
    bool ok = write(fd, "x", 1) == 1;
    struct timespec times[2] = {{mtime_ns / NS, mtime_ns % NS}, {mtime_ns / NS, mtime_ns % NS}};
    ok = ok && futimens(fd, times) == 0;
    return close(fd) == 0 && ok;
}

static bool fresh_directory(void)
{
    char command[256];

    (void)snprintf(command, sizeof(command), "rm -rf '%s' && mkdir -p '%s'", DIR_PATH, DIR_PATH);
    return system(command) == 0;
}

/* The recorder hands ffmpeg's segment muxer <dir>/<session>-%06d.mkv. */
static bool test_ffmpeg_names_segments_by_session_and_number(void)
{
    krtsp_args_request request;
    char *argv[KRTSP_ARGV_MAX];
    char storage[KRTSP_ARGV_STORAGE_MAX];
    size_t count;

    (void)memset(&request, 0, sizeof(request));
    request.url = "rtsp://192.0.2.10/stream";
    request.roles = KRTSP_ROLE_RECORD;
    request.record_dir = "/tmp/segments/cam1";
    request.record_session = "20261202T101500Z-3fa2c901";
    request.segment_seconds = 60;
    count = krtsp_build_argv(&request, argv, KRTSP_ARGV_MAX, storage, sizeof(storage));
    CHECK(count > 0u);
    CHECK(strcmp(argv[count - 1u], "/tmp/segments/cam1/20261202T101500Z-3fa2c901-%06d.mkv") == 0);
    return true;
}

/* Name, header and every line of a session's life, byte for byte. */
static bool test_index_lines_are_pinned(void)
{
    krtsp_record_session session;
    char path[256], text[1024], expected[1024], session_name[64];
    struct stat info;
    long number = -1;

    CHECK(fresh_directory());
    krtsp_record_session_init(&session);
    CHECK(krtsp_record_session_begin_at(&session, DIR_PATH, T0));
    /* UTC second the session began, '-', eight lowercase hex digits. */
    CHECK(matches("^20261202T101500Z-[0-9a-f]{8}$", session.id));
    (void)snprintf(session_name, sizeof(session_name), "%s", session.id);
    (void)snprintf(path, sizeof(path), "%s/.%s.kseg", DIR_PATH, session_name);
    CHECK(stat(path, &info) == 0 && S_ISREG(info.st_mode));

    const int64_t open0 = T0 + 2 * NS + 1;
    const int64_t open1 = open0 + 58 * NS + 600000000LL;
    const int64_t last_write = open1 + 31 * NS + 250000000LL;
    CHECK(touch(session_name, 0, open0));
    krtsp_record_session_poll_at(&session, open0);
    CHECK(touch(session_name, 1, last_write));
    krtsp_record_session_poll_at(&session, open1);
    krtsp_record_session_end_at(&session, last_write + 5 * NS);

    (void)snprintf(path, sizeof(path), "%s/%s-000001.mkv", DIR_PATH, session_name);
    CHECK(krtsp_segment_name_parse(strrchr(path, '/') + 1, NULL, 0u, &number) && number == 1);
    CHECK(matches("/[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}-[0-9]{6}\\.mkv$", path));

    (void)snprintf(path, sizeof(path), "%s/.%s.kseg", DIR_PATH, session_name);
    CHECK(slurp(path, text, sizeof(text)));
    (void)snprintf(expected, sizeof(expected),
                   "kilix-segments 1 %s\n"
                   "open 0 %lld\n"
                   "done 0 %lld %lld\n"
                   "open 1 %lld\n"
                   "done 1 %lld %lld\n",
                   session_name, (long long)open0, (long long)open0, (long long)open1,
                   (long long)open1, (long long)open1, (long long)last_write);
    if (strcmp(text, expected) != 0) {
        (void)fprintf(stderr, "index was:\n%sexpected:\n%s", text, expected);
    }
    CHECK(strcmp(text, expected) == 0);

    /* Readers get the same nanoseconds back. */
    size_t count = 0u;
    krtsp_segment *all = krtsp_segments_list(DIR_PATH, &count);
    CHECK(all != NULL && count == 2u);
    CHECK(all[0].start_ns == open0 && all[0].end_ns == open1 && all[0].finalized);
    CHECK(all[1].start_ns == open1 && all[1].end_ns == last_write && all[1].finalized);
    free(all);
    return true;
}

/*
 * A writer that dies leaves `open` without `done`, maybe half a line; the
 * next session in the directory seals it: the torn line is ended where it
 * stands and a `done` from the file's last write follows.
 */
static bool test_crash_recovery_appends_done(void)
{
    krtsp_record_session dead, next;
    char path[256], text[1024], expected[1024], session_name[64];
    int fd;

    CHECK(fresh_directory());
    krtsp_record_session_init(&dead);
    CHECK(krtsp_record_session_begin_at(&dead, DIR_PATH, T0));
    (void)snprintf(session_name, sizeof(session_name), "%s", dead.id);
    const int64_t open0 = T0 + NS;
    const int64_t last_write = open0 + 17 * NS + 5;
    CHECK(touch(session_name, 0, last_write));
    krtsp_record_session_poll_at(&dead, open0);
    (void)snprintf(path, sizeof(path), "%s/.%s.kseg", DIR_PATH, session_name);
    fd = open(path, O_WRONLY | O_APPEND | O_CLOEXEC);
    CHECK(fd >= 0 && write(fd, "done 0 17", 9) == 9 && close(fd) == 0);
    /* The process is gone: its lease (and lock) with it. */
    CHECK(close(dead.lease) == 0 && close(dead.dir) == 0);

    krtsp_record_session_init(&next);
    CHECK(krtsp_record_session_begin_at(&next, DIR_PATH, T0 + 60 * NS));
    CHECK(strcmp(next.id, session_name) != 0);
    CHECK(slurp(path, text, sizeof(text)));
    (void)snprintf(expected, sizeof(expected),
                   "kilix-segments 1 %s\n"
                   "open 0 %lld\n"
                   "done 0 17\n"
                   "done 0 %lld %lld\n",
                   session_name, (long long)open0, (long long)open0, (long long)last_write);
    if (strcmp(text, expected) != 0) {
        (void)fprintf(stderr, "index was:\n%sexpected:\n%s", text, expected);
    }
    CHECK(strcmp(text, expected) == 0);
    krtsp_record_session_end_at(&next, T0 + 61 * NS);
    return true;
}

int main(void)
{
    struct {
        const char *name;
        bool (*run)(void);
    } tests[] = {
        {"ffmpeg names segments by session and number",
         test_ffmpeg_names_segments_by_session_and_number},
        {"index lines are pinned", test_index_lines_are_pinned},
        {"crash recovery appends done", test_crash_recovery_appends_done},
    };
    int failed = 0;

    for (size_t i = 0u; i < sizeof(tests) / sizeof(tests[0]); i++) {
        bool ok = tests[i].run();

        (void)printf("%s: %s\n", ok ? "ok" : "FAIL", tests[i].name);
        failed += ok ? 0 : 1;
    }
    return failed == 0 ? 0 : 1;
}

/*
 * The recorder's one-second activity pulses, as they reach the disk.
 *
 * One thread steps every camera.  A pulse committed on its own costs a
 * WAL sync, and a camera step that waits for one holds up every later
 * camera's motion, frame publication and detector submission behind
 * storage latency.  Completed seconds are staged during the pass and
 * committed together after it.  A wrapping VFS counts and delays syncs
 * so the test sees what the disk would.
 */
#include "../src/knvr_run.c"

#include <sqlite3.h>

#define CHECK(condition)                                                      \
    do {                                                                      \
        if (!(condition)) {                                                   \
            (void)fprintf(stderr, "%s:%d: check failed: %s\n",                \
                          __FILE__, __LINE__, #condition);                    \
            return false;                                                     \
        }                                                                     \
    } while (false)

#define CAMERAS 8
#define SYNC_DELAY_MS 20

static const char *STORE = "build/test-run-pulses.db";
static sqlite3_vfs counting;
static sqlite3_vfs *real_vfs;
static int syncs;
static int sync_delay_ms;
static struct {
    const sqlite3_io_methods *real;
    sqlite3_io_methods wrapped;
} tables[8];
static size_t table_count;

static int counted_sync(sqlite3_file *file, int flags);

static const sqlite3_io_methods *real_methods(const sqlite3_io_methods *wrapped)
{
    for (size_t i = 0u; i < table_count; i++) {
        if (&tables[i].wrapped == wrapped) {
            return tables[i].real;
        }
    }
    return NULL;
}

static int counted_sync(sqlite3_file *file, int flags)
{
    const sqlite3_io_methods *real = real_methods(file->pMethods);

    syncs++;
    if (sync_delay_ms > 0) {
        const struct timespec pause = {0, sync_delay_ms * 1000000L};
        (void)nanosleep(&pause, NULL);
    }
    return real->xSync(file, flags);
}

/* The real file is used as is; only its method table is swapped for a
 * copy whose xSync counts. */
static int counted_open(sqlite3_vfs *vfs, const char *name, sqlite3_file *file,
                        int flags, int *out_flags)
{
    int rc = real_vfs->xOpen(real_vfs, name, file, flags, out_flags);
    size_t i;

    (void)vfs;
    if (rc != SQLITE_OK || file->pMethods == NULL) {
        return rc;
    }
    for (i = 0u; i < table_count; i++) {
        if (tables[i].real == file->pMethods) {
            break;
        }
    }
    if (i == table_count) {
        if (table_count == sizeof(tables) / sizeof(tables[0])) {
            return rc;
        }
        tables[i].real = file->pMethods;
        tables[i].wrapped = *file->pMethods;
        tables[i].wrapped.xSync = counted_sync;
        table_count++;
    }
    file->pMethods = &tables[i].wrapped;
    return rc;
}

static bool install_counting_vfs(void)
{
    real_vfs = sqlite3_vfs_find(NULL);
    CHECK(real_vfs != NULL);
    counting = *real_vfs;
    counting.zName = "knvr-counting";
    counting.pNext = NULL;
    counting.xOpen = counted_open;
    return sqlite3_vfs_register(&counting, 1) == SQLITE_OK;
}

static int64_t elapsed_ms(int64_t since)
{
    return monotonic_ms() - since;
}

static bool motion_at(knvr_store *store, const char *camera, int64_t at,
                      float *motion)
{
    knvr_pulse pulse;

    CHECK(knvr_store_pulse_series(store, camera, at, at + 1, &pulse, 1u));
    *motion = pulse.motion;
    return true;
}

static bool test_completed_seconds_share_one_commit(void)
{
    static camera_run runs[CAMERAS];
    knvr_store *store = NULL;
    const int64_t second = 1760000000;
    int one_commit;
    int before;
    int64_t started;
    float motion = 0.0f;

    (void)remove(STORE);
    CHECK(knvr_store_open(&store, STORE));

    /* What one pulse committed on its own costs. */
    before = syncs;
    CHECK(knvr_store_pulse(store, "reference", second - 10, 0.0f, 0.0f));
    one_commit = syncs - before;
    CHECK(one_commit > 0);

    (void)memset(runs, 0, sizeof(runs));
    for (int i = 0; i < CAMERAS; i++) {
        (void)snprintf(runs[i].name, sizeof(runs[i].name), "cam%d", i + 1);
        write_pulse(&runs[i], store, second, 0.1f * (float)(i + 1), 0.0f, false);
    }

    /* Every camera turns over into the next second: no step waits for
     * the disk, however slow it is. */
    sync_delay_ms = SYNC_DELAY_MS;
    before = syncs;
    started = monotonic_ms();
    for (int i = 0; i < CAMERAS; i++) {
        write_pulse(&runs[i], store, second + 1, 0.0f, 0.0f, false);
    }
    CHECK(syncs == before);
    CHECK(elapsed_ms(started) < SYNC_DELAY_MS);

    /* Then the pass commits all of them together. */
    flush_pulses(runs, CAMERAS, store);
    CHECK(syncs - before == one_commit);
    for (int i = 0; i < CAMERAS; i++) {
        CHECK(motion_at(store, runs[i].name, second, &motion));
        CHECK(motion > 0.1f * (float)(i + 1) - 0.001f &&
              motion < 0.1f * (float)(i + 1) + 0.001f);
    }

    /* Nothing staged, nothing written. */
    before = syncs;
    flush_pulses(runs, CAMERAS, store);
    CHECK(syncs == before);

    /* A camera that completes two seconds before the pass ends loses
     * neither. */
    sync_delay_ms = 0;
    write_pulse(&runs[0], store, second + 1, 0.3f, 0.0f, false);
    write_pulse(&runs[0], store, second + 2, 0.4f, 0.0f, false);
    write_pulse(&runs[0], store, second + 3, 0.0f, 0.0f, false);
    flush_pulses(runs, CAMERAS, store);
    CHECK(motion_at(store, "cam1", second + 1, &motion));
    CHECK(motion > 0.299f && motion < 0.301f);
    CHECK(motion_at(store, "cam1", second + 2, &motion));
    CHECK(motion > 0.399f && motion < 0.401f);

    knvr_store_close(store);
    (void)remove(STORE);
    return true;
}

static bool test_a_batch_merges_with_what_is_stored(void)
{
    knvr_store *store = NULL;
    const knvr_pulse_row rows[] = {
        {"cam1", {1760000000, 0.2f, 0.0f}, false},
        {"cam2", {1760000000, 0.1f, 0.6f}, false},
        {"cam1", {1760000000, 0.5f, 0.1f}, false},
    };
    knvr_pulse pulse;

    (void)remove(STORE);
    CHECK(knvr_store_open(&store, STORE));
    CHECK(knvr_store_pulse(store, "cam2", 1760000000, 0.4f, 0.0f));
    CHECK(knvr_store_pulses(store, rows, 3u));
    CHECK(knvr_store_pulse_series(store, "cam1", 1760000000, 1760000001,
                                  &pulse, 1u));
    CHECK(pulse.motion > 0.499f && pulse.audio > 0.099f);
    CHECK(knvr_store_pulse_series(store, "cam2", 1760000000, 1760000001,
                                  &pulse, 1u));
    CHECK(pulse.motion > 0.399f && pulse.audio > 0.599f);
    CHECK(knvr_store_pulses(store, rows, 0u));
    CHECK(!knvr_store_pulses(store, NULL, 1u));
    CHECK(!knvr_store_pulses(NULL, rows, 1u));
    knvr_store_close(store);
    (void)remove(STORE);
    return true;
}

/*
 * Motion retention keeps a segment for movement inside the camera's regions,
 * not for any change of level: the region flag must survive the batch.
 */
static bool test_region_motion_survives_the_batch(void)
{
    static camera_run runs[2];
    knvr_store *store = NULL;
    const int64_t second = 1760000100;
    bool keep = false;

    (void)remove(STORE);
    CHECK(knvr_store_open(&store, STORE));
    (void)memset(runs, 0, sizeof(runs));
    (void)snprintf(runs[0].name, sizeof(runs[0].name), "inside");
    (void)snprintf(runs[1].name, sizeof(runs[1].name), "masked");
    /* Two frames in one second: the region seen on either one counts. */
    write_pulse(&runs[0], store, second, 0.2f, 0.0f, true);
    write_pulse(&runs[0], store, second, 0.1f, 0.0f, false);
    write_pulse(&runs[1], store, second, 0.3f, 0.0f, false);
    write_pulse(&runs[0], store, second + 1, 0.0f, 0.0f, false);
    write_pulse(&runs[1], store, second + 1, 0.0f, 0.0f, false);
    flush_pulses(runs, 2u, store);
    CHECK(knvr_store_segment_activity(store, "inside", second, second, false, &keep));
    CHECK(keep);
    CHECK(knvr_store_segment_activity(store, "masked", second, second, false, &keep));
    CHECK(!keep);
    knvr_store_close(store);
    (void)remove(STORE);
    return true;
}

int main(void)
{
    const struct {
        const char *name;
        bool (*function)(void);
    } tests[] = {
        {"completed seconds share one commit",
         test_completed_seconds_share_one_commit},
        {"a batch merges with what is stored",
         test_a_batch_merges_with_what_is_stored},
        {"region motion survives the batch",
         test_region_motion_survives_the_batch},
    };

    if (!install_counting_vfs()) {
        (void)fprintf(stderr, "cannot install the counting VFS\n");
        return 1;
    }
    for (size_t i = 0u; i < sizeof(tests) / sizeof(tests[0]); i++) {
        const bool ok = tests[i].function();

        (void)printf("%s %s\n", ok ? "ok" : "not ok", tests[i].name);
        if (!ok) {
            return 1;
        }
    }
    (void)printf("%zu tests passed\n", sizeof(tests) / sizeof(tests[0]));
    return 0;
}

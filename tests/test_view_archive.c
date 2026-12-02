#include "../src/knvr_view.c"
#include <assert.h>
#include <utime.h>

int main(void)
{
    char root[] = "/tmp/knvr-archive-XXXXXX";
    char chosen[KNVR_PATH_MAX];
    int64_t start;
    const time_t noon = 1704110400;
    const char *first = "segments/cam1/2024-01-01_12.00.00.mkv";
    const char *second = "segments/cam1/2024-01-01_12.01.00.mkv";
    view state = {0};
    knvr_event event = {.camera = "cam1", .started = noon + 45};

    assert(mkdtemp(root) && chdir(root) == 0);
    assert(setenv("KILIX_NVR_HOME", root, 1) == 0);
    assert(setenv("TZ", "UTC", 1) == 0);
    tzset();
    assert(mkdir("segments", 0700) == 0 && mkdir("segments/cam1", 0700) == 0);
    /* The shared archive lookup measures actual video coverage. */
    assert(system("ffmpeg -nostdin -v error -f lavfi -i color=size=16x16:rate=1:duration=60 "
                  "-c:v ffv1 -threads 1 clip.mkv") == 0);
    assert(link("clip.mkv", first) == 0 && link("clip.mkv", second) == 0);
    assert(segment_at("cam1", noon+45, chosen, sizeof(chosen), &start));
    assert(start == noon && strstr(chosen, first));
    assert(!segment_at("cam1", noon+180, chosen, sizeof(chosen), &start));
    assert(unlink(first) == 0 && unlink(second) == 0);
    assert(knvr_store_open(&state.store, ":memory:"));
    assert(knvr_store_event_open(state.store, "cam1", KNVR_TRIGGER_MOTION, event.started, &event.id));
    assert(knvr_store_add_media(state.store, event.id, "clip", "clip.mkv"));
    state.back.muted = true;
    replay_open(&state, &event);
    assert(strcmp(state.back.segment, "clip.mkv") == 0);
    replay_stop(&state.back);
    knvr_store_close(state.store);
    assert(unlink("clip.mkv") == 0 && rmdir("segments/cam1") == 0 && rmdir("segments") == 0);
    return 0;
}

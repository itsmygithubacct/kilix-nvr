#include <stdio.h>
static size_t byte_writes;
static inline int counted_putc(int c, FILE *stream)
{
    byte_writes++;
    return fputc(c, stream);
}
#define fputc counted_putc
#include "../src/knvr_view.c"
#undef fputc
#include <assert.h>
#include "knvr_png.h"
#include <utime.h>

static void check_replacement(knvr_store *store)
{
    feed at = {0};
    char name[128];
    krtsp_frame *producer = NULL;
    snprintf(at.name, sizeof(at.name), "cam1-%ld", (long)getpid());
    assert(knvr_run_ring_name(at.name, name, sizeof(name)));
    assert(krtsp_frame_init_shared(&producer, name, DECODE_W, DECODE_H, 2));
    assert(krtsp_frame_attach(&at.attached, name));
    at.frame = malloc(krtsp_frame_size(producer));
    assert(at.frame);
    memset(krtsp_frame_back(producer), 37, krtsp_frame_size(producer));
    krtsp_frame_publish(producer, NULL);
    assert(feed_step(&at, store) && at.frame[0] == 37);
    krtsp_frame_free(producer);
    assert(krtsp_frame_init_shared(&producer, name, DECODE_W, DECODE_H, 2));
    memset(krtsp_frame_back(producer), 83, krtsp_frame_size(producer));
    krtsp_frame_publish(producer, NULL);
    for (int i = 0; i < 40 && at.frame[0] != 83; i++) {
        memset(krtsp_frame_back(producer), 83, krtsp_frame_size(producer));
        krtsp_frame_publish(producer, NULL);
        (void)feed_step(&at, store);
        usleep(100000);
    }
    krtsp_frame_free(producer);
    assert(at.frame[0] == 83);
    feed_stop(&at);
}

static void check_file_end(knvr_store *store)
{
    view state = {.store = store};
    knvr_event event = {.started = 1704110400, .camera = "cam1"};
    struct utimbuf stamp = {event.started, event.started + 1};
    const char *path = "segments/cam1/2024-01-01_12.00.00.mkv";
    assert(system("ffmpeg -nostdin -loglevel error -f lavfi "
                  "-i color=size=160x90:rate=5:duration=1 -c:v ffv1 -threads 1 "
                  "-y segments/cam1/2024-01-01_12.00.00.mkv") == 0);
    assert(utime(path, &stamp) == 0);
    state.back.muted = true;
    replay_open(&state, &event);
    for (int i = 0; i < 100 && !state.back.ended; i++) {
        replay_step(&state.back);
        usleep(50000);
    }
    assert(state.back.seen == 5 && state.back.ended);
    replay_stop(&state.back);
    assert(unlink(path) == 0);
}


/* A variable-rate recording: seven frames, unevenly spaced. */
static const int64_t vfr_us[] = {0, 37000, 112000, 500000, 1533000, 2501000, 3200000};
enum { VFR_FRAMES = 7 };

/* Run the decoder (in real time) while the playback clock stands at
 * `now`, until the frame at `want` is on screen. */
static bool vfr_shows(view *state, int64_t now, int64_t want)
{
    for (int i = 0; i < 500; i++) {
        replay_advance(&state->back, now);
        if (state->back.media_us == want && state->back.land_us < 0 &&
            state->back.seen > 0) {
            return true;
        }
        usleep(10000);
    }
    fprintf(stderr, "vfr: wanted %lld, showing %lld\n", (long long)want,
            (long long)state->back.media_us);
    return false;
}

/* Hold the clock at `now` for a while: the picture must not move. */
static bool vfr_holds(view *state, int64_t now, int64_t still)
{
    for (int i = 0; i < 15; i++) {
        replay_advance(&state->back, now);
        if (state->back.media_us != still) {
            fprintf(stderr, "vfr: moved to %lld before its time\n",
                    (long long)state->back.media_us);
            return false;
        }
        usleep(10000);
    }
    return true;
}

static void vfr_paced(view *state, const knvr_event *event, bool fast)
{
    const int64_t origin = 1000000000000;   /* any clock reading */
    const int rate = fast ? 4 : 1;

    state->back.fast = fast;
    replay_open(state, event);
    assert(state->back.timed);
    assert(vfr_shows(state, origin, 0));
    for (int k = 1; k < VFR_FRAMES; k++) {
        const int64_t due = origin + vfr_us[k] / rate;

        assert(vfr_holds(state, due - 1000, vfr_us[k - 1]));
        assert(vfr_shows(state, due, vfr_us[k]));
    }
    replay_stop(&state->back);
    state->back.fast = false;
}

static void check_vfr_replay(knvr_store *store)
{
    view state = {.store = store};
    const int64_t start = 1704114000;            /* 2024-01-01 13:00:00 UTC */
    const char *path = "segments/cam1/2024-01-01_13.00.00.mkv";
    knvr_event event = {.started = start, .camera = "cam1"};
    knvr_detection mark = {.at = start + 1, .x = 40, .y = 40, .w = 80, .h = 80,
                           .score = .9};
    struct utimbuf stamp = {start, start + 4};
    int64_t id;

    assert(system("ffmpeg -nostdin -loglevel error -f lavfi "
                  "-i testsrc2=size=160x90:rate=10 -frames:v 7 -vf "
                  "\"settb=1/1000,setpts='eq(N,1)*37+eq(N,2)*112+eq(N,3)*500+"
                  "eq(N,4)*1533+eq(N,5)*2501+eq(N,6)*3200'\" "
                  "-fps_mode passthrough -c:v ffv1 -threads 1 -y "
                  "segments/cam1/2024-01-01_13.00.00.mkv") == 0);
    assert(utime(path, &stamp) == 0);
    assert(knvr_store_event_open(store, "cam1", KNVR_TRIGGER_MOTION, start, &id));
    mark.event = id;
    strcpy(mark.label, "person");
    assert(knvr_store_add_detection(store, &mark));
    state.back.muted = true;

    /* Paused, the right arrow visits every frame in order, each at its
     * own time, with the boxes for its second. */
    replay_open(&state, &event);
    assert(state.back.timed);
    state.back.paused = true;
    assert(vfr_shows(&state, 0, 0));
    for (int k = 1; k < VFR_FRAMES; k++) {
        assert(vfr_holds(&state, 0, vfr_us[k - 1]));
        replay_frame_step(&state, 1);
        assert(vfr_shows(&state, 0, vfr_us[k]));
        assert(state.back.at == start + vfr_us[k] / 1000000);
        assert(state.back.seen == (uint64_t)k + 1u);
        if (vfr_us[k] / 1000000 == 1) {
            assert(state.back.mark_count == 1u);
        }
    }
    /* And the left arrow goes back one frame at a time. */
    for (int k = VFR_FRAMES - 2; k >= 2; k--) {
        replay_frame_step(&state, -1);
        assert(vfr_shows(&state, 0, vfr_us[k]));
        assert(state.back.paused);
    }
    replay_stop(&state.back);

    /* Normal and fast play put each frame up when the clock reaches its
     * timestamp at one and four times real time - not at a guessed frame
     * rate, and not at whatever speed the decoder runs. */
    vfr_paced(&state, &event, false);
    vfr_paced(&state, &event, true);

    /* A seek goes exactly where it was asked, with no pre-roll: the
     * first frame at or after one second in. */
    replay_open(&state, &event);
    assert(vfr_shows(&state, 0, 0));
    replay_seek(&state, start + 1);
    assert(state.back.at == start + 1);
    assert(vfr_shows(&state, 0, vfr_us[4]));
    assert(state.back.at == start + 1);
    replay_stop(&state.back);
    assert(unlink(path) == 0);
}


static void check_attached_history(knvr_store *store)
{
    feed at = {0};
    strcpy(at.name, "cam1");
    at.showing_boxes = true;
    assert(knvr_ring_init(&at.motion_ring, HISTORY));
    assert(krtsp_frame_init(&at.attached, DECODE_W, DECODE_H));
    size_t size = krtsp_frame_size(at.attached);
    at.frame = malloc(size);
    assert(at.frame);
    memset(krtsp_frame_back(at.attached), 0, size);
    krtsp_frame_publish(at.attached, NULL);
    assert(feed_step(&at, store));
    at.second = time(NULL) - 1;
    assert(knvr_store_pulse(store, at.name, at.second, .75f, 0));
    knvr_detection box = {.at = at.second, .x = 40, .y = 40,
                          .w = 80, .h = 80, .score = .9};
    strcpy(box.label, "person");
    assert(knvr_store_event_open(store, at.name, KNVR_TRIGGER_MOTION, box.at, &box.event));
    assert(knvr_store_add_detection(store, &box));
    (void)feed_step(&at, store);
    assert(at.motion_ring.values[0] == .75f);
    memset(krtsp_frame_back(at.attached), 0, size);
    krtsp_frame_publish(at.attached, NULL);
    assert(feed_step(&at, store));
    const uint8_t *border = at.frame + 4 * (40 * DECODE_W + 40);
    assert(border[0] || border[1] || border[2]);
    feed_stop(&at);
}

static void check_compact_strip(void)
{
    sr_canvas frame;
    float samples[] = {1};
    knvr_strip strip = {.samples=samples, .count=1, .colour=0xfe1200,
                        .threshold=-1, .cursor=-1};
    assert(sr_canvas_init(&frame, 160, 20));
    knvr_strip_draw(&frame,&strip,0,0,160,20);
    assert(frame.px[10*160+2] != 0);
    sr_canvas_free(&frame);
}

static void check_sidebar(void)
{
    view state = {0};
    int64_t id;
    assert(knvr_store_open(&state.store, ":memory:"));
    for (int i=0; i<40; i++) {
        assert(knvr_store_event_open(state.store,"cam1",KNVR_TRIGGER_MOTION,100+i,&id));
        assert(knvr_store_event_close(state.store,id,100+i));
    }
    refresh_events(&state);
    state.event_picked=30;
    int64_t picked=state.events[30].id;
    assert(knvr_store_event_open(state.store,"cam1",KNVR_TRIGGER_MOTION,200,&id));
    state.events_read=0;
    refresh_events(&state);
    assert(state.events[state.event_picked].id==picked);
    sr_canvas frame;
    assert(sr_canvas_init(&frame, 300, 140));
    draw_events(&frame,&state,0,0,300,140);
    bool found=false;
    for(int y=0; y<140; y++) {
        if ((frame.px[300*y+1] & 0xffffffu)==PICKED) found=true;
    }
    assert(found);
    sr_canvas_free(&frame);
    knvr_store_close(state.store);
}

static void check_opening_frame(void)
{
    sr_canvas frame;
    view state={0};
    assert(sr_canvas_init(&frame,800,460));
    state.back.frame=malloc((size_t)DECODE_W*DECODE_H*4);
    assert(state.back.frame);
    memset(state.back.frame,0xff,(size_t)DECODE_W*DECODE_H*4);
    strcpy(state.back.segment,"clip.mkv");
    compose_replay(&frame,&state);
    assert((frame.px[100*800+100] & 0xffffffu) == PANEL);
    free(state.back.frame);
    sr_canvas_free(&frame);
}

static void check_civil_day(knvr_store *store)
{
    view state = {.store=store};
    assert(setenv("TZ","America/Los_Angeles",1)==0);
    tzset();
    int months[]={2,10}, days[]={8,1}, hours[]={23,25};
    for(int i=0;i<2;i++) {
        struct tm noon={.tm_year=126,.tm_mon=months[i],.tm_mday=days[i],.tm_hour=12,.tm_isdst=-1};
        knvr_event e={.camera="cam2",.started=mktime(&noon)};
        replay_open(&state,&e);
        time_t from=state.back.day_from;
        struct tm local;
        assert(localtime_r(&from,&local) && local.tm_mday==days[i] && local.tm_hour==0);
        assert(state.back.day_to-from==hours[i]*3600);
    }
    assert(setenv("TZ","UTC",1)==0);
    tzset();
}

static void check_last_annotation(knvr_store *store)
{
    int64_t event;
    assert(knvr_store_event_open(store,"cam2",KNVR_TRIGGER_MOTION,500,&event));
    knvr_detection mark = {.event=event,.w=5,.h=5,.score=.9};
    strcpy(mark.label,"person");
    for (int i=0; i<80; i++) {
        mark.at=500+i;
        mark.x=i;
        assert(knvr_store_add_detection(store,&mark));
    }
    view state={.store=store};
    knvr_event selected={.id=event,.started=579,.camera="cam2"};
    replay_open(&state,&selected);
    bool found=false;
    for(size_t i=0;i<state.back.mark_count;i++) {
        if (state.back.marks[i].x==79) found=true;
    }
    assert(found);
    replay_stop(&state.back);
}

static void check_small_boxes(void)
{
    for (int size=1; size<=2; size++) {
        for (int x=0; x<=5-size; x++) {
            for (int y=0; y<=5-size; y++) {
                uint8_t pixels[5*5*4]={0};
                knvr_png_draw_rect(pixels,5,5,x,y,size,size,2,0xffffff);
                for(int j=0;j<5;j++) for (int i=0;i<5;i++) {
                    bool inside=i>=x && i<x+size && j>=y && j<y+size;
                    assert((pixels[4*(j*5+i)]!=0)==inside);
                }
            }
        }
    }
}

static void check_ppm(void)
{
    sr_canvas frame;
    assert(sr_canvas_init(&frame,80,2));
    sr_clear(&frame,0x123456);
    assert(write_ppm("frame.ppm",&frame));
    FILE *file=fopen("frame.ppm","rb");
    const char *header="P6\n80 2\n255\n";
    assert(file);
    for (const char *p=header;*p;p++) assert(fgetc(file)==*p);
    for(int i=0;i<160;i++) {
        assert(fgetc(file)==0x12 && fgetc(file)==0x34 && fgetc(file)==0x56);
    }
    assert(fgetc(file)==EOF && !ferror(file));
    assert(fclose(file)==0 && unlink("frame.ppm")==0);
    assert(byte_writes <= (size_t)frame.h);
    sr_canvas_free(&frame);
}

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
    check_replacement(state.store);
    check_file_end(state.store);
    check_vfr_replay(state.store);
    check_attached_history(state.store);
    check_compact_strip();
    check_sidebar();
    check_opening_frame();
    check_civil_day(state.store);
    check_last_annotation(state.store);
    check_small_boxes();
    check_ppm();
    knvr_store_close(state.store);
    assert(unlink("clip.mkv") == 0 && rmdir("segments/cam1") == 0 && rmdir("segments") == 0);
    (void)unlink("state/ffmpeg.log");
    assert(rmdir("state") == 0 && chdir("/") == 0 && rmdir(root) == 0);
    return 0;
}

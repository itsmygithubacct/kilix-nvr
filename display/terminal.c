/* Small ABI for the display script. Terminal state and input parsing stay
 * in the same Kilix session library used by the native camera viewer. */
#include "kitty_terminal_session.h"
#include <poll.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

int display_start(void);
void display_stop(void);
void display_size(int *w, int *h);
int display_frame(const unsigned char *pixels, int w, int h);
int display_input(int *x, int *y, int *value);
int display_guide(const unsigned char *base, unsigned char *work, int w, int h,
                  int divider, int split, int old_pos, int pos, int radius);
int display_box(const unsigned char *base, unsigned char *work, int w, int h,
                const int *old_box, const int *box, int thickness);

static kittyts_session session;

/* The last frame put on screen, to find what the next one changes. */
static unsigned char *shown;
static int shown_w, shown_h;
static void forget_shown(void) { shown_w = shown_h = 0; }

/* The damage present takes at most 64 rects. */
enum { TILE = 64, MAX_RECTS = 64 };

int display_start(void)
{
    kittyts_options options;
    kittyts_session_init(&session);
    kittyts_options_init(&options);
    /* The wall occupies the pane, including on UHD and portrait monitors. */
    options.framebuffer.max_width = 8192;
    options.framebuffer.max_height = 8192;
    options.mouse_tracking = KITTYIN_MOUSE_TRACKING_DRAG;
    options.pixel_mouse = true;
    forget_shown();
    return kittyts_start(&session, STDIN_FILENO, STDOUT_FILENO, &options);
}
void display_stop(void) { kittyts_stop(&session); }
void display_size(int *w, int *h)
{
    if (kittyts_check_resize(&session, w, h)) forget_shown();
    *w = kittyts_width(&session);
    *h = kittyts_height(&session);
}
/*
 * Mirrors kittyfb_present_changes() in kitty-framebuffer (0.5.0); this
 * adapter can call that directly once the vendored copy includes it.
 *
 * The tiles of `next` that differ from `shown`, as rects: each 64-pixel
 * band's runs of changed tiles become one rect apiece.  When that is more
 * rects than a damage present takes, each band collapses to the span of
 * its changes, and then neighbouring bands merge until they fit.
 */
static size_t changed_tiles(
    const uint8_t *next,
    const uint8_t *before,
    int width,
    int height,
    kittyfb_rect *rects)
{
    const int tile = TILE;
    size_t count = 0u;
    bool spans = false;

    for (int y0 = 0; y0 < height; y0 += tile) {
        int y1 = y0 + tile < height ? y0 + tile : height;
        int run = -1;
        int first = -1;
        int last = -1;

        for (int x0 = 0; x0 <= width; x0 += tile) {
            bool changed = false;

            if (x0 < width) {
                int x1 = x0 + tile < width ? x0 + tile : width;
                size_t bytes = (size_t)(x1 - x0) * 4u;

                for (int y = y0; y < y1 && !changed; ++y) {
                    size_t at = ((size_t)y * (size_t)width + (size_t)x0) * 4u;
                    changed = memcmp(next + at, before + at, bytes) != 0;
                }
            }
            if (changed) {
                if (run < 0) {
                    run = x0;
                }
                if (first < 0) {
                    first = x0;
                }
                last = x0 + tile < width ? x0 + tile : width;
            } else if (run >= 0) {
                if (!spans && count == MAX_RECTS) {
                    spans = true;  /* too many runs: one span per band */
                    count = 0u;
                    y0 = -tile;    /* start again over every band */
                    break;
                }
                if (!spans) {
                    rects[count++] = (kittyfb_rect){
                        run, y0, x0 < width ? x0 : width, y1};
                }
                run = -1;
            }
        }
        if (y0 < 0) {
            continue;
        }
        if (spans && first >= 0) {
            if (count == MAX_RECTS) {
                /* Halve: merge each pair of neighbouring spans. */
                size_t merged = 0u;

                for (size_t i = 0u; i < count; i += 2u) {
                    kittyfb_rect a = rects[i];

                    if (i + 1u < count) {
                        kittyfb_rect b = rects[i + 1u];

                        a.x0 = a.x0 < b.x0 ? a.x0 : b.x0;
                        a.x1 = a.x1 > b.x1 ? a.x1 : b.x1;
                        a.y1 = b.y1;
                    }
                    rects[merged++] = a;
                }
                count = merged;
            }
            rects[count++] = (kittyfb_rect){first, y0, last, y1};
        }
    }
    return count;
}

/* Present a whole frame, sending only what changed since the last one:
 * nothing for an identical frame, patches through the session's damage
 * present (which itself falls back to a full frame when patching would not
 * pay), and a full frame the first time or after a resize. */
int display_frame(const unsigned char *pixels, int w, int h)
{
    static kittyfb_rect rects[MAX_RECTS];
    size_t bytes = (size_t)w * (size_t)h * 4u;
    int ok;

    if (shown != NULL && shown_w == w && shown_h == h) {
        size_t count = changed_tiles(pixels, shown, w, h, rects);
        if (count == 0) return 1;
        ok = kittyts_present_damage(&session, pixels, w, h, rects, count);
    } else {
        ok = kittyts_present(&session, pixels, w, h);
        if (shown_w * shown_h != w * h) {
            free(shown);
            shown = malloc(bytes);
            shown_w = shown_h = 0;
        }
    }
    if (ok && shown != NULL) {
        memcpy(shown, pixels, bytes);
        shown_w = w;
        shown_h = h;
    } else {
        forget_shown();
    }
    return ok;
}
/* Restore the previous guide and paint the new one. Both buffers contain a
 * complete RGBA frame so transports that need a full refresh still work. */
int display_guide(const unsigned char *base, unsigned char *work, int w, int h,
                  int divider, int split, int old_pos, int pos, int radius)
{
    kittyfb_rect patches[2];
    size_t count = 0;
    for (int pass = 0; pass < 2; ++pass) {
        int at = pass == 0 ? old_pos : pos;
        if (at < 0) continue;
        kittyfb_rect rect = divider == 0
            ? (kittyfb_rect){at-radius, 0, at+radius+1, h}
            : (kittyfb_rect){split, at-radius, w, at+radius+1};
        if (rect.x0 < 0) rect.x0 = 0;
        if (rect.y0 < 0) rect.y0 = 0;
        if (rect.x1 > w) rect.x1 = w;
        if (rect.y1 > h) rect.y1 = h;
        if (rect.x1 <= rect.x0 || rect.y1 <= rect.y0) continue;
        patches[count++] = rect;
        for (int y = rect.y0; y < rect.y1; ++y) {
            size_t offset = ((size_t)y * (size_t)w + (size_t)rect.x0) * 4u;
            unsigned char *dst = work + offset;
            if (pass == 0) {
                memcpy(dst, base + offset, (size_t)(rect.x1-rect.x0) * 4u);
            } else {
                for (int x = rect.x0; x < rect.x1; ++x, dst += 4) {
                    dst[0] = 0x8f; dst[1] = 0xe3; dst[2] = 0xbc; dst[3] = 255;
                }
            }
        }
    }
    forget_shown();
    return kittyts_present_damage(&session, work, w, h, patches, count);
}

/* The four edge strips of box {x0, y0, x1, y1} (any corner order), each
 * `t` thick and clipped to the frame; returns how many are non-empty. */
static size_t box_edges(const int *box, int t, int w, int h, kittyfb_rect *out)
{
    int x0 = box[0] < box[2] ? box[0] : box[2];
    int x1 = box[0] < box[2] ? box[2] : box[0];
    int y0 = box[1] < box[3] ? box[1] : box[3];
    int y1 = box[1] < box[3] ? box[3] : box[1];
    kittyfb_rect edges[4] = {
        {x0, y0, x1 + 1, y0 + t}, {x0, y1 - t + 1, x1 + 1, y1 + 1},
        {x0, y0, x0 + t, y1 + 1}, {x1 - t + 1, y0, x1 + 1, y1 + 1},
    };
    size_t count = 0;

    for (int i = 0; i < 4; ++i) {
        kittyfb_rect r = edges[i];
        if (r.x0 < 0) r.x0 = 0;
        if (r.y0 < 0) r.y0 = 0;
        if (r.x1 > w) r.x1 = w;
        if (r.y1 > h) r.y1 = h;
        if (r.x1 > r.x0 && r.y1 > r.y0) out[count++] = r;
    }
    return count;
}

/* A box being dragged: restore the previous box's edges from `base` and
 * paint the new one's, presenting only those strips.  The cost follows the
 * box's perimeter, not the frame, so a drag keeps up with the pointer. */
int display_box(const unsigned char *base, unsigned char *work, int w, int h,
                const int *old_box, const int *box, int thickness)
{
    kittyfb_rect patches[8];
    size_t count = 0;

    if (old_box != NULL) {
        size_t n = box_edges(old_box, thickness, w, h, patches);
        for (size_t i = 0; i < n; ++i) {
            for (int y = patches[i].y0; y < patches[i].y1; ++y) {
                size_t offset = ((size_t)y * (size_t)w + (size_t)patches[i].x0) * 4u;
                memcpy(work + offset, base + offset,
                       (size_t)(patches[i].x1 - patches[i].x0) * 4u);
            }
        }
        count = n;
    }
    if (box != NULL) {
        size_t n = box_edges(box, thickness, w, h, patches + count);
        for (size_t i = count; i < count + n; ++i) {
            for (int y = patches[i].y0; y < patches[i].y1; ++y) {
                unsigned char *dst = work + ((size_t)y * (size_t)w + (size_t)patches[i].x0) * 4u;
                for (int x = patches[i].x0; x < patches[i].x1; ++x, dst += 4) {
                    dst[0] = 0xff; dst[1] = 0xd1; dst[2] = 0x66; dst[3] = 255;
                }
            }
        }
        count += n;
    }
    if (count == 0) return 1;
    forget_shown();
    return kittyts_present_damage(&session, work, w, h, patches, count);
}

/* 1 = click, 2 = scroll, 3 = key, 4 = context menu, 5 = drag, 6 = release. */
int display_input(int *x, int *y, int *value)
{
    struct pollfd fd = {STDIN_FILENO, POLLIN, 0};
    kittyin_event event;
    if (poll(&fd, 1, 0) > 0) kittyts_read_input(&session);
    while (kittyts_next_event(&session, &event)) {
        if (event.kind == KITTYIN_EVENT_MOUSE) {
            kittyin_mouse_event m = event.data.mouse;
            *x = m.x - kittyts_origin_x(&session);
            *y = m.y - kittyts_origin_y(&session);
            if (m.action == KITTYIN_MOUSE_MOVE && m.button == 1) return 5;
            if (m.action == KITTYIN_MOUSE_RELEASE) return 6;
            if (m.wheel_y) { *value = m.wheel_y; return 2; }
            if (m.action == KITTYIN_MOUSE_PRESS && m.button == 3) return 4;
            if (m.action == KITTYIN_MOUSE_PRESS && m.button == 1) return 1;
        }
        if (event.kind == KITTYIN_EVENT_KEY &&
            event.data.key.action != KITTYKB_ACTION_RELEASE) {
            *value = (int)event.data.key.key;
            if (*value == KITTYKB_KEY_ESCAPE) *value = 27;
            if (*value == KITTYKB_KEY_DOWN) *value = 'j';
            if (*value == KITTYKB_KEY_UP) *value = 'k';
            return 3;
        }
    }
    return 0;
}

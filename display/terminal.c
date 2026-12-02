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
    return kittyts_start(&session, STDIN_FILENO, STDOUT_FILENO, &options);
}
void display_stop(void) { kittyts_stop(&session); }
void display_size(int *w, int *h)
{
    kittyts_check_resize(&session, w, h);
    *w = kittyts_width(&session);
    *h = kittyts_height(&session);
}
/* Present a whole frame; kitty-framebuffer compares it with the last one and
 * sends nothing, only the changed tiles, or a full frame, as it pays. */
int display_frame(const unsigned char *pixels, int w, int h)
{
    return session.framebuffer_active &&
           kittyfb_present_changes(&session.framebuffer, pixels, w, h);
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
            if (*value == KITTYKB_KEY_ENTER) *value = 13;
            if (*value == KITTYKB_KEY_TAB) *value = 9;
            if (*value == KITTYKB_KEY_ESCAPE) *value = 27;
            if (*value == KITTYKB_KEY_DOWN) *value = 'j';
            if (*value == KITTYKB_KEY_UP) *value = 'k';
            return 3;
        }
    }
    return 0;
}

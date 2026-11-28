/* Small ABI for the display script. Terminal state and input parsing stay
 * in the same Kilix session library used by the native camera viewer. */
#include "kitty_terminal_session.h"
#include <poll.h>
#include <unistd.h>

int display_start(void);
void display_stop(void);
void display_size(int *w, int *h);
int display_frame(const unsigned char *pixels, int w, int h);
int display_input(int *x, int *y, int *value);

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
int display_frame(const unsigned char *pixels, int w, int h)
{
    return kittyts_present(&session, pixels, w, h);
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

#include "knvr_clip.h"
#include "knvr_watch.h"
#include "kilix_rtsp.h"
#include "kitty_input.h"
#include "knvr_run.h"
#include "knvr_service.h"
#include "knvr_view.h"

/* Require linkable symbols without invoking a recorder or service. */
auto *volatile clip_ready = knvr_clip_ready;
auto *volatile run_init = knvr_run_options_init;
auto *volatile view_init = knvr_view_options_init;
auto *volatile service = knvr_service;
static krtsp_pixfmt requested_format = KRTSP_PIXFMT_RGBA;

extern "C" bool __wrap_krtsp_source_start(krtsp_source **, const char *,
                                         const krtsp_source_options *options)
{
    requested_format = options->pixfmt;
    return false;
}

int main()
{
    knvr_watch_options options;
    knvr_watch_options_init(&options);
    options.motion = false;
    knvr_watch *watch = nullptr;
    if (knvr_watch_start(&watch, "fixture", &options) || requested_format != KRTSP_PIXFMT_BGRA)
        return 1;

    kittyin_input parser;
    kittyin_input_init(&parser);
    if (kittyin_input_keyboard(&parser) != &parser.keyboard_storage) return 1;
    kittykb_input external;
    kittykb_input_init(&external);
    kittyin_input_bind_keyboard(&parser, &external);
    if (kittyin_input_keyboard(&parser) != &external) return 1;
    kittyin_input_bind_keyboard(&parser, nullptr);
    return !(clip_ready && run_init && view_init && service &&
             kittyin_input_keyboard(&parser) == &parser.keyboard_storage);
}

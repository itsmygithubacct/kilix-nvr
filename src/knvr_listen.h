#ifndef KNVR_LISTEN_H
#define KNVR_LISTEN_H

#include "kilix_rtsp.h"
#include "kilix_sound_detect.h"

#include <stdbool.h>
#include <stddef.h>

/*
 * A camera's audio listener.  The sound provider runs its own FFmpeg on the
 * stream, and FFmpeg's RTSPS does not check certificates, so a checked
 * rtsps:// camera is given to it as the rtsp:// URL of a TLS relay that
 * kilix-rtsp has verified.  *relay is owned until knvr_listener_close();
 * `error` names the refusal, never the URL.
 */
bool knvr_listener_open(ksd_listener **listener, krtsp_tls_relay **relay,
                        const char *url, const ksd_options *options,
                        char *error, size_t capacity);
void knvr_listener_close(ksd_listener *listener, krtsp_tls_relay *relay);

#endif

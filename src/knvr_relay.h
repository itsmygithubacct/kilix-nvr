#ifndef KNVR_RELAY_H
#define KNVR_RELAY_H

#include "kilix_rtsp.h"
#include <stdbool.h>
#include <stdint.h>
#include <sys/types.h>

typedef struct knvr_relay {
    int fd;
    pid_t pid;
    bool birdseye;
    char base[256];
} knvr_relay;

bool knvr_relay_open(knvr_relay *relay, const char *settings);
bool knvr_relay_path(knvr_relay *relay, const char *path, const char *source);
bool knvr_relay_ready(knvr_relay *relay);
bool knvr_relay_alive(knvr_relay *relay);
void knvr_relay_close(knvr_relay *relay);
void knvr_relay_frame(knvr_relay *relay, const char *name, const uint8_t *bgra,
                      int width, int height);

#endif

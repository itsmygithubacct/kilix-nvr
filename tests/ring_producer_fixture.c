/*
 * A stand-in recorder for one camera: its public ring, published the way
 * the recorder publishes - a frame every 50 ms, copied only while a reader
 * is attached - until stdin closes or SIGTERM arrives.
 *
 *     ring-producer CAMERA BYTE
 *
 * Every pixel byte is BYTE.  "ready" on stdout once the ring exists.
 */
#include "knvr_run.h"

#include "kilix_rtsp.h"

#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static volatile sig_atomic_t stopping;

static void stop(int signal_number)
{
    (void)signal_number;
    stopping = 1;
}

int main(int argc, char **argv)
{
    char name[KRTSP_FRAME_NAME_MAX];
    krtsp_frame *ring = NULL;
    static unsigned char frame[640 * 360 * 4];

    if (argc != 3 || !knvr_run_ring_name(argv[1], name, sizeof(name)) ||
        !krtsp_frame_init_shared(&ring, name, 640, 360, 4)) {
        (void)fprintf(stderr, "ring-producer: cannot create the ring\n");
        return 1;
    }
    (void)memset(frame, (int)strtol(argv[2], NULL, 0), sizeof(frame));
    (void)signal(SIGTERM, stop);
    (void)puts("ready");
    (void)fflush(stdout);
    while (!stopping) {
        struct pollfd input = {STDIN_FILENO, POLLIN, 0};
        char byte;

        (void)knvr_run_publish_frame(ring, frame);
        if (poll(&input, 1, 50) > 0 && read(STDIN_FILENO, &byte, 1) <= 0) {
            break;
        }
    }
    krtsp_frame_free(ring);
    return 0;
}

/* The local recorder's published frames, for the camera wall.  A Kilix
 * tile on the recorder's machine reads the frame the recorder already
 * decoded, through one attachment per camera, instead of starting a
 * decoder and a camera session for every picture.  The attachment is also
 * what makes the recorder copy frames into the ring at all. */
#include "knvr_run.h"
#include "kilix_rtsp.h"
#include <stdint.h>
#include <string.h>

void *frames_open(const char *camera);
void frames_close(void *ring);
int frames_read(void *ring, unsigned char *out, size_t size,
                unsigned long long *sequence);

/* Attach to `camera`'s ring; NULL when no live recorder publishes it. */
void *frames_open(const char *camera)
{
    char name[KRTSP_FRAME_NAME_MAX];
    krtsp_frame *ring = NULL;

    if (camera == NULL || !knvr_run_ring_name(camera, name, sizeof(name)) ||
        !krtsp_frame_attach(&ring, name)) {
        return NULL;
    }
    return ring;
}

void frames_close(void *ring) { krtsp_frame_free(ring); }

/* Copy the newest frame (BGRA) into `out`, which must be exactly the
 * ring's frame size.  Returns its age in milliseconds, or -1 when there is
 * none yet or the size differs. */
int frames_read(void *ring, unsigned char *out, size_t size,
                unsigned long long *sequence)
{
    uint64_t counter = 0u;
    int age_ms = -1;
    const uint8_t *pixels;

    if (ring == NULL || out == NULL || krtsp_frame_size(ring) != size) {
        return -1;
    }
    pixels = krtsp_frame_borrow(ring, &counter, &age_ms);
    if (pixels == NULL) {
        return -1;
    }
    (void)memcpy(out, pixels, size);
    krtsp_frame_release(ring);
    if (sequence != NULL) {
        *sequence = (unsigned long long)counter;
    }
    return age_ms < 0 ? 0 : age_ms;
}

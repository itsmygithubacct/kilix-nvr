#ifndef KNVR_MOTION_INPUT_H
#define KNVR_MOTION_INPUT_H

#include "kilix_motion_detect.h"
#include <stdint.h>
#include <stddef.h>
#include <string.h>

/* On success the caller owns both buffers. On failure returns a diagnostic. */
const char *knvr_motion_mask_load(kmd_detector *detector, const char *path,
                                  int width, int height, uint8_t **visible,
                                  uint8_t **scratch);

/* The detector averages source pixels before applying its scaled mask.
 * A cell straddling a painted edge stays active for its visible pixels.
 * Pin excluded samples before averaging too, without altering the shared
 * frame used for viewing, recording and object detection. */
static inline const uint8_t *knvr_motion_input(const uint8_t *frame,
                                               const uint8_t *visible,
                                               uint8_t *scratch, size_t pixels)
{
    if (!visible) return frame;
    for (size_t i = 0; i < pixels; i++) {
        if (visible[i]) memcpy(scratch + i * 4, frame + i * 4, 4);
        else memset(scratch + i * 4, 0, 4);
    }
    return scratch;
}

#endif

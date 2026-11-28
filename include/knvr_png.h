#ifndef KNVR_PNG_H
#define KNVR_PNG_H

/*
 * A minimal PNG writer for snapshots: 8-bit RGB, one zlib stream, no
 * filtering.  The recorder already links zlib, and a snapshot that opens
 * in any image viewer or browser is worth more than a smaller file.
 */

#include <stdbool.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Write a BGRA frame as an RGB PNG, atomically (temp file and rename). */
bool knvr_png_write_bgra(const char *path, const uint8_t *bgra, int width,
                         int height);

/* Draw a rectangle outline `thickness` pixels wide into a BGRA frame,
 * clipped to the frame. */
void knvr_png_draw_rect(uint8_t *bgra, int width, int height, int x, int y,
                        int w, int h, int thickness, uint32_t rgb);

#ifdef __cplusplus
}
#endif

#endif /* KNVR_PNG_H */

/* Snapshot PNGs.  See knvr_png.h. */

#include "knvr_png.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <zlib.h>

static void put32(uint8_t *out, uint32_t value)
{
    out[0] = (uint8_t)(value >> 24);
    out[1] = (uint8_t)(value >> 16);
    out[2] = (uint8_t)(value >> 8);
    out[3] = (uint8_t)value;
}

static bool chunk(FILE *file, const char *type, const uint8_t *data,
                  uint32_t length)
{
    uint8_t header[8];
    uint8_t trailer[4];
    uLong crc = crc32(0L, Z_NULL, 0);

    put32(header, length);
    memcpy(header + 4, type, 4u);
    crc = crc32(crc, (const Bytef *)type, 4u);
    if (length > 0u) {
        crc = crc32(crc, data, length);
    }
    put32(trailer, (uint32_t)crc);
    return fwrite(header, 1u, 8u, file) == 8u &&
           (length == 0u || fwrite(data, 1u, length, file) == length) &&
           fwrite(trailer, 1u, 4u, file) == 4u;
}

bool knvr_png_write_bgra(const char *path, const uint8_t *bgra, int width,
                         int height)
{
    static const uint8_t signature[8] = {137, 80, 78, 71, 13, 10, 26, 10};
    const size_t row = (size_t)width * 3u + 1u;
    size_t raw_size;
    uint8_t *raw;
    uLongf packed_size;
    uint8_t *packed;
    uint8_t ihdr[13];
    char temporary[4200];
    FILE *file;
    bool ok;

    if (path == NULL || bgra == NULL || width <= 0 || height <= 0 ||
        width > 16384 || height > 16384) {
        return false;
    }
    if (snprintf(temporary, sizeof(temporary), "%s.tmp", path) >=
        (int)sizeof(temporary)) {
        return false;
    }
    raw_size = row * (size_t)height;
    raw = malloc(raw_size);
    packed_size = compressBound((uLong)raw_size);
    packed = malloc(packed_size);
    if (raw == NULL || packed == NULL) {
        free(raw);
        free(packed);
        return false;
    }
    for (int y = 0; y < height; y++) {
        uint8_t *out = raw + (size_t)y * row;
        const uint8_t *in = bgra + (size_t)y * (size_t)width * 4u;

        out[0] = 0u;   /* filter: none */
        for (int x = 0; x < width; x++) {
            out[1 + x * 3] = in[x * 4 + 2];
            out[2 + x * 3] = in[x * 4 + 1];
            out[3 + x * 3] = in[x * 4 + 0];
        }
    }
    if (compress2(packed, &packed_size, raw, (uLong)raw_size, 6) != Z_OK) {
        free(raw);
        free(packed);
        return false;
    }
    free(raw);
    put32(ihdr, (uint32_t)width);
    put32(ihdr + 4, (uint32_t)height);
    ihdr[8] = 8u;    /* bit depth */
    ihdr[9] = 2u;    /* truecolour */
    ihdr[10] = 0u;
    ihdr[11] = 0u;
    ihdr[12] = 0u;
    /* A recorder subprocess can start while the snapshot is being saved. */
    file = fopen(temporary, "wbe");
    if (file == NULL) {
        free(packed);
        return false;
    }
    ok = fwrite(signature, 1u, sizeof(signature), file) == sizeof(signature) &&
         chunk(file, "IHDR", ihdr, sizeof(ihdr)) &&
         chunk(file, "IDAT", packed, (uint32_t)packed_size) &&
         chunk(file, "IEND", NULL, 0u);
    free(packed);
    if (fclose(file) != 0) {
        ok = false;
    }
    if (!ok || rename(temporary, path) != 0) {
        (void)remove(temporary);
        return false;
    }
    return true;
}

static void fill(uint8_t *bgra, int width, int height, int64_t x0, int64_t y0,
                 int64_t x1, int64_t y1, uint32_t rgb)
{
    if (x0 < 0) { x0 = 0; }
    if (y0 < 0) { y0 = 0; }
    if (x1 > width) { x1 = width; }
    if (y1 > height) { y1 = height; }
    for (int64_t y = y0; y < y1; y++) {
        for (int64_t x = x0; x < x1; x++) {
            uint8_t *pixel = bgra + ((size_t)y * (size_t)width + (size_t)x) * 4u;

            pixel[0] = (uint8_t)rgb;
            pixel[1] = (uint8_t)(rgb >> 8);
            pixel[2] = (uint8_t)(rgb >> 16);
            pixel[3] = 255u;
        }
    }
}

void knvr_png_draw_rect(uint8_t *bgra, int width, int height, int x, int y,
                        int w, int h, int thickness, uint32_t rgb)
{
    if (bgra == NULL || w <= 0 || h <= 0 || thickness <= 0) {
        return;
    }
    const int64_t right = (int64_t)x + w;
    const int64_t bottom = (int64_t)y + h;
    if (thickness >= w || thickness >= h) {
        fill(bgra, width, height, x, y, right, bottom, rgb);
        return;
    }
    fill(bgra, width, height, x, y, right, (int64_t)y + thickness, rgb);
    fill(bgra, width, height, x, bottom - thickness, right, bottom, rgb);
    fill(bgra, width, height, x, y, (int64_t)x + thickness, bottom, rgb);
    fill(bgra, width, height, right - thickness, y, right, bottom, rgb);
}

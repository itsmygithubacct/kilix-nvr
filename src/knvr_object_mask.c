/*
 * Per-class object masks, each a kilix-mask file read as a zone map whose
 * painted cells are where that class does not count.
 * include/knvr_object_mask.h says why they are not the motion mask.
 */

#include "knvr_object_mask.h"

#include "kilix_object_detect.h"
#include "knvr_zone.h"

#include <dirent.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef struct object_mask {
    char label[64];
    knvr_zones *zones;
} object_mask;

struct knvr_object_masks {
    object_mask list[KNVR_OBJECT_MASK_MAX];
    size_t count;
};

static bool label_is_known(const char *label)
{
    return label != NULL && label[0] != '\0' && strchr(label, '/') == NULL &&
           (strcmp(label, KNVR_OBJECT_MASK_ALL) == 0 || kod_class_from_name(label) >= 0);
}

bool knvr_object_mask_path(char *out, size_t size, const char *directory,
                           const char *camera, const char *label)
{
    if (out == NULL || directory == NULL || camera == NULL || camera[0] == '\0' ||
        strchr(camera, '/') != NULL || strchr(camera, '@') != NULL ||
        !label_is_known(label)) {
        return false;
    }
    const int written = snprintf(out, size, "%s/%s@%s.png", directory, camera, label);
    return written > 0 && (size_t)written < size;
}

bool knvr_object_masks_load(knvr_object_masks **out, const char *directory,
                            const char *camera, int frame_width,
                            int frame_height, char *problem, size_t size)
{
    knvr_object_masks *masks;
    DIR *folder;
    struct dirent *entry;
    const size_t prefix = camera != NULL ? strlen(camera) : 0u;

    if (problem != NULL && size > 0u) {
        problem[0] = '\0';
    }
    if (out == NULL || directory == NULL || camera == NULL || prefix == 0u) {
        return false;
    }
    *out = NULL;
    masks = calloc(1u, sizeof(*masks));
    if (masks == NULL) {
        return false;
    }
    folder = opendir(directory);
    while (folder != NULL && (entry = readdir(folder)) != NULL &&
           masks->count < KNVR_OBJECT_MASK_MAX) {
        const char *name = entry->d_name;
        const size_t length = strlen(name);
        char label[64];
        char path[4096];

        /* <camera>@<label>.png */
        if (length <= prefix + 5u || strncmp(name, camera, prefix) != 0 ||
            name[prefix] != '@' || strcmp(name + length - 4u, ".png") != 0 ||
            length - prefix - 5u >= sizeof(label)) {
            continue;
        }
        (void)memcpy(label, name + prefix + 1u, length - prefix - 5u);
        label[length - prefix - 5u] = '\0';
        if (!knvr_object_mask_path(path, sizeof(path), directory, camera, label)) {
            continue;
        }
        object_mask *mask = &masks->list[masks->count];
        if (!knvr_zones_load(&mask->zones, path, frame_width, frame_height)) {
            if (problem != NULL && size > 0u) {
                (void)snprintf(problem, size, "cannot read the %s object mask", label);
            }
            continue;
        }
        (void)snprintf(mask->label, sizeof(mask->label), "%s", label);
        masks->count++;
    }
    if (folder != NULL) {
        (void)closedir(folder);
    }
    *out = masks;
    return true;
}

void knvr_object_masks_free(knvr_object_masks *masks)
{
    if (masks == NULL) {
        return;
    }
    for (size_t i = 0u; i < masks->count; i++) {
        knvr_zones_free(masks->list[i].zones);
    }
    free(masks);
}

size_t knvr_object_masks_count(const knvr_object_masks *masks)
{
    return masks != NULL ? masks->count : 0u;
}

const char *knvr_object_masks_label(const knvr_object_masks *masks, size_t index)
{
    return masks != NULL && index < masks->count ? masks->list[index].label : NULL;
}

bool knvr_object_masks_hide(const knvr_object_masks *masks, const char *label,
                            int x, int y, int w, int h)
{
    if (masks == NULL || label == NULL) {
        return false;
    }
    const int ground_x = x + w / 2;
    const int ground_y = y + (h > 0 ? h - 1 : 0);
    for (size_t i = 0u; i < masks->count; i++) {
        const object_mask *mask = &masks->list[i];

        if ((strcmp(mask->label, label) == 0 ||
             strcmp(mask->label, KNVR_OBJECT_MASK_ALL) == 0) &&
            knvr_zones_at_point(mask->zones, ground_x, ground_y) != 0u) {
            return true;
        }
    }
    return false;
}

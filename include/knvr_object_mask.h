#ifndef KNVR_OBJECT_MASK_H
#define KNVR_OBJECT_MASK_H

/*
 * Object masks: where a class of object is ignored.
 *
 * Separate from the motion mask on purpose.  The motion mask says which
 * pixels may not start or extend an event - a swaying hedge, a clock on a
 * wall.  An object mask says where a detection of one class does not
 * count: the parked car across the road that the model calls a car every
 * frame, the poster of a person in a shop window.  Masking those pixels
 * for motion as well would blind the camera to a real person walking past
 * the poster.  Frigate calls these object filter masks.
 *
 * One kilix-mask file per class, so each class's mask is painted and
 * cleared independently and the regions of two classes may overlap:
 * <masks>/<camera>@<label>.png, where label is a detector class or "all"
 * for every class.  A detection is dropped when the middle of its box's
 * bottom edge - where it touches the ground, the point zones use too -
 * falls on a painted cell of its class's mask or of the "all" mask.
 */

#include <stdbool.h>
#include <stddef.h>

#ifdef __cplusplus
extern "C" {
#endif

#define KNVR_OBJECT_MASK_MAX 32
#define KNVR_OBJECT_MASK_ALL "all"

typedef struct knvr_object_masks knvr_object_masks;

/* The file for one camera's mask of one label ("all" included).  False
 * when the label is not a detector class or the path does not fit. */
bool knvr_object_mask_path(char *out, size_t size, const char *directory,
                           const char *camera, const char *label);

/*
 * Every object mask `directory` holds for `camera`, reconciled to boxes
 * arriving in a frame_width x frame_height frame.  A camera with none
 * gets an empty set, not a failure; an unreadable file is skipped and
 * named through `problem` (may be NULL) so the caller can say so.
 */
bool knvr_object_masks_load(knvr_object_masks **masks, const char *directory,
                            const char *camera, int frame_width,
                            int frame_height, char *problem, size_t size);
void knvr_object_masks_free(knvr_object_masks *masks);

size_t knvr_object_masks_count(const knvr_object_masks *masks);
/* The label of the index'th mask, or NULL. */
const char *knvr_object_masks_label(const knvr_object_masks *masks, size_t index);

/* True when a `label` box at x,y w x h (frame pixels) is masked out. */
bool knvr_object_masks_hide(const knvr_object_masks *masks, const char *label,
                            int x, int y, int w, int h);

#ifdef __cplusplus
}
#endif

#endif /* KNVR_OBJECT_MASK_H */

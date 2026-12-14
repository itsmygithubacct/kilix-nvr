#ifndef KNVR_CLIP_WORKER_H
#define KNVR_CLIP_WORKER_H

/* Private entry point shared with the recorder executable. */
void knvr_clip_worker_setup(const char *executable, int timeout_seconds);
int knvr_clip_worker(int argc, char **argv);

#endif

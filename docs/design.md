# Design

Why the recorder is shaped the way it is: one decode per camera, models outside the core, motion-gated crops, Matroska segments, retention and the filesystem as the record. Moved from the README.

**One decode per camera.** Decoded substream frames are published into a
shared-memory ring, and everything that wants pixels - motion detection, the
object detector, the live view - reads the same frames out of it; an attaching
viewer receives the next decoded frame, and the recorder copies into a public
ring only while another process is attached. The archive is a separate
`-c copy` process on the main stream: full-quality footage without a second
decode, started and retried on its own so losing it never stops detection.

The reason is cost: decoding is the most expensive thing in the system, and a
second decode produces bytes that are already in memory. With RTSP
restreaming enabled, MediaMTX owns the upstream connections, so the camera
serves one session per stream however many consumers read it, and network
clients read the relay rather than the camera. Birdseye receives small RGB
copies of active frames over a nonblocking socket so a slow mosaic encoder
cannot stall the recorder.

**It hears as well as sees.** Sound events are a second subprocess on the same
480-byte contract, with its own ffmpeg pulling `-vn` audio: different models,
different rates and different failure modes, and a wedged audio model must not
stop a camera seeing. The model is YAMNet — Apache-2.0, 4 MB, 16 kHz mono,
3.5 ms per second of audio — mapped from its 521 AudioSet classes onto nine
worth reporting. It is fetched by hash rather than vendored. The sound-class
validation limitations above also apply to camera audio.

**The model runs outside the core.** Object detection is a supervised subprocess
speaking a fixed-size protocol on stdin/stdout — a tensor in, a
`float32[20][6]` detection array out. Nothing links an ML runtime. That keeps
inference restartable and isolated, lets the model be replaced without touching
the recorder, and makes *where* it runs a matter of which command is configured:
on the recorder, on the machine doing the rendering, or over `ssh` to whatever
box has a GPU.

**It runs on more than one kind of machine.** Commodity x86, a box with a GPU,
or a small ARM board near the cameras. The core links no accelerator anything —
no CUDA, no NPU runtime, no ONNX, no OpenCV — so every hardware dependency lives
on the far side of the detector pipe. Accelerators are detected and optional,
never assumed, and probed by running them rather than by reading a capability
list, because a listed accelerator is not a working one.

**Detection runs on crops around what moved**, not on whole frames — Frigate's
shape, in [`kilix-object-detect`](https://github.com/itsmygithubacct/kilix-object-detect).
A detector run on whole frames pays full price for every frame and sees a
person forty pixels tall as forty pixels; run on crops, it pays for the crops
and sees that person filling the frame it is given. It also means a preclusive
zone costs no inference at all, because a crop is never taken from one.

**Detection is gated behind motion.** Motion detection is cheap arithmetic on
the luma plane of a frame that is already in memory; inference is milliseconds.
Running the second only when the first finds something bounds the cost by how
much actually happens rather than by camera count times frame rate.

**Live frames during event writes.** One capture thread steps the cameras,
publishes live frames and measures motion independently of event writes.
Each camera uses two frame buffers. The event loop holds one while it
processes the image. The other holds the latest frame for its next turn.
When the event loop is busy, qualifying motion takes precedence over a
quiet frame for up to five seconds. The recorder keeps the onset time
and the latest matching frame, boxes and capture time together. Motion
masks and zone rules apply before a frame gets that priority. Inference,
sound processing and alerts can still wait for an event write to finish.
If the worker or buffers are unavailable, the event loop steps the cameras
directly.

**Saving activity.** Once a second, the recorder hands the camera peaks
and region flags to a writer with its own database connection. This lets
the next frame reach the live view while the activity transaction commits.
The queue holds up to 128 camera seconds, including the rows being written.
The recorder waits for space when the queue fills and drains it on a clean
shutdown. A failed batch gets one retry. If the worker cannot start, the
recorder writes the batches directly. A power loss can discard activity
still waiting to commit. Recovery uses the observations that reached disk.

**Saving event images.** A single writer saves copies of frames while the
recorder keeps stepping the cameras. The first still stays unmarked. A
higher scoring detection can replace a waiting snapshot for the same event.
The recorder registers each file in the database after the write succeeds,
even if the event closed in the meantime. A clean shutdown drains the queue.
The queue holds up to 16 frames including the one being written. If it fills
and a new image needs a slot, the recorder waits for the oldest write.

Each camera can also check one pending clip at a time in the background.
That check scans the segment index to see whether the end of the event has
finished recording. If a worker cannot start, the recorder does its work
on the camera loop.

**Segments are Matroska.** mp4 cannot mux the `pcm_alaw` audio these cameras
commonly carry — `-c copy` refuses outright — and MPEG-TS accepts it while
silently dropping the audio stream. mkv keeps both streams byte-exact and
tolerates a truncated segment, which mp4 does not. Overridable per camera; there
is no browser here to have an opinion.

**A segment's name is its identity; its time is in the index.** Each run of a
camera's recorder is a session, and its segments are numbered within it:
`segments/<camera>/<session>-000000.mkv`, `-000001.mkv` and so on, with
`.<session>.kseg` beside them. A wall-clock name repeats whenever two segments
start in one second, after a reconnect, or when the clock is stepped back, and
the muxer truncates whatever already has the name. The index records each
segment's wall-clock start and end and is the session's lock, so it also says
which segment is still being written ([segments.md](segments.md) specifies the
format, which is stable for outside readers).
Clip lookup, playback, custom detection and timelapse take times from it, and
segments from before sessions, named `%Y-%m-%d_%H.%M.%S.mkv`, still count
with their time from the name.

**Retention is per-camera days with a global size cap behind it.** Days express
intent, the cap is the guarantee: a camera that simply gets busier produces more
bytes for the same number of days, so intent alone does not bound size.
The cap is saved with the cameras, so the hourly job enforces it, and it covers
everything recorded: events' media and continuous segments, taken oldest first
across both. Only segments their recorder has finished are candidates, for the
age rule as for the cap, and the recorder's index decides which those are, not
a segment's time or name. A clock stepped back or a second recorder in the same
directory cannot make the segment being written look old enough to delete.

Per-second pulse history follows the camera’s event retention, with a 14-day horizon when event retention is unlimited. Sweep markers follow the source segment horizon; a numbered segment's marker goes when its file does.

**Recording never re-encodes.** `continuous` adds a second `-c copy` output sink
to the same ffmpeg process, taking the camera's own packets to disk without ever
decoding them, at near-zero CPU — at the same resolution, re-encoding reliably
produces *larger* files than the source. This is the one thing the shared ring
cannot provide, because decoded pixels cannot be turned back into packets.

Two things fall out of the sinks being independent. A camera on `continuous`
with detection off and nobody watching **never decodes at all**, costing only
I/O. And pre-roll stops being a feature and becomes a query: the seconds before
a trigger are already on disk, so an event simply names an earlier start time.

The media tree contains footage. The database holds event IDs, boxes, tracks and verdicts. Back up both as described in [configuration.md](configuration.md).

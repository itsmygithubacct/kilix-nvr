# Custom detectors

The recorder has one object detector shared by every camera (the COCO table
behind `KILIX_OBJECT_DETECTOR`) and one sound provider. A custom detector is
any other model you want a camera to run: a licence-plate finder, a package
detector, a model trained on your own chickens. It speaks the same pipe
contract as the main detector and is attached to cameras one at a time.

## The contract

A custom detector is a command that reads BGRA frames of `--geometry WxH` on
stdin and answers each with 20 rows of six little-endian float32: class,
score, ymin, xmin, ymax, xmax, boxes normalised to the frame it was given.
`tools/kilix-coral-detect` and `tests/fake_detect.py` both qualify. Class ids
are the detector's own, not COCO's: the recorder opens it with `any_class`
and names classes from the attachment's `labels` list (index order), falling
back to `class N`.

A detector called `plates` is found the same way the main one is:

1. `KILIX_DETECTOR_PLATES`, split on spaces (dashes in the name become `_`);
2. else `kilix-detect-plates` beside the binary, in the checkout's `tools/`,
   or on `PATH`.

The command is a property of the host, like `KILIX_OBJECT_DETECTOR`; which
cameras run it, and how, is policy.

## Policy

```sh
kilix-nvr detector add doorway plates mode=motion labels=plate min_score=0.6
kilix-nvr detector set doorway plates mode=sweep interval=5
kilix-nvr detector list [CAMERA]
kilix-nvr detector remove doorway plates
```

Attachments live in a `detector` table in the policy DB (`cameras.db`), keyed
by camera and name, removed with the camera. Settings:

| key | meaning | default |
|---|---|---|
| `mode` | `live`, `motion` or `sweep` | `motion` |
| `min_score` | rows below it are dropped | 0.5 |
| `interval` | seconds between frames for `live` and `sweep` | 2 |
| `labels` | comma list naming class 0, 1, ... | empty |

## Modes

- **live** — the recorder offers the whole decoded frame (letterboxed into
  the model's 320 square) every `interval` seconds, motion or not. For things
  that do not move: a parked car, an open gate, smoke.
- **motion** — the recorder offers the same crops around movement that the
  main detector gets, after preclusive and required zones. Costs nothing on
  a still scene.
- **sweep** — nothing at record time. `kilix-nvr sweep` walks the camera's
  retained segments (`record=continuous`, or `clips` with `video_days`),
  decodes one frame per `interval` seconds with ffmpeg, and runs the
  detector over each. Every segment is swept once per detector; progress is
  in the event store, so an interrupted sweep resumes. The hourly prune unit
  runs `sweep --budget 3000` after pruning, so a backlog is worked through
  across hours instead of holding the timer.

Live and motion detectors run inside `kilix-nvr run`. Each distinct detector
name gets one process shared by every camera that attaches it, with the same
offer/take split as the main detector so a slow model never stalls decoding.
A detector that fails is closed and reported; the camera keeps recording.

## Results

Findings are not events. An event is "something happened here"; a finding is
"this detector saw this label at this moment", and a sweep produces them
hours after the fact for footage no event covers. They go in a `finding`
table in `events.db` (camera, detector, time, label, score, box, mode) and
expire with the camera's `retain_days`. A detector reporting the same label
on the same camera is recorded at most once every 30 seconds, so a live
detector watching a parked car does not write 1800 rows an hour.

`kilix-nvr findings [--camera C] [--detector D]` lists them, and the camera
wall reads them through `archive.py findings`.

## Camera wall

The right-hand middle panel is now **Detections**. Its first rows are the
human and animal detections as before. Below them, each custom detector with
findings has a collapsed group row, `▸ plates (12)`; clicking it expands the
detector's findings newest first, each opening the camera's footage at that
moment as the other rows do.

The camera manager's camera menu gains **Detectors**, which lists a camera's
attachments and adds, changes or removes one.

## Open questions

- Fairness: a shared custom detector takes the first camera that offers each
  turn rather than rotating as the main detector does. Fine for a few
  cameras; worth the rotation if one camera starves the rest.
- Sweep geometry is fixed at 640x360 letterboxed, matching the substreams
  in use; a high-resolution main-stream segment loses detail.
- The 30 s repeat window is hard-coded; it may want to be a setting.
- Findings do not open events, raise notifications or reach Frigate.

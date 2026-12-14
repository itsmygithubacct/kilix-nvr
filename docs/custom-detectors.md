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
are the detector's own, not COCO's: the recorder opens it with `any_class`.

Classes are named by the attachment's `labels` list (index order) when it
has one. Otherwise the recorder asks the detector: run with `--labels`, it
should print one class name per line, in class order, and exit. The ask
happens when `run` or `sweep` opens the detector, and `detector add` shows
the answer. A detector that says nothing gets `class N`.
`tools/kilix-coral-detect --labels` prints its COCO table.

A detector called `plates` is found the same way the main one is:

1. `KILIX_DETECTOR_PLATES`, up to 13 whitespace-separated words, with single or double quotes for spaces (dashes in the name become `_`);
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
| `labels` | comma list naming class 0, 1, ... | empty: ask the detector |
| `repeat` | seconds before the same label is stored again; 0 keeps all | 30 |

## Modes

- **live** — the recorder offers the whole decoded frame (letterboxed into
  the model's 320 square) every `interval` seconds, motion or not. For things
  that do not move: a parked car, an open gate, smoke.
- **motion** — the recorder offers the same crops around movement that the
  main detector gets, after preclusive and required zones. Costs nothing on
  a still scene. Needs motion detection, which new cameras have on; the
  live tile's right-click menu has **Disable motion** / **Enable motion**.
- **sweep** — nothing at record time. `kilix-nvr sweep` walks the camera's
  retained segments (`record=continuous`, or `clips` with `video_days`),
  decodes one frame per `interval` seconds with ffmpeg at the segment's own
  aspect (no larger than 1280x720), and looks at each frame whole and in
  overlapping square tiles across its long side, so a small subject in a
  main-stream recording reaches the model near its own resolution. Every segment is swept once per detector; progress is
  in the event store, so an interrupted sweep resumes. The hourly prune unit
  runs `sweep --budget 3000` after pruning, so a backlog is worked through
  across hours instead of holding the timer.

Live and motion detectors run inside `kilix-nvr run`. Each distinct detector
name gets one process shared by every camera that attaches it, with the same
offer/take split as the main detector so a slow model never stalls decoding.
Cameras take turns: one that finds the detector busy queues by when it
first asked, and the longest-waiting camera goes next, so a busy camera
cannot starve a quiet one.
A detector that fails is closed and reported; the camera keeps recording.

## Results

Findings are not events. An event is "something happened here"; a finding is
"this detector saw this label at this moment", and a sweep produces them
hours after the fact for footage no event covers. They go in a `finding`
table in `events.db` (camera, detector, time, label, score, box, mode) and
expire with the camera's `retain_days` unless manually labeled or given a
verdict. Clearing a verdict makes an automatic finding eligible for expiry
again. Event media still follows its own retention policy.

Sightings reads the selected detector's retained history, optionally filtered
by camera. The camera wall loads the latest 2,000 findings per camera and
detector plus older manual labels and verdicts. Rejected findings stay
available to training and remain hidden on the wall.

A detector reporting the same label
on the same camera is recorded at most once per `repeat` seconds, so a live
detector watching a parked car does not write 1800 rows an hour.

A live or motion finding also:

- **joins the camera's event**, opening one (trigger `detector`) if none is
  open, with a detection row in it. The event closes after the usual quiet,
  and a `clips` camera cuts a clip of it as it would for motion.
- **runs `KILIX_NVR_NOTIFY`**, if set: a command (split on spaces) given
  `KNVR_CAMERA`, `KNVR_DETECTOR`, `KNVR_LABEL`, `KNVR_SCORE`, `KNVR_AT` and
  `KNVR_MODE` in its environment. It is not waited for. For every event
  kind, with filters and cooldowns, see `kilix-nvr notify`
  ([integrations](integrations.md)).
- **creates a Frigate event**, only if `KILIX_NVR_FRIGATE_URL` is set to a
  non-empty URL (unset, the default, contacts no Frigate), with
  `POST /api/events/<camera>/<label>/create` (sub label: the detector),
  on the Frigate camera of the same name. Use an `https://` URL (curl checks
  the certificate) unless Frigate runs on this machine: over `http://` the
  camera, label and time of every finding cross the network in cleartext.

Both variables belong in the service's environment file, like
`KILIX_OBJECT_DETECTOR`. Sweep findings are stored only: they describe
footage hours old.

`kilix-nvr findings [--camera C] [--detector D]` lists them, and the camera
wall reads them through `archive.py findings`.

## Camera wall

The right-hand column is, top to bottom: **Motion clips**, **Custom
detections**, **Detections** (human and animal subjects) and **Camera
recordings**, with draggable dividers between them. A layout saved with the
older three panels loads with Custom detections taking the lower part of
the old Motion clips panel.

Custom detections works as Motion clips does: a thumbnail card per
detector showing its newest finding, `▸ pets (11)` with the label, time and
camera; clicking the name expands the group into a card per finding, and
**Recents · 15m** also shows the last quarter hour's. Each thumbnail is the
moment from retained video (a full-video segment, else an event clip);
clicking a card opens the camera's footage there. A finding whose video has
expired keeps an empty thumbnail.

Right-click a custom detection card to judge it: **✓ Right: LABEL**,
**✗ Wrong: not LABEL**, or **✗ It is OTHER** for another class the detector
reports; **Clear verdict** takes it back. A card judged right carries ✓;
one judged wrong (including "it is") leaves the panel at once, since it is
training material now, not a detection. Its verdict stays listed in the
training GUI's Sightings, and `kilix-nvr verdict ID clear` brings it back. The
verdict is stored where the recorder runs (`kilix-nvr verdict FINDING
agree|disagree|clear [--label CLASS]`, a `verdict` table beside the findings,
expiring with them), so judging works from any wall and needs no training
machine to be on.

When a detector misses something, right-click the picture of a camera it
is attached to (a live tile, the live view, or a recording being played) and
choose **Add detection › DETECTOR › CLASS**. The wall freezes that picture;
drag a box around the thing, or press Esc to cancel. The frame and box go to
the recorder (`kilix-nvr label CAMERA DETECTOR CLASS X,Y,W,H --frame WxH
--at T < frame.png`, kept in `labels/`) as a finding already judged right,
T being a Unix time, whole or fractional (findings keep whole seconds; a
second already labelled for that camera passes the new label to the next
free second, said on stderr, rather than replacing its frame),
so it reaches training like any other verdict. The very frame you drew on is
kept: footage of the same second could be a frame off, and a moving animal
would leave the box.

The training GUI's **Sightings → Import verdicts from the camera wall**
turns them into labels: the finding's frame is pulled from retained video,
and its box (scaled from the frame the detector saw, which findings record
as `frame_w`×`frame_h`) becomes a box of its class when right, of the named
class when "it is", or a rejected proposal when wrong, which makes a frame
with nothing else labelled a hard negative. A verdict changed since the last
import replaces what the earlier one added. Findings stored before frame
sizes were recorded borrow the size of a later finding from the same
camera, detector and mode; with none to borrow, the frame waits in Label
for its box to be drawn.

### Retraining automatically

`kilix-nvr train PROJECT --auto [--detector NAME]` does the import and the
rest without the GUI, and suits a user service on the training machine. It
looks for new verdicts every two minutes (`--every`). After new ones arrive
and `auto_quiet_minutes` (default 10) pass without more, so a burst of marks
becomes one round, it:

1. freezes a dataset with the new labels;
2. fine-tunes the selected model on it for `auto_epochs` (default 30),
   keeping that model's input size;
3. evaluates the candidate and the current model on the same held-out frames;
4. exports the candidate, and selects and installs it on the recorder only
   if it is no worse: AP50 within 0.02 overall, and each class's AP50 and
   recall at 0.3 within 0.05. With `restart_recorder` (default on), the
   recorder is restarted so the new model runs.

Each round, kept or installed, is a line in the project's `auto.jsonl` with
its reason. A checkpoint trained outside the GUI can seed a project with
`Project.adopt(checkpoint, (H, W), note)`.

Camera recordings flows into a second column when its list is longer than
the panel and the panel is wide enough for two.

Right-clicking a camera lists every installed detector (a `kilix-detect-*`
on the recorder's `PATH` or in `~/.local/bin`, or a `KILIX_DETECTOR_*` in the
service's env file) as **Use detector NAME**, or **Stop detector NAME** when
the camera already runs it. Use attaches it in `motion` mode; change the mode
under **Detectors**. Like other settings it takes effect on **Apply changes**.

The camera manager's camera menu gains **Detectors**, which lists a camera's
attachments and adds, changes or removes one.

## Training a detector

`kilix-nvr train [PROJECT]` opens a GUI that takes a detector from no
model to an installed one. It packages the workflow that produced the first
private detector built this way: labelled frames with confirmed negatives →
a frozen, hashed export → a date-grouped split with untouched validation
and rare classes oversampled → fine-tuning COCO-pretrained YOLOX-s on a GPU
→ per-class evaluation on held-out frames **and** on real recorded video →
ONNX export checked against PyTorch → running live, with the sightings fed
back for review.

### Where things live

A training project holds pictures of the owner's property, animals and
people, so it is private by construction:

- `~/.local/share/kilix-nvr/training/<project>/` (mode 700, override with
  `KILIX_TRAIN_HOME`): `project.db` (frames, classes, boxes, proposals,
  the held-out days), `images/`, `datasets/dNNN/` + `dNNN.zip` +
  `dNNN.zip.sha256`, `models/mNNN/`, `jobs/<id>/` (status and log).
- `~/.config/kilix-nvr/training.json`: where training runs and with what
  (below). No host is built in.
- Nothing from a project is ever written into the repository; the repo
  holds only the generic tools.

### The tabs

| tab | does |
|---|---|
| **Frames** | for a camera and time range, pulls candidate frames from the recorder: motion clips, object detections, custom-detector findings, and frames every N seconds of retained full video, spread evenly up to a limit. Or imports image files. Each frame is stored once, by sha256, at full resolution. |
| **Label** | draw a box by dragging, pick or type its class (1–9 picks), move or relabel it; **n** marks a confirmed negative (none of the classes here), **s** skips. A model's boxes appear dashed with their scores: **Enter**/**a** accept one or all, **x**/**r** reject one or all. A frame whose every proposal is rejected and has no box becomes a negative: a hard negative, the most useful kind. **Propose** runs the chosen model over this frame or the whole list. |
| **Train** | **Freeze dataset** with a note; train from COCO weights or continue a previous version, for N epochs; evaluate; export; **Review on video** samples a camera's recorded video and keeps per-class counts and the best frame of each. Jobs run in the background with progress, a log and cancel. |
| **Models** | each version with its dataset, held-out AP50 and recall at 0.3 per class, and video counts; **Select** records why (required, kept in `selection.json` with the metrics it was chosen on); **Install** with a detector name, a confidence slider (`min_score`) and a mode per camera (off, motion, live, sweep). |
| **Sightings** | what the installed detector has reported (the `finding` table); pulling a selection brings those frames into Label with the selected model's proposals: the review loop that grows the dataset where the model is weakest. |

### Datasets

`freeze` writes COCO `instances_train.json` / `instances_val.json`, the
images, `manifest.jsonl` (every image's sha256, day and split),
`audit.json` (counts, warnings, repeats, note) and
`instances_train_balanced.json`, then zips it and records the zip's sha256.
Training refuses a dataset whose zip or images no longer match.

- **Split by capture day**, so near-identical neighbouring frames never
  straddle train and validation. New days are drawn in a stable hashed
  order until about a fifth of frames validate; a class with no validation
  example borrows its smallest day if training keeps one.
- **Validation days are fixed forever**: once a day has validated, it
  validates in every later dataset, so a new model is never scored on what
  an older one trained on.
- **Rare classes are oversampled in training only**: frames holding a
  class repeat until it has about as many boxes as the commonest (at most
  8×). More exposures, not more examples, which the audit says.
- Negatives are images with no boxes in either split.

### Jobs and where they run

The GUI talks to a trainer through a three-command contract, so YOLOX is
the shipped choice, not the only one:

```
TRAINER train    DATASET MODEL [--epochs N] [--base CKPT]   -> checkpoint.pth, labels.txt
TRAINER evaluate MODEL DATASET                              -> evaluation.json
TRAINER export   MODEL DATASET                              -> model.onnx, labels.txt, manifest.json
```

It prints `progress FRACTION TEXT` lines. The shipped trainer is
`kilix-train-yolox` (libexec): YOLOX-s at 640×384 by default (the
recorder's 16:9 frames with little padding), mosaic/mixup with modest
viewpoint change, fp16 on CUDA, best checkpoint by validation; evaluation
gives COCO AP and AP50 per class plus TP/FP/FN at 0.1–0.7 with a note when
a class has under five held-out boxes; export writes the nine raw heads to
ONNX and refuses if any output differs from PyTorch by more than 0.01 on
the validation images. It needs torch, YOLOX (`KILIX_YOLOX_SRC` for a
checkout), pycocotools, onnx and onnxruntime, and the COCO YOLOX-s weights
(`KILIX_YOLOX_WEIGHTS`, else downloaded once).

`--arch tiny` trains YOLOX-tiny instead (`KILIX_YOLOX_WEIGHTS_TINY`, else
downloaded once). At 8 bits it is about 5 MB, small enough to stay in a USB
Coral's parameter cache. A job started with `start_job(..., arch="tiny",
size=(H, W))` records `arch` in `train.json`, and a fine-tune always keeps
its base's architecture and size.

`training.json` settings:

| key | meaning | default |
|---|---|---|
| `train_host` | ssh destination for train/evaluate/export; blank is this machine | blank |
| `remote_dir` | work directory there | `~/.cache/kilix-nvr-train` |
| `trainer` | the trainer command | `kilix-train-yolox` |
| `runtime_python` | Python with numpy + onnxruntime, for proposals/review here and the detector on the recorder | `python3` |
| `recorder_ssh` | where the recorder runs | the camera wall's `recorder_ssh` |

With a `train_host`, a job rsyncs the dataset (and the base checkpoint)
there, runs the trainer over ssh, and rsyncs the model directory back.
Video review and proposals run here on the exported ONNX, with no GPU.

### Models and installing

`models/mNNN/` holds `train.json` (dataset and its sha256, base, epochs,
start weights' sha256), `checkpoint.pth`, `evaluation.json`, `model.onnx`,
`manifest.json` (input shape, classes, ONNX/checkpoint/dataset hashes,
parity error), `review.json` and `selection.json`. A failed training run
leaves no version behind; its job log remains.

Install packages `model.onnx`, `labels.txt`, the manifests and
`kilix-yolox-detect` into `~/.local/share/kilix-nvr/detectors/<name>/` where
the recorder runs (over `recorder_ssh` if set), writes the launcher
`~/.local/bin/kilix-detect-<name>`, checks it answers `--labels`, and sets
each camera with `kilix-nvr detector add|set|remove`. The previous package
is replaced only once the new one is in place. `kilix-yolox-detect` needs
only numpy and onnxruntime (it reads PNGs itself when Pillow is absent), so
a recorder needs no GPU and no OpenCV. **Apply changes** starts it.

### On a USB Coral

With `coral_export` set in `training.json`, every export is followed by
`kilix-coral-export MODEL_DIR DATASET_DIR`, which adds
`model_edgetpu.tflite`, `model_int8.tflite` and `coral.json` to the model,
and install ships the first and last.

```json
"coral_export": "/path/to/venv/bin/python /usr/local/libexec/kilix-nvr/kilix-coral-export --compiler /path/to/edgetpu_compiler"
```

That Python needs onnx, onnxruntime, onnx2tf, tensorflow, pycocotools and
Pillow. `edgetpu_compiler` is the x86-64 build in google-coral/edgetpu
(`compiler/x86_64`); Google's apt repository no longer serves it. The export:

- replaces YOLOX's Focus stem (strided slices the Edge TPU cannot run) with
  the identical 6×6 stride-2 convolution, and checks the two agree;
- ends the objectness and class heads in a sigmoid, so 8 bits cover their
  fixed 0..1 range instead of a guessed logit range;
- calibrates on up to 200 of the dataset's training frames, letterboxed as
  the detector does, with TensorFlow's converter;
- rewrites the transposes that converter leaves around channel concats, so
  that every operation maps to the Edge TPU in one subgraph;
- scores model.onnx and the int8 model on the validation frames (COCO AP50).

`coral.json` keeps those numbers and the compiler's report. `usable` is true
only when the whole model runs on the Edge TPU and loses no more than 0.03
AP50 (`--max-drop`).

On the recorder, `kilix-yolox-detect --backend auto` (the default; also
`KILIX_YOLOX_BACKEND`) uses the Edge TPU when the package has a usable
build and the Coral runtime is installed, and says on stderr which it chose
and why. If the Coral fails mid-run it carries on with model.onnx on the
CPU. `--backend cpu` or `coral` forces a choice.

A USB Coral can be opened by only one process, so `kilix-coral-serve` owns
it and runs every model for every detector, one inference at a time, over
a Unix socket only you can reach (`$XDG_RUNTIME_DIR/kilix-coral.sock`).
`kilix-coral-install` puts it in the Coral runtime. The first detector to
need it starts it, and it exits after ten idle minutes.
`~/.local/gpu_terminal/runtimes/coral-detector/serve --status` shows the
device state and loaded models.

Each model gets 8 MiB of on-chip parameter cache. A YOLOX-s does not fit
(about 1.9 MiB streams over USB each frame), and models running in turn
evict each other. Measured on a recorder at 320×320: 24 ms a frame against
35 ms on two CPU threads, and 0.6 ms of the detector's CPU time against
70 ms.

## Open questions

- Frigate rejects events for cameras it does not know; such findings are
  still stored here, and the failure is not reported.
- `KILIX_NVR_NOTIFY` runs once per stored finding; `repeat` is its only
  rate limit.
- Training-tool dependencies (torch, YOLOX, onnxruntime) are not
  installed by `make install`: the GPU host and `runtime_python` are set
  up by hand, as the Coral runtime is by `kilix-coral-install`. A
  `kilix-train-install` could pin and build them.
- Video review samples frames, not motion-weighted moments, and counts
  predictions, not accuracy; a person still has to look. Labelling a
  sample of reviewed video would turn it into a second held-out set.
- One job per project at a time, and a job dies with the GUI that started
  it (remote jobs too, since ssh carries them). Detaching jobs (systemd-run
  or nohup on the host) would let a long training survive closing the GUI.
- Proposal boxes from a model trained at 640×384 are run on full frames;
  very small subjects may want the sweep's tiling here too.
- A class renamed after a dataset was frozen keeps its old name in that
  dataset and its models; installs read the model's own `labels.txt`.
- Frames are pulled at full resolution from the recorder; for a remote
  recorder that is one ssh round trip per frame.

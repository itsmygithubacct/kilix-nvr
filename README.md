# kilix-nvr

A network video recorder that lives in a terminal.

**Status: it works.** Cameras record, motion gates a detector, detections
become tracked objects, zones say where they were, sound events are heard,
events are stored and reviewable, and retention deletes. Built and verified
against live cameras. What is not here yet: a positive control for six of the
nine sound classes. Sound-model coverage is
incomplete; do not treat the available classes as equally validated.

**Delivery:** Kilix runs it as `kilix nvr` (aliases `record`, `recorder`),
which clones the commit Kilix pins into
`~/.local/gpu_terminal/sources/kilix-apps/kilix-nvr` with its submodules and
builds it. The Kilix Content catalog lists the same commit as the app **Camera
Recorder** (`kilix install kilix-nvr`) and has a system app, **Camera Wall**,
that runs `kilix nvr view`. That pin, `e68b5d14`, is on the
`work/023-rc1-closure` branch, nine commits ahead of `main`; this README
describes `main`. No detector model ships with it: `kilix install yolox` and
`kilix yamnet install` build the detector runtimes and fetch the YOLOX and
YAMNet models through Kilix Content on first use. On Plebian-OS 0.2.3 those
models (`yolox_nano`, `yolox_s`, `yamnet`) are already installed at first boot
from the ISO's offline default model bundle.

## What it does

`kilix-nvr` records RTSP cameras, detects people and animals in what they see,
and lets you review what happened in a terminal or an optional authenticated
browser interface. Terminal live views, playback and review render through the [Kitty graphics
protocol](https://sw.kovidgoyal.net/kitty/graphics-protocol/), using
[`kilix-rtsp`](https://github.com/itsmygithubacct/kilix-rtsp) for acquisition
and presentation.

- Records each camera as stills, clips or continuous `-c copy` segments, with
  per-camera retention behind a global size cap.
- Gates object detection behind motion, runs it on crops, tracks what it finds
  and places it in painted zones.
- Hears camera audio through a sound classifier on the same pipe contract.
- Shows a live view, a camera grid, an event list, review and playback, all in
  the terminal.

## Quick start

```sh
git submodule update --init --recursive
make && make test
make install PREFIX="$HOME/.local"   # kilix-nvr, kilix-look-detect and the sound tools
```

`make` alone leaves the command at `build/kilix-nvr`; the commands below assume
it is on `PATH`. Inside Kilix, `kilix nvr ARGS` runs an installed `kilix-nvr`,
or builds the commit Kilix pins the first time.

Personal camera names, URLs, credentials, recordings, and deployment notes must stay outside this repository. Keep camera configuration in `~/.local/gpu_terminal/kilix-rtsp/config/cameras.conf` with mode `0600` and private parent directories. Repository examples use synthetic camera names.

Define the camera in `cameras.conf` (see
[docs/configuration.md](docs/configuration.md)), then add policy for it, check
it and watch it:

```sh
kilix-nvr add doorway
kilix-nvr check doorway --seconds 10
kilix-nvr view doorway
kilix-nvr set doorway detect=always   # records continuously, motion on, by default
kilix-nvr service install
```

## Usage

| Command | What it does |
|---|---|
| `kilix-nvr add NAME` / `set NAME k=v...` | Add policy for a camera from `cameras.conf`, or change any capability. |
| `kilix-nvr cameras` / `check NAME` | What each camera is doing; verify fresh video without recording. |
| `kilix-nvr view [NAME]` | One camera, or every configured camera in a grid (`g`, Tab, `q`). |
| `kilix-nvr web` | Open the optional [browser interface](docs/web.md) for live cameras, review, playback and MP4 export, with a read-only JSON API. |
| `kilix-nvr notify` | Run hooks and publish MQTT with Home Assistant discovery for motion, objects, zones, sound and custom findings ([integrations](docs/integrations.md)). |
| `kilix-nvr run [NAME...]` / `watch NAME` | Run camera policies until stopped, or one camera in the foreground. |
| `kilix-nvr service install` | Install the user recorder service and the hourly retention timer. |
| `kilix-nvr events` / `review` / `play` / `clip` / `objects` | Query, browse, play back and cut events, and list their tracked objects. |
| `kilix-nvr reanalyze EVENT` | Re-run detection over stored footage. |
| `kilix-nvr export NAME --from T --until T [--speed N]` | Export retained footage between two times as an MP4, optionally as a timelapse ([docs/timelapse.md](docs/timelapse.md)). |
| `kilix-nvr zones NAME` / `zone add\|remove\|paint NAME ...` | List and edit a camera's painted zones. |
| `kilix-nvr object-mask NAME LABEL x,y,...` / `object-masks NAME` | Ignore one class of object in part of the picture, apart from the motion mask ([object masks](docs/zones-and-tracking.md#object-masks)). |
| `kilix-nvr prune` | Apply retention. |
| `kilix-nvr backup DIR` / `restore DIR` | Copy the recorder root with its event history while it records, and put it back ([backup and restore](docs/configuration.md#archive-backup-and-restore)). |
| `kilix-nvr detector add\|set\|remove\|list` / `findings` / `sweep` | Attach custom detectors per camera (live, motion or sweep) and read what they found. |
| `kilix-coral-install` | Optional USB Coral detector, downloaded and verified from upstream. |
| `make && make test` | Build and run the C, shell and Python tests. The C build requires SQLite, zlib and libpng development headers. |
| `make test-integration` | Also run every bundled library's suite (`test-components`) and the build, packaging and isolation checks (`test-build`, several clean builds and a sanitizer run). |

Every option and the viewer details are in [docs/commands.md](docs/commands.md).

## What you configure

Every camera is a set of independently selectable capabilities. You choose them
when you add the camera, and you can change any of them afterwards:

| capability | values | on a new camera |
| --- | --- | --- |
| record | `off` / `stills` / `clips` / `continuous` / `motion` | **`continuous`** |
| retain mode | `all` / `motion` / `active_objects` | `all` |
| motion detection | on / off (right-click a live tile to toggle) | **on** |
| object detection | `off` / `always` / `on-view` | off |
| object classes | any COCO labels | person + animals |
| audio record | on / off | **on** |
| audio detection | on / off | off |
| sound labels and thresholds | which of the nine classes, and the score each needs | all, 0.5 |
| zone map | a kilix-mask file | — |
| retain days | days this camera keeps | 14 |

For a week of motion footage, use `kilix-nvr set front record=motion retain_days=7`.
See [recording retention](docs/configuration.md#recording-retention) and
[review severity](docs/zones-and-tracking.md#review-severity).

**New cameras record continuously with motion enabled and 14 days of retention**
when the recorder runs. Set `record=off` to disable footage recording.
Clip pre-roll is fixed at ten seconds, subject to available footage.

Object detection implies motion detection, which is its gate. Motion detection
on its own is a complete configuration — events for movement, without ever
asking a model what caused it.

## How it works

```
stream --RTSP, one upstream pull--> ffmpeg decode (kilix-rtsp) --> shared-memory frame ring
   |                                                  |            |           |
   | -c copy packets                       motion gate (luma)   live view   review
   v                                       kilix-motion-detect
Matroska segments on disk                             | crops around what moved
                                                      v
                       detector subprocess: tensor in, float32[20][6] out
                       (default: kilix-look-detect -> kilix yolox run)
camera audio --ffmpeg -vn--> sound classifier, same 480-byte contract (YAMNet)
                                                      |
                 tracks -> zones (kilix-mask maps) -> events: files + SQLite index
```

The recorder pulls each distinct RTSP stream once. It copies main-stream
packets to disk and uses the substream, when available, for motion, detection
and the wall. An optional RTSP relay shares both tiers with other clients and
can serve a Birdseye mosaic of recently active cameras. For MediaMTX v1.22.1
installation and older version support, see
[relay configuration](docs/configuration.md#rtsp-relay-and-birdseye). Inference never links into the recorder: object and
sound detection are supervised subprocesses on a fixed-size pipe, so the
command can run locally or on another machine. Detections become tracks, a
track's ground point is placed in a painted zone, and zone attributes decide
whether it raises an event or suppresses one. Events live on disk by camera and
timestamp, and SQLite holds the event history and must be backed up with the media. The reasons are in
[docs/design.md](docs/design.md) and [docs/zones-and-tracking.md](docs/zones-and-tracking.md).

The bundled sound and object dispatchers enter `kilix yamnet run` and `kilix yolox run`. These commands verify existing runtimes without installing or changing selection. The recorder accepts all nine sound classes unless a camera's `sound_labels` narrows them, applies per-camera `sound_thresholds` over the classifier's defaults ([configuration](docs/configuration.md#sound-events-per-camera)), and continued sound refreshes its five-second event quiet interval. Sound can open an event without motion; preclusive motion zones still suppress object requests. Provider outages remain explicit, and the live view marks unavailable providers. Sound strips display PCM amplitude and therefore have no class-probability threshold line.

## Documentation

- [docs/zones-and-tracking.md](docs/zones-and-tracking.md): tracks, parked
  objects and painted zone maps with their attributes.
- [docs/design.md](docs/design.md): shared decode, sound, the detector pipe,
  crops, motion gating, segments, retention and the filesystem index.
- [docs/custom-detectors.md](docs/custom-detectors.md): per-camera custom
  detectors on the live stream, on motion, or swept over retained video.
- [docs/commands.md](docs/commands.md): every command, the camera grid, the
  user service, the camera check and display launches.
- [docs/configuration.md](docs/configuration.md): dependencies, where
  inference runs, data locations and the camera secret file.
- [docs/integrations.md](docs/integrations.md): event notifications through
  hook commands and MQTT, with Home Assistant discovery.
- [docs/segments.md](docs/segments.md): the segment file names and their
  `.kseg` index, a stable format other programs may read.

## Related repositories

- [kilix-rtsp](https://github.com/itsmygithubacct/kilix-rtsp#readme): camera
  acquisition and presentation, and the shared `cameras.conf`.
- [kilix-motion-detect](https://github.com/itsmygithubacct/kilix-motion-detect#readme),
  [kilix-object-detect](https://github.com/itsmygithubacct/kilix-object-detect#readme)
  and [kilix-sound-detect](https://github.com/itsmygithubacct/kilix-sound-detect#readme):
  the motion gate, crop detection and sound events, as submodules.
- [kilix-mask](https://github.com/itsmygithubacct/kilix-mask#readme): the
  zone painter and file format.
- [kilix-yolox](https://github.com/itsmygithubacct/kilix-yolox#readme): the
  default object detector behind `kilix yolox run`.
- [kilix-tui-utils](https://github.com/itsmygithubacct/kilix-tui-utils#readme):
  Camera Manager, for camera profiles and groups.
- [kilix-content](https://github.com/itsmygithubacct/kilix-content#readme): the
  catalog entries and the detector model assets.

## Part of Plebian-OS

kilix-nvr is one of the repositories behind
[Plebian-OS](https://github.com/itsmygithubacct/plebian-os#readme), a Debian
install whose desktop is [Kilix](https://github.com/itsmygithubacct/kilix#readme)
running the [Kilix 95](https://github.com/itsmygithubacct/kilix-95#readme)
desktop through [Pleb](https://github.com/itsmygithubacct/pleb#readme).
It is a content-catalog app: Kilix fetches and builds a pinned commit when a
user installs Camera Recorder or first runs `kilix nvr`. Its detector models
come from the ISO's offline default model bundle at first boot. The map of every repository and how it ships is on the
[components page](https://github.com/itsmygithubacct/plebian-os/blob/main/docs/components.md).

## License

MIT. See `LICENSE`.

## Camera wall

Run `kilix nvr display` in a Kilix pane to open a Camera wall tab. The left
side refreshes live previews two cameras across. The right side shows the
retained activity grouped by camera, with the most recently active camera first. Motion-only cameras contribute motion
events. The display reads the existing recorders; opening it does not start
recording or inference.

Click a detection to open that camera's retained footage at the nearest
available recording. The history includes older dates and recordings between
events. Scroll the list to browse, click a recording to play, scroll over
the picture to step between recordings, or click the progress bar to seek.
Click **Camera wall** or press Escape to return. Press Q on the wall to exit.

The display defaults to the local Kilix camera definitions and archive,
and to no Frigate. For a remote recorder, create
`~/.config/kilix-nvr/display.json`. Every field is optional:

```json
{
  "recorder_ssh": "recorder.example",
  "screensaver": {"idle_minutes": 5, "thumbnails": 5, "wake_on_motion": false}
}
```

After `idle_minutes` without input the wall shows a screensaver: detection
pictures floating about, `thumbnails` of them in all, the latest finding of
each custom detector first and then the most recent detections. Any key or
click, a new detection or a new custom detection wakes it (new motion too,
with `wake_on_motion`); `"enabled": false` turns it off. It never starts
while a recording, clip or single camera's live view is playing.

Use an SSH alias with non-interactive login as the recording user. The recorder
needs Python 3 and FFmpeg. The workstation needs Kilix, Python 3 with Pillow,
DejaVu Sans, FFmpeg (with `ffplay` for playback sound) and OpenSSH for remote
archives.

Frigate is optional and off unless configured. Without a `frigate_url` (absent,
empty or blank), the wall, the browser interface and exports make no
connection to any Frigate: no requests, no retries and no Frigate tiles,
events or errors; the wall shows only this recorder's cameras and events. The
recorder announces custom findings to Frigate only when
`KILIX_NVR_FRIGATE_URL` is set ([custom detectors](docs/custom-detectors.md)).
To show a Frigate's cameras beside this recorder's on the wall, add
`"frigate_url": "https://frigate.example"` to `display.json`. Frigate support uses its
existing API and was tested with 0.14. The wall reads camera previews,
snapshots and event details from Frigate's unauthenticated API (port 5000),
which is plain HTTP: across a network it sends all of them in cleartext to
anyone on the path. Put that API behind an HTTPS reverse proxy and use its
`https://` URL (the certificate is checked against the system's trusted CAs),
or reach it through an SSH tunnel (`ssh -N -L 5000:127.0.0.1:5000
frigate.example`, then `http://127.0.0.1:5000`). Use `http://` directly only
for a Frigate on the same machine. For a camera present on both systems,
the wall uses the Frigate preview and combines retained footage from both
recorders. If the selected moment has expired, compare the displayed recording
timestamp with the event time. Use `--config PATH` for another installation or
`--inside` to use the current Kilix pane.

The upper list shows motion thumbnails and gives person clips priority. The lower list shows the last hour of camera recordings on the wall and the full recording history when a camera is open. Scroll over either list independently. Tab switches lists. Use Up/Down to select a row and Enter to open it.

## Manage cameras

Open **Manage cameras** on the camera wall (shortcut **M**), run
`kilix nvr camera gui` on the recorder desktop, or run `kilix nvr camera tui`
in a terminal. For remote administration use `ssh -t recorder.example kilix nvr camera tui`.
The terminal interface uses whiptail and the graphical interface uses Python Tk.

To register a camera and record motion clips with seven days of retention:

```sh
kilix nvr camera add front
kilix nvr camera check front
kilix nvr camera configure front record=clips motion=on retain_days=7
kilix nvr camera apply
```

Add prompts privately for the main and optional secondary RTSP URLs. New
policies enable continuous recording and motion with 14 days of retention. Use `camera streams NAME` to replace URLs,
or `camera add NAME --existing` to adopt a camera already in kilix-rtsp.
Scripts can supply URLs one per line on standard input with `--stdin`.
Use `camera list --json` for an inventory without credentials.

Changes are saved immediately. **Apply** briefly restarts the active shared
recorder so all cameras pick up the changes. A stopped recorder picks them
up on its next start. **Remove** unregisters a camera and preserves its
existing footage. These controls manage cameras on the selected Kilix recorder.

On the camera wall, **Motion clips** groups retained detections
by camera. Cameras with the newest activity appear first. Each collapsed
group shows its latest clip plus any others from the last 15 minutes. Click
**Recents · 15m** to hide or show those extra clips across collapsed cameras. Click
the camera name beside the triangle to expand or collapse the group. Click
a thumbnail or timestamp to open camera history at that detection.
The **Camera recordings** panel starts with one collapsed row per camera.
Click a camera name to load its retained recordings, newest first; click a
timestamp to play, or click the camera name again to collapse the list.

Right-click a live camera tile to open its recorder options. Choose **Paint
motion mask** to draw over a fresh frame. Paint region **1** over areas the
motion detector should ignore, press **s** to save, then **q** to return.
Choose **Apply changes** when ready to reload the shared recorder. **Paint
zones** edits the separate named detection regions. From a Kilix terminal,
the same menu is available with `kilix nvr camera tui NAME`.

The mask painter has a mouse toolbar. Choose **Brush** or **Eraser**, use
**Size +**, **Size -** or a size preset, and drag over the frame. **Undo**,
**Redo**, **Save** and **Close** are clickable. **More tools** cycles through
additional controls on smaller displays.

Motion clips and camera recordings share the same playback controls. Click
**Pause** or **Resume**, jump back ten seconds, or select **¼×**, **½×**,
**1×**, **2×** or **4×**. Click the timeline to seek, including while paused.
At the end, **Replay** starts the same footage from the beginning. A recording
from this recorder that has sound plays it through `ffplay` on the
workstation, from the displayed position, following pause, seeks and the
speed (pitch-preserving); **♪ Sound** mutes it and **♪ Muted** brings it
back. The picture and the sound are paced separately and resynchronise at
every pause, seek or speed change. Without `ffplay` the picture plays alone.

A motion clip or detection the recorder has not seen reviewed shows a dot
before its time. Right-click it and choose **Mark reviewed** (or **Mark new**);
the mark is stored with the recorder's events and shared with `kilix-nvr
reviewed`, the terminal review and the browser.

Right-click a live tile, playback picture, motion clip or recording to open the
camera's graphical menu. **Save as…** opens the Kilix desktop file picker in
the viewing user's Downloads folder. Choose a different folder or filename to
save there. Live tiles export the displayed frame as JPEG. Playback and
archive entries export the video file. Motion-only Frigate entries use the
recording segment covering the detection. The wall reports completion after
the entire copy is written.

During playback, **Previous** opens the older item and **Next** the newer
one from the same camera. When playback starts from Motion clips, the buttons
step between detections, including person detections. When it starts from
Camera recordings, they step between recording files.

**Custom detections**, between Motion clips and Detections, works like
Motion clips: a thumbnail card per custom detector for its newest finding,
`▸ name (count)`; click the name to expand a card per finding, and click a
card to open the camera's footage at that moment.

**Detections** lists retained human and animal clips across watched
cameras, newest first. Each row shows the detection time, camera, and label.
Click a row to play it or scroll this section to browse older detections.
**Camera recordings** uses two columns when its list is longer than the
panel and the panel is wide enough. Add or change a
camera's custom detectors with **Detectors** in the camera menu.

Drag the vertical divider to resize Live cameras. Drag either horizontal
divider on the right to resize Motion clips, Detections, or
Camera recordings. Each grip is centered on its divider. A highlighted guide tracks the pointer.
Release to resize the panels and save their proportions, or press Escape to
cancel the drag.

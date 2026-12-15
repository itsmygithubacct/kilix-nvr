# Commands

Every `kilix-nvr` command, the camera grid, the user service, the camera check and display launches. Moved from the README.

```sh
kilix-nvr add       <name>          # add policy for a camera in cameras.conf
kilix-nvr set       <name> <k=v>... # change any capability afterwards
kilix-nvr cameras                   # what exists and what each one is doing
kilix-nvr check     <name>          # verify fresh video without recording
kilix-nvr view      [name]          # one camera, or all configured cameras in a grid
kilix-nvr run       [name...]       # run camera policies until stopped
kilix-nvr service   install         # install the user recorder service and prune timer
kilix-nvr watch     <name>          # run one camera, honouring its config
kilix-nvr web user NAME             # create a browser login or reset its password
kilix-nvr web                       # serve the browser UI on loopback, port 8971
kilix-nvr web install-service       # enable the optional web user service
kilix-nvr web token add|remove|list [NAME]  # read-only JSON API tokens
kilix-nvr notify [check]            # hooks and MQTT for events (docs/integrations.md)
kilix-nvr notify install-service    # enable the optional notification user service
kilix-nvr events    [--since ...]   # query what happened (--unreviewed: new items only)
kilix-nvr review                    # review interface
kilix-nvr reviewed  <event>...      # mark review items seen; --clear makes them new
kilix-nvr play      <event-id>      # print the footage path; use view --replay to browse by time
kilix-nvr reanalyze <event>         # re-run detection over stored footage
kilix-nvr clip      <event>         # cut it out of the segments, -c copy
kilix-nvr export    <name> --from 08:00 --until 18:00 --speed 60  # timelapse of retained footage
kilix-nvr objects   <event>         # the things it was, not the frames
kilix-nvr zones     <name>          # a camera's zones and what they do
kilix-nvr zone      add|remove|paint <name> ...
kilix-nvr object-mask <name> <label|all> x,y,... | --clear | paint  # where a class is ignored
kilix-nvr object-masks <name>       # the classes masked on a camera
kilix-nvr prune                     # apply retention
kilix-nvr prune --set-cap-mb 500000 # save a global size cap; off removes it
kilix-nvr backup    <new-dir>       # recorder root and event history, while recording
kilix-nvr restore   [--check] <dir> # verify, then restore to the root it came from
kilix-nvr detector add porch plates mode=motion  # attach a custom detector
kilix-nvr detector list [porch]     # custom detectors, per camera
kilix-nvr findings [--detector plates]  # what custom detectors saw
kilix-nvr sweep [porch] [--budget S]    # run sweep detectors over retained video
```

There is no separate `record` or `detect` command: what a camera does is its
configuration, not an invocation.

`clip <event>` cuts an event out of the segments without re-encoding, and
`watch <name>` is what runs one camera in the foreground. A cut that fails,
here or in the recorder (`clip for event N failed: ...` in its log), says
why: no retained segment holds the event's start, the event has no start
time, footage missing between two times (a recorder restart during the
event), footage ending before the event did, or FFmpeg's exit status and
first error line. An event that
began while the recorder was restarting, before its new session's first
segment, is cut from where that footage begins.

When video ends early, automatic recording keeps the available portion
if it includes video from the event itself. The recorder checks the last
video packet before the requested end. Audio can continue through a
camera outage, and pictures can resume later in the same file.
The recorder logs a short cut and indexes it as `partial` in a separate
`.partial.mkv` file.
`play <event>` prefers a complete clip and warns before playing a partial
one. The JSON event fields `has_partial_clip` and `has_clip` distinguish
these recordings. A manual cut still requires the end of the event.
Neither mode joins separate recording sessions across a gap inside an
event. A single stream can still have missing or damaged frames.
In the wall's **Camera recordings** panel, expand the camera and select
**Partial** to watch a clip with a known start and video end. The wall
lists it separately from complete motion clips.

If recording stops unexpectedly, the next start closes interrupted events
using the last saved camera second and any later detections. If the
recorder stopped before it saved any activity, recovery keeps the
opening second and any later observations. In clips mode
the recorder also resumes outstanding cuts, including events that were
waiting for a segment to close. A saved clip or partial clip completes the
request. Recovery still needs the original footage.

To show all configured cameras together, use `kilix-nvr view --no-detect`.
Four cameras form a 2×2 grid; they are ordered by their configured names.
The grid displays up to nine available feeds from at most 64 configured
policies. Larger policy lists require a named view, which looks up the camera
directly without the grid's list limit.
Press `g` to toggle the grid, Tab to cycle cameras, and `q` to quit.
`--no-detect` disables viewer object detection; it does not change an existing
recorder's policy or disable the viewer's motion and sound processing.

**Viewing does not record.** New camera policies enable continuous recording and motion, with 14 days of retention.
Use `set` to select recording and retention, then `run` or the user service to
execute those policies. The event list and replay read this NVR's own store;
pointing a camera at another recorder's RTSP relay does not import that
recorder's history.

`kilix-nvr service install` creates missing user-unit directories, writes the
recorder and hourly retention units, then enables retention before restarting
the recorder. A retention setup failure returns an error and leaves an already
running recorder alone. Check `systemctl --user status kilix-nvr.service` and
`systemctl --user list-timers kilix-nvr-prune.timer` after installation.

The hourly job runs `prune` with no arguments, so the cap it enforces is the
one saved with `--set-cap-mb`; `--cap-mb N` applies N to one run only. Each
run prints the cap it used.

Service installation snapshots the resolved NVR and RTSP data roots, plus any
explicit `KILIX_OBJECT_DETECTOR`, `KILIX_SOUND_CLASSIFIER`, and
`KILIX_RTSP_FFMPEG` overrides, in `<NVR root>/state/service.env` with mode
`0600`. The recorder and retention job use the same file. Re-run installation
after changing these settings; a shell export alone does not update a running
service. Explicit saved settings take precedence over the optional Kilix
environment file. Removing the service preserves this file and recordings.

Before opening a view, `kilix-nvr check doorway --seconds 10` tests the configured
substream (or main stream when no substream exists). It succeeds only after at
least three decoded frames and a frame less than one second old. It opens a
short independent session, stops it on success, timeout or interruption, and
does not start recording, detection or an event database. The timeout accepts
1–60 seconds; FFmpeg startup probing and process cleanup can add a few seconds.
Diagnostics do not print the camera URL. A failure can mean a missing LAN route
or tunnel, an unavailable camera, rejected credentials, or a local FFmpeg issue;
it does not establish which of those failed.

On Plebian OS, `pleb displays launch DP-1 -- kilix nvr view doorway` opens the
viewer in its own Kilix window on the named display, when that display command
is available. The viewer follows terminal resizing up to 3840×2160 pixels,
including a window maximized after startup. Resizing replaces the presentation
canvas without restarting its camera decoders. Use `pleb displays list` for connector names. A camera on another
subnet still needs a working route or a private relay/tunnel before the viewer
can receive frames. Keep its endpoint in the private `kilix-rtsp` configuration,
not in a desktop launcher or this checkout.

## Custom detectors

A camera can run models besides the shared object detector, each live on the
whole frame, on motion crops, or as a sweep over retained segments. The hourly
prune unit also runs `sweep --budget 3000`. Design, command lookup and
settings: [custom-detectors.md](custom-detectors.md).

`kilix-nvr findings` lists what custom detectors saw, each with its id;
`kilix-nvr verdict ID agree|disagree|clear [--label CLASS]` records whether a
finding was right (the camera wall's right-click menu on a custom detection
does the same) for the training GUI to import.

`kilix-nvr train [PROJECT]` opens the training GUI: pull frames from the
recorder, label and review them, freeze datasets, train/evaluate/export
(here or on a GPU host set in `~/.config/kilix-nvr/training.json`), and
install a model as a custom detector on chosen cameras. Projects stay in
`~/.local/share/kilix-nvr/training/`. Details in
[custom-detectors.md](custom-detectors.md#training-a-detector).

## Camera wall controls

- **Detection boxes:** any right-click menu on the wall has **Hide detection
  boxes** / **Show detection boxes**. With boxes on, the recorder's
  detections and custom findings are drawn (label and score) over live
  pictures, recording playback and custom detection thumbnails; Frigate
  cameras use Frigate's own boxed picture. With them off, pictures are
  plain, and event thumbnails come from the clip rather than the stored
  snapshot, which has its box burned in. The choice is saved with the panel
  layout.
- **Maximize:** the □ button at the top right of the camera pane, Motion
  clips, Custom detections, Detections and Camera recordings fills the
  window with that pane; ▣ or Esc returns to the saved layout.
- **Live cameras:** two tiles to a row across the panel's full width; the
  wheel scrolls when they do not all fit. Drag a camera by its name onto
  another tile's left or top half to put it before that camera, right or
  bottom half to put it after; the order is saved with the layout, and new
  cameras join the end alphabetically.
- **Collapse all:** while any camera's list is open, the ⊟ button left of
  Camera recordings' maximize button folds every camera back to one line.
- **Loop:** playback controls include ⟳ Loop. It is on when a clip opens
  from Detections or Custom detections and plays the whole clip (for a
  recording segment over two minutes, from 10 seconds before the detection);
  motion clips and recordings open with it off.
- **Rotate:** right-click a camera's live picture (or a recording playing)
  and pick **↻ Rotate clockwise** or **↺ Rotate counter-clockwise**. The
  picture, its thumbnails and detection boxes turn on this wall; the choice is
  kept in `rotation.json` (see configuration.md).
- **Seeking and saving:** a row of ‹ 3s ‹ 2s ‹ 1s · 1s › 2s › 3s › buttons sits
  above the playback controls; the Left and Right arrow keys jump 5 seconds
  and Space pauses. **Save as…** in the controls saves the clip being played.
- **Notifications** appear in a band under the camera name, above the
  picture, clear of the playback controls and progress bar.
- **Timelapse:** a recorder camera's right-click menu has **Timelapse**,
  which renders the camera's timelapse on the recorder and plays it in the
  camera pane, looping ([timelapse.md](timelapse.md)).
- **Screensaver:** after a few idle minutes, detection pictures float over
  the wall until a key, a click or a new detection; settings in
  `display.json` (README, "Camera wall").
- **Manage cameras** while the camera manager is already open brings its
  window to the front.

## Optional USB Coral detector

`kilix-coral-install` sets up a USB Coral (Edge TPU) object detector. Nothing
ships with kilix-nvr or Plebian-OS: the script downloads libedgetpu and
tflite_runtime from feranick's builds, the SSDLite MobileDet COCO models and
labels from google-coral/test_data, and numpy and Pillow from PyPI, each at a
pinned URL, and refuses any file whose size or SHA-256 differs
(`kilix-coral-install --print-pins` lists them). tflite_runtime has no build
for Python 3.13, so it uses python3.12 or python3.11 from PATH, or a
uv-managed 3.12.

```sh
kilix-coral-install --udev --service   # runtime, device rule (sudo), service drop-in
systemctl --user restart kilix-nvr
```

The runtime lands in `~/.local/gpu_terminal/runtimes/coral-detector` and is
self-tested before it replaces anything. The adapter answers on the same
detector pipe as the CPU detector. If the Coral is missing or busy it says so
on stderr and runs the CPU build of the same model; `KILIX_CORAL=off` forces
that. `kilix-coral-install --uninstall` removes the runtime and the drop-in.

The runtime also holds `serve`, which owns the Coral and shares it with
custom detectors trained for the Edge TPU (docs/custom-detectors.md, "On a
USB Coral"); `serve --status` says what it has loaded.

## Browser interface

Use `kilix-nvr web --port PORT` to change the loopback port, and `--bind`
with `--tls-cert` and `--tls-key` to serve HTTPS on another address. Place
options before `install-service` to persist them. See [Browser access](web.md) for
HTTPS proxy setup, live view, review filters, recordings and MP4 export.

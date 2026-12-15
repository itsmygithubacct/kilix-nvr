# Dependencies, configuration and data

What the recorder needs at build and run time, where inference runs, where its data lives and how camera secrets are kept. Moved from the README.

## Dependencies

A C11 compiler, POSIX, pthreads, and development headers and libraries for SQLite, zlib and OpenSSL (Debian packages `libsqlite3-dev`, `zlib1g-dev` and `libssl-dev`; OpenSSL checks `rtsps://` camera certificates). At runtime: the
`ffmpeg` binary and a detector command. No ML library is linked, and no
accelerator runtime — those live behind the detector command, wherever it runs.

**Where inference runs is an environment variable**, since it is a property of
the host rather than of a camera:

```sh
KILIX_OBJECT_DETECTOR="ssh gpubox kilix-look-detect"
KILIX_SOUND_CLASSIFIER="$HOME/.venvs/audio/bin/python \
                        /usr/local/bin/kilix-listen-classify"
```

Unset, each falls back to the bundled tool — beside the binary if `make
install` put it there, else in the checkout's `tools/`, else on `PATH`. The
bundled object helper runs `kilix yolox run`: it checks the selected installed
YOLOX model, agreement and runtime before starting inference. Prepare that
runtime with `kilix install yolox`; recording never installs a model or
answers its agreement prompt. Missing or invalid runtime state reports a
detector failure while motion recording remains available. An explicit
`KILIX_OBJECT_DETECTOR` continues to select your own command. Both overrides
are split on spaces with no quoting: a path containing a space needs a wrapper
script, which is a smaller surprise than half-implemented shell quoting.

## Configuration and data

Recorder policy, recordings, the event index, state and logs live outside this
repository under `~/.local/gpu_terminal/kilix-nvr/`. Override that root with
`KILIX_NVR_HOME`, using an absolute path. Missing parent directories are
created privately; a relative override is refused instead of silently opening
the default store. Camera names and URLs are shared with `kilix-rtsp` through
`~/.local/gpu_terminal/kilix-rtsp/config/cameras.conf` (root override:
`KILIX_RTSP_HOME`). Define the URL there before adding NVR policy for its name.
For a private local relay, a minimal camera definition is:

```ini
[camera "doorway"]
main = rtsp://127.0.0.1:18554/doorway
sub = rtsp://127.0.0.1:18554/doorway
```

The example requires an existing relay at that address. Keep the file mode
`0600` and its component directories `0700`; then run `kilix-nvr add doorway`,
`kilix-nvr check doorway`, and `kilix-nvr view doorway`. Adding policy starts
continuous recording kept for 14 days (`retain_days`) with motion detection
and audio recording enabled. Object and sound detection start disabled.
Use `set <name> record=clips` for event clips or `record=off` to disable recording.

**Camera configuration is a secret file.** RTSP URLs embed credentials as
`rtsp://user:password@host/path`, so it lives outside the work tree, is refused
unless owned by you with no group or world permission bits, and is redacted
everywhere it would otherwise be shown — logs, event records, error messages
and the detector handoff included.

### Secure camera streams

FFmpeg doesn't check RTSPS certificates. Its RTSPS demuxer ignores
`tls_verify`, so on its own it sends requests and credentials to any server
that answers. For an `rtsps://` camera, kilix-rtsp opens and checks the TLS
connection itself. FFmpeg gets plain RTSP to a loopback relay of that checked
connection. Every process that opens the camera goes through the relay: the
recorder's decode and archive, its sound listener, `check`, `view` and the
wall's snapshots. Each reconnection is checked again. A camera that fails the
check gets no request. The reason, without credentials, appears in `kilix-nvr
check` and in the camera's FFmpeg log, for example:

```
kilix-nvr: TLS to cam1.example.invalid:322 refused: certificate rejected: self-signed certificate
```

Choose the check per camera in `cameras.conf`:

```ini
[camera "porch"]
main = rtsps://USER:PASSWORD@cam1.example.invalid/stream1
# Default: the chain must reach a trusted CA and the certificate must name
# the host. tls_ca uses a private CA bundle instead of the system store.
tls = verify
tls_ca = /etc/kilix/camera-ca.pem

[camera "cam2"]
main = rtsps://USER:PASSWORD@cam2.example.invalid/stream1
# The camera's own self-signed certificate, accepted by its SHA-256
# fingerprint (implies tls = pin).
tls_pin = sha256:AB:CD:...:EF

[camera "legacy"]
main = rtsps://USER:PASSWORD@cam3.example.invalid/stream1
# Explicit opt-out: FFmpeg's own TLS, which checks nothing.
tls = insecure
```

Read a pin from the camera's certificate over a path you trust, with
`openssl x509 -noout -fingerprint -sha256 -in cert.pem`. A refused pin reports
the fingerprint the server presented. Settings belong to the endpoint (host
and port), so cameras on one endpoint must agree. The camera manager keeps
these lines when you edit a camera's URLs. Before upgrading, add `tls_pin`,
`tls_ca` or `tls = insecure` to every `rtsps://` camera that a public CA
doesn't vouch for. Until you do, those cameras are refused, and `check` says
so.

The camera sees requests addressed to the relay (`rtsp://127.0.0.1:PORT/...`)
rather than to its own name. Digest authentication still works, because it is
computed over that address. A camera that insists on its own host name in the
request needs `tls = insecure`.

## Damaged video frames

When damaged pictures cause motion alerts, try
`kilix-nvr set cam1 strict_decode=on`
and reload the recorder. Strict decoding asks FFmpeg to reject damaged
video frames and uses a single decoder thread to limit how far errors
spread. It can skip pictures and reduce throughput on large streams.
Check live motion and frame rates before enabling it on other cameras.
The default is off. The recorder keeps the original encoded video,
including any damaged packets, in the archive.

## Motion masks

Use **Paint motion mask** to exclude areas such as a changing clock or a
flashing light. The recorder and standalone viewer exclude painted pixels
before shrinking the frame for motion detection. Movement just outside the
painted edge can still trigger an event. The original picture remains
visible in recordings and on the wall.

## Camera rotation on the wall

`<KILIX_NVR_HOME>/rotation.json` (by default
`~/.local/gpu_terminal/kilix-nvr/rotation.json`) turns a camera's picture on
the camera wall of that machine, in degrees clockwise:

```json
{"porch": 90, "garden": 270}
```

Values are 90, 180 or 270; anything else is ignored. The wall's right-click
**Rotate** options write this file. Recording and detection are unaffected:
only the view turns.

## RTSP relay and Birdseye

To serve camera feeds, create `relay.json` under `KILIX_NVR_HOME` (the
recorder root described above). Use mode `0600` and restart the recorder.
An empty JSON object enables anonymous RTSP over TCP on `127.0.0.1:8554`.
Removing the file disables client access on the next start.

```json
{
  "address": "127.0.0.1",
  "port": 8554,
  "birdseye": true
}
```

| Setting | Meaning |
| --- | --- |
| `address` | IPv4 or IPv6 listener address. Use a LAN interface address to allow clients on that network. |
| `port` | TCP port, 1–65535. Default 8554. |
| `user`, `password` | Optional pair of strings for read access to every published path. Choose a username other than `any`. |
| `birdseye` | Publish the activity mosaic at `/birdseye`. Defaults to false. Reserve that camera name when enabled. |

For a camera named `front`, open `rtsp://127.0.0.1:8554/front` (main)
or `rtsp://127.0.0.1:8554/front/sub` in a TCP-capable client such as VLC
or Frigate. Enter relay credentials in the client when configured. Each
path carries the camera's encoded tracks, including available audio.
A single configured tier serves both paths. Only cameras selected for the
current recorder run are published.

Birdseye uses the recorder's decoded frames and stays black while idle.
Motion that passes the camera's zone filters and accepted object detections
keep the camera visible for ten seconds. Active tiles share a 640×360
H.264 stream at five frames per second. The layout updates as cameras
enter or leave, including when shared-memory publishing is disabled.

The relay requires MediaMTX v1.12.3 or newer. The tested releases are
v1.12.3 and v1.22.1. To install v1.22.1 on Linux, run the following in
an empty directory. Select `amd64` for x86-64 or `arm64` for AArch64.

```sh
(
  set -eu
  arch=amd64
  version=v1.22.1
  archive="mediamtx_${version}_linux_${arch}.tar.gz"
  url="https://github.com/bluenviron/mediamtx/releases/download/$version"
  curl -fLO "$url/$archive"
  curl -fLO "$url/checksums.sha256"
  sha256sum --check --ignore-missing checksums.sha256
  tar -xzf "$archive" mediamtx
  sudo install -m 0755 mediamtx /usr/local/bin/mediamtx
  /usr/local/bin/mediamtx --version
)
```

Include the installation directory on the recorder service's PATH.
The generated configuration disables Media-over-QUIC on releases that
include it, so only the configured RTSP listener opens.
Birdseye also requires Python Pillow and
an FFmpeg build with the libx264 encoder. The recorder starts and stops
its own MediaMTX process. With client access disabled, RTSP sound detection
and URLs shared across camera definitions use a private, authenticated
loopback listener on an ephemeral port and also require MediaMTX. A single
camera with video recording and motion detection can use FFmpeg directly.

At boot, the recorder can start before the network has its configured
address. The relay waits up to seven seconds for that address to appear.
Loopback and wildcard listeners start immediately. If the address stays
unavailable, the recorder reads cameras directly for that run.

MediaMTX refuses some camera streams that FFmpeg reads. For a synthetic
H.264 and AAC Main camera, v1.22.1 reports
`invalid SDP: media 2 is invalid: invalid AAC config: 0A08`.
The relay checks each camera when it starts. For a
refused camera, it runs one FFmpeg that reads the camera, copies the
video unchanged, converts the audio to AAC-LC and publishes the result
on the camera's paths. The recorder log names such cameras with
`relay converts audio to AAC-LC`. Their archives hold the camera's own
video and AAC-LC audio, and the camera still serves one session. If that
FFmpeg cannot publish within ten seconds, for instance because it cannot
decode the audio, the recorder reads the camera directly and logs
`reading directly; relay source unavailable`. This check adds up to fifteen
seconds to startup, only when a camera is refused. MediaMTX then restarts
once, so other cameras reconnect once, one session at a time. The
converter's local publish login appears in its command line. It is
generated for each run, allows publishing only to that camera's path and
only from this host, and grants no read access.

The relay monitors video frame counts for each audio conversion publisher.
It allows 30 seconds for the first frame and 12 seconds between advances
after that. If a publisher exits or stalls after ten seconds of advancing
video, the relay retries immediately with a shorter input probe. A failed
start or a brief burst of video gets the usual three-second delay and full
probe. Other publishers continue running. The log identifies the affected
camera and reports when the publisher sends video again. Recording can
resume once the reader reconnects and receives a keyframe. Readers of
the local relay wait at most two seconds between connection attempts.
Direct camera connections retain their normal retry delays.

Run `make test-relay` with those dependencies installed to exercise the
relay using local synthetic camera feeds.

## Sound events per camera

With `sound_events=on` a camera hears all nine sound classes (speech, shout,
dog, glass, alarm, siren, gunshot, vehicle, knock) at the classifier's
score bar: 0.5, or the per-class file named by `KILIX_SOUND_THRESHOLDS`
(`class=score` lines). Each camera can narrow both:

```sh
kilix-nvr set yard sound_events=on sound_labels=dog,glass,alarm \
    sound_thresholds=dog:0.65,glass:0.3
kilix-nvr set yard sound_labels= sound_thresholds=   # back to all, at the defaults
```

`sound_labels` lists the classes that open and extend events on this
camera; any other class is ignored there. `sound_thresholds` sets the score
a class needs on this camera, from 0 to 1, over the defaults; classes it
does not name keep theirs. A sound event's detections carry the class as
their label, so `alert_labels=person,glass` makes breaking glass an alert
and `detection_labels` can list sound classes too (see
[review severity](zones-and-tracking.md#review-severity)). The camera
manager offers both settings, and a running recorder picks them up when
changes are applied.

## Recording retention

To keep a week of activity on the front camera, run:

```sh
kilix-nvr set front record=motion retain_days=7
kilix-nvr cameras
kilix-nvr prune --dry-run
```

Reload the recorder after changing its policy. In motion recording mode it
writes continuous segments and runs motion detection. The hourly prune keeps
whole segments overlapping a detected motion region or an event, including
ten seconds on either side. A sound or custom detector event can therefore
preserve video even when the scene is still. Segments written in the last two
minutes stay in the cache so rotation and detection can finish.

| `retain_mode` | Segments kept inside the retention window |
| --- | --- |
| `all` (default) | All segments for continuous recording. With `record=motion`, the motion rule applies. |
| `motion` | Detected movement or an open or closed event, with padding. Also keeps segments with gaps in motion samples as described below. |
| `active_objects` | A confirmed, nonstationary tracked object observed during the segment or its padding. Enable object detection for this mode. |

In `motion` mode, a recorder delay can leave video with missing motion
samples. Prune keeps a segment if a missing second falls inside it and the
recorder has readings on both sides within the segment or its ten seconds
of padding. A gap confined to the padding keeps no extra video. This check
requires per-second region flags and creates no event or alert. Age and
storage limits still apply.

`kilix-nvr cameras` shows the effective mode. Motion and continuous cameras
use their existing `retain_days` (14 on a new camera). Zero disables age
expiry and still applies the selected activity filter. With `record=clips`,
the two-hour cutting buffer is preserved and the filter applies to full
video kept longer with `video_days`. Events and snapshots keep their own age
rules. For footage recorded before activity flags existed, prune uses the
recorded motion level and treats tracked observations as potentially active.

## Archive backup and restore

`kilix-nvr backup DIR` copies the whole recorder root (`KILIX_NVR_HOME`) into
`DIR`, a new directory it creates with mode `0700`. Every SQLite database —
the event history in `state/events.db`, camera policy, browser logins,
training projects — goes through SQLite's online backup API, so rows the
running recorder has committed but not yet checkpointed out of its
write-ahead log are kept; a plain copy of an open database can lose them.
If `state/events.db` links to a database on another disk, the backup
includes a standalone database. Restore puts that database inside the
restored recorder root.
Media, segments, stills, masks and zones are copied as they are, with their
private permissions. A `manifest.json` with each file's size and SHA-256 is
written last, so a backup without one was cut short. The recorder may keep
running: a segment still being written is copied as far as it has got, and
footage retention removes while the copy runs is skipped and counted.

```sh
kilix-nvr backup /backups/nvr-2026-12-03
kilix-nvr restore --check /backups/nvr-2026-12-03   # verify only
```

To restore, stop the recorder service and move the old root aside (or lose
it), then run `kilix-nvr restore DIR` with the same `KILIX_NVR_HOME` the backup
was taken from. Restore verifies every file against the manifest and every
database with SQLite's integrity check before it writes anything, builds the
root beside its final location and renames it into place, so a damaged backup
restores nothing. It refuses a different root, since media rows hold absolute
paths, and refuses to merge into an existing one.

Your own backup tooling can do the same by hand: take a consistent
filesystem snapshot of the root, or copy each database with SQLite's online
backup API (Python `sqlite3.Connection.backup`, or the sqlite3 shell's
`.backup`) and the rest of the root with its layout and permissions, then
restore both together under the original absolute path before starting the
recorder.

The camera URLs live in kilix-rtsp's `cameras.conf`, outside the recorder
root. They carry credentials, so the backup leaves them out; keep a separate
private copy of that file.

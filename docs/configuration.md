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
on; object detection and audio stay off until configured. `set <name> record=clips` or `record=off`
changes that.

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

[camera "garage"]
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

## Archive backup and restore

Take a consistent filesystem snapshot of the full recorder root, or quiesce writers while copying the media and databases. Back up every database under `state/` using SQLite’s online backup API (Python `sqlite3.Connection.backup`) or the sqlite3 shell’s `.backup` command. A plain copy of an open database can omit committed WAL records. Preserve directory layout and private permissions. Restore the database backups and media together under the original absolute recorder path before starting it, since media rows can contain absolute paths. Keep a separate private backup of the stream definitions.

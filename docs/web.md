# Browser access

Create a local login and start the web interface as the user who runs the recorder.

```sh
kilix-nvr web user operator
kilix-nvr web
```

Open **http://127.0.0.1:8971** and sign in. The password prompt asks twice.
Run the user command again to reset a password and revoke that user's sessions.
Each login can view every camera, export recordings and mark shared review items.
Sessions expire after twelve hours. Sign out revokes the current session.

The web listener is off by default. It uses the Python standard library,
Pillow for live JPEG encoding, the installed recorder display library and
FFmpeg/ffprobe for archived media. The recorder and browser service must
share the same recorder account, data directories and shared-memory namespace.
The web process reads the recorder's event index and writes only review
marks to it. It keeps salted scrypt password hashes and session and API
token digests in private `state/web.db` under `KILIX_NVR_HOME`. Review marks
an earlier version kept in `web.db` move to the event index the next time
the web interface starts.

## Run at login

```sh
kilix-nvr web install-service
systemctl --user status kilix-nvr-web.service
systemctl --user disable --now kilix-nvr-web.service
```

The installer starts a separate systemd user service and preserves explicit
`KILIX_NVR_HOME` and `KILIX_RTSP_HOME` settings. To change the port, use
`kilix-nvr web --port 8972 install-service`. The recorder's service installer
leaves browser access off.

## Access from another computer

For private access over SSH, forward a loopback port and open the same URL
on the workstation.

```sh
ssh -N -L 8971:127.0.0.1:8971 recorder.example
```

For HTTPS, terminate TLS at a reverse proxy on the recorder, forward the
entire site to the loopback listener, and enable Secure session cookies.

```sh
kilix-nvr web --secure-cookie install-service
```

For example, with DNS and a certificate configured for your recorder, this
Caddy site forwards all routes and flushes live frames as they arrive.

```caddyfile
recorder.example {
    reverse_proxy 127.0.0.1:8971 {
        flush_interval -1
    }
}
```

## Live, review and recordings

- **Live** shows a grid of JPEG previews. Select a camera for a four-frame-per-second
  MJPEG stream. The recorder publishes frames when running with its default
  settings. An offline camera or a recorder running with `--no-publish` has
  no preview. Opening a tile reads only the shared ring.
- **Review** lists events and custom detector findings newest first. Filter
  by camera, type, review state, exact label, zone or recorder-local date.
  Alerts and detections follow each camera's `alert_labels`, `alert_zones`
  and `detection_labels` (see
  [review severity](zones-and-tracking.md#review-severity)). To further limit
  alerts to some zones, start with e.g. `kilix-nvr web --required-zone yard`
  and repeat the option for additional zones; an alert outside them appears
  as a detection. Custom findings show their detector and label. Their
  thumbnails use a labelled frame or retained footage when available. New
  items have a yellow edge. **Mark reviewed** and **Mark new** change one
  item; **Mark all reviewed** marks every new item the current camera, type,
  label, zone and date filters list. Marks are shared with `kilix-nvr
  reviewed`, the terminal review and the camera wall.
- **Recordings** opens a camera and date. The green timeline shows retained
  intervals. Select a time or choose a recording, then press **Play**.
  Choosing a recording plays the whole file, including pre-roll. Selecting
  a time prepares the MP4 from that moment using the file's clock. This
  also avoids converting the beginning of a long clip when you only need
  the end. Segment markers use the recorder's
  rotation times and the nominal minute length when the next boundary is unknown.
  An entry marked **partial** spans the saved video, including pre-roll.
  An interruption during one event can leave several partial clips. The
  automatic recorder saves each continuous section separately. The timeline
  shows each section with known start and end times and leaves gaps between
  them. Individual frames can still be missing within a recording.
  The command `kilix-nvr play ID` selects the first available section when
  there is no complete clip. A manual cut still requires continuous footage.
- **Export MP4** downloads the retained parts between **From** and **Until**.
  The fields accept a range across midnight. Calendar filters use recorder
  dates and displayed times use the browser's local timezone. The server
  probes actual video lengths, trims partial segments, joins across rotations
  and skips recording gaps. Where sources overlap, the server prefers
  continuous segments, then complete clips, then partial clips. It uses a
  saved packet timestamp to align clips. For older complete clips without
  one, it estimates pre-roll from the event duration and clip length.
  Exports transcode to H.264 with AAC when audio is present. **Speed**
  turns the range into a silent timelapse at 10x to 1800x (see
  [timelapse](timelapse.md#a-stretch-of-footage-sped-up)); the download is
  named `timelapse-xN.mp4`. Allow temporary
  space under the recorder's state directory for the encoded parts and MP4.
  Files are removed when the request finishes. The newest segment becomes
  available once it passes the archive adapter's 65-second age threshold.

## JSON API

The same listener serves a read-only JSON API under `/api/v1/` for scripts
and home automation. Every route is `GET` and nothing changes the recorder.
Create a token for each client; it is printed once and only its digest is
kept in `state/web.db`.

```sh
kilix-nvr web token add home-assistant   # prints the token
kilix-nvr web token list                 # names and creation times
kilix-nvr web token remove home-assistant
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8971/api/v1/events?limit=10
```

A browser session also works, so the routes can be opened while signed in.
`kilix-nvr web` starts once a login or a token exists.

| route | returns |
| --- | --- |
| `/api/v1/cameras` | `[{"name", "latest_url"}]` |
| `/api/v1/cameras/NAME/latest.jpg` | the camera's current preview frame |
| `/api/v1/events` | `{"items": [...], "more": bool}`, newest first |
| `/api/v1/events/ID` | one event with its tracked `objects` and linked `findings` |
| `/api/v1/events/ID/snapshot.jpg` | full-size snapshot, else the still or a frame of its footage |
| `/api/v1/events/ID/clip.mp4` | H.264 MP4 of the event's retained footage, to now while open |
| `/api/v1/findings` | custom detector findings, `{"items": [...], "more": bool}` |
| `/api/v1/findings/ID/snapshot.jpg` | the finding's labelled frame or footage |

Events have the fields of the MQTT `kilix/events` messages
([integrations](integrations.md#topics)) plus `snapshot_url`, `clip_url`
and their review state: `reviewed` (true once someone marked the event
reviewed in the browser, the terminal review, the camera wall or with
`kilix-nvr reviewed`) and `reviewed_at` (Unix seconds of that mark, else
null). Filter `/api/v1/events` with `camera`, `label`, `zone`, `severity`,
`reviewed` (`true` or `false`), `after` and `before` (Unix seconds, start
time), and
`/api/v1/findings` with `camera`, `detector`, `label`, `after` and
`before`. Page with `limit` (1 to 1000, default 100) and `offset`; `more`
is true when another page exists. Clip exports share the two-export limit
with the browser, so a third answers 429.

### Listening address

The listener binds to 127.0.0.1 unless `--bind ADDRESS` names another IP
address. Off loopback it serves only HTTPS, and needs `--tls-cert FILE` and
`--tls-key FILE`. Session cookies are then marked Secure. Every API request
needs a token or a session wherever the listener is bound.

```sh
kilix-nvr web --bind 192.0.2.10 --tls-cert /path/fullchain.pem --tls-key /path/key.pem
```

`--api-without-token` lets any client of a loopback listener read the API
without a token, for a client on the recorder itself. Other accounts on the
same machine can then read events, pictures and footage, and so can anyone
reaching a reverse proxy that forwards to the listener. Do not combine it
with a proxy. The option is refused with a non-loopback `--bind`, and the
browser interface still requires a login.

Options given before `install-service` are kept in the user service.

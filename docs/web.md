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
The web process reads the recorder's event index. It keeps salted scrypt
password hashes, session token digests and review marks in private
`state/web.db` under `KILIX_NVR_HOME`.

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
  by camera, type, exact label, zone or recorder-local date. A person or car
  makes an event an alert. To require one of several zones for that label,
  start with e.g. `kilix-nvr web --required-zone yard`. Repeat the option for
  additional zones. Other events appear as detections. Custom findings show
  their detector and label. Their thumbnails use a labelled frame or retained
  footage when available. **Mark reviewed** persists across logins.
- **Recordings** opens a camera and date. The green timeline shows retained
  intervals. Select a time or choose a recording, then press **Play**. The
  player seeks within the prepared MP4. Segment markers use the recorder's
  rotation times and the nominal minute length when the next boundary is unknown.
- **Export MP4** downloads the retained parts between **From** and **Until**.
  The fields accept a range across midnight. Calendar filters use recorder
  dates and displayed times use the browser's local timezone. The server
  probes actual video lengths, trims partial segments, joins across rotations
  and skips recording gaps. Continuous segments take precedence where clips
  overlap. Older event clips omit their exact pre-roll start in the index,
  so the server estimates it from the event duration and clip length.
  Exports transcode to H.264 with AAC when audio is present. Allow temporary
  space under the recorder's state directory for the encoded parts and MP4.
  Files are removed when the request finishes. The newest segment becomes
  available once it passes the archive adapter's 65-second age threshold.

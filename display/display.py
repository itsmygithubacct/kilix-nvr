"""Kilix camera wall and recording browser."""

import argparse
import concurrent.futures
import configparser
import ctypes as C
import datetime as dt
import http.client
import io
import json
import math
import os
import shlex
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import weakref
from collections import OrderedDict
from pathlib import Path

from archive import clip_times, read_archive
from export_media import copy_media, media_item, suggested_name
import screensaver

HERE = Path(__file__).resolve().parent
CONFIG = (
    Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    / "kilix-nvr/display.json"
)


def rotation_path():
    """Per-camera view rotation: <KILIX_NVR_HOME>/rotation.json, e.g.
    {"porch": 90} -- degrees clockwise, one of 0, 90, 180, 270."""
    home = os.environ.get("KILIX_NVR_HOME")
    return (Path(home) if home else Path.home() / ".local/gpu_terminal/kilix-nvr") / "rotation.json"


def load_rotations(path):
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {name: value % 360 for name, value in raw.items()
            if isinstance(name, str) and isinstance(value, int)
            and not isinstance(value, bool) and value % 90 == 0 and value % 360}


def save_rotations(path, rotations):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
        try:
            json.dump(dict(sorted(rotations.items())), f, indent=1)
            f.write("\n")
            f.flush()
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


def rotate_box(degrees, x, y, w, h):
    """A box (0..1 of the frame) after turning the frame `degrees` clockwise."""
    if degrees == 90:
        return 1 - y - h, x, h, w
    if degrees == 180:
        return 1 - x - w, 1 - y - h, w, h
    if degrees == 270:
        return y, 1 - x - w, h, w
    return x, y, w, h


def tls_input(path):
    """FFmpeg options that make an https:// recording check its server.

    FFmpeg's HTTPS does not check certificates unless asked.  Ask, against
    the same trust the Frigate metadata requests use: SSL_CERT_FILE when
    set, else the system store.
    """
    if not str(path).lower().startswith("https://"):
        return []
    options = ["-tls_verify", "1"]
    if os.environ.get("SSL_CERT_FILE"):
        options += ["-ca_file", os.environ["SSL_CERT_FILE"]]
    return options


def request(url, params=None, raw=False):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    # Full-resolution previews and recording inventories have different bounds.
    limit = 8 * 1024 * 1024 if raw else 32 * 1024 * 1024
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            expected = getattr(response, "length", None)
            body = response.read(limit + 1)
    except http.client.HTTPException as exc:
        raise OSError("Incomplete source response") from exc
    if len(body) > limit:
        raise ValueError("Frigate response too large")
    if isinstance(expected, int) and len(body) < expected:
        raise OSError("Incomplete source response")
    return body if raw else json.loads(body)


TIMELAPSE_FPS = 8
BACKGROUND = (0x10, 0x17, 0x1C, 255)
NOTHING = ()  # one shared empty result, so unchanged inputs compare equal by id


_text_font_class = None


def text_font(font):
    """`font` with its rendered text kept: the wall draws the same labels
    every frame, and rendering glyphs was the largest part of a frame."""
    global _text_font_class
    if _text_font_class is None:
        from PIL import ImageFont

        class TextFont(ImageFont.FreeTypeFont):
            LIMIT = 4096

            def getmask2(self, text, mode="", *args, **kwargs):
                key = (text, mode, args, tuple(sorted(kwargs.items(), key=lambda kv: kv[0])))
                try:
                    return self.rendered[key]
                except (AttributeError, TypeError, KeyError):
                    pass
                result = super().getmask2(text, mode, *args, **kwargs)
                try:
                    cache = self.__dict__.setdefault("rendered", {})
                    if len(cache) >= self.LIMIT:
                        cache.clear()  # clocks and timestamps keep changing
                    cache[key] = result
                except TypeError:  # an unhashable argument: draw uncached
                    pass
                return result

            def font_variant(self, **kwargs):
                return text_font(super().font_variant(**kwargs))

        _text_font_class = TextFont
    if not isinstance(font, _text_font_class):
        font.__class__ = _text_font_class
    return font
LOOP_WHOLE_CLIP = 120  # seconds; shorter clips loop from their start
LOOP_LEAD_IN = 10
ROTATE_ACTIONS = {"↻ Rotate clockwise": 90, "↺ Rotate counter-clockwise": 270}
SEEK_KEYS = {0xE006: -5, 0xE007: 5}  # Left / Right arrow


class PreviewFile:
    """Keep a private local preview alive while a player or export uses it."""
    def __init__(self):
        directory = tempfile.TemporaryDirectory(prefix="kilix-preview-",
            dir=os.environ.get("XDG_RUNTIME_DIR") or None)
        # Both the player and an export can own the same preview. Release
        # its directory only when the last user has dropped the preview.
        self.cleanup = weakref.finalize(self, directory.cleanup)
        self.path = Path(directory.name) / "preview.mp4"

    def __fspath__(self):
        return os.fspath(self.path)


class LocalFrames:
    """The local recorder's published frames, one ring attachment per camera.

    A Kilix tile on the recorder's own machine reads the frame the recorder
    already decoded instead of opening another camera session and decoder for
    every picture. latest() returns None when there is no local publisher.
    A live publisher with no fresh frame raises TimeoutError so the wall
    keeps the previous picture and its original timestamp."""
    WIDTH, HEIGHT = 640, 360  # the recorder's decode size
    FRESH_MS = 2000
    WAIT = 1.0  # for the first frame after attaching

    def __init__(self, path=HERE / "frames.so"):
        self.lock = threading.Lock()
        self.rings = {}
        try:
            lib = C.CDLL(str(path))
        except OSError:
            self.lib = None
            return
        lib.frames_open.argtypes = [C.c_char_p]
        lib.frames_open.restype = C.c_void_p
        lib.frames_close.argtypes = [C.c_void_p]
        lib.frames_close.restype = None
        lib.frames_read.argtypes = [C.c_void_p, C.c_void_p, C.c_size_t,
                                    C.POINTER(C.c_ulonglong)]
        lib.frames_read.restype = C.c_int
        self.lib = lib

    def _drop(self, cam):
        ring = self.rings.pop(cam, None)
        if ring:
            self.lib.frames_close(ring)

    def latest(self, cam):
        from PIL import Image

        if self.lib is None:
            return None
        size = self.WIDTH * self.HEIGHT * 4
        pixels = bytearray(size)
        buffer = (C.c_char * size).from_buffer(pixels)
        sequence = C.c_ulonglong()
        deadline = time.monotonic() + self.WAIT
        reattached = False
        while True:
            with self.lock:
                ring = self.rings.get(cam)
                if ring is None:
                    ring = self.lib.frames_open(os.fsencode(cam))
                    if not ring:
                        return None
                    self.rings[cam] = ring
                    reattached = True
                age = self.lib.frames_read(ring, buffer, size, C.byref(sequence))
                if not 0 <= age < self.FRESH_MS and not reattached:
                    # Gone quiet: the recorder may have restarted under the
                    # same name, so look the ring up again.
                    self._drop(cam)
                    continue
            if 0 <= age < self.FRESH_MS:
                break
            # Attached just now: the recorder copies the next frame in.
            if time.monotonic() >= deadline:
                with self.lock:
                    self._drop(cam)
                # Reattaching succeeded, so a live recorder still owns
                # this feed. A direct snapshot would open a second camera
                # session during recovery. The next poll checks again.
                raise TimeoutError("Waiting for a fresh recorder frame")
            time.sleep(0.05)
        del buffer
        image = Image.frombuffer("RGBA", (self.WIDTH, self.HEIGHT), bytes(pixels),
                                 "raw", "BGRA", 0, 1)
        return image.convert("RGB").resize((480, 270), Image.BILINEAR)


def frigate_base(settings):
    """The Frigate API base from display.json, or "" for none: Frigate is
    optional, and an absent, empty or blank frigate_url means this wall
    makes no request to any Frigate at all."""
    url = settings.get("frigate_url")
    return url.strip().rstrip("/") if isinstance(url, str) else ""


class Sources:
    def __init__(self, settings):
        self.api = frigate_base(settings)
        self.host = settings.get("recorder_ssh")
        self.ssh = (
            ["ssh", "-oBatchMode=yes", "-oConnectTimeout=4", "--", self.host]
            if self.host
            else []
        )
        self.screensaver = settings.get("screensaver")
        self.object_ids = {False: {}, True: {}}
        self.object_clips = {False: {}, True: {}}
        self.archive_script = (HERE / "archive.py").read_bytes()
        self.local_frames = None
        self.local_frames_lock = threading.Lock()

    def timelapse(self, camera, fps=TIMELAPSE_FPS):
        """Render a camera's timelapse where its pictures are (the recorder,
        over SSH when remote) and return (private local preview, picture count)."""
        preview = PreviewFile()
        try:
            if self.host:
                # Stream the movie out of a private directory. The remote
                # shell owns cleanup even when the client disconnects.
                script = ('set -e; umask 077; PATH="$HOME/.local/bin:$PATH"; '
                          'd=$(mktemp -d) || exit 1; '
                          "trap 'rm -f \"$d/preview.mp4\"; rmdir \"$d\"' EXIT; "
                          f'kilix-nvr timelapse export {shlex.quote(camera)} '
                          f'"$d/preview.mp4" --fps {int(fps)} >/dev/null; '
                          'cat -- "$d/preview.mp4"')
                with preview.path.open("wb") as out:
                    subprocess.run(self.ssh + [script], stdout=out, stderr=subprocess.PIPE,
                                   timeout=180, check=True)
                listing = self.ssh + ['PATH="$HOME/.local/bin:$PATH" ' +
                                      shlex.join(["kilix-nvr", "timelapse", "list", camera])]
            else:
                binary = os.environ.get("KILIX_NVR_EXECUTABLE", "kilix-nvr")
                subprocess.run([binary, "timelapse", "export", camera, preview.path,
                                "--fps", str(int(fps))], capture_output=True, timeout=180, check=True)
                listing = [binary, "timelapse", "list", camera]
            count = subprocess.run(listing, capture_output=True, timeout=30, check=True)
            return preview, len(count.stdout.splitlines())
        except BaseException:
            preview.cleanup()
            raise

    def archive(self, action, camera="", stamp=""):
        args = [action] + ([camera] if camera or stamp else [])
        if stamp:
            args.append(str(stamp))
        binary = action in ("snapshot", "thumbnail", "frame", "finding_thumbnail")
        if self.host or binary:
            cmd = (
                self.ssh + [shlex.join(["python3", "-I", "-", *args])]
                if self.host
                else ["python3", "-I", "-", *args]
            )
            data = subprocess.run(
                cmd,
                input=self.archive_script,
                capture_output=True,
                timeout=18,
                check=True,
            ).stdout
            return data if binary else json.loads(data)
        return read_archive(*args)

    def frigate(self, path, params=None, raw=False):
        """One Frigate API request. Every Frigate request goes through here,
        and none leaves without a configured frigate_url."""
        if not self.api:
            raise FileNotFoundError("No Frigate is configured")
        return request(self.api + path, params, raw)

    def frigate_cameras(self):
        if not self.api:
            return {}
        stats = self.frigate("/api/stats")
        return {k: v.get("camera_fps", 0) for k, v in stats["cameras"].items()}

    def objects(self, archived=False):
        if not self.api:
            return []
        rows = []
        ids = {}
        clips = {}
        before = time.time()
        cutoff = before - 86400
        if archived:
            before, cutoff = cutoff + 3600, 0
        while before > cutoff:
            batch = self.frigate(
                "/api/events",
                {
                    "after": cutoff,
                    "before": before,
                    "limit": 500,
                    "include_thumbnails": 0,
                },
            )
            for r in batch:
                if r.get("has_clip"):
                    event = (r["camera"], r["start_time"], r["label"])
                    ids[event] = r["id"]
                    url = self.api + "/api/events/" + urllib.parse.quote(r["id"], safe="") + "/clip.mp4"
                    clips[event] = (event[1], r.get("end_time") or time.time(),
                                    "Motion clip", url, "Frigate")
                    rows.append(event)
            if len(batch) < 500:
                break
            earliest = min(r["start_time"] for r in batch)
            if earliest >= before:
                break
            before = earliest
        self.object_ids[archived] = ids
        self.object_clips[archived] = clips
        return rows

    def recordings(self, cam, after, before=None):
        if not self.api:
            return []
        return self.frigate(
            f"/api/{urllib.parse.quote(cam, safe='')}/recordings",
            {"after": after, "before": before if before is not None else time.time()},
        )

    def motion(self, cam, archived=False):
        # Adjacent motion-bearing segments form one list entry.
        groups = []
        end = 0
        rows = (self.recordings(cam, 0, time.time() - 86400 + 3600) if archived
                else self.recordings(cam, time.time() - 86400))
        for r in sorted(rows, key=lambda r: r["start_time"]):
            if r["motion"] <= 0:
                continue
            if r["start_time"] > end + 2:
                groups.append((cam, r["start_time"], "motion"))
            end = r["end_time"]
        return groups

    def history(self, cam, origin, after=0):
        if origin == "Kilix":
            rows = self.archive("history", cam)
        elif not self.api:
            rows = []
        else:
            name = urllib.parse.quote(cam, safe="")
            rows = [
                (
                    r["start_time"],
                    r["end_time"],
                    "Recording",
                    f"{self.api}/api/{name}/start/{float(r['start_time'])}/end/{float(r['end_time'])}/clip.mp4",
                )
                for r in self.recordings(cam, after)
            ]
        return [(*row, origin) for row in rows if row[1] >= after]

    def thumbnail(self, event, local, boxes=True):
        from PIL import Image

        cam, stamp, _ = event
        # Without Frigate every event is this recorder's.
        if local or not self.api:
            # The stored snapshot has its box burned in: without boxes, the
            # clip's own first frame.
            data = self.archive("thumbnail", cam, stamp if boxes else f"{stamp}|plain")
        elif event in self.object_ids[False] or event in self.object_ids[True]:
            event_id = urllib.parse.quote(self.object_ids[False].get(event) or self.object_ids[True][event], safe="")
            data = self.frigate(f"/api/events/{event_id}/thumbnail.jpg", raw=True)
        else:
            path = f"/api/{urllib.parse.quote(cam, safe='')}/recordings/{stamp + 0.1}/snapshot.png"
            data = self.frigate(path, raw=True)
        with Image.open(io.BytesIO(data)) as image:
            image.thumbnail((160, 100))
            return image.convert("RGB")

    def verdict(self, finding_id, verdict, label=""):
        """Record a person's verdict on a finding where the recorder is."""
        return self.nvr(["verdict", str(int(finding_id)), verdict]
                        + (["--label", label] if label else []))

    def detector_labels(self, name):
        """The classes a custom detector reports."""
        return list(self.archive("detector_labels", name) or [])

    def add_label(self, camera, detector, label, image, box, at):
        """Send a box a person drew on `image` (a PIL image) to the
        recorder: a confirmed finding, with the frame kept for training."""
        out = io.BytesIO()
        image.save(out, "PNG")
        args = ["label", camera, detector, label, ",".join(str(int(v)) for v in box),
                "--frame", f"{image.width}x{image.height}", "--at", str(int(at))]
        return self.nvr(args, out.getvalue())

    def nvr(self, args, data=None):
        """Run a kilix-nvr command where the recorder is."""
        if self.host:
            cmd = self.ssh + ['PATH="$HOME/.local/bin:$PATH" ' + shlex.join(["kilix-nvr", *args])]
        else:
            cmd = [os.environ.get("KILIX_NVR_EXECUTABLE", "kilix-nvr"), *args]
        done = subprocess.run(cmd, capture_output=True, input=data, timeout=30)
        stdout, stderr = done.stdout.decode(errors="replace"), done.stderr.decode(errors="replace")
        if done.returncode != 0:
            raise OSError((stderr or stdout).strip()[-200:] or f"kilix-nvr {args[0]} failed")
        return stdout.strip()

    def finding_thumbnail(self, finding):
        from PIL import Image

        cam, stamp = finding[0], finding[1]
        data = self.archive("finding_thumbnail", cam, stamp)
        with Image.open(io.BytesIO(data)) as image:
            image.thumbnail((160, 100))
            return image.convert("RGB")

    def snapshot(self, cam, frigate, boxes=False):
        from PIL import Image

        frigate = frigate and bool(self.api)
        if not frigate and not self.host:
            with self.local_frames_lock:
                if self.local_frames is None:
                    self.local_frames = LocalFrames()
            frame = self.local_frames.latest(cam)
            if frame is not None:
                frame.info["received_at"] = time.time()
                return frame
        data = (
            self.frigate(
                f"/api/{urllib.parse.quote(cam, safe='')}/latest.jpg",
                {"h": 320, **({"bbox": 1} if boxes else {})},
                True,
            )
            if frigate
            else self.archive("snapshot", cam)
        )
        received_at = time.time()
        with Image.open(io.BytesIO(data)) as im:
            frame = im.convert("RGB")
        frame.info["received_at"] = received_at
        return frame


class RemoteClip:
    """One cancellable transfer shared by decoders seeking in the same file."""
    def __init__(self, sources, path):
        self.path = path
        directory = tempfile.TemporaryDirectory(prefix="kilix-replay-")
        # Seeking may leave several decoders waiting on this transfer.
        # Cleanup must run only once, even when wait and cancel race.
        self._cleanup = weakref.finalize(self, directory.cleanup)
        self.local = Path(directory.name) / "clip.mkv"
        try:
            with self.local.open("wb") as out:
                self.proc = subprocess.Popen(sources.ssh + [shlex.join(["cat", "--", path])],
                                             stdout=out, stderr=subprocess.DEVNULL)
        except BaseException:
            self._cleanup()
            raise
        self.deadline = time.monotonic() + 25

    def ready(self):
        try:
            rc = self.proc.wait(timeout=max(0, self.deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            self.cancel()
            raise
        if rc:
            self._cleanup()
            raise OSError("Recording transfer failed")
        return str(self.local)

    def cancel(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()
        self._cleanup()


class Player:
    def __init__(self, sources):
        self.sources = sources
        self.download = None
        self.generation = 0
        self.frame = None
        self.status = ""
        self.position = self.duration = 0.0
        self.media_start = None
        self.proc = None
        self.lock = threading.Condition()
        self.paused = False
        self.speed = 1.0
        self.row = None
        self.ended = False
        # Looping replays from where playback began (a detection's moment,
        # not the start of its recording segment).
        self.loop = False
        self.loop_from = 0.0
        # The recording's sound, as its own ffplay on the same file from the
        # displayed position: the picture is paced here and the sound by
        # ffplay, which is close enough to reviewing a doorbell, and
        # restarted at every pause, seek and speed change so it never
        # drifts far.
        self.has_audio = False
        self.muted = False
        self.audio = None
        self.audio_path = None

    def stop(self, keep_download=None):
        with self.lock:
            if self.download is not None and self.download.path != keep_download:
                self.download.cancel()
                self.download = None
            self.generation += 1
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()
            self.proc = self.frame = self.row = None
            self.has_audio = False
            self.audio_path = None
            self.stop_audio()
            self.lock.notify_all()

    def stop_audio(self):
        audio, self.audio = self.audio, None
        if audio is not None and audio.poll() is None:
            audio.terminate()
            try:
                audio.wait(timeout=1)
            except subprocess.TimeoutExpired:
                audio.kill()
                audio.wait()

    def start_audio(self, position):
        """Play the sound from `position`, when there is sound to play and
        nothing says not to. Called with the lock held."""
        self.stop_audio()
        if (not self.has_audio or self.muted or self.paused or self.ended
                or self.audio_path is None or self.row is None):
            return
        tempo, factors = self.speed, []
        while tempo > 2:
            factors.append(2.0)
            tempo /= 2
        while tempo < 0.5:
            factors.append(0.5)
            tempo /= 0.5
        if tempo != 1:
            factors.append(tempo)
        try:
            self.audio = subprocess.Popen(
                ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", "-vn",
                 "-ss", f"{max(0.0, position):.3f}",
                 *(["-af", ",".join(f"atempo={f:g}" for f in factors)] if factors else []),
                 *tls_input(self.audio_path), self.audio_path],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL)
        except OSError:
            # No ffplay: the picture still plays.
            self.audio = None

    def toggle_mute(self):
        with self.lock:
            self.muted = not self.muted
            self.start_audio(self.position)

    def toggle_pause(self):
        with self.lock:
            if self.ended and self.row:
                self.paused = False
                self.seek(0)
            else:
                self.paused = not self.paused
                self.start_audio(self.position)
            self.lock.notify_all()

    def toggle_loop(self):
        self.loop = not self.loop
        if self.loop and self.ended and self.row:
            self.start(self.row, self.loop_from)

    def set_speed(self, speed):
        with self.lock:
            self.speed = speed
            self.start_audio(self.position)
            self.lock.notify_all()

    def rewind(self):
        self.skip(-10)

    def skip(self, seconds):
        self.seek(self.position + seconds)

    def seek(self, position):
        with self.lock:
            if self.row:
                self.start(self.row, max(0, min(position, max(0, self.duration - 0.125))))

    def play(self, row, seek=0):
        self.paused, self.speed = False, 1.0
        self.loop_from = seek
        self.start(row, seek, initial=True)

    def wall_time(self, row):
        start = self.media_start if self.row == row and self.media_start is not None else row[0]
        return start + self.position

    def start(self, row, seek, initial=False):
        self.stop(row[3] if row[4] == "Kilix" and self.sources.host else None)
        generation = self.generation
        self.row, self.ended = row, False
        self.media_start = row[0]
        self.position = seek
        self.duration = max(0, row[1] - row[0])
        self.status = "Opening recording…"
        threading.Thread(
            target=self.decode, args=(generation, row, seek, initial), daemon=True
        ).start()

    def decode(self, generation, row, seek, initial):
        from PIL import Image

        _, _, _, path, origin = row
        try:
            if origin == "Kilix" and self.sources.host:
                with self.lock:
                    if generation != self.generation:
                        return
                    if self.download is None or self.download.proc.poll() not in (None, 0):
                        self.download = RemoteClip(self.sources, path)
                    download = self.download
                path = download.ready()
                with self.lock:
                    if generation != self.generation:
                        return
            if origin == "Kilix":
                if row[2] == "Motion clip":
                    start, end = clip_times(path)
                elif row[2] == "Partial clip":
                    start, end = row[:2]
                else:
                    start, end = None, None
                with self.lock:
                    if generation != self.generation:
                        return
                    if start is not None:
                        self.media_start = start
                        # A detection starts at a wall time. Playback controls
                        # and loop restarts already use positions in the file.
                        if initial and seek > 0:
                            seek += row[0] - start
                            if seek < 0 or (end is not None and seek >= end - start):
                                self.status = "Footage unavailable"
                                return
                            self.position = self.loop_from = seek
                duration = subprocess.run(
                    [
                        "ffprobe",
                        "-v",
                        "error",
                        "-show_entries",
                        "format=duration:stream=codec_type",
                        "-of",
                        "json",
                        path,
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=8,
                )
                if generation == self.generation and duration.returncode == 0:
                    try:
                        info = json.loads(duration.stdout)
                        seconds = float(info.get("format", {}).get("duration", "nan"))
                        with self.lock:
                            if generation == self.generation:
                                if end is not None:
                                    self.duration = end - start
                                elif math.isfinite(seconds) and seconds > 0:
                                    self.duration = seconds
                                self.has_audio = any(stream.get("codec_type") == "audio"
                                                     for stream in info.get("streams", ()))
                                self.audio_path = path
                    except (ValueError, AttributeError):
                        pass
            with self.lock:
                if generation != self.generation:
                    return
                proc = self.proc = subprocess.Popen(
                    [
                        "ffmpeg",
                        "-nostdin",
                        "-loglevel",
                        "error",
                        "-threads",
                        "2",
                        "-ss",
                        str(seek),
                        *tls_input(path),
                        "-i",
                        path,
                        "-an",
                        "-vf",
                        "fps=8,scale=640:360:force_original_aspect_ratio=decrease,pad=640:360:(ow-iw)/2:(oh-ih)/2",
                        "-threads",
                        "1",
                        "-pix_fmt",
                        "rgb24",
                        "-f",
                        "rawvideo",
                        "pipe:1",
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
            try:
                next_position = seek
                deadline = time.monotonic()
                while generation == self.generation:
                    data = proc.stdout.read(640 * 360 * 3)
                    if len(data) != 640 * 360 * 3:
                        break
                    frame = Image.frombytes("RGB", (640, 360), data)
                    with self.lock:
                        while generation == self.generation and self.frame is not None:
                            if self.paused:
                                self.lock.wait()
                                deadline = time.monotonic()
                                continue
                            remaining = deadline + 1 / (8 * self.speed) - time.monotonic()
                            if remaining <= 0:
                                break
                            self.lock.wait(remaining)
                        if generation != self.generation:
                            break
                        if self.frame is None and self.audio is None:
                            # The first picture: start the sound with it.
                            self.start_audio(next_position)
                        self.frame, self.status = frame, ""
                        self.position = next_position
                        next_position += 1 / 8
                        deadline = time.monotonic()
            finally:
                proc.stdout.close()
                if proc.poll() is None and generation != self.generation:
                    proc.terminate()
                rc = proc.wait()
            with self.lock:
                if (generation == self.generation and self.loop and rc == 0
                        and self.frame is not None and self.row == row):
                    self.start(row, self.loop_from)
                    return
                if generation == self.generation:
                    self.ended = rc == 0 and self.frame is not None
                    self.status = (
                        "End of recording"
                        if rc == 0 and self.frame
                        else "Footage unavailable"
                    )
        except (OSError, subprocess.SubprocessError):
            if generation == self.generation:
                self.status = "Footage unavailable"


def grouped_clips(events, expanded, now, show_recents=True):
    """Return visible detections and the size of each camera group, newest first."""
    groups = {}
    for event in events:  # tick supplies newest-first events, including stable ties
        groups.setdefault(event[0], []).append(event)
    visible = []
    for camera, detections in groups.items():
        visible.extend(event for index, event in enumerate(detections)
                       if index == 0 or camera in expanded or (show_recents and event[1] >= now - 900))
    return visible, {rows[0]: len(rows) for rows in groups.values()}


def ordered_cameras(names, order):
    """Cameras in the order someone dragged them into; any not placed yet
    follow, alphabetically."""
    place = {name: i for i, name in enumerate(order)}
    return sorted(names, key=lambda n: (place.get(n, len(place)), n))


def detection_rows(subjects):
    """The Detections panel: human and animal rows."""
    return [("subject", event) for event in subjects]


def custom_cards(findings, expanded, now, show_recents=True):
    """The Custom detections panel, laid out as Motion clips is: one card per
    detector for its newest finding, which opens the group, then the rest of
    an expanded group's findings and any from the last 15 minutes.  Returns
    the visible findings (camera, at, label, detector), newest detector
    first, and the size of each group keyed by its head card."""
    groups = {}
    for finding in findings:  # newest first
        groups.setdefault(finding[3], []).append(finding)
    visible = []
    for name, items in groups.items():
        visible.extend(item for index, item in enumerate(items)
                       if index == 0 or name in expanded or (show_recents and item[1] >= now - 900))
    return visible, {items[0]: len(items) for items in groups.values()}


ANIMATE_LABELS = frozenset("""
    person human animal pet bird cat dog horse sheep cow elephant bear zebra giraffe
    deer fox rabbit raccoon squirrel rodent rat goat pig chicken duck turkey coyote wolf
    moose elk bobcat cougar opossum skunk hedgehog kangaroo monkey tiger lion
""".split())


class Wall:
    def __init__(self, sources, layout_path=None):
        self.layout_path = layout_path
        # Left/right split, then the bottoms of Motion clips, Custom
        # detections and Detections; Camera recordings takes the rest.
        self.layout = [0.60, 0.36, 0.56, 0.76]
        self.drag_divider = None
        # Detection boxes over pictures (right-click to toggle; saved with
        # the layout), and the one pane filling the window, if any.
        self.show_boxes = True
        self.maximized = None
        self.fitted = {}         # scaled pictures kept from the last frame
        self.variants = {}       # fonts at other sizes
        self.canvas_image = None # the frame, reused (see canvas())
        self.pixels = None
        self.event_signature = self.clip_signature = None
        # How each camera's picture is turned (rotation.json, right-click).
        self.rotation_file = rotation_path() if layout_path else None
        self.rotations = load_rotations(self.rotation_file) if self.rotation_file else {}
        # The live grid's order (saved with the layout), its scroll in
        # rows, and a camera being dragged by its name to a new place.
        self.camera_order = []
        self.live_scroll = 0
        self.live_rows = 1
        self.dragging_camera = None
        self.drag_point = None
        self.camera_labels = []
        if layout_path:
            try:
                saved = json.loads(layout_path.read_text())
                if isinstance(saved, dict):
                    self.show_boxes = saved.get("show_boxes", True) is not False
                    order = saved.get("camera_order")
                    if isinstance(order, list) and all(isinstance(n, str) for n in order):
                        self.camera_order = order
                    saved = saved.get("layout")
                if (isinstance(saved, list) and len(saved) == 3
                        and all(type(v) in (int, float) and math.isfinite(v) for v in saved)
                        and 0 < saved[0] < 1 and 0 < saved[1] < saved[2] < 1):
                    # A layout from before Custom detections: it takes the
                    # lower part of the old Motion clips panel.
                    saved = [saved[0], saved[1] * 0.64, saved[1], saved[2]]
                if (isinstance(saved, list) and len(saved) == 4
                        and all(type(v) in (int, float) and math.isfinite(v) for v in saved)
                        and 0 < saved[0] < 1 and 0 < saved[1] < saved[2] < saved[3] < 1):
                    self.layout = saved
            except (ValueError, OSError):
                pass
        self.sources = sources
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=12)
        self.jobs, self.results, self.next, self.errors = {}, {}, {}, {}
        self.player = Player(sources)
        self.camera = None
        self.anchor = 0
        self.local_events = set()
        self.events_offset = 0
        self.motion_camera = None
        self.motion_anchor = None
        self.playing_event = None
        self.selected = None
        self.targets = []
        self.scrubber = None
        self.clip_page = self.record_page = 1
        self.record_cols = self.record_rows_per_col = 1
        self.show_recents = True
        self.expanded_cameras = set()
        self.expanded_recordings = set()
        self.record_rows = []
        self.camera_tiles = []
        self.context = None
        self.context_targets = []
        self.media_targets = []
        self.command = None
        self.export_job = None
        self.feedback = ""
        self.feedback_until = 0
        self.manager_requested = False
        self.key_row = 0
        self.keyboard_focus = False
        self.focus_panel = "clips"
        self.thumbnails = OrderedDict()
        self.thumb_jobs = {}
        self.recordings = []
        self.record_scroll = 0
        self.subject_offset = 0
        self.custom_offset = 0
        self.custom_page = 1
        self.custom_rows = []
        self.custom_groups = {}
        self.finding_inputs = None
        self.finding_info = {}
        self.finding_boxes = {}
        # A box being drawn by hand: camera, detector, label, the frozen
        # picture and its moment; where it is shown, and the drag so far.
        self.drawing = None
        self.pending_verdicts = {}
        self.alert_events = set()
        # (camera, start) -> (event id, reviewed) for the recorder's events,
        # with marks made here kept until the recorder reports them.
        self.event_review = {}
        self.pending_reviews = {}
        self.subjects = []
        self.findings = []
        self.policies = {}
        self.custom = {}
        self.detection_rows = []
        self.expanded_detectors = set()
        self.subject_playback = False
        self.live = False
        # The idle screensaver: settings, the last input, the saver while
        # it runs, and the newest detection/finding (and motion) it wakes on.
        self.saver_settings = screensaver.settings(getattr(sources, "screensaver", None))
        self.last_activity = time.monotonic()
        self.saver_on = False
        self.saver = None
        self.saver_clock = 0.0
        self.saver_marks = None
        self.timelapse_job = None

    def update(self, key, seconds, fn, *args):
        if isinstance(key, tuple) and key[0] == "row boxes":
            old = getattr(self, "playback_box_key", None)
            if old != key:
                job = self.jobs.pop(old, None)
                if job:
                    job.cancel()
                for cache in (self.results, self.next, self.errors):
                    cache.pop(old, None)
                self.playback_box_key = key
        future = self.jobs.get(key)
        if future and future.done():
            try:
                self.results[key] = future.result()
                if isinstance(key, tuple) and key[0] == "frame" and self.results[key] is not None:
                    self.results[key].info.setdefault("received_at", time.time())
                self.errors.pop(key, None)
            except (
                OSError,
                ValueError,
                KeyError,
                subprocess.SubprocessError,
                sqlite3.Error,
                configparser.Error,
            ) as exc:
                self.errors[key] = type(exc).__name__
            del self.jobs[key]
            self.next[key] = time.monotonic() + (
                min(5, seconds) if key in self.errors else seconds
            )
        if key not in self.jobs and time.monotonic() >= self.next.get(key, 0):
            self.jobs[key] = self.pool.submit(fn, *args)
        return self.results.get(key)

    def tick(self):
        src = self.sources
        self.finish_timelapse()
        self.local = self.update("Kilix cameras", 30, src.archive, "cameras") or []
        self.policies = self.update("Kilix policies", 30, src.archive, "policies") or {}
        self.custom = self.update("Kilix detectors", 30, src.archive, "detectors") or {}
        self.frigate = (
            (self.update("Frigate cameras", 5, src.frigate_cameras) or {})
            if src.api
            else {}
        )
        self.names = ordered_cameras(set(self.local) | self.frigate.keys(), self.camera_order)
        parts = [self.update("Kilix events", 5, src.archive, "events") or NOTHING]
        if src.api:
            parts.append(self.update("Frigate events", 12, src.objects) or NOTHING)
            parts.append(self.update("Archived objects", 900, src.objects, True) or NOTHING)
        visible = {name for _, name in self.camera_tiles}
        if self.camera:
            visible = {self.camera} if self.live else set()
        if self.saver_on or self.maximized not in (None, "camera"):
            visible.clear()
        for name in self.names:
            if name in visible:
                frigate = name in self.frigate and (self.frigate[name] > 0 or name not in self.local)
                self.update(
                    ("frame", name), 0.5 if self.live else 1, src.snapshot, name, frigate,
                    # Frigate draws its own boxes; the recorder's are drawn here.
                    frigate and self.show_boxes,
                )
            if name in self.frigate:
                recent = self.update(("motion", name), 60, src.motion, name) or NOTHING
                parts.append(recent)
                archive_key = ("archived motion", name)
                if name in self.expanded_cameras or not recent:
                    parts.append(self.update(archive_key, 900, src.motion, name, True) or NOTHING)
                else:
                    parts.append(self.results.get(archive_key, NOTHING))
        labels = self.update("Kilix object labels", 12, src.archive, "subjects") or NOTHING
        # Rebuilt only when a fetch brought new lists (thousands of rows).
        signature = (tuple(map(id, parts)), id(labels), tuple(self.names))
        if signature != self.event_signature:
            self.event_signature = signature
            self.alert_events = {tuple(row[:2]) for rows in (parts[0], labels)
                                 for row in rows if len(row) > 3 and row[3] == "alert"}
            review = {tuple(row[:2]): (row[5], bool(row[4])) for rows in (parts[0], labels)
                      for row in rows if len(row) > 5}
            for key, pending in self.pending_reviews.copy().items():
                if key not in review or review[key] == pending:
                    self.pending_reviews.pop(key, None)
                else:
                    review[key] = pending
            self.event_review = review
            parts[0] = [row[:3] for row in parts[0]]
            self.local_events = {tuple(event) for event in parts[0]}
            names = set(self.names)
            self.events = sorted(
                {
                    (cam, stamp, label)
                    for part in parts
                    for cam, stamp, label in part
                    if cam in names
                },
                key=lambda r: (-r[1], r[0], r[2]),
            )
            extra = {tuple(row[:3]) for row in labels if row[0] in names and
                     (len(row) > 3 or row[2].lower() in ANIMATE_LABELS)}
            self.local_events.update(extra)
            self.subjects = sorted(extra.union(e for e in self.events if e[2].lower() in ANIMATE_LABELS),
                                   key=lambda e: (-e[1], e[0], e[2]))
        if self.show_boxes and self.local:
            now = time.time()
            if not self.camera or self.live:
                self.update("Kilix boxes", 1, src.archive, "boxes", "", f"{now - 4:.0f}|{now + 1:.0f}")
            elif self.selected and self.selected[4] == "Kilix":
                row = self.selected
                self.update(("row boxes", self.camera, row[0]), 30, src.archive, "boxes",
                            self.camera, f"{row[0] - 1:.0f}|{row[1] + 1:.0f}")
        found = self.update("Kilix findings", 12, src.archive, "findings") or NOTHING
        if (self.finding_inputs is None or self.finding_inputs[0] is not found
                or self.finding_inputs[1] != self.names):
            self.finding_inputs = (found, self.names)
            rows = [row for row in found if len(row) >= 4 and row[0] in self.names]
            # (id, verdict, the label a person gave) for each finding; verdicts
            # given since the last read stay until the recorder reports them.
            def key_for(row):
                return tuple(row[:5] if len(row) > 4 and row[4] else row[:4])
            info = {key_for(row): tuple((list(row[4:7]) + [0, "", ""])[:3]) for row in rows}
            self.finding_boxes = {key_for(row): row[7:11] for row in rows if len(row) >= 11}
            for fid, pending in self.pending_verdicts.copy().items():
                key = next((key for key in info if info[key][0] == fid), None)
                if key is None or info[key] == pending:
                    self.pending_verdicts.pop(fid, None)
                else:
                    info[key] = pending
            self.finding_info = info
            self.findings = sorted(info, key=lambda r: (-r[1], r[3], r[0], r[2]))
        self.detection_rows = detection_rows(self.subjects)
        inputs = []
        ready = True
        for cam in sorted(self.expanded_recordings | ({self.camera} if self.camera else set())):
            for source, names in (("Kilix", self.local), ("Frigate", self.frigate)):
                if cam not in names:
                    continue
                key = ("history", cam, source)
                rows = self.update(key, 60, src.history, cam, source)
                inputs.append((cam, rows))
                if cam == self.camera:
                    ready &= rows is not None or key in self.errors
        signature = (self.camera, tuple(self.names), frozenset(self.expanded_recordings),
                     tuple((cam, id(rows)) for cam, rows in inputs), frozenset(self.errors))
        if signature != getattr(self, "history_signature", None):
            indexed = sorted(
                ((cam, row) for cam, rows in inputs for row in (rows or [])),
                key=lambda pair: -pair[1][0],
            )
            self.recordings = [
                (cam, row) for cam, row in indexed if row[2] in ("Recording", "Partial clip")
            ]
            self.history = [row for cam, row in indexed if cam == self.camera]
            by_camera = {}
            for cam, row in self.recordings:
                by_camera.setdefault(cam, []).append(row)
            self.record_rows = []
            for cam in self.names:
                self.record_rows.append((cam, None))
                if cam in self.expanded_recordings:
                    self.record_rows.extend((cam, row) for row in by_camera.get(cam, ()))
                    sources = [source for source, names in (("Kilix", self.local), ("Frigate", self.frigate)) if cam in names]
                    keys = [("history", cam, source) for source in sources]
                    if any(key in self.errors for key in keys):
                        self.record_rows.append((cam, "Archive unavailable · retrying"))
                    elif any(key not in self.results for key in keys):
                        self.record_rows.append((cam, "Loading recordings…"))
                    elif cam not in by_camera:
                        self.record_rows.append((cam, "No retained recordings"))
            self.history_signature = signature
        self.check_saver()
        if self.camera:
            if (ready and self.history and self.selected is None and not self.live
                    and self.timelapse_job is None):
                # Prefer a clip or segment covering the clicked instant.
                candidates = self.history
                if self.playing_event is not None or self.player.loop:
                    candidates = [r for r in candidates if r[0] <= self.anchor < r[1]]
                    if not candidates:
                        self.player.status = "Footage unavailable"
                        return
                row = min(
                    candidates,
                    key=lambda r: (
                        max(r[0] - self.anchor, self.anchor - r[1], 0),
                        r[2] != "Motion clip",
                        r[2] == "Partial clip",
                        abs(r[0] - self.anchor),
                    ),
                )
                self.select(row)
                self.align_recording(row)

    def align_recording(self, row):
        candidates = ((abs(entry[0] - row[0]), i) for i, (cam, entry) in enumerate(self.record_rows)
                      if cam == self.camera and isinstance(entry, (tuple, list)))
        nearest = min(candidates, default=None)
        if nearest:
            self.record_scroll = max(0, nearest[1] - 1)

    def drop_side(self, x, y):
        """(camera, "before" | "after") for the tile under x, y: its left or
        top half puts the dragged camera before it, right or bottom after."""
        for (left, top, right, bottom), name in self.camera_tiles:
            if left <= x < right and top <= y < bottom:
                dx = (x - (left + right) / 2) / max(1, right - left)
                dy = (y - (top + bottom) / 2) / max(1, bottom - top)
                return name, ("before" if (dx if abs(dx) >= abs(dy) else dy) < 0 else "after")
        return None

    def drop_camera(self, x, y):
        moving, self.dragging_camera, self.drag_point = self.dragging_camera, None, None
        start = getattr(self, "drag_start", (x, y))
        if abs(x - start[0]) < 6 and abs(y - start[1]) < 6:
            self.open_live(moving)  # a click on the name, not a drag
            return
        target = self.drop_side(x, y)
        if not target or target[0] == moving:
            return
        names = [n for n in self.names if n != moving]
        at = names.index(target[0]) + (target[1] == "after")
        names.insert(at, moving)
        self.names = names
        self.camera_order = list(names)
        try:
            self.save_layout()
        except OSError as exc:
            self.message("Could not save the camera order: " + str(exc))

    def toggle_recordings(self, camera):
        self.expanded_recordings.symmetric_difference_update({camera})

    def collapse_recordings(self):
        """Every camera's recordings folded back to its header line."""
        self.expanded_recordings.clear()
        self.record_scroll = 0

    def open_recording(self, cam, row):
        if cam != self.camera:
            self.open(cam, row[0])
        self.playing_event = None
        self.anchor = row[0]
        self.select(row)

    def playback_neighbors(self):
        if self.playing_event is not None:
            # Distinct detections may share a recording segment.
            events = self.subjects if self.subject_playback else self.events
            items = (e for e in events if e[0] == self.camera)
            current = self.playing_event
        else:
            items = (r for r in self.history if r[2] == self.selected[2])
            current = self.selected
        newer = None
        for item in items:
            if item == current:
                return next(items, None), newer
            newer = item
        return None, None

    def navigate_playback(self, item):
        if self.playing_event is not None:
            self.playing_event = item
            self.anchor = item[1]
            self.player.stop()
            self.selected = None  # tick resolves detections without a direct clip
            self.select_object_clip(item)
        else:
            self.anchor = item[0]
            self.select(item)
            self.align_recording(item)

    def select(self, row):
        self.cancel_timelapse()
        self.live = False
        self.selected = row
        seek = max(0, self.anchor - row[0]) if row[0] <= self.anchor < row[1] else 0
        if self.player.loop:
            # A looping detection shows its whole clip, or for a long
            # recording segment the stretch from a little before the moment.
            seek = 0 if row[1] - row[0] <= LOOP_WHOLE_CLIP else max(0, seek - LOOP_LEAD_IN)
        if self.saver_on:
            self.wake()
        self.player.play(row, seek)

    def open_clip(self, event, visible_row):
        self.motion_anchor = (event, visible_row)
        self.open(event[0], event[1], keep_motion_list=True)
        self.playing_event = event
        self.select_object_clip(event)

    def open_subject(self, event):
        self.open(event[0], event[1], keep_motion_list=True)
        self.playing_event = event
        self.subject_playback = True
        self.player.loop = True
        self.select_object_clip(event)

    def select_object_clip(self, event):
        if event not in self.local_events:
            clips = self.sources.object_clips
            if not isinstance(clips, dict):
                return
            row = clips[False].get(event) or clips[True].get(event)
            if row:
                self.select(row)

    def open_live(self, cam):
        self.open(cam, time.time())
        self.live = True

    def go_live(self):
        self.cancel_timelapse()
        self.player.stop()
        self.selected = None
        self.playing_event = None
        self.live = True

    def open(self, cam, stamp, keep_motion_list=False):
        self.cancel_timelapse()
        self.live = False
        self.player.stop()
        self.player.loop = False
        self.subject_playback = False
        self.playing_event = None
        if cam != self.camera:
            self.history = []
        if not keep_motion_list:
            self.motion_camera = cam
            self.motion_anchor = None
            self.events_offset = 0
        self.camera, self.anchor, self.selected = cam, stamp, None
        self.expanded_recordings.add(cam)
        self.record_scroll = 0
        self.history_signature = None

    def toggle_detector(self, name):
        self.expanded_detectors.symmetric_difference_update({name})

    def open_finding(self, finding):
        cam, stamp, _label, _detector = finding[:4]
        self.open(cam, stamp, keep_motion_list=True)
        self.player.loop = True

    def give_verdict(self, action, finding):
        """Act on a verdict chosen from a custom detection's menu."""
        info = self.finding_info.get(finding)
        if not info or not info[0]:
            self.message("This recorder is too old to take verdicts; update it.")
            return
        label = ""
        if action.startswith("✓"):
            verdict = "agree"
        elif action.startswith("✗ It is "):
            verdict, label = "disagree", action[len("✗ It is "):]
        elif action.startswith("✗"):
            verdict = "disagree"
        else:
            verdict = "clear"
        self.finding_inputs = None
        self.pending_verdicts[info[0]] = (info[0], "" if verdict == "clear" else verdict, label)
        self.finding_info[finding] = self.pending_verdicts[info[0]]

        def send():
            try:
                self.sources.verdict(info[0], verdict, label)
                self.message(f"Saved for {finding[3]}: {action} — kept for training")
            except (OSError, subprocess.SubprocessError) as exc:
                self.finding_inputs = None
                self.pending_verdicts.pop(info[0], None)
                self.finding_info[finding] = info
                self.message("Could not save the verdict: " + str(exc))
            self.next["Kilix findings"] = 0
        self.pool.submit(send)

    def reviewed(self, camera, stamp):
        """True or False for a recorder event's review state, None when the
        recorder does not say (a Frigate event, or an older recorder)."""
        state = self.event_review.get((camera, stamp))
        return None if state is None else state[1]

    def mark_reviewed(self, event, reviewed):
        """Mark a recorder event reviewed, or new again, where it is stored."""
        key = tuple(event[:2])
        ident, before = self.event_review[key]
        self.pending_reviews[key] = self.event_review[key] = (ident, reviewed)

        def send():
            try:
                self.sources.nvr(["reviewed", *([] if reviewed else ["--clear"]), str(int(ident))])
            except (OSError, subprocess.SubprocessError) as exc:
                self.pending_reviews.pop(key, None)
                self.event_review[key] = (ident, before)
                self.message("Could not save the review mark: " + str(exc))
            self.event_signature = None
            self.next["Kilix events"] = self.next["Kilix object labels"] = 0
        self.pool.submit(send)

    def request_retrain(self, detector):
        """Ask the training machine to retrain a detector now."""
        def send():
            try:
                self.sources.nvr(["retrain", detector])
                self.message(f"Asked for {detector} to be retrained; the training "
                             "machine picks it up within a few minutes")
            except (OSError, subprocess.SubprocessError) as exc:
                self.message("Could not ask for retraining: " + str(exc))
        self.pool.submit(send)

    def toggle_recents(self):
        self.show_recents = not self.show_recents

    def toggle_group(self, camera):
        self.motion_anchor = None
        self.expanded_cameras.symmetric_difference_update({camera})

    def panel_targets(self):
        actions = {"clips": (self.open_clip,), "custom": (self.open_finding,),
                   "subjects": (self.open_subject,),
                   "recordings": (self.toggle_recordings, self.open_recording)}
        return [target for target in self.targets if target[1] in actions[self.focus_panel]]

    def scroll(self, step):
        if self.focus_panel == "clips":
            self.motion_anchor = None
            self.events_offset = max(
                0, min(self.events_offset + step, len(self.clips) - self.clip_page)
            )
        elif self.focus_panel == "custom":
            self.custom_offset = max(0, min(self.custom_offset + step, len(self.custom_rows) - self.custom_page))
        elif self.focus_panel == "subjects":
            self.subject_offset = max(0, min(self.subject_offset + step, len(self.detection_rows) - self.subject_page))
        else:
            self.record_scroll = max(
                0,
                min(self.record_scroll + step, len(self.record_rows) - self.record_page),
            )

    def cached_thumbnail(self, event, finding=False):
        for key, future in list(self.thumb_jobs.items()):
            if future.done():
                try:
                    image = future.result()
                except (OSError, ValueError, subprocess.SubprocessError):
                    image = None
                self.thumbnails[key] = (image, time.monotonic())
                del self.thumb_jobs[key]
        while len(self.thumbnails) > 128:
            self.thumbnails.popitem(last=False)
        if event in self.thumbnails:
            image, stamp = self.thumbnails[event]
            self.thumbnails.move_to_end(event)
            if image is not None or time.monotonic() - stamp < 90:
                return image
        if event not in self.thumb_jobs and len(self.thumb_jobs) < 4:
            self.thumb_jobs[event] = (
                self.pool.submit(self.sources.finding_thumbnail, event) if finding
                else self.pool.submit(self.sources.thumbnail, event, event in self.local_events,
                                      self.show_boxes))
        return None

    def request_manager(self):
        self.manager_requested = True

    def toggle_boxes(self):
        self.show_boxes = not self.show_boxes
        self.thumbnails.clear()       # thumbnails differ with and without boxes
        self.thumb_jobs.clear()
        for key in [k for k in self.results if isinstance(k, tuple) and k[0] == "frame"]:
            self.next[key] = 0
        self.message("Detection boxes " + ("shown" if self.show_boxes else "hidden"))
        try:
            self.save_layout()
        except OSError as exc:
            self.message("Could not save the setting: " + str(exc))

    def frigate_picture(self, name):
        """Whether `name`'s picture comes from Frigate (which draws its own
        boxes) rather than the recorder."""
        return name in self.frigate and (self.frigate[name] > 0 or name not in self.local)

    def attached_detectors(self, camera):
        custom = self.custom if isinstance(self.custom, dict) else {}
        return sorted((custom.get("attached") or {}).get(camera, []))

    def labels_of(self, detector):
        return self.update(("detector labels", detector), 60,
                           self.sources.detector_labels, detector) or []

    @staticmethod
    def frame_age(frame):
        if frame is None or "received_at" not in frame.info:
            return ""
        return f" · last picture {max(0, int(time.time() - frame.info['received_at']))}s ago"

    def picture_of(self, camera, selection):
        """The picture a right-click was on, frozen, and its moment."""
        if selection[0] == "snapshot" and selection[1] is not None:
            return selection[1].copy(), selection[1].info.get("received_at", time.time())
        if (selection[0] == "row" and selection[1] == self.selected
                and self.player.frame is not None and self.camera == camera):
            return self.player.frame.copy(), self.player.wall_time(selection[1])
        return None, None

    def start_drawing(self, camera, selection, detector, label):
        image, at = self.picture_of(camera, selection)
        if image is None:
            self.message("No picture to draw on yet; try again in a moment")
            return
        self.drawing = {"camera": camera, "detector": detector, "label": label,
                        "image": image, "at": at, "placed": None, "start": None, "end": None}

    def finish_drawing(self):
        drawing, self.drawing = self.drawing, None
        (x0, y0), (x1, y1) = drawing["start"], drawing["end"]
        left, top, right, bottom = drawing["placed"]
        sx = drawing["image"].width / max(1, right - left)
        sy = drawing["image"].height / max(1, bottom - top)
        x0, x1 = sorted((min(max(x0, left), right), min(max(x1, left), right)))
        y0, y1 = sorted((min(max(y0, top), bottom), min(max(y1, top), bottom)))
        box = (round((x0 - left) * sx), round((y0 - top) * sy),
               max(2, round((x1 - x0) * sx)), max(2, round((y1 - y0) * sy)))
        box = (min(box[0], drawing["image"].width - box[2]),
               min(box[1], drawing["image"].height - box[3]), box[2], box[3])

        def send():
            try:
                self.sources.add_label(drawing["camera"], drawing["detector"], drawing["label"],
                                       drawing["image"], box, drawing["at"])
                self.message(f"Added {drawing['label']} for {drawing['detector']}; "
                             "it goes into the next training round")
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                self.message("Could not add the detection: " + str(exc))
            self.next["Kilix findings"] = 0
        self.pool.submit(send)

    def toggle_maximized(self, pane):
        self.maximized = None if self.maximized == pane else pane

    def boxes_at(self, camera, at=None):
        """Boxes to draw over `camera`'s picture: live (the newest second
        seen in the last few), or at a moment of the playing recording."""
        if not self.show_boxes:
            return []
        if at is None:
            rows = [r for r in self.results.get("Kilix boxes") or [] if r[0] == camera]
            newest = max((r[1] for r in rows), default=None)
            if newest is None or newest < time.time() - 3:
                return []
            return [r[2:8] for r in rows if r[1] == newest]
        rows = self.results.get(("row boxes", camera, self.selected[0])) if self.selected else None
        second = math.floor(at)
        return [r[2:8] for r in rows or [] if r[0] == camera and second - 1 <= r[1] <= second]

    def canvas(self, w, h, clear=True):
        """The frame to draw on, cleared, kept from frame to frame. Its
        pixels are `self.pixels`, which the terminal is given directly."""
        from PIL import Image

        if self.canvas_image is None or self.canvas_image.size != (w, h):
            buffer = bytearray(w * h * 4)
            image = Image.frombuffer("RGBA", (w, h), buffer, "raw", "RGBA", 0, 1)
            image.readonly = 0  # draw into `buffer` itself
            image.putpixel((0, 0), (1, 2, 3, 4))
            if buffer[:4] != b"\x01\x02\x03\x04":  # a Pillow that copied it
                image, buffer = Image.new("RGBA", (w, h)), None
            self.canvas_image = image
            self.pixels = None if buffer is None else (C.c_ubyte * len(buffer)).from_buffer(buffer)
        if clear:
            self.canvas_image.paste(BACKGROUND, (0, 0, w, h))
        return self.canvas_image

    def variant(self, font, size):
        """`font` at another size, made once (a font load is not cheap)."""
        key = (font.path, font.size, size)
        if key not in self.variants:
            self.variants[key] = font.font_variant(size=size)
        return self.variants[key]

    def rotate(self, camera, degrees):
        turned = (self.rotations.get(camera, 0) + degrees) % 360
        if turned:
            self.rotations[camera] = turned
        else:
            self.rotations.pop(camera, None)
        if self.rotation_file is not None:
            try:
                save_rotations(self.rotation_file, self.rotations)
            except OSError as exc:
                self.message("Could not save the rotation: " + str(exc))
                return
        self.message(f"{camera} turned to {turned}°")

    def save_layout(self):
        if self.layout_path is None:
            return
        path = self.layout_path
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
            try:
                json.dump({"layout": self.layout, "show_boxes": self.show_boxes,
                           "camera_order": self.camera_order}, f)
                f.flush()
                os.replace(f.name, path)
            finally:
                Path(f.name).unlink(missing_ok=True)

    def resize_panels(self, x, y):
        w, h = self.wall_size
        index = self.drag_divider
        if index == 0:
            self.layout[0] = min(max(x, self.min_width), w - self.min_width) / w
            return
        edges = [0, self.panel_boundary, self.custom_boundary, self.record_boundary, h]
        low = edges[index - 1] + (self.min_height if index > 1 else self.min_height)
        high = edges[index + 1] - self.min_height
        self.layout[index] = min(max(y, low), high) / h

    def input(self, kind, x, y, value):
        self.last_activity = time.monotonic()
        if self.saver_on:
            self.wake()
            return True
        if self.drawing is not None:
            placed = self.drawing["placed"]
            if kind == 3 and value in (27, ord("q")):
                self.drawing = None
                self.message("Not added")
            elif kind == 1 and placed and placed[0] <= x < placed[2] and placed[1] <= y < placed[3]:
                self.drawing["start"] = self.drawing["end"] = (x, y)
            elif kind in (5, 6) and self.drawing["start"]:
                self.drawing["end"] = (x, y)
                if kind == 6:
                    (x0, y0), (x1, y1) = self.drawing["start"], self.drawing["end"]
                    if abs(x1 - x0) >= 6 and abs(y1 - y0) >= 6:
                        self.finish_drawing()
                    else:
                        self.drawing["start"] = self.drawing["end"] = None
            return True
        if self.dragging_camera is not None:
            if kind in (5, 6):
                self.drag_point = (x, y)
            if kind == 6:
                self.drop_camera(x, y)
            elif kind == 3 and value == 27:
                self.dragging_camera = self.drag_point = None
            return True
        if self.drag_divider is not None:
            if kind in (5, 6):
                self.resize_panels(x, y)
            if kind == 6:
                self.drag_divider = None
                try:
                    self.save_layout()
                except OSError as exc:
                    self.message("Could not save panel sizes: " + str(exc))
            return True
        if kind in (5, 6):
            return True
        if kind == 1 and not self.context:
            # A pane's maximize and collapse buttons sit on the divider
            # above it: the button wins.
            buttons = (self.toggle_maximized, self.collapse_recordings)
            for box, action, args in self.targets:
                if action in buttons and box[0] <= x < box[2] and box[1] <= y < box[3]:
                    action(*args)
                    return True
        if kind == 1 and not self.context and not self.camera:
            # A live camera's name is its handle: drag it onto another tile.
            for (left, top, right, bottom), name in self.camera_labels:
                if left <= x < right and top <= y < bottom:
                    self.dragging_camera, self.drag_point = name, (x, y)
                    self.drag_start = (x, y)
                    return True
        if kind == 2 and not self.camera and x < self.split:
            self.live_scroll = max(0, min(self.live_scroll + (1 if value > 0 else -1),
                                          self.live_rows))
            return True
        if kind == 1 and not self.context and self.maximized is None:
            if abs(x - self.split) <= self.grip_radius:
                self.drag_divider = 0
            elif x > self.split:
                for index, edge in enumerate((self.panel_boundary, self.custom_boundary,
                                              self.record_boundary), 1):
                    if abs(y - edge) <= self.grip_radius:
                        self.drag_divider = index
                        break
            if self.drag_divider is not None:
                return True
        if kind == 4:
            self.context = None
            self.context_targets = []
            for (left, top, right, bottom), camera, selection in self.media_targets:
                if left <= x < right and top <= y < bottom:
                    self.context = (x, y, camera, selection)
                    break
            return True
        if self.context:
            if kind == 1:
                for (left, top, right, bottom), action in self.context_targets:
                    if left <= x < right and top <= y < bottom:
                        selection = self.context[3]
                        if action == "Add detection ›":
                            x0, y0, camera, picked = self.context
                            self.context = (x0, y0, camera, ("add", picked))
                            self.context_targets = []
                            return True
                        if selection[0] == "add":
                            detector, _, label = action.partition(" › ")
                            self.start_drawing(self.context[2], selection[1], detector, label)
                        elif action in ("Show detection boxes", "Hide detection boxes"):
                            self.toggle_boxes()
                        elif action in ROTATE_ACTIONS:
                            self.rotate(self.context[2], ROTATE_ACTIONS[action])
                        elif action == "Timelapse":
                            self.open_timelapse(self.context[2])
                        elif selection[0] == "finding" and action.startswith("↻ Retrain "):
                            self.request_retrain(selection[1][3])
                        elif selection[0] == "finding" and (
                                action[:1] in "✓✗" or action == "Clear verdict"):
                            self.give_verdict(action, selection[1])
                        elif selection[0] == "event" and action in ("Mark reviewed", "Mark new"):
                            self.mark_reviewed(selection[1], action == "Mark reviewed")
                        else:
                            self.command = (action, *self.context[2:])
                        break
                self.context = None
            elif kind == 3 and value in (27, ord("q")):
                self.context = None
            return True
        if kind == 3 and value == 27 and self.maximized:
            self.maximized = None
            return True
        if kind == 3 and self.camera and self.selected and not self.live:
            if value in SEEK_KEYS:
                self.player.skip(SEEK_KEYS[value])
                return True
            if value == ord(" "):
                self.player.toggle_pause()
                return True
        if kind == 3 and value in (ord("m"), ord("M")):
            self.request_manager()
            return True
        if kind == 3 and value in (ord("q"), 27):
            if self.camera:
                self.player.stop()
                self.camera = self.selected = None
                self.cancel_timelapse()
                self.live = False
                if self.motion_camera:
                    self.motion_camera = self.motion_anchor = None
                    self.events_offset = 0
            else:
                return False
        if (
            kind == 2
            and self.camera
            and self.selected
            and x < self.split
            and self.history
        ):
            try:
                idx = self.history.index(self.selected)
            except ValueError:
                idx = 0
            idx = max(0, min(len(self.history) - 1, idx + value))
            self.playing_event = None
            self.anchor = self.history[idx][0]
            self.select(self.history[idx])
            self.align_recording(self.selected)
            return True
        if kind in (1, 2):
            self.keyboard_focus = False
            self.key_row = 0
        if kind in (1, 2) and x >= self.split:
            self.focus_panel = ("clips" if y < self.panel_boundary else
                                "custom" if y < self.custom_boundary else
                                "subjects" if y < self.record_boundary else "recordings")
        if kind == 3 and value == 9:
            self.keyboard_focus = True
            self.key_row = 0
            panels = ("clips", "custom", "subjects", "recordings")
            self.focus_panel = panels[(panels.index(self.focus_panel) + 1) % len(panels)]
        if kind == 3 and value in (ord("j"), ord("k"), 13):
            self.keyboard_focus = True
            rows = self.panel_targets()
            if rows:
                self.key_row = min(self.key_row, len(rows) - 1)
                if value == 13:
                    _, action, args = rows[self.key_row]
                    action(*args)
                else:
                    step = 1 if value == ord("j") else -1
                    if 0 <= self.key_row + step < len(rows):
                        self.key_row += step
                    else:
                        self.scroll(step)
            return True
        if kind == 2:
            self.scroll(value * 3)
        if kind == 1:
            if self.camera and self.selected and self.scrubber:
                left, top, right, bottom = self.scrubber
                if left <= x < right and top <= y < bottom:
                    self.player.seek(
                        self.player.duration * (x - left) / (right - left),
                    )
                    return True
            for box, action, args in self.targets:
                if box[0] <= x < box[2] and box[1] <= y < box[3]:
                    action(*args)
                    break
        return True

    def draw(self, w, h, font):
        from PIL import Image, ImageDraw, ImageOps

        if self.saver_on:
            return self.draw_saver(w, h, font)
        font = text_font(font)
        # Drawn straight in the terminal's RGBA, into memory the terminal
        # reads as it is: no conversion and no copy per frame.
        im = self.canvas(w, h)
        d = ImageDraw.Draw(im)
        unit = font.size
        line = unit + 12
        pad = max(6, unit // 2)
        self.wall_size = (w, h)
        self.grip_radius = max(3, unit // 5)
        self.min_width = min(w // 3, max(150, 13 * unit))
        self.min_height = min(h // 3, 2 * line + 2 * pad)
        split = self.split = max(self.min_width, min(w - self.min_width, round(w * self.layout[0])))
        if self.maximized == "camera":
            split = self.split = w
        elif self.maximized:
            split = self.split = 0
        ink, muted, accent = "#edf4f3", "#a4b4bd", "#8fe3bc"
        self.targets = []
        self.camera_tiles = []
        self.media_targets = []
        self.scrubber = None

        def text(x, y, s, color=ink):
            d.text((x, y), s, font=font, fill=color)

        fitted, self.fitted = self.fitted, {}

        def picture(image, box, camera=None):
            # Scaling is most of a frame's work; a picture that has not
            # changed keeps last frame's scaled copy.
            turn = self.rotations.get(camera, 0)
            key = (id(image), box[2] - box[0], box[3] - box[1], turn)
            kept = fitted.get(key) or self.fitted.get(key)
            if kept and kept[0] is image:
                fit = kept[1]
            else:
                if turn:
                    image_turned = image.rotate(-turn, expand=True)
                else:
                    image_turned = image
                fit = ImageOps.contain(
                    image_turned, (max(1, box[2] - box[0]), max(1, box[3] - box[1]))
                )
            self.fitted[key] = (image, fit)
            left = box[0] + (box[2] - box[0] - fit.width) // 2
            top = box[1] + (box[3] - box[1] - fit.height) // 2
            im.paste(fit, (left, top))
            return (left, top, left + fit.width, top + fit.height)

        box_font = self.variant(font, max(10, round(unit * 0.6)))

        def overlay(placed, boxes, camera=None):
            """Boxes (label, score, x, y, w, h; 0..1 of the frame) over a
            picture placed at `placed`, turned with the camera's picture."""
            left, top, right, bottom = placed
            turn = self.rotations.get(camera, 0)
            boxes = [(label, score, *rotate_box(turn, *where))
                     for label, score, *where in boxes]
            for label, score, bx, by, bw, bh in boxes:
                x0, y0 = left + bx * (right - left), top + by * (bottom - top)
                x1, y1 = x0 + bw * (right - left), y0 + bh * (bottom - top)
                d.rectangle((x0, y0, x1, y1), outline="#ffd166", width=2)
                caption = label + (f" {score:.0%}" if score else "")
                cy = max(top, y0 - box_font.size - 3)
                d.rectangle((x0, cy, x0 + d.textlength(caption, font=box_font) + 4,
                             cy + box_font.size + 3), fill="#ffd166")
                d.text((x0 + 2, cy + 1), caption, font=box_font, fill="#10171c")

        hidden = []

        def begin(pane):
            """Draw a pane unless another fills the window: then into a
            scrap canvas, with its click targets dropped afterwards."""
            nonlocal d, im
            if self.maximized in (None, pane):
                hidden.append(None)
                return
            hidden.append((d, im, len(self.targets), len(self.media_targets)))
            im = Image.new("RGB", (1, 1))
            d = ImageDraw.Draw(im)

        def end():
            nonlocal d, im
            saved = hidden.pop()
            if saved:
                d, im = saved[0], saved[1]
                del self.targets[saved[2]:]
                del self.media_targets[saved[3]:]

        begin("camera")
        if self.maximized not in (None, "camera"):
            self.camera_labels = []
        elif self.camera:
            text(pad, pad, "‹  Camera wall", accent)
            self.targets.append(((0, 0, split, line), self.input, (3, 0, 0, 27)))
            text(pad, line + pad, self.camera)
            playing = bool(self.selected) and not self.live
            bottom = h - line * (5 if playing else 4)
            self.camera_tiles.append(((pad, line * 3, split - pad, bottom), self.camera))
            if self.selected:
                self.media_targets.append((*self.camera_tiles[-1], ("row", self.selected)))
            if self.live:
                frame = self.results.get(("frame", self.camera))
                if frame:
                    placed = picture(frame, (pad, line * 3, split - pad, h - line * 4), self.camera)
                    self.media_targets.append((placed, self.camera, ("snapshot", frame)))
                    if not self.frigate_picture(self.camera):
                        overlay(placed, self.boxes_at(self.camera), self.camera)
                failed = ("frame", self.camera) in self.errors
                text(pad, h - line * 4,
                     "Live picture unavailable · retrying" + self.frame_age(frame) if failed
                     else "● Live   ·   pick a motion clip on the right to play it",
                     muted if failed else accent)
            else:
                if self.player.frame:
                    placed = picture(self.player.frame, (pad, line * 3, split - pad, bottom), self.camera)
                    if self.selected:
                        overlay(placed, self.boxes_at(self.camera, self.player.wall_time(self.selected)),
                                self.camera)
                text(pad, bottom, self.player.status, muted)
                label = "● Live"
                right = split - pad
                left = right - int(d.textlength(label, font=font)) - 2 * pad
                if self.selected:
                    left -= sum(int(d.textlength(t, font=font)) + 3 * pad
                                for t in ("Next ›", "‹ Previous"))
                    right = left + int(d.textlength(label, font=font)) + 2 * pad
                d.rectangle((left, line, right - 1, line * 2 - 1), fill="#345b57")
                text(left + pad, line, label, accent)
                self.targets.append(((left, line, right, line * 2), self.go_live, ()))
            if self.selected:
                row = self.selected
                text(
                    pad,
                    h - line * 2,
                    (row[2] if row[4] == "Timelapse" else
                     dt.datetime.fromtimestamp(row[0]).strftime("%b %d  %H:%M:%S")
                     + "   "
                     + row[2])
                    + f"   {int(self.player.position) // 60}:{int(self.player.position) % 60:02d}"
                    + f" / {int(self.player.duration) // 60}:{int(self.player.duration) % 60:02d}",
                )

                previous, following = self.playback_neighbors()
                right = split - pad
                for label, item in (("Next ›", following), ("‹ Previous", previous)):
                    left = right - int(d.textlength(label, font=font)) - 2 * pad
                    top = line
                    d.rectangle((left, top, right - 1, line * 2 - 1),
                                fill="#253239" if item is not None else "#192227")
                    text(left + pad, top, label, ink if item is not None else muted)
                    if item is not None:
                        self.targets.append(((left, top, right, line * 2),
                                             self.navigate_playback, (item,)))
                    right = left - pad

                controls = [
                    ("Replay" if self.player.ended else "Resume" if self.player.paused else "Pause",
                     self.player.toggle_pause, ()),
                    ("↶ 10s", self.player.rewind, ()),
                    ("⟳ Loop", self.player.toggle_loop, ()),
                    *((f"{speed:g}×", self.player.set_speed, (speed,))
                      for speed in (0.25, 0.5, 1, 2, 4)),
                ]
                if self.player.has_audio:
                    controls.append(("♪ Muted" if self.player.muted else "♪ Sound",
                                     self.player.toggle_mute, ()))
                if row[4] != "Timelapse":
                    controls.append(("Save as…", self.request_save_as, (self.camera, ("row", row))))
                seeks = [(f"{'‹' if s < 0 else '›'} {abs(s)}s", self.player.skip, (s,))
                         for s in (-3, -2, -1, 1, 2, 3)]
                buttons = [(i, len(controls), h - 3 * line, c) for i, c in enumerate(controls)]
                buttons += [(i, len(seeks), h - 4 * line, c) for i, c in enumerate(seeks)]
                for i, count, top, (label, action, args) in buttons:
                    left = pad + i * (split - 2 * pad) // count
                    right = pad + (i + 1) * (split - 2 * pad) // count
                    active = (bool(action == self.player.set_speed and args[0] == self.player.speed)
                              or (action == self.player.toggle_loop and self.player.loop)
                              or (action == self.player.toggle_mute and not self.player.muted))
                    d.rectangle((left, top, right - 2, top + line - 2),
                                fill="#345b57" if active else "#253239")
                    text((left + right - d.textlength(label, font=font)) / 2,
                         top + 2, label, accent if active else ink)
                    self.targets.append(((left, top, right, top + line), action, args))

                self.scrubber = (pad, h - line, split - pad, h)
                d.rectangle((pad, h - line + 6, split - pad, h - 8), fill="#345b57")
                progress = min(1, self.player.position / max(1, self.player.duration))
                d.rectangle(
                    (pad, h - line + 6, pad + progress * (split - 2 * pad), h - 8),
                    fill=accent,
                )
        else:
            text(pad, pad, "Live cameras", accent)
            label = "Manage cameras"
            left = max(pad, split - line - pad - int(d.textlength(label, font=font)))
            text(left, pad, label, accent)
            self.targets.append(
                ((left - pad, 0, split - line, line + pad), self.request_manager, ())
            )
            # Tiles fill the panel's width, 16:9 under a name line; rows
            # that do not fit are reached by scrolling.
            self.camera_labels = []
            cols = min(2, max(1, len(self.names)))
            nr = max(1, math.ceil(len(self.names) / cols))
            gap = max(2, pad // 3)
            tw = max(1, (split - 2 * pad + gap) // cols)
            th = max(1, tw - gap) * 9 // 16 + line + gap
            top_edge = line + pad
            fit = max(1, (h - top_edge) // th)
            self.live_rows = max(0, nr - fit)
            self.live_scroll = max(0, min(self.live_scroll, self.live_rows))
            grid_left = pad
            for i, name in enumerate(self.names):
                row = i // cols - self.live_scroll
                if row < 0 or top_edge + row * th >= h:
                    continue
                x = grid_left + (i % cols) * tw
                y = top_edge + row * th
                box = (x, y, x + tw - gap, min(h, y + th - gap))
                self.camera_tiles.append((box, name))
                self.camera_labels.append(
                    ((x, y, x + int(d.textlength(name, font=font)) + pad, y + line), name))
                self.targets.append((box, self.open_live, (name,)))
                frame = self.results.get(("frame", name))
                self.media_targets.append((box, name, ("snapshot", frame)))
                failed = ("frame", name) in self.errors or (
                    name not in self.local and self.frigate.get(name, 1) == 0)
                text(
                    x,
                    y,
                    name + (" · offline" + self.frame_age(frame) if failed else ""),
                    muted if failed else ink,
                )
                if frame and box[3] - y > line + pad:
                    placed = picture(frame, (x, y + line, box[2], box[3]), name)
                    if not self.frigate_picture(name):
                        overlay(placed, self.boxes_at(name), name)
            if self.live_rows:
                # Where the visible rows sit in the whole list.
                track = h - top_edge
                knob = max(line, track * fit // nr)
                at = top_edge + (track - knob) * self.live_scroll // self.live_rows
                d.rectangle((split - 4, at, split - 1, at + knob), fill="#41545d")
            if self.dragging_camera and self.drag_point:
                target = self.drop_side(*self.drag_point)
                if target and target[0] != self.dragging_camera:
                    (l, t, r, b), _ = next(tile for tile in self.camera_tiles if tile[1] == target[0])
                    px, py = self.drag_point
                    dx = (px - (l + r) / 2) / max(1, r - l)
                    dy = (py - (t + b) / 2) / max(1, b - t)
                    if abs(dx) >= abs(dy):
                        edge = (l, t, l + 3, b) if dx < 0 else (r - 3, t, r, b)
                    else:
                        edge = (l, t, r, t + 3) if dy < 0 else (l, b - 3, r, b)
                    d.rectangle(edge, fill=accent)
                px, py = self.drag_point
                d.text((px + pad, py), self.dragging_camera, font=font, fill=accent)
        end()
        self.clips = [r for r in self.events if not self.motion_camera or r[0] == self.motion_camera]
        if self.motion_camera:
            known = {event[1] for event in self.clips}
            older = [
                (self.motion_camera, row[0], "motion")
                for row in self.history
                if row[2] == "Motion clip" and row[0] not in known
            ]
            self.local_events.update(older)
            self.clips.extend(older)
        total_clips = len(self.clips)
        group_sizes = {}
        if not self.motion_camera:
            now = time.time()
            signature = (id(self.events), frozenset(self.expanded_cameras),
                         self.show_recents, int(now // 5))
            if signature != self.clip_signature:
                self.clip_signature = signature
                self.grouped = grouped_clips(self.clips, self.expanded_cameras, now,
                                             self.show_recents)
            self.clips, group_sizes = self.grouped
        boundary = self.panel_boundary = min(h - 3 * self.min_height,
                                             max(self.min_height, round(h * self.layout[1])))
        custom_top = boundary
        custom_bottom = self.custom_boundary = min(h - 2 * self.min_height,
                                                   max(boundary + self.min_height, round(h * self.layout[2])))
        record_top = self.record_boundary = min(h - self.min_height,
                                                max(custom_bottom + self.min_height, round(h * self.layout[3])))
        thumb_h = max(24, min(4 * unit, (boundary - line - pad) // 3 - 3))
        thumb_w = thumb_h * 16 // 9
        card_font = font
        card_cols = 1
        if w - split >= 640:
            compact = self.variant(font, max(12, round(unit * 0.72)))
            # Captions stack (time, then type, then camera), so the widest
            # line is the time or a camera name.
            caption_width = int(max([d.textlength("12/31 23:59:59", font=compact)] +
                                    [d.textlength(cam, font=compact) for cam in self.names]))
            room = (w - split) // 2 - caption_width - 4 * pad
            if room >= 80:
                card_cols = 2
                card_font = compact
                thumb_w = min(thumb_w, room)
                thumb_h = max(thumb_w * 9 // 16, 2 * (compact.size + 3))
        # A maximized right-hand pane takes the whole height (thumbnails
        # keep the size the layout gives them).
        edges = {"clips": (h, h, h), "custom": (0, h, h), "detections": (0, 0, h),
                 "recordings": (0, 0, 0)}.get(self.maximized)
        if edges:
            boundary, custom_bottom, record_top = edges
            custom_top = self.panel_boundary = boundary
            self.custom_boundary, self.record_boundary = custom_bottom, record_top
        caption = card_font.size + 2
        # A card is as tall as its thumbnail or its stacked captions: Motion
        # clips has camera, time, type; Custom detections adds the camera
        # under a group's head and a verdict line.
        clip_step = max(thumb_h, 3 * caption) + pad
        custom_step = max(thumb_h, 5 * caption) + pad
        # Detections are cards too, laid out as Motion clips is.
        self.subject_page = card_cols * max(0, (record_top - custom_bottom - line - pad) // clip_step)
        self.subject_offset = max(0, min(self.subject_offset, len(self.detection_rows) - self.subject_page))
        self.clip_page = card_cols * max(1, (boundary - line - pad) // clip_step)
        # A finding someone marked wrong is training material now, not a
        # detection: it leaves the panel (and its group's count) at once.
        shown = [f for f in self.findings
                 if (self.finding_info.get(f) or (0, "", ""))[1] != "disagree"]
        self.custom_rows, self.custom_groups = custom_cards(shown, self.expanded_detectors,
                                                            time.time(), self.show_recents)
        self.custom_page = card_cols * max(1, (custom_bottom - custom_top - line - pad) // custom_step)
        self.custom_offset = max(0, min(self.custom_offset, len(self.custom_rows) - self.custom_page))
        record_rows_fit = max(1, (h - record_top - line - pad) // line)
        # Two columns when the list overflows and both fit side by side, in
        # the smaller card font if that is what makes them fit.
        def widest(face):
            return max([d.textlength(f"▾ {cam}", font=face) for cam in self.names] +
                       [d.textlength("  12/31 23:59:59  Motion clip", font=face)])

        self.record_font = font
        self.record_cols = 1
        if len(self.record_rows) > record_rows_fit:
            small = self.variant(font, max(12, round(unit * 0.72)))
            for face in (font, small):
                if w - split >= 2 * (widest(face) + 2 * pad):
                    self.record_cols, self.record_font = 2, face
                    break
        self.record_rows_per_col = record_rows_fit
        self.record_page = record_rows_fit * self.record_cols
        if self.motion_anchor:
            event, visible_row = self.motion_anchor
            try:
                self.events_offset = self.clips.index(event) - visible_row
            except ValueError:
                self.motion_anchor = None
        self.events_offset = max(
            0, min(self.events_offset, len(self.clips) - self.clip_page)
        )
        self.record_scroll = max(
            0, min(self.record_scroll, len(self.record_rows) - self.record_page)
        )
        begin("dividers")
        d.line((split, 0, split, h), fill="#41545d")
        d.line((split, boundary, w, boundary), fill="#41545d")
        d.line((split, custom_bottom, w, custom_bottom), fill="#41545d")
        d.line((split, record_top, w, record_top), fill="#41545d")
        end()
        begin("custom")
        text(split + pad, custom_top + pad, f"Custom detections   {len(shown)}", accent)
        if not self.custom_rows:
            text(split + pad, custom_top + line + pad, "No custom detections", muted)
        for i, finding in enumerate(self.custom_rows[self.custom_offset:self.custom_offset + self.custom_page]):
            cam, stamp, label, detector = finding[:4]
            y = custom_top + line + pad + (i // card_cols) * custom_step
            left = split + (i % card_cols) * (w - split) // card_cols
            right = split + ((i % card_cols) + 1) * (w - split) // card_cols
            bottom = min(custom_bottom, y + custom_step)
            head = finding in self.custom_groups
            self.media_targets.append(((left, y, right, bottom), cam, ("finding", finding)))
            inset = 0 if head else pad * 2
            thumb = (left + pad + inset, y, left + pad + inset + thumb_w, y + thumb_h)
            d.rectangle(thumb, fill="#253239")
            image = self.cached_thumbnail(finding, finding=True)
            if image is not None:
                placed = picture(image, thumb, cam)
                where = self.finding_boxes.get(finding)
                if self.show_boxes and where:
                    overlay(placed, [(label, 0, *where)], cam)
            tx = thumb[2] + pad
            if head:
                marker = "▾" if detector in self.expanded_detectors else "▸"
                d.text((tx, y), f"{marker} {detector} ({self.custom_groups[finding]})",
                       font=card_font, fill=ink)
                self.targets.append(((tx, y, right, y + card_font.size + 2),
                                     self.toggle_detector, (detector,)))
            else:
                d.text((tx, y), cam, font=card_font, fill=ink)
            # Time, then type, then (under a group's head) the camera, each
            # on its own line so narrow panes fit.
            lines = [(dt.datetime.fromtimestamp(stamp).strftime("%m/%d %H:%M:%S"), accent),
                     (label, accent)]
            if head:
                lines.append((cam, muted))
            said = verdict_text(self.finding_info.get(finding), label)
            if said:
                lines.append((said, accent if said.startswith("✓") else "#f0a35e"))
            for n, (said_line, colour) in enumerate(lines, 1):
                d.text((tx, y + n * caption), said_line, font=card_font, fill=colour)
            self.targets.append(((left, y, right, bottom), self.open_finding, (finding,)))
        end()
        begin("clips")
        text(
            split + pad,
            pad,
            f"Motion clips   {total_clips}",
            accent,
        )
        if not self.motion_camera:
            marker = "▾" if self.show_recents else "▸"
            label = f"{marker} Recents · 15m"
            left = w - line - pad - int(d.textlength(label, font=font))
            # Keep the control usable when the sidebar is narrow.
            if left <= split + 2 * pad + d.textlength(f"Motion clips   {total_clips}", font=font):
                label = f"{marker} 15m"
                left = w - line - pad - int(d.textlength(label, font=font))
            text(left, pad, label, accent)
            self.targets.append(((left - pad, 0, w - line, line + pad), self.toggle_recents, ()))
        end()
        begin("detections")
        text(split + pad, custom_bottom + pad, f"Detections   {len(self.subjects)}", accent)
        if not self.detection_rows and self.subject_page:
            text(split + pad, custom_bottom + line + pad, "No retained detections", muted)
        rows = self.detection_rows[self.subject_offset:self.subject_offset + self.subject_page]
        for i, (kind, item) in enumerate(rows):
            y = custom_bottom + line + pad + (i // card_cols) * clip_step
            left = split + (i % card_cols) * (w - split) // card_cols
            right = split + ((i % card_cols) + 1) * (w - split) // card_cols
            box = (left, y, right, min(record_top, y + clip_step))
            cam, stamp, label = item[:3]
            thumb = (left + pad, y, left + pad + thumb_w, y + thumb_h)
            d.rectangle(thumb, fill="#253239")
            image = self.cached_thumbnail(tuple(item[:3]))
            if image is not None:
                picture(image, thumb, cam)
            tx = thumb[2] + pad
            if (cam, stamp) in self.alert_events:
                label = "Alert · " + label
            colour = accent if (cam, stamp) in self.alert_events or label == "person" else muted
            if self.reviewed(cam, stamp):
                colour = muted
            d.text((tx, y), cam, font=card_font, fill=ink)
            d.text((tx, y + caption), review_mark(self.reviewed(cam, stamp)) +
                   dt.datetime.fromtimestamp(stamp).strftime("%m/%d %H:%M:%S"),
                   font=card_font, fill=colour)
            d.text((tx, y + 2 * caption), label, font=card_font, fill=colour)
            self.targets.append((box, self.open_subject, (item,)))
            self.media_targets.append((box, cam, ("event", item)))
        end()
        failed_sources = [key for key in ("Kilix cameras", "Frigate cameras") if key in self.errors]
        discovery_status = (", ".join(failed_sources) + " unavailable · retrying") if failed_sources else ""
        begin("recordings")
        text(
            split + pad,
            record_top + pad,
            discovery_status or f"Camera recordings   {len(self.names)} cameras",
            accent,
        )
        end()
        begin("clips")
        if not self.clips:
            text(split + pad, line + pad, "No clips available", muted)
        for i, event in enumerate(
            self.clips[self.events_offset : self.events_offset + self.clip_page]
        ):
            cam, stamp, label = event
            y = line + pad + (i // card_cols) * clip_step
            left = split + (i % card_cols) * (w - split) // card_cols
            right = split + ((i % card_cols) + 1) * (w - split) // card_cols
            self.media_targets.append(((left, y, right, min(boundary, y + clip_step)), cam, ("event", event)))
            inset = pad * 2 if not self.motion_camera and event not in group_sizes else 0
            thumb = (left + pad + inset, y, left + pad + inset + thumb_w, y + thumb_h)
            d.rectangle(thumb, fill="#253239")
            image = self.cached_thumbnail(event)
            if image is not None:
                picture(image, thumb, event[0])
            tx = thumb[2] + pad
            if event in group_sizes:
                marker = "▾" if cam in self.expanded_cameras else "▸"
                d.text((tx, y), f"{marker} {cam} ({group_sizes[event]})", font=card_font, fill=ink)
                self.targets.append(
                    ((tx, y, right, y + card_font.size + 2), self.toggle_group, (cam,))
                )
            else:
                d.text((tx, y), cam, font=card_font, fill=ink)
            stamp_text = review_mark(self.reviewed(cam, stamp)) + \
                dt.datetime.fromtimestamp(stamp).strftime("%m/%d %H:%M:%S")
            if (cam, stamp) in self.alert_events:
                label = "Alert · " + label
            colour = accent if (cam, stamp) in self.alert_events or label == "person" else muted
            if self.reviewed(cam, stamp):
                colour = muted
            d.text((tx, y + caption), stamp_text, font=card_font, fill=colour)
            d.text((tx, y + 2 * caption), label, font=card_font, fill=colour)
            self.targets.append(
                ((left, y, right, min(boundary, y + clip_step)), self.open_clip, (event, i))
            )
        end()
        begin("recordings")
        if not self.names and not discovery_status:
            text(split + pad, record_top + line + pad, "No cameras available", muted)
        column_width = (w - split) // self.record_cols
        for i, (cam, row) in enumerate(
            self.record_rows[self.record_scroll : self.record_scroll + self.record_page]
        ):
            column, at = divmod(i, self.record_rows_per_col)   # down, then across
            x0 = split + column * column_width
            x1 = x0 + column_width
            y = record_top + line + pad + at * line
            if column:
                d.line((x0, y, x0, y + line), fill="#41545d")
            if row is None:
                marker = "▾" if cam in self.expanded_recordings else "▸"
                d.text((x0 + pad, y), f"{marker} {cam}", font=self.record_font, fill=ink)
                self.targets.append(((x0, y, x1, y + line), self.toggle_recordings, (cam,)))
                continue
            if isinstance(row, str):
                d.text((x0 + 3 * pad, y), row, font=self.record_font, fill=muted)
                continue
            self.media_targets.append(((x0, y, x1, y + line), cam, ("row", row)))
            stamp = dt.datetime.fromtimestamp(row[0]).strftime("%m/%d %H:%M:%S")
            label = "Partial" if row[2] == "Partial clip" else row[4]
            d.text((x0 + pad, y), f"  {stamp}  {label}", font=self.record_font,
                   fill=accent if row == self.selected else ink)
            self.targets.append(
                ((x0, y, x1, y + line), self.open_recording, (cam, row))
            )
        end()
        begin("dividers")
        for index, edge in enumerate((split, boundary, custom_bottom, record_top)):
            color = accent if self.drag_divider == index else "#81969e"
            center = (split + w) // 2
            grip = ((edge, h // 2 - unit, edge, h // 2 + unit) if index == 0
                    else (center - unit, edge, center + unit, edge))
            d.line(grip, fill=color, width=max(3, self.grip_radius))
        end()
        if self.keyboard_focus and not self.context:
            rows = self.panel_targets()
            if rows:
                self.key_row = min(self.key_row, len(rows) - 1)
                d.rectangle(rows[self.key_row][0], outline=accent, width=2)
        # Each shown pane's maximize (or restore) button, top right; ahead
        # of every other target, so it wins over a header's own.
        buttons = []

        def centred(glyph, box, fill):
            """Draw a glyph in the middle of box by its inked extent, not
            its advance width and line height."""
            x0, y0, x1, y1 = d.textbbox((0, 0), glyph, font=font)
            d.text((box[0] + (box[2] - box[0] - (x1 - x0)) / 2 - x0,
                    box[1] + (box[3] - box[1] - (y1 - y0)) / 2 - y0), glyph, font=font, fill=fill)

        for pane, left, top, right in (("camera", 0, 0, split), ("clips", split, 0, w),
                                       ("custom", split, custom_top, w),
                                       ("detections", split, custom_bottom, w),
                                       ("recordings", split, record_top, w)):
            if self.maximized not in (None, pane) or right - left < 2 * line:
                continue
            box = (right - line, top, right, top + line)
            glyph = "▣" if self.maximized == pane else "□"
            centred(glyph, box, accent)
            buttons.append((box, self.toggle_maximized, (pane,)))
            if pane == "recordings" and self.expanded_recordings:
                # Collapse every camera's list at once, beside maximize.
                fold = (box[0] - line, top, box[0], top + line)
                centred("⊟", fold, accent)
                buttons.append((fold, self.collapse_recordings, ()))
        self.targets[:0] = buttons
        if self.export_job and self.export_job.done():
            try:
                self.export_job.result()
                self.message("Saved to " + self.export_path)
            except Exception as exc:
                self.message("Save failed: " + str(exc))
            self.export_job = None
        if self.feedback_until > time.monotonic() or self.export_job:
            # Top of the camera pane, under the camera name and above the
            # picture, clear of the playback controls and progress bar.
            top = line * 2 if self.camera else line + pad
            d.rectangle((0, top, split or w, top + line), fill="#253239")
            text(pad, top, self.feedback, accent)
        if self.context:
            x, y, camera, selection = self.context
            options = []
            if selection[0] == "add":
                options = [f"{name} › {label}" for name in self.attached_detectors(camera)
                           for label in self.labels_of(name)]
                if not options:
                    pending = any(("detector labels", name) in self.jobs
                                  for name in self.attached_detectors(camera))
                    options = ["(loading classes…)" if pending else "(no classes to offer)"]
            elif selection[0] == "finding":
                options += verdict_options(selection[1], self.finding_info.get(selection[1]),
                                           self.findings)
            elif selection[1] is not None:
                options.append("Save as…")
                if selection[0] == "event" and self.reviewed(*selection[1][:2]) is not None:
                    options.append("Mark new" if self.reviewed(*selection[1][:2]) else "Mark reviewed")
            if camera in self.local and selection[0] != "add":
                policy = self.policies.get(camera) if isinstance(self.policies, dict) else None
                if policy:
                    options.append("Disable motion" if policy.get("motion") else "Enable motion")
                options += detector_options(self.custom, camera)
                options += ["Timelapse", "Paint motion mask", "Configure", "Detectors", "Edit streams", "Check video",
                            "List zones", "Add zone", "Paint zones", "Remove zone",
                            "Apply changes", "Remove"]
            if selection[0] != "add":
                if (selection[0] == "snapshot" or (selection[0] == "row" and selection[1] == self.selected
                        and self.camera == camera)) and self.attached_detectors(camera):
                    options.insert(0, "Add detection ›")
                options.append("Hide detection boxes" if self.show_boxes else "Show detection boxes")
                if selection[0] in ("snapshot", "row"):
                    options += list(ROTATE_ACTIONS)
            options.append("Cancel")
            step = min(line + pad, max(1, h // (len(options) + 1)))
            width = min(w, int(max(d.textlength(label, font=font) for label in [camera, *options])) + 4 * pad)
            left = max(0, min(x, w-width))
            top = max(0, min(y, h - (len(options)+1)*step))
            d.rectangle((left, top, left+width-1, top+(len(options)+1)*step-1),
                        fill="#233139", outline="#8ca5ad", width=2)
            text(left+pad, top+2, camera, accent)
            self.context_targets = []
            for i, action in enumerate(options, 1):
                yy = top + i * step
                text(left+pad, yy+2, action)
                if action not in ("Cancel", "(loading classes…)", "(no classes to offer)"):
                    self.context_targets.append(((left, yy, left+width, yy+step), action))
        if self.drawing is not None:
            drawing = self.drawing
            d.rectangle((0, 0, w, h), fill="#10171c")
            text(pad, pad, f"Drag a box around {drawing['label']} ({drawing['detector']} · "
                           f"{drawing['camera']})   ·   Esc cancels", accent)
            placed = drawing["placed"] = picture(drawing["image"], (pad, line + pad, w - pad, h - pad))
            if drawing["start"] and drawing["end"]:
                d.rectangle((min(drawing["start"][0], drawing["end"][0]),
                             min(drawing["start"][1], drawing["end"][1]),
                             max(drawing["start"][0], drawing["end"][0]),
                             max(drawing["start"][1], drawing["end"][1])),
                            outline="#ffd166", width=3)
            self.targets = []
            self.media_targets = []
            self.drawing["placed"] = placed
        return im


    def cancel_timelapse(self):
        if self.timelapse_job is not None:
            self.timelapse_job[1].cancel()
            self.timelapse_job = None

    def open_timelapse(self, camera):
        """Play a camera's timelapse in the camera pane, looping; it is
        rendered where the pictures are, then fetched like a clip."""
        self.open(camera, time.time())
        self.player.loop = True
        self.timelapse_job = (camera, self.pool.submit(self.sources.timelapse, camera))
        self.message(f"Making {camera}'s timelapse…")

    def finish_timelapse(self):
        if self.timelapse_job is None or not self.timelapse_job[1].done():
            return
        camera, job = self.timelapse_job
        self.timelapse_job = None
        if camera != self.camera or self.live or self.selected is not None:
            return
        try:
            path, count = job.result()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            self.message(f"No timelapse for {camera}: {exc}")
            return
        self.feedback_until = 0
        self.selected = (0.0, count / TIMELAPSE_FPS, f"Timelapse · {count} pictures", path, "Timelapse")
        self.player.play(self.selected)
        self.player.loop = True

    # -- idle screensaver -------------------------------------------------
    def saver_blocked(self):
        """Video playing (a recording, a clip, or one camera live) or the
        person mid-task keeps the screensaver away."""
        playing = bool(self.camera and (self.live or (
            self.player.row and self.player.status != "Footage unavailable"
            and not self.player.paused and not self.player.ended)))
        return (playing or self.timelapse_job is not None or self.drawing is not None
                or self.context is not None or self.dragging_camera is not None
                or self.drag_divider is not None)

    def saver_marks_now(self):
        marks = (frozenset(self.subjects), frozenset(self.findings))
        if self.saver_settings["wake_on_motion"]:
            marks += (frozenset(self.events),)
        return marks

    def check_saver(self):
        now = time.monotonic()
        if self.saver_on:
            marks = self.saver_marks_now()
            added = any(current - previous for current, previous in zip(marks, self.saver_marks))
            self.saver_marks = marks
            if self.saver_blocked() or added:
                self.wake()
            return
        if not self.saver_settings["enabled"] or self.saver_blocked():
            if self.saver_blocked():
                self.last_activity = now
            return
        if now - self.last_activity >= self.saver_settings["idle_minutes"] * 60:
            self.saver_on = True
            self.saver_marks = self.saver_marks_now()
            self.saver_clock = now

    def wake(self):
        self.saver_on = False
        self.saver = None
        self.saver_marks = None
        self.last_activity = time.monotonic()

    def draw_saver(self, w, h, font):
        if self.saver is None or (self.saver.w, self.saver.h) != (w, h):
            self.saver = screensaver.FloatingPictures((w, h), font)
        pictures = []
        eligible = (f for f in self.findings if (self.finding_info.get(f) or (0, "", ""))[1] != "disagree")
        for kind, item in screensaver.choose(eligible, self.subjects,
                                             self.saver_settings["thumbnails"]):
            image = self.cached_thumbnail(item, finding=kind == "finding")
            when = dt.datetime.fromtimestamp(item[1]).strftime("%b %d %H:%M")
            pictures.append((item, image, f"{item[2]} · {item[0]} · {when}"))
        self.saver.set_pictures(pictures)
        now = time.monotonic()
        frame = self.saver.step(min(0.5, max(0.0, now - self.saver_clock)), self.canvas(w, h, clear=False))
        self.saver_clock = now
        self.targets, self.media_targets, self.camera_tiles = [], [], []
        self.context_targets = []
        return frame

    def message(self, message):
        self.feedback = message
        self.feedback_until = time.monotonic() + 8

    def request_save_as(self, camera, selection):
        self.command = ("Save as…", camera, selection)

    def save_as(self, camera, selection):
        if self.export_job is not None:
            self.message("An export is already in progress.")
            return
        item = media_item(self.sources, camera, selection, self.local_events)
        kind, value = selection
        stamp = value.info.get("received_at", time.time()) if kind == "snapshot" else value[1] if kind == "event" else value[0]
        filename = suggested_name(camera, stamp, item[2])
        with tempfile.TemporaryDirectory() as tmp:
            result = Path(tmp) / "destination"
            subprocess.run([sys.executable, str(HERE / "save_picker.py"), filename, str(result)], check=True)
            if not result.exists():
                return
            self.export_path = result.read_text()
        self.message("Saving to " + self.export_path)
        self.export_job = self.pool.submit(copy_media, item, self.export_path, self.sources)


def review_mark(reviewed):
    """The dot before a new recorder event's time; nothing once reviewed or
    when the recorder keeps no review state."""
    return "● " if reviewed is False else ""


def verdict_text(info, label):
    """The mark a finding card carries once a person has judged it."""
    if not info or not info[1]:
        return ""
    if info[1] == "agree":
        return "✓ confirmed"
    return f"✗ {info[2]}, not {label}" if info[2] else f"✗ not {label}"


def verdict_options(finding, info, findings):
    """Right-click entries for a custom detection: right, wrong, or another
    of the detector's classes; and undo."""
    cam, stamp, label, detector = finding[:4]
    others = sorted({f[2] for f in findings if f[3] == detector and f[2] != label})
    options = [f"✓ Right: {label}", f"✗ Wrong: not {label}"]
    options += [f"✗ It is {other}" for other in others]
    if info and info[1]:
        options.append("Clear verdict")
    options.append(f"↻ Retrain {detector} now")
    return options


def detector_options(custom, camera):
    """Right-click entries that attach or detach each installed detector."""
    if not isinstance(custom, dict):
        return []
    attached = set((custom.get("attached") or {}).get(camera, []))
    names = sorted(set(custom.get("available") or []) | attached)
    return [("Stop detector " if n in attached else "Use detector ") + n for n in names]


def drag_guide(t, wall, pixels):
    """Track the pointer on the last presented frame until release."""
    w, h = wall.wall_size
    work = (C.c_ubyte * len(pixels)).from_buffer_copy(pixels)
    x, y, v, width, height = (C.c_int() for _ in range(5))
    divider = wall.drag_divider
    drawn = -1
    previous_layout = wall.layout[:]
    while wall.drag_divider is not None:
        started = time.monotonic()
        # Drain queued motion before presenting. Stop at release so the next
        # click is handled against the freshly laid-out hit targets.
        for _ in range(256):
            kind = t.display_input(C.byref(x), C.byref(y), C.byref(v))
            if not kind:
                break
            if kind == 3 and v.value == 27:
                wall.layout = previous_layout
                wall.drag_divider = None
                return True
            wall.input(kind, x.value, y.value, v.value)
            if wall.drag_divider is None:
                return True
        t.display_size(C.byref(width), C.byref(height))
        if (width.value, height.value) != (w, h):
            wall.drag_divider = None
            wall.layout = previous_layout
            return True
        position = round(wall.layout[divider] * (h if divider else w))
        if position != drawn:
            if not t.display_guide(pixels, work, w, h, divider, wall.split,
                                   drawn, position, max(1, wall.grip_radius // 2)):
                return False
            drawn = position
        time.sleep(max(0, 1 / 60 - (time.monotonic() - started)))
    return True


def box_guide(t, wall, pixels):
    """Track a hand-drawn box from press to release on the last presented
    frame: only the box's edges are repainted and sent (display_box), so a
    drag costs its perimeter, not a full redraw of the wall per move."""
    w, h = wall.wall_size
    drawing = wall.drawing
    left, top, right, bottom = drawing["placed"]
    work = (C.c_ubyte * len(pixels)).from_buffer_copy(pixels)
    x, y, v, width, height = (C.c_int() for _ in range(5))
    start = drawing["start"]
    end = shown = None
    thickness = 3
    while True:
        started = time.monotonic()
        released = False
        for _ in range(256):
            kind = t.display_input(C.byref(x), C.byref(y), C.byref(v))
            if not kind:
                break
            if kind == 3 and v.value in (27, ord("q")):
                wall.drawing = None
                wall.message("Not added")
                return True
            if kind in (5, 6):
                end = (min(max(x.value, left), right - 1), min(max(y.value, top), bottom - 1))
            if kind == 6:
                released = True
                break
        if released:
            drawing["end"] = end or start
            (x0, y0), (x1, y1) = start, drawing["end"]
            if abs(x1 - x0) >= 6 and abs(y1 - y0) >= 6:
                wall.finish_drawing()
            else:
                drawing["start"] = drawing["end"] = None
            return True
        t.display_size(C.byref(width), C.byref(height))
        if (width.value, height.value) != (w, h):
            drawing["start"] = drawing["end"] = None    # laid out anew: start over
            return True
        if end is not None and end != shown:
            box = (C.c_int * 4)(start[0], start[1], end[0], end[1])
            previous = (C.c_int * 4)(*shown_box) if shown is not None else None
            if not t.display_box(pixels, work, w, h, previous, box, thickness):
                return False
            shown, shown_box = end, (start[0], start[1], end[0], end[1])
        time.sleep(max(0, 1 / 120 - (time.monotonic() - started)))


def manager_command(host, binary, args):
    if host:
        return ["ssh", "-t", "-oBatchMode=yes", "--", host,
                'PATH="$HOME/.local/bin:$PATH" ' + shlex.join(["kilix-nvr", *args])]
    return [binary, *args]


def run(sources, config_path=CONFIG):
    from PIL import ImageFont

    t = C.CDLL(str(HERE / "terminal.so"))
    if t.display_start():
        raise SystemExit("A graphics-capable Kilix terminal is required.")
    wall = Wall(sources, config_path.with_name(config_path.name + ".layout.json"))
    w, h, x, y, v = (C.c_int() for _ in range(5))
    fonts = {}
    editor = None
    editor_started = 0.0
    try:
        running = True
        while running:
            if editor is not None and editor.poll() is not None:
                editor = None
            if wall.manager_requested or wall.command:
                wall.manager_requested = False
                binary = os.environ.get("KILIX_NVR_EXECUTABLE", "kilix-nvr")
                command, wall.command = wall.command, None
                if not command and not sources.host and os.environ.get("DISPLAY"):
                    if editor is None:
                        editor = subprocess.Popen([binary, "camera", "gui"])
                        editor_started = time.monotonic()
                    elif time.monotonic() - editor_started > 2:
                        # Already open, probably behind the wall: raise it.
                        # (Not in its first seconds: until its handler is
                        # in place, SIGUSR1 would end it.)
                        try:
                            editor.send_signal(signal.SIGUSR1)
                        except OSError:
                            pass
                else:
                    # Give the manager a real terminal, including over SSH.
                    t.display_stop()
                    try:
                        if command and command[0] == "Save as…":
                            wall.save_as(command[1], command[2])
                            continue
                        args = ["camera", "tui"] + ([command[1], "--action", command[0]] if command else [])
                        cmd = manager_command(sources.host, binary, args)
                        if subprocess.run(cmd).returncode:
                            wall.message("Camera action could not be completed.")
                    except (OSError, ValueError, subprocess.SubprocessError) as exc:
                        wall.message("Camera action failed: " + str(exc))
                    finally:
                        if t.display_start():
                            raise SystemExit(
                                "Could not restore the camera wall terminal."
                            )
            t.display_size(C.byref(w), C.byref(h))
            wall.tick()
            size = max(12, min(44, w.value // 85))
            # Opening a font by name searches the font folders: once per size.
            font = fonts.get(size) or fonts.setdefault(size, ImageFont.truetype("DejaVuSans.ttf", size))
            frame = wall.draw(w.value, h.value, font)
            pixels = wall.pixels if frame is wall.canvas_image and wall.pixels else frame.tobytes()
            del frame
            if not t.display_frame(pixels, w.value, h.value):
                break
            until = time.monotonic() + (0.1 if wall.saver_on else 0.13 if wall.camera else 0.40)
            while running and time.monotonic() < until:
                kind = t.display_input(C.byref(x), C.byref(y), C.byref(v))
                if kind:
                    running = wall.input(kind, x.value, y.value, v.value)
                    if wall.drag_divider is not None:
                        running = drag_guide(t, wall, pixels)
                    elif kind == 1 and wall.drawing is not None and wall.drawing["start"]:
                        running = box_guide(t, wall, pixels)
                    break
                time.sleep(0.008)
    finally:
        t.display_stop()
        wall.player.stop()
        wall.pool.shutdown(wait=False, cancel_futures=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--inside", action="store_true", help="use the current graphics terminal"
    )
    parser.add_argument("--config", type=Path)
    args = parser.parse_args()
    if args.config is not None and not args.config.is_file():
        parser.error(f"wall profile does not exist: {args.config}")
    explicit = args.config is not None
    args.config = args.config or CONFIG
    if not args.inside:
        os.execlp(
            "kilix",
            "kilix",
            "new-tab",
            "--title",
            "Camera wall",
            "--",
            sys.executable,
            str(Path(__file__).resolve()),
            "--inside",
            *(["--config", str(args.config.resolve())] if explicit else []),
        )
    run(Sources(json.loads(args.config.read_text()) if args.config.exists() else {}), args.config)

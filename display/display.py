"""Kilix camera wall and recording browser."""

import argparse
import concurrent.futures
import configparser
import ctypes as C
import datetime as dt
import io
import json
import math
import os
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

from archive import read_archive

HERE = Path(__file__).resolve().parent
CONFIG = (
    Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    / "kilix-nvr/display.json"
)


def request(url, params=None, raw=False):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    with urllib.request.urlopen(url, timeout=10) as response:
        return response.read() if raw else json.load(response)


class Sources:
    def __init__(self, settings):
        self.api = settings.get("frigate_url", "").rstrip("/")
        self.host = settings.get("recorder_ssh")
        self.ssh = (
            ["ssh", "-oBatchMode=yes", "-oConnectTimeout=4", "--", self.host]
            if self.host
            else []
        )
        self.archive_script = (HERE / "archive.py").read_bytes()

    def archive(self, action, camera=""):
        args = [action] + ([camera] if camera else [])
        if self.host or action == "snapshot":
            cmd = (
                self.ssh + [shlex.join(["python3", "-", *args])]
                if self.host
                else ["python3", "-", *args]
            )
            data = subprocess.run(
                cmd,
                input=self.archive_script,
                capture_output=True,
                timeout=18,
                check=True,
            ).stdout
            return data if action == "snapshot" else json.loads(data)
        return read_archive(*args)

    def frigate_cameras(self):
        stats = request(self.api + "/api/stats")
        return {k: v.get("camera_fps", 0) for k, v in stats["cameras"].items()}

    def objects(self):
        rows = []
        before = time.time()
        cutoff = before - 86400
        while before > cutoff:
            batch = request(
                self.api + "/api/events",
                {
                    "after": cutoff,
                    "before": before,
                    "limit": 500,
                    "include_thumbnails": 0,
                },
            )
            rows.extend((r["camera"], r["start_time"], r["label"]) for r in batch)
            if len(batch) < 500:
                break
            earliest = min(r["start_time"] for r in batch)
            if earliest >= before:
                break
            before = earliest
        return rows

    def recordings(self, cam, after):
        return request(
            f"{self.api}/api/{urllib.parse.quote(cam, safe='')}/recordings",
            {"after": after, "before": time.time()},
        )

    def motion(self, cam):
        # Adjacent motion-bearing segments form one list entry.
        groups = []
        end = 0
        for r in sorted(
            self.recordings(cam, time.time() - 86400), key=lambda r: r["start_time"]
        ):
            if r["motion"] <= 0:
                continue
            if r["start_time"] > end + 2:
                groups.append((cam, r["start_time"], "motion"))
            end = r["end_time"]
        return groups

    def history(self, cam, origin):
        if origin == "Kilix":
            rows = self.archive("history", cam)
        else:
            name = urllib.parse.quote(cam, safe="")
            rows = [
                (
                    r["start_time"],
                    r["end_time"],
                    "Recording",
                    f"{self.api}/api/{name}/start/{float(r['start_time'])}/end/{float(r['end_time'])}/clip.mp4",
                )
                for r in self.recordings(cam, 0)
            ]
        return [(*row, origin) for row in rows]

    def snapshot(self, cam, frigate):
        from PIL import Image

        data = (
            request(
                f"{self.api}/api/{urllib.parse.quote(cam, safe='')}/latest.jpg",
                {"h": 320},
                True,
            )
            if frigate
            else self.archive("snapshot", cam)
        )
        with Image.open(io.BytesIO(data)) as im:
            return im.convert("RGB")


class Player:
    def __init__(self, sources):
        self.sources = sources
        self.generation = 0
        self.frame = None
        self.status = ""
        self.position = self.duration = 0.0
        self.proc = None
        self.lock = threading.Lock()

    def stop(self):
        with self.lock:
            self.generation += 1
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()
            self.proc = self.frame = None

    def play(self, row, seek=0):
        self.stop()
        generation = self.generation
        self.position = seek
        self.duration = max(0, row[1] - row[0])
        self.status = "Opening recording…"
        threading.Thread(
            target=self.decode, args=(generation, row, seek), daemon=True
        ).start()

    def decode(self, generation, row, seek):
        from PIL import Image

        _, _, _, path, origin = row
        with tempfile.TemporaryDirectory(prefix="kilix-replay-") as temp:
            try:
                if origin == "Kilix" and self.sources.host:
                    dest = Path(temp) / "clip.mkv"
                    with dest.open("wb") as f:
                        subprocess.run(
                            self.sources.ssh + [shlex.join(["cat", "--", path])],
                            stdout=f,
                            stderr=subprocess.DEVNULL,
                            timeout=25,
                            check=True,
                        )
                    path = str(dest)
                if origin == "Kilix":
                    duration = subprocess.run(
                        [
                            "ffprobe",
                            "-v",
                            "error",
                            "-show_entries",
                            "format=duration",
                            "-of",
                            "csv=p=0",
                            path,
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=8,
                    )
                    if generation == self.generation and duration.returncode == 0:
                        try:
                            self.duration = float(duration.stdout)
                        except ValueError:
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
                            "-re",
                            "-ss",
                            str(seek),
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
                    while generation == self.generation:
                        data = proc.stdout.read(640 * 360 * 3)
                        if len(data) != 640 * 360 * 3:
                            break
                        frame = Image.frombytes("RGB", (640, 360), data)
                        if generation == self.generation:
                            self.frame, self.status = frame, ""
                            self.position += 1 / 8
                finally:
                    proc.stdout.close()
                    if proc.poll() is None and generation != self.generation:
                        proc.terminate()
                    rc = proc.wait()
                if generation == self.generation:
                    self.status = (
                        "End of recording"
                        if rc == 0 and self.frame
                        else "Footage unavailable"
                    )
            except (OSError, subprocess.SubprocessError):
                if generation == self.generation:
                    self.status = "Footage unavailable"


class Wall:
    def __init__(self, sources):
        self.sources = sources
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=12)
        self.jobs, self.results, self.next, self.errors = {}, {}, {}, {}
        self.player = Player(sources)
        self.camera = None
        self.anchor = 0
        self.events_offset = self.history_offset = 0
        self.selected = None
        self.targets = []
        self.scrubber = None
        self.page = 1

    def update(self, key, seconds, fn, *args):
        future = self.jobs.get(key)
        if future and future.done():
            try:
                self.results[key] = future.result()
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
        self.local = self.update("Kilix cameras", 30, src.archive, "cameras") or []
        self.frigate = (
            (self.update("Frigate cameras", 5, src.frigate_cameras) or {})
            if src.api
            else {}
        )
        self.names = sorted(set(self.local) | self.frigate.keys())
        data = list(self.update("Kilix events", 5, src.archive, "events") or [])
        if src.api:
            data.extend(self.update("Frigate events", 12, src.objects) or [])
        for name in self.names:
            if not self.camera:
                self.update(
                    ("frame", name), 1, src.snapshot, name, name in self.frigate
                )
            if name in self.frigate:
                data.extend(self.update(("motion", name), 60, src.motion, name) or [])
        cutoff = time.time() - 86400
        self.events = sorted(
            {
                (cam, stamp, label)
                for cam, stamp, label in data
                if stamp >= cutoff and cam in self.names
            },
            key=lambda r: (r[2] != "person", -r[1], r[0]),
        )
        if self.camera:
            inputs = []
            ready = True
            for source, names in (("Kilix", self.local), ("Frigate", self.frigate)):
                if self.camera in names:
                    rows = self.update(
                        ("history", self.camera, source),
                        60,
                        src.history,
                        self.camera,
                        source,
                    )
                    inputs.append(rows)
                    ready &= (
                        rows is not None
                        or ("history", self.camera, source) in self.errors
                    )
            signature = (self.camera, *(id(rows) for rows in inputs))
            if signature != getattr(self, "history_signature", None):
                self.history = sorted(
                    (row for rows in inputs for row in (rows or [])),
                    key=lambda r: -r[0],
                )
                self.history_signature = signature
            if ready and self.history and self.selected is None:
                # Prefer a clip or segment covering the clicked instant.
                row = min(
                    self.history,
                    key=lambda r: (
                        max(r[0] - self.anchor, self.anchor - r[1], 0),
                        r[2] != "Motion clip",
                        abs(r[0] - self.anchor),
                    ),
                )
                self.select(row)
                self.history_offset = max(0, self.history.index(row) - 2)

    def select(self, row):
        self.selected = row
        self.player.play(
            row, max(0, self.anchor - row[0]) if row[0] <= self.anchor < row[1] else 0
        )

    def open(self, cam, stamp):
        self.player.stop()
        self.camera, self.anchor, self.selected, self.history_offset = (
            cam,
            stamp,
            None,
            0,
        )
        self.history = []

    def scroll(self, step):
        if self.camera:
            self.history_offset = max(
                0, min(self.history_offset + step, len(self.history) - self.page)
            )
        else:
            self.events_offset = max(
                0, min(self.events_offset + step, len(self.events) - self.page)
            )

    def input(self, kind, x, y, value):
        if kind == 3 and value in (ord("q"), 27):
            if self.camera:
                self.player.stop()
                self.camera = None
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
            self.anchor = self.history[idx][0]
            self.select(self.history[idx])
            self.history_offset = max(0, idx - 2)
            return True
        if kind == 2 or (kind == 3 and value in (ord("j"), ord("k"))):
            self.scroll(value * 3 if kind == 2 else (1 if value == ord("j") else -1))
        if kind == 1:
            if self.camera and self.selected and self.scrubber:
                left, top, right, bottom = self.scrubber
                if left <= x < right and top <= y < bottom:
                    self.player.play(
                        self.selected,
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

        im = Image.new("RGB", (w, h), "#10171c")
        d = ImageDraw.Draw(im)
        unit = font.size
        line = unit + 12
        pad = max(6, unit // 2)
        split = self.split = int(w * 0.60)
        ink, muted, accent = "#edf4f3", "#a4b4bd", "#8fe3bc"
        self.targets = []
        self.scrubber = None

        def text(x, y, s, color=ink):
            d.text((x, y), s, font=font, fill=color)

        def picture(image, box):
            fit = ImageOps.contain(
                image, (max(1, box[2] - box[0]), max(1, box[3] - box[1]))
            )
            im.paste(
                fit,
                (
                    box[0] + (box[2] - box[0] - fit.width) // 2,
                    box[1] + (box[3] - box[1] - fit.height) // 2,
                ),
            )

        if self.camera:
            text(pad, pad, "‹  Camera wall", accent)
            self.targets.append(((0, 0, split, line + pad), self.input, (3, 0, 0, 27)))
            text(pad, line + pad, self.camera)
            if self.player.frame:
                picture(self.player.frame, (pad, line * 2, split - pad, h - line * 3))
            text(pad, h - line * 3, self.player.status, muted)
            if self.selected:
                row = self.selected
                text(
                    pad,
                    h - line * 2,
                    dt.datetime.fromtimestamp(row[0]).strftime("%b %d  %H:%M:%S")
                    + "   "
                    + row[2],
                )

                self.scrubber = (pad, h - line, split - pad, h)
                d.rectangle((pad, h - line + 6, split - pad, h - 8), fill="#345b57")
                progress = min(1, self.player.position / max(1, self.player.duration))
                d.rectangle(
                    (pad, h - line + 6, pad + progress * (split - 2 * pad), h - 8),
                    fill=accent,
                )
            title = "Camera history"
            rows = self.history
            offset = self.history_offset
        else:
            text(pad, pad, "Live cameras", accent)
            cols = min(2, max(1, len(self.names)))
            nr = max(1, math.ceil(len(self.names) / cols))
            tw = (split - pad) // cols
            th = max(1, (h - line * 2) // nr)
            for i, name in enumerate(self.names):
                x = pad + (i % cols) * tw
                y = line + pad + (i // cols) * th
                box = (x, y, x + tw - pad, y + th - pad)
                self.targets.append((box, self.open, (name, time.time())))
                frame = self.results.get(("frame", name))
                failed = ("frame", name) in self.errors or self.frigate.get(
                    name, 1
                ) == 0
                text(
                    x,
                    y,
                    name + (" · offline" if failed else ""),
                    muted if failed else ink,
                )
                if frame and th > line + pad:
                    picture(frame, (x, y + line, box[2], box[3]))
            title = "Detections · 24 hours"
            rows = self.events
            offset = self.events_offset
        d.line((split, 0, split, h), fill="#41545d")
        text(split + pad, pad, title, accent)
        self.page = max(1, (h - 2 * line) // line)
        offset = max(0, min(offset, len(rows) - self.page))
        for i, row in enumerate(rows[offset : offset + self.page]):
            y = (i + 1) * line + pad
            stamp = row[0] if self.camera else row[1]
            label = dt.datetime.fromtimestamp(stamp).strftime("%m/%d %H:%M:%S")
            if self.camera:
                label += f"   {row[2]} · {row[4]}"
                action, args = self.select, (row,)
            else:
                label += f"   {row[0]} · {row[2]}"
                action, args = self.open, (row[0], row[1])
            color = accent if row == self.selected or row[2] == "person" else ink
            text(split + pad, y, label, color)
            self.targets.append(((split, y, w, y + line), action, args))
        if not rows:
            text(
                split + pad,
                line + pad,
                "Loading…" if self.jobs and not self.results else "No entries yet",
                muted,
            )
        failures = [
            str(k) for k in self.errors if not isinstance(k, tuple) or k[0] != "frame"
        ]
        footer = (
            "Unavailable: " + ", ".join(failures)
            if failures
            else f"{offset + 1 if rows else 0}–{min(offset + self.page, len(rows))} of {len(rows)}   ·   scroll to browse"
        )
        text(split + pad, h - line, footer, muted)
        return im.convert("RGBA")


def run(sources):
    from PIL import ImageFont

    t = C.CDLL(str(HERE / "terminal.so"))
    if t.display_start():
        raise SystemExit("A graphics-capable Kilix terminal is required.")
    wall = Wall(sources)
    w, h, x, y, v = (C.c_int() for _ in range(5))
    try:
        running = True
        while running:
            t.display_size(C.byref(w), C.byref(h))
            wall.tick()
            size = max(12, min(20, w.value // 85))
            font = ImageFont.truetype("DejaVuSans.ttf", size)
            frame = wall.draw(w.value, h.value, font)
            if not t.display_frame(frame.tobytes(), w.value, h.value):
                break
            until = time.monotonic() + (0.13 if wall.camera else 0.40)
            while running and time.monotonic() < until:
                kind = t.display_input(C.byref(x), C.byref(y), C.byref(v))
                if kind:
                    running = wall.input(kind, x.value, y.value, v.value)
                    break
                time.sleep(0.02)
    finally:
        t.display_stop()
        wall.player.stop()
        wall.pool.shutdown(wait=False, cancel_futures=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--inside", action="store_true", help="use the current graphics terminal"
    )
    parser.add_argument("--config", type=Path, default=CONFIG)
    args = parser.parse_args()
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
            "--config",
            str(args.config.resolve()),
        )
    run(Sources(json.loads(args.config.read_text()) if args.config.exists() else {}))

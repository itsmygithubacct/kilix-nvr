"""Per-camera timelapse: a still from each camera at set times of day.

Stills are cut from the recorder's own segments, so taking them opens no
second camera session. `capture` catches up on every slot of the last
CATCH_UP_DAYS whose picture is missing and whose video still exists; run
it often (the installed timer runs it every 10 minutes) and a slot is
never missed while the recorder keeps two hours of video. Pictures live
under <home>/timelapse/<camera>/ and no retention sweep touches them.
"""

import argparse
from bisect import bisect_right
from collections import namedtuple
from functools import lru_cache
from operator import itemgetter
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from archive import jpeg_filter, scan_segments

DEFAULT = {"times": ["15:00"]}
CATCH_UP_DAYS = 2
SEGMENT = re.compile(r"^(\d{4}-\d\d-\d\d_\d\d\.\d\d\.\d\d)\.(mkv|mp4|ts)$")
STAMP = "%Y-%m-%d_%H.%M.%S"
PICTURE = "%Y-%m-%d_%H.%M"
# A segment is trusted to cover at most this long after its start.
MAX_SEGMENT_SECONDS = 15 * 60
# With no footage at a picture's instant (a restart's gap, or a segment's
# video ending a moment before its index says), the nearest frame up to
# this far away stands in for it.
NEAREST_SECONDS = 5.0
# What covering() says once the recorder has moved past an instant
# without recording anything near it.
NO_FOOTAGE = "no footage"

# Local datetimes; end is None where the index does not say (old-style
# segments, and one still being written).
Span = namedtuple("Span", "start end path")


def home():
    env = os.environ.get("KILIX_NVR_HOME")
    if env and not Path(env).is_absolute():
        raise Problem("KILIX_NVR_HOME must be absolute")
    return Path(env) if env else Path.home() / ".local/gpu_terminal/kilix-nvr"


class Problem(Exception):
    pass


class NoFootage(Problem):
    """The segment has no video at or near the instant: skip the picture."""


def camera_name(name):
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,63}", name):
        raise Problem(f"invalid camera name {name!r}")
    return name


def parse_time(text):
    match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", text.strip())
    if not match:
        raise Problem(f"{text!r} is not a time of day like 15:00")
    return f"{int(match[1]):02d}:{match[2]}"


def spaced(per_day, start="00:00"):
    """N times evenly spread over the day, the first at start."""
    if not 1 <= per_day <= 1440:
        raise Problem("pictures per day must be 1..1440")
    h, m = map(int, parse_time(start).split(":"))
    first, step = h * 60 + m, 1440 / per_day
    return sorted({f"{int(first + i * step) % 1440 // 60:02d}:{int(first + i * step) % 60:02d}"
                   for i in range(per_day)})


class Timelapse:
    def __init__(self, root=None):
        self.root = Path(root) if root else home()
        self.config_path = self.root / "state/timelapse.json"
        self.pictures = self.root / "timelapse"

    # -- settings -------------------------------------------------------
    def config(self):
        try:
            data = json.loads(self.config_path.read_text())
        except FileNotFoundError:
            data = {}
        data.setdefault("default", dict(DEFAULT))
        data.setdefault("cameras", {})
        return data

    def save(self, data):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.config_path.parent.mkdir(mode=0o700, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=self.config_path.parent, delete=False) as tmp:
            try:
                json.dump(data, tmp, indent=2, sort_keys=True)
                tmp.write("\n")
                tmp.close()
                os.replace(tmp.name, self.config_path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)

    def cameras(self):
        segments = self.root / "segments"
        found = {p.name for p in segments.iterdir() if p.is_dir() and not p.is_symlink()} if segments.is_dir() else set()
        return sorted(camera_name(name) for name in found | set(self.config()["cameras"]))

    def policy(self, camera):
        data = self.config()
        return {**data["default"], **data["cameras"].get(camera, {})}

    def times(self, camera):
        policy = self.policy(camera)
        if policy.get("off"):
            return []
        return sorted(parse_time(t) for t in policy.get("times", DEFAULT["times"]))

    def set(self, camera, times=None, per_day=None, start="00:00", off=None):
        camera_name(camera)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.config_path.parent.mkdir(mode=0o700, exist_ok=True)
        lock = self.config_path.with_suffix(".lock")
        with os.fdopen(os.open(lock, os.O_CREAT | os.O_RDWR, 0o600), "r+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            return self._set(camera, times, per_day, start, off)

    def _set(self, camera, times, per_day, start, off):
        data = self.config()
        target = data["default"] if camera == "default" else data["cameras"].setdefault(camera, {})
        if per_day is not None:
            target["times"] = spaced(per_day, start)
        elif times is not None:
            target["times"] = sorted({parse_time(t) for t in times})
        if off is not None:
            if off:
                target["off"] = True
            elif camera != "default":
                target["off"] = False
            else:
                target.pop("off", None)
        self.save(data)
        return self.policy(camera) if camera != "default" else data["default"]

    # -- capture --------------------------------------------------------
    def camera_dir(self, parent, camera):
        folder = parent / camera_name(camera)
        if folder.is_symlink():
            raise Problem(f"camera directory is a symbolic link: {camera}")
        return folder

    def segments(self, camera):
        """Spans, oldest first: numbered segments timed by the recorder's
        index, old-style ones by their names."""
        folder = self.camera_dir(self.root / "segments", camera)
        if not folder.is_dir():
            return []
        found = [Span(dt.datetime.fromtimestamp(s.start),
                      dt.datetime.fromtimestamp(s.end) if s.finalized and not s.legacy else None,
                      s.path) for s in scan_segments(folder)]
        for p in folder.iterdir():
            m = SEGMENT.match(p.name)
            if m and m[2] != "mkv":    # .mkv ones were listed above
                found.append(Span(dt.datetime.strptime(m[1], STAMP), None, p))
        return sorted(found, key=lambda s: (s.start, s.path.name))

    @staticmethod
    def final_duration(path):
        # ffmpeg writes the Matroska duration on close. Verify that the
        # file stayed unchanged while inspecting that final metadata.
        try:
            before = path.stat()
            probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                                    "format=duration", "-of", "csv=p=0", str(path)],
                                   capture_output=True, text=True, timeout=10)
            after = path.stat()
            if (probe.returncode == 0 and before.st_ino == after.st_ino
                    and before.st_size == after.st_size and before.st_mtime_ns == after.st_mtime_ns):
                return float(probe.stdout)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
        return 0.0

    def covering(self, segments, when, final_duration=None):
        """Where the picture for `when` is: (path, offset) in the segment
        that contains the instant, else the nearest frame within
        NEAREST_SECONDS; NO_FOOTAGE once later footage shows the recorder
        moved past the instant without any; None while it may still come
        or the instant precedes all footage kept."""
        index = bisect_right(segments, when, key=itemgetter(0)) - 1
        later = segments[index + 1] if index + 1 < len(segments) else None
        after = (later.start - when).total_seconds() if later else float("inf")
        if index < 0:
            return (later.path, 0.0) if after <= NEAREST_SECONDS else None
        start, end, path = segments[index]
        limit = start + dt.timedelta(seconds=MAX_SEGMENT_SECONDS)
        if later:
            limit = min(limit, later.start)
        if end is None and later is None:
            # The newest segment: its file says how long it is once final.
            duration = (final_duration or self.final_duration)(path)
            if not duration:
                return None
            end = start + dt.timedelta(seconds=duration)
        end = limit if end is None else min(end, limit)
        if when < end:
            return path, (when - start).total_seconds()
        before = (when - end).total_seconds()
        if min(before, after) > NEAREST_SECONDS:
            return NO_FOOTAGE if later else None
        if after <= before:
            return later.path, 0.0
        return path, (end - start).total_seconds()

    def due(self, camera, now):
        slots = []
        for back in range(CATCH_UP_DAYS, -1, -1):
            day = (now - dt.timedelta(days=back)).date()
            for t in self.times(camera):
                h, m = map(int, t.split(":"))
                when = dt.datetime.combine(day, dt.time(h, m))
                if when <= now and not self.picture(camera, when).exists():
                    slots.append(when)
        return slots

    def picture(self, camera, when):
        return self.camera_dir(self.pictures, camera) / f"{when.strftime(PICTURE)}.jpg"

    def capture(self, now=None, extract=None, errors=None, skipped=None):
        """Take every due picture. A camera that fails is reported and
        the rest still get theirs: with an errors list, failures are
        appended to it; without one, they are raised together at the end
        (after every camera was tried). A picture whose instant has no
        footage is not a failure: (camera, when, "no footage") goes to the
        skipped list, if given, and it is looked for again next run."""
        now = now or dt.datetime.now()
        extract = extract or extract_frame
        taken = []
        failed = [] if errors is None else errors
        final_duration = lru_cache(maxsize=1)(self.final_duration)
        for camera in self.cameras():
            try:
                slots = self.due(camera, now)
                segments = self.segments(camera) if slots else []
            except (Problem, OSError) as error:
                failed.append(f"{camera}: {error}")
                continue
            for when in slots:
                hit = self.covering(segments, when, final_duration)
                if hit == NO_FOOTAGE:
                    if skipped is not None:
                        skipped.append((camera, when, NO_FOOTAGE))
                    continue
                if not hit:
                    continue
                out = self.picture(camera, when)
                try:
                    out.parent.mkdir(parents=True, exist_ok=True)
                    if not extract(hit[0], hit[1], out):
                        raise Problem("no frame produced")
                    taken.append((camera, when, out))
                except NoFootage:
                    if skipped is not None:
                        skipped.append((camera, when, NO_FOOTAGE))
                except (Problem, OSError, subprocess.SubprocessError) as error:
                    failed.append(f"{camera} {when:%Y-%m-%d %H:%M}: {error}")
        if errors is None and failed:
            raise Problem("\n".join(failed))
        return taken

    def list(self, camera):
        folder = self.camera_dir(self.pictures, camera)
        return sorted(p for p in folder.glob("*.jpg")
                      if re.fullmatch(r"\d{4}-\d\d-\d\d_\d\d\.\d\d\.jpg", p.name)
                      and p.is_file()) if folder.is_dir() else []

    # -- playback -------------------------------------------------------
    def render(self, camera, output, fps=8, since=None, until=None, width=1280):
        frames = [p for p in self.list(camera)
                  if (not since or p.stem >= since) and (not until or p.stem[:10] <= until)]
        if not frames:
            raise Problem(f"{camera} has no timelapse pictures yet")
        with tempfile.TemporaryDirectory() as tmp:
            listing = Path(tmp) / "frames.txt"
            def entry(path):
                text = str(path.resolve())
                if "\n" in text or "\r" in text:
                    raise Problem("a picture path contains a line break")
                return "file '" + text.replace("'", "'\\''") + "'\n"

            listing.write_text("".join(entry(p) + f"duration {1 / fps:.6f}\n" for p in frames)
                               + entry(frames[-1]))
            subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "concat",
                            "-safe", "0", "-i", str(listing),
                            "-vf", f"scale={width}:-2,format=yuv420p", "-r", str(fps),
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", str(output)],
                           check=True)
        return output, len(frames)




def extract_frame(segment, offset, out):
    """The frame at `offset` seconds into `segment`. The offset is wall-clock
    time from the index, and a segment's video may end a moment sooner:
    past its end by up to NEAREST_SECONDS, the last frame is taken;
    further, NoFootage is raised."""
    with tempfile.NamedTemporaryFile(dir=out.parent, prefix=".capture-", suffix=".jpg",
                                     delete=False) as handle:
        tmp = Path(handle.name)

    def grab(seek, *output):
        return subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y",
                               "-ss", f"{seek:.2f}", "-i", str(segment), *output,
                               "-vf", jpeg_filter(), "-q:v", "3", str(tmp)],
                              capture_output=True, text=True, timeout=120)

    try:
        result = grab(offset, "-frames:v", "1")
        if result.returncode or not tmp.stat().st_size:
            duration = Timelapse.final_duration(segment)
            if duration and offset >= duration:
                if offset - duration > NEAREST_SECONDS:
                    raise NoFootage(f"{segment.name} has {duration:.1f} s of video, "
                                    f"not {offset:.1f} s")
                # Decode the last second; -update leaves its last frame.
                result = grab(max(0.0, duration - 1), "-update", "1")
        if result.returncode or not tmp.stat().st_size:
            # One report per picture: FFmpeg's lines follow, indented.
            detail = "".join("\n    " + line.strip() for line in result.stderr.splitlines()
                             if line.strip())
            raise Problem(f"{segment.name}: ffmpeg produced no picture{detail}")
        tmp.replace(out)
        return True
    finally:
        tmp.unlink(missing_ok=True)


TIMER = """[Unit]
Description=kilix-nvr: take timelapse pictures every 10 minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=10min
Persistent=true

[Install]
WantedBy=timers.target
"""
SERVICE = """[Unit]
Description=kilix-nvr: take due timelapse pictures

[Service]
Type=oneshot
ExecStart={exe} timelapse capture
{env}NoNewPrivileges=true
"""


def unit_quote(text):
    """Quote a literal systemd unit value, including specifiers."""
    escaped = text.replace('\\', '\\\\').replace('"', '\\"').replace("%", "%%")
    return '"' + escaped + '"'


def install_timer(executable):
    units = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "systemd/user"
    units.mkdir(parents=True, exist_ok=True)
    root = str(home().resolve())
    if any(ord(c) < 32 for c in root):
        raise Problem("the NVR home contains a control character")
    env_file = Path(root) / "state/service.env"
    env = f"EnvironmentFile={unit_quote(str(env_file))}\n" if env_file.exists() else ""
    env += "Environment=" + unit_quote("KILIX_NVR_HOME=" + root) + "\n"
    (units / "kilix-nvr-timelapse.service").write_text(SERVICE.format(exe=unit_quote(executable).replace("$", "$$"), env=env))
    (units / "kilix-nvr-timelapse.timer").write_text(TIMER)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", "kilix-nvr-timelapse.timer"], check=True)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="kilix-nvr timelapse",
                                     description="A still from each camera at set times, played back as a timelapse.")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("status", help="each camera's times and picture count (default)")
    sub.add_parser("capture", help="take every due picture still in recorded video")
    s = sub.add_parser("set", help="change a camera's (or 'default') schedule")
    s.add_argument("camera")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--at", help="comma-separated times of day, e.g. 15:00 or 09:00,15:00")
    g.add_argument("--per-day", type=int, help="N pictures a day, evenly spaced")
    s.add_argument("--start", default="00:00", help="first picture for --per-day (default 00:00)")
    s.add_argument("--off", action="store_true", help="stop taking pictures for this camera")
    s.add_argument("--on", action="store_true", help="resume taking pictures")
    ls = sub.add_parser("list", help="a camera's pictures")
    ls.add_argument("camera")
    for name, text in (("play", "play a camera's timelapse"), ("export", "write it to a video file")):
        p = sub.add_parser(name, help=text)
        p.add_argument("camera")
        if name == "export":
            p.add_argument("output")
        p.add_argument("--fps", type=int, default=8, help="pictures per second (default 8)")
        p.add_argument("--since", help="first day, YYYY-MM-DD")
        p.add_argument("--until", help="last day, YYYY-MM-DD")
    sub.add_parser("install-timer", help="take pictures every 10 minutes via a systemd user timer")
    args = parser.parse_args(argv)
    if args.command in ("play", "export"):
        if args.fps <= 0:
            parser.error("--fps must be positive")
        for date in (args.since, args.until):
            if date is not None:
                try:
                    if dt.date.fromisoformat(date).isoformat() != date:
                        raise ValueError
                except ValueError:
                    parser.error("dates must be valid calendar dates in YYYY-MM-DD format")
        if args.since and args.until and args.since > args.until:
            parser.error("--since must be on or before --until")
    try:
        tl = Timelapse()
        if args.command in (None, "status"):
            try:
                active = subprocess.run(["systemctl", "--user", "is-active", "--quiet",
                                         "kilix-nvr-timelapse.timer"], capture_output=True,
                                        timeout=3).returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                active = False
            print("Capture timer active" if active else
                  "Capture timer inactive or unavailable; enable with kilix-nvr timelapse install-timer")
            print(f"{'CAMERA':<16} {'TIMES':<40} PICTURES  LATEST")
            for cam in tl.cameras():
                times = ",".join(tl.times(cam)) or "off"
                pics = tl.list(cam)
                print(f"{cam:<16} {times[:40]:<40} {len(pics):>8}  {pics[-1].stem if pics else '-'}")
        elif args.command == "capture":
            failed, skipped = [], []
            for cam, when, out in tl.capture(errors=failed, skipped=skipped):
                print(f"{cam} {when:%Y-%m-%d %H:%M} -> {out}")
            for cam, when, reason in skipped:
                print(f"{cam} {when:%Y-%m-%d %H:%M} skipped: {reason}")
            for error in failed:
                print(f"kilix-nvr timelapse: {error}", file=sys.stderr)
            if failed:
                return 1
        elif args.command == "set":
            off = True if args.off else False if args.on else None
            times = args.at.split(",") if args.at else None
            policy = tl.set(args.camera, times, args.per_day, args.start, off)
            print(f"{args.camera}: {'off' if policy.get('off') else ','.join(policy['times'])}")
        elif args.command == "list":
            for p in tl.list(args.camera):
                print(p)
        elif args.command == "export":
            out, n = tl.render(args.camera, args.output, args.fps, args.since, args.until)
            print(f"{out}: {n} pictures")
        elif args.command == "play":
            if not shutil.which("ffplay"):
                raise Problem("ffplay is not installed; use export instead")
            with tempfile.TemporaryDirectory() as tmp:
                out, n = tl.render(args.camera, Path(tmp) / "timelapse.mp4",
                                   args.fps, args.since, args.until)
                subprocess.run(["ffplay", "-autoexit", "-loglevel", "error",
                                "-window_title", f"{args.camera} timelapse ({n} pictures)", str(out)])
        elif args.command == "install-timer":
            install_timer(os.environ.get("KILIX_NVR_EXECUTABLE", shutil.which("kilix-nvr") or "kilix-nvr"))
            print("kilix-nvr-timelapse.timer enabled")
    except Problem as error:
        print(f"kilix-nvr timelapse: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())

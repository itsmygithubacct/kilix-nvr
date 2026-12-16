"""Read-only Kilix archive adapter; may also run on the recorder via SSH."""

from bisect import bisect_right
import configparser
from contextlib import closing
import datetime
from functools import lru_cache
import hashlib
import hmac
import ipaddress
import json
import math
from operator import itemgetter
import os
import re
import select
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit
from collections import namedtuple
import errno
import fcntl

ROOT = Path(
    os.environ.get("KILIX_NVR_HOME") or "~/.local/gpu_terminal/kilix-nvr"
).expanduser()


def reader(path):
    # A connection's own context manager ends a transaction but leaves
    # the handle open. The wall polls these stores throughout the day.
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True))


DETECTOR_NAME = re.compile(r"[a-z0-9_-]{1,31}")


def custom_detectors():
    """Detectors the camera menu can offer, and what each camera runs.

    Available: any kilix-detect-NAME on PATH or in ~/.local/bin, and any
    KILIX_DETECTOR_NAME in this environment or the service's env file
    (docs/custom-detectors.md has the lookup the recorder itself uses).
    """
    found = set()
    dirs = os.environ.get("PATH", "").split(os.pathsep)
    dirs.append(str(Path("~/.local/bin").expanduser()))
    for directory in dirs:
        try:
            for entry in os.scandir(directory or "."):
                name = entry.name[len("kilix-detect-"):]
                if (entry.name.startswith("kilix-detect-") and DETECTOR_NAME.fullmatch(name)
                        and os.access(entry.path, os.X_OK)):
                    found.add(name)
        except OSError:
            continue
    keys = list(os.environ)
    try:
        keys += [line.split("=", 1)[0].strip()
                 for line in (ROOT / "state/service.env").read_text().splitlines()]
    except OSError:
        pass
    for key in keys:
        if key.startswith("KILIX_DETECTOR_"):
            name = key[len("KILIX_DETECTOR_"):].lower()
            if DETECTOR_NAME.fullmatch(name):
                found.add(name)
    attached = {}
    policy = ROOT / "state/cameras.db"
    if policy.exists():
        try:
            with reader(policy) as con:
                for camera, name in con.execute(
                        "SELECT camera, name FROM detector ORDER BY camera, name"):
                    attached.setdefault(camera, []).append(name)
        except sqlite3.OperationalError:
            pass  # a policy DB from before custom detectors
    return {"available": sorted(found), "attached": attached}


def detector_labels(name):
    """The classes custom detector `name` reports (its --labels), found the
    way the recorder finds it."""
    if not DETECTOR_NAME.fullmatch(name or ""):
        raise ValueError("not a detector name")
    key = "KILIX_DETECTOR_" + name.upper().replace("-", "_")
    command = os.environ.get(key)
    if not command:
        try:
            for line in (ROOT / "state/service.env").read_text().splitlines():
                if line.split("=", 1)[0].strip() == key:
                    command = line.split("=", 1)[1].strip()
                    if command.startswith('"') and command.endswith('"'):
                        # Undo the outer EnvironmentFile quoting emitted by quote_value.
                        command = re.sub(r'\\(["\\])', r'\1', command[1:-1])
        except OSError:
            pass
    env = os.environ.copy()
    env["PATH"] = os.pathsep.join([env.get("PATH", ""), str(Path("~/.local/bin").expanduser())])
    if command:
        env[key] = command
    binary = env.get("KILIX_NVR_EXECUTABLE", "kilix-nvr")
    out = subprocess.run([binary, "detector", "labels", name], env=env,
                         capture_output=True, text=True, timeout=60, check=True).stdout
    return [line.strip() for line in out.splitlines() if line.strip()]


def drawn_frame(camera, at):
    """The frame a person drew a box on (kilix-nvr label), if this was one."""
    path = ROOT / "labels" / f"{camera}-{int(float(at))}.png"
    return path if path.is_file() else None


# -- recorded segments ---------------------------------------------------
#
# The recorder names each segment by its session and a number,
# <session>-000000.mkv, and keeps the wall-clock times beside them in
# .<session>.kseg: an append-only index that is also the session's lease,
# locked while the recorder lives. A name is an identity, not a time, so
# the time comes from the index. Files named by the old pattern,
# %Y-%m-%d_%H.%M.%S.mkv, keep their time from the name in local time.
# This mirrors krtsp_segments_list() in third_party/kilix-rtsp, and lives
# here because this file is also run alone, piped to a remote python3.

SEGMENT_NUMBERED = re.compile(r"^(\d{8}T\d{6}Z-[0-9a-f]{8})-(\d{6,9})\.mkv$")
SEGMENT_INDEX = re.compile(r"^\.(\d{8}T\d{6}Z-[0-9a-f]{8})\.kseg$")
SEGMENT_LEGACY = re.compile(r"^(\d{4}-\d\d-\d\d_\d\d\.\d\d\.\d\d)\.mkv$")
SEGMENT_STAMP = "%Y-%m-%d_%H.%M.%S"
SEGMENT_MAGIC = "kilix-segments 1"
# Matches KRTSP_SEGMENT_QUIET_SECONDS: an unindexed file is closed once
# nothing has written it for this long.
SEGMENT_QUIET_SECONDS = 600

# start and end are epoch seconds (floats); end is the last write so far
# while a segment is still being recorded.
Segment = namedtuple("Segment", "start end finalized legacy path")


def _read_index(folder, session):
    """(live, {number: (start_ns, end_ns or None)}) or None without an index."""
    try:
        fd = os.open(folder / f".{session}.kseg", os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            live = False
        except OSError as error:
            if error.errno not in (errno.EWOULDBLOCK, errno.EAGAIN):
                raise
            live = True
        with os.fdopen(os.dup(fd), "r", errors="replace") as stream:
            text = stream.read()
    finally:
        os.close(fd)
    lines = text.split("\n")
    if not lines or lines[0] != f"{SEGMENT_MAGIC} {session}":
        return None
    records = {}
    for line in lines[1:-1]:      # the last piece is empty or a torn line
        parts = line.split(" ")
        try:
            if parts[0] == "done" and len(parts) == 4:
                records[int(parts[1])] = (int(parts[2]), int(parts[3]))
            elif parts[0] == "open" and len(parts) == 3:
                number = int(parts[1])
                if records.get(number, (0, None))[1] is None:
                    records[number] = (int(parts[2]), None)
        except ValueError:
            continue
    return live, records


def scan_segments(folder, now=None, *, session_ends=None):
    """Every segment in `folder`, oldest start first.

    If requested, also collect the final indexed path of each closed
    session. The inventory itself always reports the original times.
    """
    now = time.time() if now is None else now
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        return []
    numbered, legacy, sessions = [], [], {}
    for name in names:
        match = SEGMENT_NUMBERED.match(name)
        if match:
            numbered.append((name, match[1], int(match[2])))
            continue
        match = SEGMENT_LEGACY.match(name)
        if match:
            legacy.append((name, match[1]))
            continue
        match = SEGMENT_INDEX.match(name)
        if match:
            sessions[match[1]] = None
    highest = {}
    for _, session, number in numbered:
        highest[session] = max(highest.get(session, -1), number)
    final_numbers = {}
    for session in list(sessions):
        index = sessions[session] = _read_index(folder, session)
        if session_ends is not None and index and not index[0] and index[1]:
            # Pruning can remove the final file. Never promote the last
            # surviving minute to the end of a recording session.
            final_numbers[session] = max(index[1])

    def quiet(info):
        return info.st_mtime <= now and now - info.st_mtime >= SEGMENT_QUIET_SECONDS

    found = []
    for name, session, number in numbered:
        path = folder / name
        try:
            info = path.lstat()
        except OSError:
            continue
        if not path.is_file() or path.is_symlink():
            continue
        if session_ends is not None and final_numbers.get(session) == number:
            session_ends.add(path)
        index = sessions.get(session)
        record = index[1].get(number) if index else None
        if index is None:
            finalized = quiet(info)
        elif not index[0]:
            finalized = True
        else:
            finalized = (record is not None and record[1] is not None) or number < highest[session]
        start = record[0] / 1e9 if record else info.st_mtime
        end = record[1] / 1e9 if record and record[1] is not None else info.st_mtime
        found.append(Segment(start, max(start, end), finalized, False, path))
    for name, stamp in legacy:
        path = folder / name
        try:
            info = path.lstat()
            start = time.mktime(datetime.datetime.strptime(stamp, SEGMENT_STAMP).timetuple())
        except (OSError, ValueError, OverflowError):
            continue
        if not path.is_file() or path.is_symlink():
            continue
        found.append(Segment(start, max(start, info.st_mtime), quiet(info), True, path))
    return sorted(found, key=lambda s: (s.start, s.path.name))


CANDIDATE_KINDS = ("motion", "detection", "finding", "recording")
SMALL_RECORDING_BYTES = 8192


def check_packets(seconds, size):
    """Probe unusually short or small files, without scanning ordinary video."""
    return seconds <= 1 or size <= SMALL_RECORDING_BYTES


def _media_version(path, info):
    # Restores can preserve the modification time and length. Tiny files
    # can even be rewritten in place within one filesystem clock tick.
    digest = None
    if info.st_size <= SMALL_RECORDING_BYTES:
        with open(path, "rb") as file:
            digest = hashlib.sha256(file.read(SMALL_RECORDING_BYTES)).digest()
    return (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns,
            info.st_size, digest)


def _single_picture(path):
    # A truncated keyframe can yield only the decoder's gray replacement
    # image. Keep clean uniform pictures and damaged but visible frames.
    frame = subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-threads", "1", "-filter_threads", "1",
        "-i", path, "-map", "0:v:0", "-frames:v", "1", "-vf", "scale=64:36:flags=neighbor",
        "-vsync", "0", "-threads", "1", "-pix_fmt", "rgb24", "-f", "rawvideo", "-"],
        capture_output=True, timeout=10)
    return (frame.returncode == 0 and bool(frame.stdout)
            and (not frame.stderr or len(set(frame.stdout)) > 1))


def video_info(path, modified, size, packets=False):
    """Duration, dimensions, sound and early video flag, or None."""
    try:
        info = os.stat(path)
        if info.st_mtime_ns != modified or info.st_size != size:
            return None
        version = _media_version(path, info)
    except OSError:
        return None
    return _video_info(path, version, packets)


@lru_cache(maxsize=4096)
def _video_info(path, version, packets):
    try:
        entries = "format=duration,start_time:stream=index,codec_type,width,height"
        args = ["ffprobe", "-v", "error"]
        limit = 256
        if packets:
            args.extend(["-read_intervals", f"%+#{limit}"])
            entries += ":packet=stream_index,pts_time,duration_time"
        data = subprocess.check_output(
            [*args, "-show_entries", entries, "-of", "json", path],
            timeout=10, stderr=subprocess.DEVNULL)
        info = json.loads(data)
        video = next((s for s in info["streams"] if s["codec_type"] == "video"), None)
        if not video:
            return None
        container = info.get("format", {})
        duration = float(container.get("duration", 0))
        early = False
        if packets:
            # The container can name a video track but hold only audio.
            sample = info.get("packets", [])
            pictures = [p for p in sample if p["stream_index"] == video["index"]]
            if not pictures and len(sample) < limit:
                return None
            if pictures and len(sample) < limit:
                if len(pictures) == 1 and not _single_picture(path):
                    return None
                # Matroska may have closed before the duration was written.
                # Use a complete packet span, never the end of a sample.
                if all("pts_time" in p for p in pictures):
                    first = min(float(p["pts_time"]) for p in pictures)
                    # A delayed audio track may be reported as the start
                    # of the file even when a video packet exists at zero.
                    early = first == 0 and float(container.get("start_time", 0)) > 0
                    last = max(pictures, key=lambda p: float(p["pts_time"]))
                    step = float(last.get("duration_time", 0))
                    if step > 0:
                        duration = float(last["pts_time"]) + step - first
            if not duration:
                # This short sample may have filled up before the end of
                # an interrupted recording. Use the same complete video
                # span as history, even if the file has no duration.
                duration, early = _packet_span(path)
                if not duration:
                    return None
        elif not duration:
            return _video_info(path, version, True)
        if not math.isfinite(duration) or duration <= 0:
            return None
        width, height = int(video["width"]), int(video["height"])
        if width > 0 and height > 0:
            audio = any(s["codec_type"] == "audio" for s in info["streams"])
            return duration, width, height, audio, early
    except (subprocess.CalledProcessError, KeyError, TypeError, ValueError, OverflowError):
        pass
    return None


def _elements(data):
    """Iterate EBML IDs and their values within a bounded Matroska header."""
    pos = 0
    while pos < len(data):
        width = 9 - data[pos].bit_length()
        if width > 4 or pos + width >= len(data):
            return
        key = int.from_bytes(data[pos:pos + width], "big")
        pos += width
        width = 9 - data[pos].bit_length()
        if width > 8 or pos + width > len(data):
            return
        size = int.from_bytes(data[pos:pos + width], "big") - (1 << (7 * width))
        pos += width
        # Only the enclosing Segment can extend beyond our header read.
        if key != 0x18538067 and (pos + size > len(data) or size == (1 << (7 * width)) - 1):
            return
        yield key, data[pos:pos + size]
        pos += size


def _packet_span(path):
    """Return video end and whether a picture at zero precedes the file clock."""
    limit = 8192
    try:
        data = json.loads(subprocess.check_output([
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-read_intervals", f"%+#{limit}", "-show_entries",
            "format=start_time:stream=time_base:packet=pts_time,duration_time",
            "-of", "json", path], stderr=subprocess.DEVNULL, timeout=10))
        packets = data["packets"]
        if len(packets) >= limit:
            return None, False  # a prefix cannot establish the end
        if not packets or (len(packets) == 1 and not _single_picture(path)):
            return 0, False
        first = min(float(p["pts_time"]) for p in packets)
        start = float(data["format"].get("start_time", 0))
        origin = min(first, start)
        last = max(packets, key=lambda p: float(p["pts_time"]))
        step = float(last.get("duration_time", 0))
        if step <= 0:
            # Keep the final picture addressable even without a frame rate.
            num, den = data["streams"][0]["time_base"].split("/")
            step = int(num) / int(den)
        end = float(last["pts_time"]) + step - origin
        if math.isfinite(end) and end > 0:
            return end, first == 0 and start > 0
    except (OSError, subprocess.SubprocessError, KeyError, IndexError,
            ValueError, TypeError, OverflowError, ZeroDivisionError):
        pass
    return None, False


@lru_cache(maxsize=2048)
def _last_video_end(path, version):
    """FFmpeg's video end in seconds from file zero, if known.

    At disconnect the final write can be a trailer, seconds after the
    last picture. History may include hundreds of sessions. Read just
    the front of each final file without spawning a probe for each one.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            header = memoryview(stream.read(32768))
    except OSError:
        return None
    if header[:4] != b"\x1a\x45\xdf\xa3":
        return None
    end = _track_end(header)
    return end if end is not None else _packet_span(path)[0]


def _track_end(header):
    """Look for a duration tag targeting the first video track."""
    segment = next((value for key, value in _elements(header) if key == 0x18538067), None)
    if segment is None:
        return None
    video = tags = None
    tick = 1000000  # Matroska's default TimestampScale, in nanoseconds
    frame = 0
    for key, value in _elements(segment):
        if key == 0x1F43B675:  # Cluster
            break
        if key == 0x1549A966:  # Info
            scale = dict(_elements(value)).get(0x2AD7B1)
            if scale is not None:
                if not 1 <= len(scale) <= 8:
                    return None
                tick = int.from_bytes(scale, "big")
        if key == 0x1654AE6B:  # Tracks
            for kind, entry in _elements(value):
                if kind == 0xAE:  # TrackEntry
                    track = dict(_elements(entry))
                    if track.get(0x83) == b"\x01":  # TrackType: video
                        video = track.get(0x73C5)  # TrackUID
                        duration = track.get(0x23E383, b"")  # DefaultDuration
                        if 1 <= len(duration) <= 8:
                            frame = int.from_bytes(duration, "big")
                        break
        if key == 0x1254C367:  # Tags
            tags = value
    # With a frame shorter than one tick, the muxer can put the last
    # picture's timestamp in DURATION. An exclusive end there loses it.
    if not 0 < tick <= frame or not video or len(video) > 8 or not tags:
        return None
    for kind, entry in _elements(tags):
        if kind != 0x7373:  # Tag
            continue
        fields = list(_elements(entry))
        target = dict(fields).get(0x63C0, b"")
        if dict(_elements(target)).get(0x63C5) != video:  # TagTrackUID
            continue
        for key, value in fields:
            if key != 0x67C8:  # SimpleTag
                continue
            tag = dict(_elements(value))
            if tag.get(0x45A3) != b"DURATION":
                continue
            stamp = re.fullmatch(rb"(\d{2,6}):([0-5]\d):([0-5]\d\.\d{1,9})\0*",
                                 tag.get(0x4487, b""))
            if stamp:
                h, m, s = stamp.groups()
                end = int(h) * 3600 + int(m) * 60 + float(s)
                if end > 0:
                    return end
    return None


def recordings(camera, since=None):
    """(start, end, path) of a camera's finished full-video segments, oldest first.

    Times come from the recorder's index; a numbered segment counts once its
    writer has closed it, an old-style one a little after its named start."""
    rows = []
    if Path(camera).name != camera:
        return rows
    now = time.time()
    try:
        session_ends = set()
        found = scan_segments(ROOT / "segments" / camera, now, session_ends=session_ends)
    except OSError:
        return rows
    for segment in found:
        # Avoid opening old interrupted files on each frame lookup. Allow
        # the browser's two-minute lookback for files without an index.
        if since is not None:
            if segment.legacy and segment.start + 120 <= since:
                continue
            if not segment.legacy and segment.start < segment.end <= since:
                continue
        try:
            info = segment.path.stat()
            if not info.st_size:
                continue
        except OSError:
            continue
        if segment.legacy:
            if segment.start >= now - 65:
                continue
            end = segment.start + 60
        elif segment.finalized:
            end = segment.end
        else:
            continue
        span = segment.end - segment.start
        if check_packets((span or 60) if segment.legacy else span, info.st_size):
            try:
                details = video_info(segment.path, info.st_mtime_ns, info.st_size, True)
            except (OSError, subprocess.TimeoutExpired):
                continue
            if not details:
                continue
            measured = segment.start + details[0]
            # A single write may have no clock span at all. Otherwise a
            # positive indexed end still bounds the session's coverage.
            end = measured if segment.legacy or end <= segment.start else min(end, measured)
        elif segment.path in session_ends:
            video_end = _last_video_end(segment.path, _media_version(segment.path, info))
            if video_end == 0:
                continue
            if video_end is not None:
                end = min(end, segment.start + video_end)
        if since is not None and not segment.legacy and end <= since:
            continue
        rows.append((segment.start, end, str(segment.path)))
    return rows


def segments(camera):
    """(start, path) of a camera's retained full-video segments, oldest first."""
    return [(start, path) for start, _, path in recordings(camera)]


def segment_at(video, at):
    """Look up a moment in sorted recording intervals with exclusive ends."""
    i = bisect_right(video, at, key=itemgetter(0)) - 1
    if i >= 0:
        start, end, path = video[i]
        if at < end:
            return path, at - start
    return None


def candidates(camera, spec):
    """Frames worth labelling for the training GUI (docs/custom-detectors.md).

    `spec` is "START,END[,KINDS[,LIMIT[,STEP]]]": epoch seconds, a
    '+'-joined subset of motion, detection, finding and recording, the most
    rows to return (spread evenly over the range), and the seconds between
    frames sampled from full video.  Each row names a file under the
    recorder's home and an offset into it; `frame` decodes one.
    """
    parts = (spec or "").split(",")
    start, end = float(parts[0] or 0), float(parts[1] if len(parts) > 1 and parts[1] else time.time())
    kinds = set((parts[2] if len(parts) > 2 and parts[2] else "+".join(CANDIDATE_KINDS)).split("+"))
    limit = int(parts[3]) if len(parts) > 3 and parts[3] else 200
    step = max(1.0, float(parts[4])) if len(parts) > 4 and parts[4] else 30.0
    if kinds - set(CANDIDATE_KINDS) or limit < 1 or end < start:
        raise ValueError("candidates: START,END[,KINDS[,LIMIT[,STEP]]]")
    video = recordings(camera, start)
    clips = []
    partials = []
    rows = []

    def locate(at):
        """The segment, else the event clip, holding moment `at`."""
        hit = segment_at(video, at)
        if hit:
            return hit
        for clip_start, clip_end, path in clips:
            if clip_start <= at <= max(clip_end, clip_start + 1):
                offset = clip_offset(path, at, clip_start)
                if offset is not None:
                    return path, offset
        for begin, stop, path in partials:
            if begin <= at < stop:
                return path, at - begin
        return None, 0.0

    db = ROOT / "state/events.db"
    if db.exists():
        with reader(db) as con:
            # A long event can begin hours before the requested window.
            for started, ended, path in con.execute(
                    """SELECT e.started, e.ended, m.path FROM event e JOIN media m ON m.event=e.id
                    WHERE e.camera=? AND m.kind='clip' AND e.started<=?
                    AND (e.ended>=? OR e.started>=?)
                    ORDER BY e.started""", (camera, end, start, start - 1)):
                if Path(path).is_file():
                    clips.append((started, ended, path))
            if "motion" in kinds:
                for started, ended, path in clips:
                    if start <= started <= end:
                        middle = min(2.0, max(0, (ended or started) - started) / 2)
                        offset = clip_offset(path, started + middle, started)
                        if offset is None:
                            continue
                        rows.append({"kind": "motion", "at": started + middle, "path": path,
                                     "offset": offset, "label": ""})
            queries = []
            if "detection" in kinds:
                queries.append(("detection", """SELECT d.at, d.label FROM detection d
                    JOIN event e ON e.id=d.event WHERE e.camera=? AND d.at BETWEEN ? AND ?
                    ORDER BY d.at"""))
            if "finding" in kinds:
                queries.append(("finding", """SELECT at, label || ' (' || detector || ')'
                    FROM finding WHERE camera=? AND at BETWEEN ? AND ? ORDER BY at"""))
            if queries:
                partials = list(partial_recordings(con, camera, start))
            for kind, query in queries:
                last = {}
                try:
                    found = con.execute(query, (camera, start, end)).fetchall()
                except sqlite3.OperationalError:
                    found = []  # a store from before this table
                for at, label in found:
                    if at - last.get(label, -1e18) < 5:
                        continue  # one frame per label per five seconds
                    last[label] = at
                    path, offset = locate(at)
                    if path:
                        rows.append({"kind": kind, "at": float(at), "path": path,
                                     "offset": offset, "label": label})
    if "recording" in kinds:
        for seg_start, seg_end, path in video:
            if seg_end <= start or seg_start >= end:
                continue
            at = max(start, seg_start)
            at = seg_start + step * -(-(at - seg_start) // step)
            while at < min(end, seg_end):
                rows.append({"kind": "recording", "at": at, "path": path,
                             "offset": at - seg_start, "label": ""})
                at += step
    rows.sort(key=lambda row: row["at"])
    if len(rows) > limit:
        rows = [rows[i * len(rows) // limit] for i in range(limit)]
    return rows


def boxes(con, camera, span):
    """What was boxed between two times ("T0|T1"), on one camera or all:
    [camera, at, label, score, x, y, w, h] with the box as 0..1 of the
    frame.  The recorder's detections are in its 640x360 decode; a custom
    finding says its own frame size."""
    start, end = (float(v) for v in span.split("|"))
    out = []
    try:
        out += [list(r) for r in con.execute(
            """SELECT e.camera, d.at, d.label, d.score, d.x / 640.0, d.y / 360.0,
            d.w / 640.0, d.h / 360.0 FROM detection d JOIN event e ON e.id = d.event
            WHERE d.at BETWEEN ? AND ? AND (? = '' OR e.camera = ?)
            ORDER BY d.at LIMIT 4000""", (start, end, camera, camera))]
    except sqlite3.OperationalError:
        pass
    try:
        out += [list(r) for r in con.execute(
            """SELECT camera, at, detector || ': ' || label, score,
            x * 1.0 / COALESCE(NULLIF(frame_w, 0), 640), y * 1.0 / COALESCE(NULLIF(frame_h, 0), 360),
            w * 1.0 / COALESCE(NULLIF(frame_w, 0), 640), h * 1.0 / COALESCE(NULLIF(frame_h, 0), 360)
            FROM finding WHERE at BETWEEN ? AND ? AND (? = '' OR camera = ?)
            ORDER BY at LIMIT 1000""", (start, end, camera, camera))]
    except sqlite3.OperationalError:
        pass
    return out


def verdicts(con, detector=""):
    """What people said about findings, for the training GUI: each finding's
    box and the frame size it is in pixels of.  A finding stored before
    frame sizes were recorded borrows the size of the nearest later finding
    from the same camera, detector and mode (the decode size rarely
    changes); 0 when there is none."""
    try:
        rows = con.execute(
            """SELECT f.id, f.camera, f.detector, f.at, f.label, f.score,
            f.x, f.y, f.w, f.h, f.mode, f.frame_w, f.frame_h,
            v.verdict, v.label, v.at
            FROM verdict v JOIN finding f ON f.id = v.finding
            WHERE ? = '' OR f.detector = ? ORDER BY v.at""", (detector, detector)).fetchall()
    except sqlite3.OperationalError:
        return []
    keys = ("id", "camera", "detector", "at", "label", "score", "x", "y", "w", "h",
            "mode", "frame_w", "frame_h", "verdict", "correct", "decided")
    out = []
    for row in rows:
        item = dict(zip(keys, row))
        if not item["frame_w"]:
            near = con.execute(
                """SELECT frame_w, frame_h FROM finding WHERE camera=? AND detector=?
                AND mode=? AND frame_w > 0 ORDER BY ABS(at - ?) LIMIT 1""",
                (item["camera"], item["detector"], item["mode"], item["at"])).fetchone()
            if near:
                item["frame_w"], item["frame_h"] = near
                item["frame_size_borrowed"] = True
        out.append(item)
    return out


def _h264_picture_hash(packet, width):
    """Hash a length-prefixed H.264 packet without SPS and PPS units."""
    if width not in (1, 2, 4):
        return None
    digest = hashlib.sha256()
    offset = 0
    picture = False
    while offset < len(packet):
        start = offset + width
        size = int.from_bytes(packet[offset:start], "big")
        end = start + size
        if not size or end > len(packet):
            return None
        kind = packet[start] & 31
        if kind not in (7, 8):
            digest.update(packet[offset:end])
        picture |= kind == 5
        offset = end
    return "SHA256:" + digest.hexdigest() if picture else None


def _h264_matches(path, packets, stream, fingerprint):
    # Joining H.264 rotations can insert parameter sets in a keyframe.
    # Keep those in the recording for decoder changes. Only use this
    # fallback when the unmodified packet hash could not be found.
    if stream.get("codec_name") != "h264":
        return []
    width = int(stream["nal_length_size"])
    sizes = [int(p["size"]) for p in packets]
    if not sizes or min(sizes) <= 0 or sum(sizes) > 32 * 1024 * 1024:
        return []
    data = subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-i", path, "-map", "0:v:0",
        "-c:v", "copy", "-frames:v", str(len(sizes)), "-f", "data", "pipe:1"],
        capture_output=True, check=True, timeout=15).stdout
    if len(data) != sum(sizes):
        return []
    offset = 0
    hits = []
    for p, size in zip(packets, sizes):
        if "K" in p["flags"]:
            packet = memoryview(data)[offset:offset + size]
            if ("SHA256:" + hashlib.sha256(packet).hexdigest() == p["data_hash"]
                    and _h264_picture_hash(packet, width) == fingerprint):
                hits.append(float(p["pts_time"]))
        offset += size
    return hits


@lru_cache(maxsize=256)
def _clip_times(path, version):
    """Recover the file clock from a source packet and the end from video alone."""
    limit = 1024
    try:
        result = subprocess.run([
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-read_intervals", f"%+#{limit}", "-show_data_hash", "sha256",
            "-show_entries", "format=start_time:format_tags=kilix_anchor:stream_tags=duration:"
                             "stream=codec_name,nal_length_size:packet=pts_time,duration_time,data_hash,size,flags",
            "-of", "json", path], capture_output=True, check=True, timeout=15)
        data = json.loads(result.stdout)
        info, packets = data["format"], data["packets"]
        tags = {k.lower(): v for k, v in info.get("tags", {}).items()}
        epoch, fingerprint = tags["kilix_anchor"].split("|")
        hits = [float(p["pts_time"]) for p in packets
                if p.get("data_hash") == fingerprint and "pts_time" in p]
        if not hits and data.get("streams"):
            hits = _h264_matches(path, packets, data["streams"][0], fingerprint)
        match, = hits
        zero = float(epoch) - match
        origin = zero + float(info["start_time"])
        if not math.isfinite(origin):
            return None, None
    except (KeyError, TypeError, ValueError):
        return None, None
    # Short clips fit in the probe. For longer files, use Matroska's
    # video track end. Neither the event nor trailing audio bounds video.
    try:
        if len(packets) < limit:
            last = max(packets, key=lambda p: float(p["pts_time"]))
            end = zero + float(last["pts_time"]) + float(last.get("duration_time", 0))
        else:
            tags = {k.lower(): v for k, v in data["streams"][0]["tags"].items()}
            h, m, s = tags["duration"].split(":")
            end = zero + int(h) * 3600 + int(m) * 60 + float(s)
        if math.isfinite(end) and end > origin:
            return origin, end
    except (KeyError, IndexError, TypeError, ValueError, OverflowError):
        pass
    return origin, None


def clip_times(path):
    try:
        return _clip_times(path, _media_version(path, os.stat(path)))
    except (OSError, subprocess.SubprocessError):
        return None, None


def clip_start_time(path):
    return clip_times(path)[0]


def clip_offset(path, at, fallback=None):
    origin, stop = clip_times(path)
    if origin is None:
        origin = fallback
    if origin is not None and at >= origin and (stop is None or at < stop):
        return at - origin
    return None


def partial_recordings(db, camera, since=0):
    """Only place a partial clip on the timeline when both bounds are known."""
    paths = db.execute("""SELECT DISTINCT m.path FROM media m JOIN event e ON e.id=m.event
                          WHERE e.camera=? AND m.kind='partial' AND (e.ended>=? OR e.ended=0)""",
                       (camera, since)).fetchall()
    for path, in paths:
        file = Path(path)
        if not file.is_file() or not file.resolve().is_relative_to(ROOT.resolve()):
            continue
        begin, stop = clip_times(path)
        if stop is not None:
            yield begin, stop, path


def footage_at(camera, at, exact=False):
    """(path, offset) of the retained video holding moment `at`: a full-video
    segment, else an event clip; (None, 0) when none is kept."""
    hit = segment_at(recordings(camera, at), at)
    if hit:
        return hit
    db = ROOT / "state/events.db"
    if db.exists():
        with reader(db) as con:
            for started, ended, path in con.execute(
                    """SELECT e.started, e.ended, m.path FROM event e JOIN media m ON m.event=e.id
                    WHERE e.camera=? AND m.kind='clip' AND e.started<=?
                    AND (e.ended>=? OR e.started>=?)
                    ORDER BY e.started DESC""", (camera, at, at, at - 1)):
                if at <= max(ended, started + 1) and Path(path).is_file():
                    offset = clip_offset(path, at, None if exact else started)
                    if offset is not None:
                        return path, offset
            for begin, stop, path in partial_recordings(con, camera, at):
                if begin <= at < stop:
                    return path, at - begin
    return None, 0.0



# JPEG (JFIF) samples are full range. Most cameras send limited-range
# (16-235) H.264, and depending on the FFmpeg build that range can reach
# the mjpeg encoder as plain yuv420p, which it refuses ("Non full-range
# YUV is non-standard"). Scale to full range and hand it yuvj420p, which
# every mjpeg encoder accepts, so the picture is a standard JPEG with
# correct blacks and whites. `-strict unofficial` would instead write
# limited-range samples into a JFIF file that viewers show washed out.
# Every JPEG this program has ffmpeg encode goes through this filter.
def jpeg_filter(width=None):
    size = f"{width}:-2:" if width else ""
    return f"scale={size}out_range=full,format=yuvj420p"


def picture_seek(offset):
    """At the beginning, decode the first picture even if audio starts later."""
    return ["-ss", "%.3f" % offset] if offset > 0 else ["-vsync", "0"]


def finding_thumbnail(camera, at):
    """A small JPEG of the moment a custom detector reported, for the camera
    wall's Custom detections panel."""
    drawn = drawn_frame(camera, at)
    path, offset = (str(drawn), 0.0) if drawn else footage_at(camera, at)
    if not path:
        raise FileNotFoundError("no retained video at that moment")
    subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", *picture_seek(offset),
         "-i", path, "-frames:v", "1", "-vf", jpeg_filter(240), "-threads", "1",
         "-c:v", "mjpeg", "-f", "image2pipe", "pipe:1"],
        timeout=10, check=True)


def frame(spec):
    """One full-resolution PNG from a recorder file, for the training GUI.

    `spec` is "OFFSET|PATH"; the path must lie inside the recorder's home,
    so this is no way to read arbitrary files over ssh.
    """
    offset, _, path = (spec or "").partition("|")
    target = Path(path).resolve()
    if not target.is_relative_to(ROOT.resolve()) or not target.is_file():
        raise ValueError("frame: not a recorder file")
    data = subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", *picture_seek(float(offset)),
         "-i", str(target), "-frames:v", "1", "-c:v", "png", "-f", "image2pipe", "pipe:1"],
        capture_output=True, timeout=30, check=True).stdout
    if not data:
        raise ValueError("frame: no picture at that offset")
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()


def camera_lines(stream):
    # Native groups may append members with several cameras= lines.
    # The archive needs only stream fields. Preserve line numbers and
    # strict duplicate detection for the camera sections themselves.
    group = False
    for line in stream:
        stripped = line.strip()
        if stripped.startswith("["):
            group = re.fullmatch(r'\[\s*group\s+"[^"]+"\s*\]', stripped) is not None
            yield line
        else:
            yield "\n" if group else line


def camera_sections():
    root = Path(
        os.environ.get("KILIX_RTSP_HOME", "~/.local/gpu_terminal/kilix-rtsp")
    ).expanduser()
    config = configparser.ConfigParser(interpolation=None)
    path = root / "config/cameras.conf"
    if not path.exists():
        return {}
    with path.open() as stream:
        info = os.fstat(stream.fileno())
        if info.st_mode & 0o077 or info.st_uid != os.getuid():
            raise PermissionError(
                "camera definitions must be private and owned by the viewer"
            )
        try:
            config.read_file(camera_lines(stream), source=str(path))
        except (configparser.Error, UnicodeError) as exc:
            line = getattr(exc, "lineno", None)
            where = f" at line {line}" if line else ""
            raise ValueError("Invalid camera definitions" + where) from None
    return {
        m[1]: config[s]
        for s in config.sections()
        if (m := re.fullmatch(r'\s*camera\s+"([^"]+)"\s*', s))
    }


def cameras():
    return {
        name: section.get("sub") or section.get("main")
        for name, section in camera_sections().items()
    }


# Camera TLS, as kilix-rtsp checks it (its README, "Secure streams").
# FFmpeg's RTSPS ignores tls_verify, so a checked rtsps:// stream reaches
# FFmpeg only as plain RTSP through a loopback relay to a connection this
# code opened and checked.  The settings are tls = verify (default, with an
# optional tls_ca bundle), tls_pin = sha256:... (implies pin) and
# tls = insecure.


def camera_tls(section):
    """(mode, ca_file, pin) for a camera section; ValueError if malformed."""
    mode = section.get("tls")
    ca = section.get("tls_ca")
    pin_text = section.get("tls_pin")
    if mode not in (None, "verify", "pin", "insecure"):
        raise ValueError("tls must be verify, pin or insecure")
    pin = None
    if pin_text is not None:
        digits = pin_text[7:] if pin_text.lower().startswith("sha256:") else pin_text
        digits = digits.replace(":", "")
        if not re.fullmatch(r"[0-9A-Fa-f]{64}", digits):
            raise ValueError("tls_pin must be a SHA-256 fingerprint")
        pin = bytes.fromhex(digits)
        if mode not in (None, "pin"):
            raise ValueError("tls_pin needs tls = pin")
        mode = "pin"
    mode = mode or "verify"
    if mode == "pin" and pin is None:
        raise ValueError("tls = pin needs tls_pin")
    if ca is not None and (mode != "verify" or not ca.startswith("/")):
        raise ValueError("tls_ca must be an absolute path, with tls = verify")
    return mode, ca, pin


def needs_relay(url, tls):
    return url.lower().startswith("rtsps://") and tls[0] != "insecure"


class TlsRefused(ConnectionError):
    """The camera's certificate failed the configured check."""


class TlsRelay:
    """A loopback relay to one checked rtsps:// endpoint.

    The first connection is opened and checked here, so a refusal raises
    TlsRefused before FFmpeg exists.  Each connection FFmpeg makes is
    joined to its own checked TLS connection; one that fails is closed
    before a byte reaches the camera.
    """

    def __init__(self, url, tls, timeout=10):
        self.mode, ca, self.pin = tls
        parts = urlsplit(url)
        self.host = parts.hostname
        self.port = parts.port or 322
        if not self.host:
            raise TlsRefused("cannot read the host of the rtsps:// URL")
        try:
            ipaddress.ip_address(self.host)
            self.literal = True
        except ValueError:
            self.literal = False
        self.timeout = timeout
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        if self.mode == "verify":
            if ca:
                context.load_verify_locations(cafile=ca)
            else:
                context.load_default_certs()
        else:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        self.context = context
        self.spare = self.open_checked()
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(4)
        self.wake_read, self.wake_write = os.pipe()
        authority_end = len(parts.scheme) + 3 + len(parts.netloc)
        userinfo = parts.netloc.rpartition("@")[0]
        self.local_url = ("rtsp://" + (userinfo + "@" if "@" in parts.netloc else "")
                          + "127.0.0.1:%d" % self.listener.getsockname()[1]
                          + url[authority_end:])
        self.error = None
        self.threads = []
        self.closed = False
        thread = threading.Thread(target=self.accept_loop, daemon=True)
        thread.start()
        self.threads.append(thread)

    def where(self):
        host = "[%s]" % self.host if ":" in self.host else self.host
        return "%s:%d" % (host, self.port)

    def open_checked(self):
        try:
            raw = socket.create_connection((self.host, self.port), timeout=self.timeout)
        except OSError as exc:
            raise TlsRefused("TLS to %s refused: cannot connect: %s"
                             % (self.where(), exc.strerror or exc)) from None
        try:
            tls = self.context.wrap_socket(
                raw, server_hostname=None if self.literal and self.mode != "verify"
                else self.host)
        except ssl.SSLCertVerificationError as exc:
            raw.close()
            raise TlsRefused("TLS to %s refused: certificate rejected: %s"
                             % (self.where(), exc.verify_message)) from None
        except (ssl.SSLError, OSError) as exc:
            raw.close()
            raise TlsRefused("TLS to %s refused: TLS handshake failed: %s"
                             % (self.where(), getattr(exc, "reason", None) or exc)) from None
        if self.mode == "pin":
            seen = hashlib.sha256(tls.getpeercert(binary_form=True) or b"").digest()
            if not hmac.compare_digest(seen, self.pin):
                tls.close()
                raise TlsRefused(
                    "TLS to %s refused: certificate fingerprint sha256:%s does not "
                    "match tls_pin" % (self.where(), ":".join("%02X" % b for b in seen)))
        return tls

    def accept_loop(self):
        while True:
            ready, _, _ = select.select([self.listener, self.wake_read], [], [])
            if self.wake_read in ready:
                return
            try:
                client, peer = self.listener.accept()
            except OSError:
                continue
            if not peer[0].startswith("127."):
                client.close()
                continue
            camera, self.spare = self.spare, None
            if camera is None:
                try:
                    camera = self.open_checked()
                except TlsRefused as exc:
                    self.error = str(exc)
                    client.close()
                    continue
            thread = threading.Thread(target=self.pump, args=(client, camera), daemon=True)
            thread.start()
            self.threads.append(thread)

    def pump(self, client, camera):
        # One thread per connection owns both sockets; an SSL object is not
        # shared between threads, and non-blocking I/O cannot deadlock on a
        # record that needs the other direction.
        client.setblocking(False)
        camera.setblocking(False)
        up = down = b""
        camera_closed = False
        try:
            while True:
                progressed = True
                while progressed:
                    progressed = False
                    if not up:
                        try:
                            up = client.recv(65536)
                        except BlockingIOError:
                            up = b""
                        else:
                            if not up:
                                return  # FFmpeg has gone
                            progressed = True
                    if up:
                        try:
                            up = up[camera.send(up):]
                            progressed = True
                        except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
                            pass
                    if not down and not camera_closed:
                        try:
                            down = camera.recv(65536)
                        except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
                            down = b""
                        else:
                            camera_closed = not down
                            progressed = True
                    if down:
                        try:
                            down = down[client.send(down):]
                            progressed = True
                        except BlockingIOError:
                            pass
                    if camera_closed and not down:
                        return
                readers = [self.wake_read]
                writers = []
                if not up:
                    readers.append(client)
                if not down:
                    readers.append(camera)
                if down:
                    writers.append(client)
                if up:
                    writers.append(camera)
                ready, _, _ = select.select(readers, writers, [], 1.0)
                if self.wake_read in ready:
                    return
        except (OSError, ssl.SSLError):
            return
        finally:
            client.close()
            camera.close()

    def close(self):
        if self.closed:
            return
        self.closed = True
        os.write(self.wake_write, b"x")
        for thread in self.threads:
            thread.join(timeout=5)
        self.listener.close()
        if self.spare is not None:
            self.spare.close()
        os.close(self.wake_read)
        os.close(self.wake_write)


def private_input(url):
    """Return ffmpeg arguments and an anonymous manifest to pass as stdin."""
    # Every configured URL goes through the manifest: query tokens and
    # user-only logins are as secret as passwords.
    safe = url
    if urlsplit(url).password is not None:
        scheme, rest = url.split("://", 1)
        authority, slash, path = rest.partition("/")
        # The last '@' ends the userinfo, so a password may contain '@'.
        userinfo, _, hostport = authority.rpartition("@")
        host = hostport + slash + path
        user, _, password = userinfo.partition(":")
        safe = f"{scheme}://{user}:{quote(unquote(password), safe='')}@{host}"
    manifest = tempfile.TemporaryFile(mode="w+", encoding="utf-8")
    try:
        manifest.write("ffconcat version 1.0\nfile '" + safe.replace("'", "'\\''")
                       + "'\noption rtsp_transport tcp\noption timeout 8000000\n")
        manifest.seek(0)
    except BaseException:
        manifest.close()
        raise
    # A plain rtsp:// input - a relay included - may not open TLS inside
    # FFmpeg, which would check nothing; only the explicit opt-out may.
    protocols = ("file,rtsp,rtsps,tcp,udp,rtp,tls,crypto"
                 if url.lower().startswith("rtsps://") else "file,rtsp,tcp,udp,rtp")
    return ["-f", "concat", "-safe", "0", "-protocol_whitelist",
            protocols, "-i", "/dev/stdin"], manifest


def snapshot(url, tls):
    """One JPEG frame of a camera to stdout."""
    relay = None
    if needs_relay(url, tls):
        relay = TlsRelay(url, tls)
        url = relay.local_url
    source, manifest = private_input(url)
    try:
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-loglevel",
                "error",
                *source,
                "-frames:v",
                "1",
                "-vf",
                jpeg_filter(480),
                "-c:v",
                "mjpeg",
                "-threads",
                "1",
                "-f",
                "image2pipe",
                "pipe:1",
            ],
            stdin=manifest, timeout=8,
            stderr=subprocess.DEVNULL,
            check=True,
        )
    except subprocess.CalledProcessError:
        if relay is not None and relay.error:
            raise TlsRefused(relay.error) from None
        raise
    finally:
        manifest.close()
        if relay is not None:
            relay.close()


def read_findings(con, camera="", detector=""):
    """Training requests a detector's history. The wall polls all groups."""
    columns = {row[1] for row in con.execute("PRAGMA table_info(finding)")}
    if not columns:
        return []
    # Old archives can lack verdicts or frame dimensions. Keep the same
    # column positions so the wall can distinguish same-second sightings.
    verdicts = "id" in columns and con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='verdict'").fetchone()
    fields = "f.camera, f.at, f.label, f.detector, " + ("f.id" if "id" in columns else "0")
    fields += ", COALESCE(v.verdict,''), COALESCE(v.label,'')" if verdicts else ", '', ''"
    if {"x", "y", "w", "h"} <= columns:
        for key, dimension, default in (("x", "frame_w", 640), ("y", "frame_h", 360),
                                        ("w", "frame_w", 640), ("h", "frame_h", 360)):
            divisor = f"COALESCE(NULLIF(f.{dimension},0),{default})" if dimension in columns else default
            fields += f", f.{key} * 1.0 / {divisor}"
    join = " LEFT JOIN verdict v ON v.finding=f.id" if verdicts else ""
    if detector:
        sql = f"""SELECT {fields} FROM finding f{join}
                  WHERE f.detector=? AND (?='' OR f.camera=?)
                  ORDER BY f.at DESC, f.rowid DESC"""
        return [list(row) for row in con.execute(sql, (detector, camera, camera))]
    # Bound automatic history per camera and detector, never across them.
    # Keep manual labels and explicit decisions even outside that window.
    keep = "f.recency <= 2000"
    if "mode" in columns:
        keep += " OR f.mode='manual'"
    if verdicts:
        keep += " OR v.finding IS NOT NULL"
    sql = f"""WITH ranked AS (
                 SELECT *, rowid AS sequence, ROW_NUMBER() OVER (
                    PARTITION BY camera, detector ORDER BY at DESC, rowid DESC) AS recency
                 FROM finding WHERE ?='' OR camera=?)
              SELECT {fields} FROM ranked f{join} WHERE {keep}
              ORDER BY f.at DESC, f.sequence DESC"""
    return [list(row) for row in con.execute(sql, (camera, camera))]


def read_archive(action, camera="", stamp=""):
    if action == "cameras":
        return list(cameras())
    if action == "snapshot":
        section = camera_sections()[camera]
        snapshot(section.get("sub") or section.get("main"), camera_tls(section))
        return
    if action == "policies":
        # What the camera menu needs to offer the right motion toggle.
        policy = ROOT / "state/cameras.db"
        if not policy.exists():
            return {}
        with reader(policy) as con:
            return {name: {"motion": bool(motion)}
                    for name, motion in con.execute("SELECT name, motion FROM camera")}
    if action == "detectors":
        return custom_detectors()
    if action == "candidates":
        return candidates(camera, stamp)
    if action == "frame":
        return frame(stamp)
    if action == "detector_labels":
        return detector_labels(camera)
    if action == "finding_frame":
        finding, sep, moment = str(stamp).partition("|")
        manual = True
        if sep:
            stamp = moment
            db = ROOT / "state/events.db"
            with reader(db) as con:
                row = con.execute("SELECT mode FROM finding WHERE id=? AND camera=? AND at=?",
                                  (int(finding), camera, float(stamp))).fetchone()
            if not row:
                raise FileNotFoundError("the selected finding has expired")
            manual = row[0] == "manual"
        drawn = drawn_frame(camera, stamp) if manual else None
        if drawn:
            return frame("0|%s" % drawn)
        path, offset = footage_at(camera, float(stamp), exact=True)
        if not path:
            raise FileNotFoundError("no retained video at that moment")
        return frame("%.3f|%s" % (offset, path))
    if action == "finding_thumbnail":
        return finding_thumbnail(camera, float(stamp))
    db = ROOT / "state/events.db"
    rows = []
    if db.exists():
        with reader(db) as con:
            if action == "thumbnail":
                row = None
                stamp, _, plain = str(stamp).partition("|")
                # Prefer the event's snapshot: the boxed best detection
                # says more than whatever the clip's first frame shows -
                # unless the wall is showing pictures without boxes.
                if plain != "plain":
                    try:
                        row = con.execute(
                            """SELECT s.path FROM snapshot s JOIN event e ON e.id=s.event
                            WHERE e.camera=? AND e.started=? LIMIT 1""",
                            (camera, float(stamp)),
                        ).fetchone()
                    except sqlite3.OperationalError:
                        row = None  # a store from before snapshots existed
                if row and not Path(row[0]).is_file():
                    row = None
                row = row or con.execute(
                    """SELECT m.path FROM media m JOIN event e ON e.id=m.event
                    WHERE e.camera=? AND e.started=? AND m.kind IN ('clip','partial')
                    ORDER BY m.kind='clip' DESC LIMIT 1""",
                    (camera, float(stamp)),
                ).fetchone()
                if not row:
                    raise FileNotFoundError("recorded clip expired")
                subprocess.run(
                    [
                        "ffmpeg",
                        "-nostdin",
                        "-loglevel",
                        "error",
                        "-i",
                        row[0],
                        "-frames:v",
                        "1",
                        "-vf",
                        jpeg_filter(144),
                        "-threads",
                        "1",
                        "-c:v",
                        "mjpeg",
                        "-f",
                        "image2pipe",
                        "pipe:1",
                    ],
                    timeout=7,
                    check=True,
                )
                return
            if action == "findings":
                return read_findings(con, camera, stamp)
            if action == "verdicts":
                return verdicts(con, camera)
            if action == "unjudged":
                # Findings that still exist but carry no verdict: one whose
                # verdict was cleared on the wall (a pruned finding is gone
                # altogether and is not listed).
                try:
                    keys = ("id", "camera", "detector", "at", "mode", "label", "x", "y", "w", "h")
                    return [dict(zip(keys, row)) for row in con.execute(
                        """SELECT f.id,f.camera,f.detector,f.at,f.mode,f.label,f.x,f.y,f.w,f.h
                        FROM finding f LEFT JOIN verdict v
                        ON v.finding = f.id WHERE v.finding IS NULL
                        AND (? = '' OR f.detector = ?)""", (camera, camera))]
                except sqlite3.OperationalError:
                    return []
            if action == "boxes":
                return boxes(con, camera, stamp)
            if action == "retrain":
                try:
                    row = con.execute("SELECT at FROM retrain WHERE detector=?",
                                      (camera,)).fetchone()
                except sqlite3.OperationalError:
                    row = None
                return row[0] if row else 0
            if action in ("subjects", "events") and con.execute(
                    "SELECT 1 FROM pragma_table_info('event') WHERE name='severity'"
            ).fetchone():
                # ...then whether it was reviewed and the event's id, for
                # marking it; a store from before review state has neither.
                state = (",e.reviewed<>0,e.id" if con.execute(
                    "SELECT 1 FROM pragma_table_info('event') WHERE name='reviewed'"
                ).fetchone() else "")
                if action == "events":
                    return con.execute(f"""
                        SELECT e.camera,e.started,COALESCE(NULLIF(e.best_label,''),'motion'),e.severity
                        {state} FROM event e WHERE review_visible AND EXISTS (
                            SELECT 1 FROM media WHERE event=e.id AND kind='clip')
                    """).fetchall()
                # Include review subjects from segment recordings as well as clips.
                return con.execute(f"""
                    SELECT DISTINCT e.camera,e.started,d.label,e.severity{state}
                    FROM detection d JOIN event e ON e.id=d.event
                    WHERE e.review_visible AND (e.detection_labels='' OR
                        instr(','||e.detection_labels||',', ','||d.label||',')>0 OR
                        (e.severity='alert' AND instr(','||e.alert_labels||',', ','||d.label||',')>0))
                    UNION SELECT e.camera,e.started,f.label,e.severity{state} FROM finding f
                    JOIN event e ON e.id=f.event WHERE f.event<>0 AND e.review_visible AND
                        (e.detection_labels='' OR instr(','||e.detection_labels||',', ','||f.label||',')>0
                         OR (e.severity='alert' AND instr(','||e.alert_labels||',', ','||f.label||',')>0))
                """).fetchall()
            if action == "subjects":
                return con.execute("""
                    SELECT DISTINCT e.camera,e.started,d.label
                    FROM detection d JOIN event e ON e.id=d.event
                    WHERE EXISTS (SELECT 1 FROM media m WHERE m.event=e.id AND m.kind='clip')
                """).fetchall()
            if action == "events":
                return [
                    [cam, start, "person" if human else label or "motion"]
                    for cam, start, label, human in con.execute(
                        """
                    SELECT e.camera,e.started,e.best_label,e.best_label='person' OR EXISTS
                    (SELECT 1 FROM detection d WHERE d.event=e.id AND d.label='person')
                    FROM event e WHERE EXISTS (SELECT 1 FROM media m WHERE m.event=e.id AND m.kind='clip')""",
                    )
                ]
            for start, end, path in con.execute(
                """
                SELECT e.started,e.ended,m.path FROM event e JOIN media m ON m.event=e.id
                WHERE e.camera=? AND m.kind='clip'""",
                (camera,),
            ):
                if Path(path).is_file():
                    rows.append([start, end, "Motion clip", path])
            rows.extend([start, end, "Partial clip", path]
                        for start, end, path in partial_recordings(con, camera))
    if action in ("events", "subjects", "findings", "verdicts", "unjudged", "retrain",
                  "boxes", "detector_labels"):
        return []
    if Path(camera).name != camera or camera not in cameras():
        return rows
    for start, end, path in recordings(camera):
        rows.append([start, end, "Recording", path])
    return rows


if __name__ == "__main__":
    try:
        result = read_archive(*sys.argv[1:])
    except TlsRefused as exc:
        sys.exit(f"kilix archive: {exc}")
    if result is not None:
        print(json.dumps(result))

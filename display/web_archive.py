"""Queries shared by the browser and its local HTTP API."""
import datetime as dt
import json
import math
import sqlite3
import subprocess
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

import archive


@contextmanager
def index():
    path = archive.ROOT / "state/events.db"
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) if path.exists() else None
    try:
        yield db
    finally:
        if db:
            db.close()


def cameras():
    names = set(archive.cameras())
    folder = archive.ROOT / "segments"
    if folder.is_dir():
        names.update(p.name for p in folder.iterdir() if p.is_dir())
    with index() as db:
        if db:
            names.update(r[0] for r in db.execute("SELECT DISTINCT camera FROM event"))
            if has_table(db, "finding"):
                names.update(r[0] for r in db.execute("SELECT DISTINCT camera FROM finding"))
    return sorted(n for n in names if n and Path(n).name == n and n not in (".", ".."))


def has_table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()


def day_bounds(date):
    day = dt.date.fromisoformat(date)
    return [dt.datetime.combine(d, dt.time()).timestamp() for d in (day, day + dt.timedelta(days=1))]


def review(filters, required_zones):
    camera, label, zone, kind = (filters.get(k, "") for k in ("camera", "label", "zone", "kind"))
    start, end = day_bounds(filters["date"]) if filters.get("date") else (0, 1e14)
    offset = max(0, int(filters.get("offset", 0)))
    rows = []
    with index() as db:
        if not db:
            return []
        zone_col = "zone" if any(r[1] == "zone" for r in db.execute(
            "PRAGMA table_info(detection)")) else "''"
        events = db.execute("""SELECT id,camera,started,best_label,trigger FROM event
            WHERE started>=? AND started<? AND (?='' OR camera=?) ORDER BY started DESC,id DESC""",
                            (start, end, camera, camera))
        if kind == "finding":
            events = ()
        for ident, cam, at, best, trigger in events:
            pairs = list(db.execute(f"SELECT DISTINCT label,{zone_col} FROM detection WHERE event=?", (ident,)))
            if best and not any(subject == best for subject, _ in pairs):
                pairs.append((best, ""))
            pairs = pairs or [({1: "sound", 2: "detector"}.get(trigger, "motion"), "")]
            alert = any(s in ("person", "car") and (not required_zones or z in required_zones)
                        for s, z in pairs)
            category = "alert" if alert else "detection"
            if kind and kind != category:
                continue
            if not any((not label or label == s) and (not zone or zone == z) for s, z in pairs):
                continue
            rows.append(dict(id=ident, camera=cam, at=at, labels=sorted({s for s, z in pairs}),
                             zones=sorted({z for s, z in pairs if z}), kind=category))
            if len(rows) == offset + 101:
                break
        if not zone and kind in ("", "finding") and has_table(db, "finding"):
            for ident, cam, at, subject, detector in db.execute("""SELECT id,camera,at,label,detector
                FROM finding WHERE at>=? AND at<? AND (?='' OR camera=?) AND (?='' OR label=?)
                ORDER BY at DESC,id DESC LIMIT ?""", (start, end, camera, camera, label, label, offset+101)):
                rows.append(dict(id=ident, camera=cam, at=at, labels=[subject], zones=[],
                                 detector=detector, kind="finding"))
    rows.sort(key=lambda r: (-r["at"], r["kind"] == "finding", -r["id"]))
    return rows[offset:offset+101]


def media_path(path):
    file = Path(path).resolve()
    if not file.is_relative_to(archive.ROOT.resolve()) or not file.is_file():
        raise FileNotFoundError("Media expired")
    return file


def thumbnail(kind, ident, width=320):
    """A JPEG of an event or finding, `width` pixels wide or full size for None."""
    with index() as db:
        if not db:
            raise FileNotFoundError
        if kind == "finding":
            row = db.execute("SELECT camera,at FROM finding WHERE id=?", (ident,)).fetchone()
            if row:
                camera, at = row
                drawn = archive.drawn_frame(camera, at)
                path, offset = (drawn, 0) if drawn else archive.footage_at(camera, at)
                if path:
                    return picture(media_path(path), offset, width)
        else:
            if has_table(db, "snapshot"):
                row = db.execute("""SELECT s.path FROM snapshot s JOIN event e ON e.id=s.event
                    AND e.camera=s.camera AND s.at>=e.started WHERE e.id=?""", (ident,)).fetchone()
                if row and Path(row[0]).is_file():
                    return picture(media_path(row[0]), 0, width)
            for path, in db.execute("""SELECT path FROM media WHERE event=?
                    AND kind IN ('clip','still') ORDER BY kind='still' DESC""", (ident,)):
                if Path(path).is_file():
                    return picture(media_path(path), 0, width)
            row = db.execute("SELECT camera,started FROM event WHERE id=?", (ident,)).fetchone()
            if row:
                path, offset = archive.footage_at(*row)
                if path:
                    return picture(media_path(path), offset, width)
    raise FileNotFoundError("Picture unavailable")


def ffmpeg(*args, **kwargs):
    return subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", *args],
                          stderr=subprocess.DEVNULL, check=True, timeout=300, **kwargs)


def picture(path, offset, width=320):
    scale = ["-vf", f"scale={width}:-2"] if width else []
    data = ffmpeg("-ss", str(offset), "-i", path, "-frames:v", "1", *scale,
                  "-threads", "1", "-c:v", "mjpeg", "-f", "image2pipe", "-",
                  stdout=subprocess.PIPE).stdout
    if not data:
        raise FileNotFoundError
    return data


@lru_cache(maxsize=4096)
def probe(path, mtime):
    data = subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,width,height",
        "-of", "json", path], timeout=10, stderr=subprocess.DEVNULL)
    info = json.loads(data)
    video = next((s for s in info["streams"] if s["codec_type"] == "video"), None)
    if not video:
        raise FileNotFoundError("Recording has no video")
    return (float(info["format"]["duration"]), video["width"], video["height"],
            any(s["codec_type"] == "audio" for s in info["streams"]))


def recordings(camera, start, end):
    # Day views use filename markers; only playback/export probe video headers.
    segments = archive.segments(camera)
    rows = []
    for i, (at, path) in enumerate(segments):
        stop = at + 60
        if i+1 < len(segments):
            following = segments[i+1][0]
            if following - at <= 120:
                stop = following
        if at < end and at + 120 > start:
            rows.append((at, stop, "segment", path))
    with index() as db:
        if db:
            rows.extend((at, stop, "clip", path) for at, stop, path in db.execute("""
                SELECT e.started,e.ended,m.path FROM media m JOIN event e ON e.id=m.event
                WHERE e.camera=? AND m.kind='clip' AND e.started<? AND e.ended>?""",
                (camera, end, start)) if Path(path).is_file())
    return sorted(rows)


def export(camera, start, end, folder, source=""):
    if not (math.isfinite(start) and math.isfinite(end) and end > start):
        raise ValueError("End must be after start")
    if source not in ("", "segment", "clip"):
        raise ValueError("Unknown recording type")
    available = []
    for at, stop, kind, path in recordings(camera, start, end):
        if source and (source != kind or at != start):
            continue
        file = media_path(path)
        length, width, height, audio = probe(file, file.stat().st_mtime_ns)
        # Older event clips contain up to ten seconds of pre-roll without
        # a stored media start time. Recover it from a complete clip.
        if kind == "clip":
            at -= min(10, max(0, length - (stop-at)))
        begin = at if source else max(start, at)
        finish = at+length if source else min(end, at+length)
        if finish > begin:
            available.append((kind, begin, finish, file, at, width, height, audio))
        if source:
            break

    # Prefer segments wherever they cover a requested instant. Fill the
    # uncovered intervals from retained clips, omitting gaps and overlaps.
    cuts = []
    covered = []
    for kind, begin, finish, file, at, width, height, audio in sorted(
            available, key=lambda r: (r[0] != "segment", r[1])):
        cursor = begin
        for left, right in covered:
            if left >= finish:
                break
            if cursor < left:
                cuts.append((cursor, left, file, at, width, height, audio))
            cursor = max(cursor, right)
            if cursor >= finish:
                break
        if cursor < finish:
            cuts.append((cursor, finish, file, at, width, height, audio))
        # The next interval only needs the union of coverage.
        merged = []
        for left, right in sorted([*covered, (begin, finish)]):
            if merged and left <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], right))
            else:
                merged.append((left, right))
        covered = merged
    if not cuts:
        raise FileNotFoundError("No retained footage in this range")
    cuts.sort()
    w, h = (v + v % 2 for v in cuts[0][4:6])
    with_audio = any(cut[-1] for cut in cuts)
    pieces = []
    for begin, finish, file, at, _, _, audio in cuts:
        part = folder / f"{len(pieces)}.mp4"
        inputs = ["-ss", str(begin-at), "-i", file]
        mapping = ["-map", "0:v:0"]
        if with_audio:
            if not audio:
                inputs += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
            mapping += ["-map", "0:a:0" if audio else "1:a:0", "-c:a", "aac", "-ar", "48000", "-ac", "2"]
        ffmpeg(*inputs, "-t", str(finish-begin), *mapping, "-c:v", "libx264", "-preset", "veryfast",
               "-vf", f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1",
               "-threads", "2", "-pix_fmt", "yuv420p", "-video_track_timescale", "90000", part)
        pieces.append(part.name)
    listing = folder / "parts.txt"
    listing.write_text("".join(f"file {name}\n" for name in pieces))
    output = folder / "recording.mp4"
    ffmpeg("-f", "concat", "-i", listing, "-c", "copy", "-movflags", "+faststart", output)
    return output

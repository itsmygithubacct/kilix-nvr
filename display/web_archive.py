"""Queries shared by the browser and its local HTTP API."""
import datetime as dt
import math
import sqlite3
import subprocess
from contextlib import contextmanager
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


REVIEWED = {"": None, "new": False, "seen": True}
KINDS = ("", "alert", "detection", "finding")


def columns(db, table):
    return {r[1] for r in db.execute(f"PRAGMA table_info({table})")}


def review(filters, required_zones, limit=101):
    """Events and findings newest first, each with its review state.

    Alert or detection is the store's own classification (the camera's
    alert_labels and alert_zones); --required-zone further limits alerts to
    those zones. A store from before classification falls back to person or
    car meaning alert."""
    camera, label, zone, kind = (filters.get(k, "") for k in ("camera", "label", "zone", "kind"))
    if kind not in KINDS:
        raise ValueError("Unknown review type")
    want = REVIEWED[filters.get("reviewed", "")]
    start, end = day_bounds(filters["date"]) if filters.get("date") else (0, 1e14)
    offset = max(0, int(filters.get("offset", 0)))
    stop = None if limit is None else offset + limit
    rows = []
    with index() as db:
        if not db:
            return []
        zone_col = "zone" if "zone" in columns(db, "detection") else "''"
        have = columns(db, "event")
        severity = "severity" if "severity" in have else "NULL"
        reviewed = "reviewed" if "reviewed" in have else "0"
        visible = "review_visible" if "review_visible" in have else "1"
        events = db.execute(f"""SELECT id,camera,started,best_label,trigger,{severity},{reviewed}
            FROM event WHERE started>=? AND started<? AND (?='' OR camera=?) AND {visible}
            AND (? IS NULL OR ({reviewed}<>0)=?) ORDER BY started DESC,id DESC""",
                            (start, end, camera, camera, want, want))
        if kind == "finding":
            events = ()
        for ident, cam, at, best, trigger, stored, marked in events:
            pairs = list(db.execute(f"SELECT DISTINCT label,{zone_col} FROM detection WHERE event=?", (ident,)))
            if best and not any(subject == best for subject, _ in pairs):
                pairs.append((best, ""))
            pairs = pairs or [({1: "sound", 2: "detector"}.get(trigger, "motion"), "")]
            if stored:
                alert = stored == "alert" and (
                    not required_zones or any(z in required_zones for _, z in pairs))
            else:
                alert = any(s in ("person", "car") and (not required_zones or z in required_zones)
                            for s, z in pairs)
            category = "alert" if alert else "detection"
            if kind and kind != category:
                continue
            if not any((not label or label == s) and (not zone or zone == z) for s, z in pairs):
                continue
            rows.append(dict(id=ident, camera=cam, at=at, labels=sorted({s for s, z in pairs}),
                             zones=sorted({z for s, z in pairs if z}), kind=category,
                             reviewed=bool(marked)))
            if stop is not None and len(rows) == stop:
                break
        if not zone and kind in ("", "finding") and has_table(db, "finding"):
            marked = "reviewed" if "reviewed" in columns(db, "finding") else "0"
            for ident, cam, at, subject, detector, seen in db.execute(f"""SELECT id,camera,at,label,detector,
                {marked} FROM finding WHERE at>=? AND at<? AND (?='' OR camera=?) AND (?='' OR label=?)
                AND (? IS NULL OR ({marked}<>0)=?) ORDER BY at DESC,id DESC LIMIT ?""",
                    (start, end, camera, camera, label, label, want, want, -1 if stop is None else stop)):
                rows.append(dict(id=ident, camera=cam, at=at, labels=[subject], zones=[],
                                 detector=detector, kind="finding", reviewed=bool(seen)))
    rows.sort(key=lambda r: (-r["at"], r["kind"] == "finding", -r["id"]))
    return rows[offset:stop]


@contextmanager
def writable():
    """The event store, for review marks only; columns a store from before
    review state lacks are added the way the recorder adds them."""
    path = archive.ROOT / "state/events.db"
    if not path.exists():
        raise FileNotFoundError("No event store")
    db = sqlite3.connect(path, timeout=10)
    try:
        for table in ("event", "finding"):
            if has_table(db, table) and "reviewed" not in columns(db, table):
                db.execute(f"ALTER TABLE {table} ADD COLUMN reviewed INTEGER NOT NULL DEFAULT 0")
        with db:
            yield db
    finally:
        db.close()


def set_reviewed(db, kind, ident, camera, at, reviewed, now):
    """Mark one item; False when no such item exists any more."""
    table, stamp = ("finding", "at") if kind == "finding" else ("event", "started")
    return db.execute(f"""UPDATE {table} SET reviewed=CASE WHEN ?=0 THEN 0
        WHEN reviewed<>0 THEN reviewed ELSE ? END WHERE id=? AND camera=? AND {stamp}=?""",
                      (int(reviewed), int(now), ident, camera, at)).rowcount > 0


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
                    AND kind IN ('clip','still','partial')
                    ORDER BY kind='still' DESC, kind='clip' DESC""", (ident,)):
                if Path(path).is_file():
                    return picture(media_path(path), 0, width)
            row = db.execute("SELECT camera,started FROM event WHERE id=?", (ident,)).fetchone()
            if row:
                path, offset = archive.footage_at(*row)
                if path:
                    return picture(media_path(path), offset, width)
    raise FileNotFoundError("Picture unavailable")


def ffmpeg(*args, timeout=300, **kwargs):
    return subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", *args],
                          stderr=subprocess.DEVNULL, check=True, timeout=timeout, **kwargs)


def picture(path, offset, width=320):
    data = ffmpeg(*archive.picture_seek(offset), "-i", path, "-frames:v", "1",
                  "-vf", archive.jpeg_filter(width),
                  "-threads", "1", "-c:v", "mjpeg", "-f", "image2pipe", "-",
                  stdout=subprocess.PIPE).stdout
    if not data:
        raise FileNotFoundError
    return data


def recordings(camera, start, end):
    segments = archive.recordings(camera, start)
    rows = []
    for i, (at, stop, path) in enumerate(segments):
        if at >= end:
            break
        # Only the old date-named files lack an indexed end. A later
        # session's first frame cannot fill a gap in a numbered recording.
        legacy = archive.SEGMENT_LEGACY.match(Path(path).name)
        if legacy and i + 1 < len(segments):
            following = segments[i + 1][0]
            if at < following < stop:
                stop = following
        # Keep the old playback lookback for date-named files. Their
        # measured length can exceed the final minute shown in a day view.
        if stop > start or (legacy and at + 120 > start):
            rows.append((at, stop, "segment", path))
    with index() as db:
        if db:
            rows.extend((at, stop, "clip", path) for at, stop, path in db.execute("""
                SELECT e.started,e.ended,m.path FROM media m JOIN event e ON e.id=m.event
                WHERE e.camera=? AND m.kind='clip' AND e.started<? AND e.ended>?""",
                (camera, end, start)) if Path(path).is_file())
            rows.extend((at, stop, "partial", path)
                        for at, stop, path in archive.partial_recordings(db, camera, start)
                        if at < end and stop > start)
    return sorted(rows)


def cuts(camera, start, end, source=""):
    """The retained footage between start and end, as (begin, finish, file,
    file start, width, height, early video, has audio) in time order: segments wherever
    they cover an instant, clips filling the rest, gaps left out."""
    if not (math.isfinite(start) and math.isfinite(end) and end > start):
        raise ValueError("End must be after start")
    if source not in ("", "segment", "clip", "partial"):
        raise ValueError("Unknown recording type")
    available = []
    for at, stop, kind, path in recordings(camera, start, end):
        if source and (source != kind or at != start):
            continue
        try:
            file = media_path(path)
            info = file.stat()
        except FileNotFoundError:
            continue
        try:
            details = archive.video_info(file, info.st_mtime_ns, info.st_size,
                                         archive.check_packets(stop - at, info.st_size))
        except (FileNotFoundError, subprocess.TimeoutExpired):
            continue
        if not details:
            continue
        length, width, height, audio, early = details
        # A keyframe seek can include more than the nominal pre-roll.
        # Estimate it only for older clips without a packet anchor.
        if kind == "clip":
            origin, video_end = archive.clip_times(path)
            if origin is None:
                at -= min(10, max(0, length - (stop-at)))
            else:
                at = origin
                if video_end is not None:
                    length = min(length, video_end - origin)
        begin = at if source else max(start, at)
        finish = at+length if source else min(end, at+length)
        if kind == "partial" or (not source and kind == "segment"
                                 and archive.SEGMENT_NUMBERED.match(file.name)):
            finish = min(finish, stop)
        if finish > begin:
            available.append((kind, begin, finish, file, at, width, height, early, audio))
        if source:
            break

    # Prefer segments wherever they cover a requested instant. Fill the
    # uncovered intervals from retained clips, omitting gaps and overlaps.
    cuts = []
    covered = []
    for kind, begin, finish, file, at, width, height, early, audio in sorted(
            available, key=lambda r: (r[0] != "segment", r[0] == "partial", r[1])):
        cursor = begin
        for left, right in covered:
            if left >= finish:
                break
            if cursor < left:
                cuts.append((cursor, left, file, at, width, height, early, audio))
            cursor = max(cursor, right)
            if cursor >= finish:
                break
        if cursor < finish:
            cuts.append((cursor, finish, file, at, width, height, early, audio))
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
    return cuts


def export(camera, start, end, folder, source="", moment=None):
    pieces_of = cuts(camera, start, end, source)
    if moment is not None:
        # The list identifies a clip by its event time. A timeline seek
        # needs the measured file clock, including any keyframe pre-roll.
        if not source or not math.isfinite(moment):
            raise ValueError("Choose a recording and a finite playback time")
        begin, finish, *details = pieces_of[0]
        if not begin <= moment < finish:
            raise FileNotFoundError("No retained footage at this time")
        pieces_of = [(moment, finish, *details)]
    w, h = (v + v % 2 for v in pieces_of[0][4:6])
    with_audio = any(cut[-1] for cut in pieces_of)
    pieces = []
    for begin, finish, file, at, _, _, early, audio in pieces_of:
        part = folder / f"{len(pieces)}.mp4"
        # A relative seek of zero can discard the only picture when the
        # muxer reported the later audio timestamp as the file's start.
        seek = ["-copyts"] if early and begin == at else ["-ss", str(begin-at)]
        inputs = [*seek, "-i", file]
        mapping = ["-map", "0:v:0"]
        if with_audio:
            if not audio:
                inputs += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
            mapping += ["-map", "0:a:0" if audio else "1:a:0", "-c:a", "aac", "-ar", "48000", "-ac", "2"]
        # Bursts can have multiple pictures inside one nominal frame
        # interval. Preserve their timestamps on the MP4 clock. With
        # B-frames, reordering across a burst can shorten the last part.
        ffmpeg(*inputs, "-t", str(finish-begin), *mapping, "-c:v", "libx264", "-preset", "veryfast",
               "-vf", f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1",
               "-bf:v", "0", "-fps_mode:v", "passthrough", "-enc_time_base:v", "1:90000",
               "-threads", "2", "-pix_fmt", "yuv420p", "-video_track_timescale", "90000", part)
        pieces.append(part.name)
    listing = folder / "parts.txt"
    listing.write_text("".join(f"file {name}\n" for name in pieces))
    output = folder / "recording.mp4"
    ffmpeg("-f", "concat", "-i", listing, "-c", "copy", "-movflags", "+faststart", output)
    return output

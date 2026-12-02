"""Read-only Kilix archive adapter; may also run on the recorder via SSH."""

import configparser
import datetime
from functools import lru_cache
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

ROOT = Path(
    os.environ.get("KILIX_NVR_HOME") or "~/.local/gpu_terminal/kilix-nvr"
).expanduser()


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
            with sqlite3.connect(policy.resolve().as_uri() + "?mode=ro", uri=True) as con:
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


CANDIDATE_KINDS = ("motion", "detection", "finding", "recording")


def segments(camera):
    """(start, path) of a camera's retained full-video segments, oldest first."""
    rows = []
    if Path(camera).name != camera:
        return rows
    for path in (ROOT / "segments" / camera).glob("*.mkv"):
        try:
            start = datetime.datetime.strptime(path.stem, "%Y-%m-%d_%H.%M.%S").timestamp()
            if path.stat().st_size and start < time.time() - 65:
                rows.append((start, str(path)))
        except (ValueError, OSError):
            continue
    return sorted(rows)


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
    video = segments(camera)
    clips = []
    rows = []

    def locate(at):
        """The segment, else the event clip, holding moment `at`."""
        for seg_start, path in reversed(video):
            if seg_start <= at < seg_start + 60:
                return path, at - seg_start
            if seg_start <= at:
                break
        for clip_start, clip_end, path in clips:
            if clip_start <= at <= max(clip_end, clip_start + 1):
                origin = clip_start_time(path)
                return path, at - (clip_start if origin is None else origin)
        return None, 0.0

    db = ROOT / "state/events.db"
    if db.exists():
        with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True) as con:
            for started, ended, path in con.execute(
                    """SELECT e.started, e.ended, m.path FROM event e JOIN media m ON m.event=e.id
                    WHERE e.camera=? AND m.kind='clip' AND e.started BETWEEN ? AND ?
                    ORDER BY e.started""", (camera, start - 600, end)):
                if Path(path).is_file():
                    clips.append((started, ended, path))
            if "motion" in kinds:
                for started, ended, path in clips:
                    if start <= started <= end:
                        middle = min(2.0, max(0, (ended or started) - started) / 2)
                        origin = clip_start_time(path)
                        offset = middle if origin is None else started + middle - origin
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
        for seg_start, path in video:
            if seg_start + 60 < start or seg_start > end:
                continue
            at = max(start, seg_start)
            at = seg_start + step * -(-(at - seg_start) // step)
            while at < min(end, seg_start + 60):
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


@lru_cache(maxsize=256)
def clip_origin(path, modified, size):
    """Match a timestamped source packet against its stream-copied packet."""
    def probe(entries, *extra):
        result = subprocess.run(["ffprobe", "-v", "error", *extra, "-show_entries", entries,
                                 "-of", "json", path], capture_output=True, check=True, timeout=15)
        return json.loads(result.stdout)
    try:
        info = probe("format=start_time:format_tags=kilix_anchor")["format"]
        tags = {k.lower(): v for k, v in info.get("tags", {}).items()}
        epoch, fingerprint = tags["kilix_anchor"].split("|")
        packets = probe("packet=pts_time,data_hash", "-select_streams", "v:0",
                        "-read_intervals", "%+#1024", "-show_data_hash", "sha256")
        matches = [float(p["pts_time"]) for p in packets["packets"]
                   if p.get("data_hash") == fingerprint and "pts_time" in p]
        if len(matches) == 1:
            return float(epoch) - matches[0] + float(info["start_time"])
    except (OSError, subprocess.SubprocessError, KeyError, ValueError):
        pass
    return None


def clip_start_time(path):
    try:
        info = os.stat(path)
    except OSError:
        return None
    return clip_origin(path, info.st_mtime_ns, info.st_size)


def footage_at(camera, at, exact=False):
    """(path, offset) of the retained video holding moment `at`: a full-video
    segment, else an event clip; (None, 0) when none is kept."""
    for seg_start, path in reversed(segments(camera)):
        if seg_start <= at < seg_start + 60:
            return path, at - seg_start
        if seg_start <= at:
            break
    db = ROOT / "state/events.db"
    if db.exists():
        with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True) as con:
            for started, ended, path in con.execute(
                    """SELECT e.started, e.ended, m.path FROM event e JOIN media m ON m.event=e.id
                    WHERE e.camera=? AND m.kind='clip' AND e.started <= ? AND e.started >= ?
                    ORDER BY e.started DESC""", (camera, at, at - 3600)):
                if at <= max(ended, started + 1) and Path(path).is_file():
                    origin = clip_start_time(path)
                    if origin is not None:
                        return path, at - origin
                    if not exact:
                        return path, at - started
    return None, 0.0


def finding_thumbnail(camera, at):
    """A small JPEG of the moment a custom detector reported, for the camera
    wall's Custom detections panel."""
    drawn = drawn_frame(camera, at)
    path, offset = (str(drawn), 0.0) if drawn else footage_at(camera, at)
    if not path:
        raise FileNotFoundError("no retained video at that moment")
    subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-ss", "%.3f" % max(0.0, offset),
         "-i", path, "-frames:v", "1", "-vf", "scale=240:-2", "-threads", "1",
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
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-ss", "%.3f" % max(0.0, float(offset)),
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


def cameras():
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
        m[1]: config[s].get("sub") or config[s].get("main")
        for s in config.sections()
        if (m := re.fullmatch(r'\s*camera\s+"([^"]+)"\s*', s))
    }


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
    return ["-f", "concat", "-safe", "0", "-protocol_whitelist",
            "file,rtsp,rtsps,tcp,udp,rtp,tls,crypto", "-i", "/dev/stdin"], manifest


def read_archive(action, camera="", stamp=""):
    if action == "cameras":
        return list(cameras())
    if action == "snapshot":
        source, manifest = private_input(cameras()[camera])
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
                    "scale=480:-2",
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
        finally:
            if manifest:
                manifest.close()
        return
    if action == "policies":
        # What the camera menu needs to offer the right motion toggle.
        policy = ROOT / "state/cameras.db"
        if not policy.exists():
            return {}
        with sqlite3.connect(policy.resolve().as_uri() + "?mode=ro", uri=True) as con:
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
            with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True) as con:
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
        with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True) as con:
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
                    WHERE e.camera=? AND e.started=? AND m.kind='clip' LIMIT 1""",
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
                        "scale=144:-2",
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
                # Custom detectors (docs/custom-detectors.md).  A store from
                # before them has no table, which means no findings.
                # camera, at, label, detector, id, verdict, verdict label;
                # the last three are empty in a store from before verdicts.
                try:
                    # ...then the box, as 0..1 of the frame (a finding
                    # from before frame sizes is in the 640x360 decode).
                    return [list(row) for row in con.execute(
                        """SELECT f.camera, f.at, f.label, f.detector, f.id,
                        COALESCE(v.verdict, ''), COALESCE(v.label, ''),
                        f.x * 1.0 / COALESCE(NULLIF(f.frame_w, 0), 640),
                        f.y * 1.0 / COALESCE(NULLIF(f.frame_h, 0), 360),
                        f.w * 1.0 / COALESCE(NULLIF(f.frame_w, 0), 640),
                        f.h * 1.0 / COALESCE(NULLIF(f.frame_h, 0), 360)
                        FROM finding f LEFT JOIN verdict v ON v.finding = f.id
                        ORDER BY f.at DESC LIMIT 2000""")]
                except sqlite3.OperationalError:
                    pass
                try:
                    return [list(row) + [0, "", ""] for row in con.execute(
                        """SELECT camera,at,label,detector FROM finding
                        ORDER BY at DESC LIMIT 2000""")]
                except sqlite3.OperationalError:
                    return []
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
    if action in ("events", "subjects", "findings", "verdicts", "unjudged", "retrain",
                  "boxes", "detector_labels"):
        return []
    if Path(camera).name != camera or camera not in cameras():
        return rows
    for path in (ROOT / "segments" / camera).glob("*.mkv"):
        try:
            start = datetime.datetime.strptime(
                path.stem, "%Y-%m-%d_%H.%M.%S"
            ).timestamp()
            if path.stat().st_size and start < time.time() - 65:
                rows.append([start, start + 60, "Recording", str(path)])
        except (ValueError, FileNotFoundError):
            continue
    return rows


if __name__ == "__main__":
    result = read_archive(*sys.argv[1:])
    if result is not None:
        print(json.dumps(result))

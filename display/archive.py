"""Read-only Kilix archive adapter; may also run on the recorder via SSH."""

import configparser
import datetime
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
    os.environ.get("KILIX_NVR_HOME", "~/.local/gpu_terminal/kilix-nvr")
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
        config.read_file(stream)
    return {
        m[1]: config[s].get("sub") or config[s].get("main")
        for s in config.sections()
        if (m := re.fullmatch(r'camera "([^"]+)"', s))
    }


def private_input(url):
    """ffmpeg input arguments that keep a credentialed URL out of argv.

    The process list is readable by every local account, so the URL goes
    in a 0600 ffconcat manifest in the user's runtime directory instead,
    the same way the recorder hands URLs to ffmpeg.  Returns the arguments
    and the manifest path to remove afterwards (None when no secret).
    """
    if not urlsplit(url).password:
        return ["-rtsp_transport", "tcp", "-i", url], None
    base = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/kilix-rtsp-{os.getuid()}")
    folder = base / "kilix-rtsp" if os.environ.get("XDG_RUNTIME_DIR") else base
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = folder.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError(f"{folder} must be private")
    scheme, rest = url.split("://", 1)
    authority, slash, path = rest.partition("/")
    # The last '@' ends the userinfo, so a password may contain '@'.
    userinfo, _, hostport = authority.rpartition("@")
    host = hostport + slash + path
    user, _, password = userinfo.partition(":")
    safe = f"{scheme}://{user}:{quote(unquote(password), safe='')}@{host}"
    fd, name = tempfile.mkstemp(dir=folder, suffix=".ffconcat")
    with os.fdopen(fd, "w") as manifest:
        manifest.write("ffconcat version 1.0\nfile '" + safe.replace("'", "'\\''")
                       + "'\noption rtsp_transport tcp\noption timeout 8000000\n")
    return ["-f", "concat", "-safe", "0", "-protocol_whitelist",
            "file,rtsp,rtsps,tcp,udp,rtp,tls,crypto", "-i", name], name


def read_archive(action, camera="", stamp=""):
    urls = cameras()
    if action == "cameras":
        return list(urls)
    if action == "snapshot":
        source, manifest = private_input(urls[camera])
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
                timeout=8,
                stderr=subprocess.DEVNULL,
                check=True,
            )
        finally:
            if manifest:
                os.unlink(manifest)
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
    db = ROOT / "state/events.db"
    rows = []
    if db.exists():
        with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True) as con:
            if action == "thumbnail":
                row = None
                # Prefer the event's snapshot: the boxed best detection
                # says more than whatever the clip's first frame shows.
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
                try:
                    return [list(row) for row in con.execute(
                        """SELECT camera,at,label,detector FROM finding
                        ORDER BY at DESC LIMIT 2000""")]
                except sqlite3.OperationalError:
                    return []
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
    if action in ("events", "subjects", "findings"):
        return []
    if camera not in urls or Path(camera).name != camera:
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

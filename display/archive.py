"""Read-only Kilix archive adapter; may also run on the recorder via SSH."""

import configparser
import datetime
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(
    os.environ.get("KILIX_NVR_HOME", "~/.local/gpu_terminal/kilix-nvr")
).expanduser()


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


def read_archive(action, camera="", stamp=""):
    urls = cameras()
    if action == "cameras":
        return list(urls)
    if action == "snapshot":
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-loglevel",
                "error",
                "-rtsp_transport",
                "tcp",
                "-i",
                urls[camera],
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
        return
    db = ROOT / "state/events.db"
    rows = []
    if db.exists():
        with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True) as con:
            if action == "thumbnail":
                row = con.execute(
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
    if action in ("events", "subjects"):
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

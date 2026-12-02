"""Recorder storage integration tests using an isolated archive."""
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
COMMAND = ROOT / "build/kilix-nvr"
DAY = 86400


class Retention(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name)
        self.env = {**os.environ, "KILIX_NVR_HOME": str(self.home), "TZ": "UTC"}
        self.run_cli("add", "cam1")
        self.run_cli("events")
        self.db = sqlite3.connect(self.home / "state/events.db")
        self.addCleanup(self.db.close)
        self.now = int(time.time())

    def run_cli(self, *args, check=True):
        return subprocess.run([COMMAND, *map(str, args)], env=self.env, check=check,
                              capture_output=True, text=True)

    def event(self, start, end, camera="cam1"):
        with self.db:
            return self.db.execute("INSERT INTO event(camera,started,ended) VALUES(?,?,?)",
                                   (camera, start, end)).lastrowid

    def media(self, event, size):
        path = self.home / f"{event}.mkv"
        path.write_bytes(b"x" * size)
        with self.db:
            self.db.execute("INSERT INTO media(event,kind,path,bytes) VALUES(?,?,?,?)",
                            (event, "clip", str(path), size))
        return path

    def test_event_end(self):
        old = self.now - 20 * DAY
        expired = self.media(self.event(old, old + 5), 10)
        recent = self.media(self.event(old, self.now - 5), 10)
        active = self.media(self.event(old, 0), 10)
        self.run_cli("prune")
        self.assertEqual([p.exists() for p in (expired, recent, active)], [False, True, True])
        self.assertEqual(self.db.execute("SELECT count(*) FROM event").fetchone(), (2,))

if __name__ == "__main__":
    unittest.main()

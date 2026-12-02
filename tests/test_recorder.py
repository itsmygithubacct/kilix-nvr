"""Exercise the recorder with synthetic frames and private state."""
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

BINARY = Path(sys.argv.pop(1)).resolve()


class RecorderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.nvr = self.root / "nvr"
        config = self.root / "rtsp/config"
        config.mkdir(parents=True)
        config.parent.chmod(0o700)
        self.sources = config / "cameras.conf"
        self.sources.write_text('[camera "cam1"]\nmain = rtsp://example.invalid/cam1\n')
        self.sources.chmod(0o600)
        self.ffmpeg = self.root / "ffmpeg"
        self.ffmpeg.write_text("""#!/usr/bin/env python3
import sys, time
if '-version' in sys.argv:
    print('libavformat 61.0.0')
    sys.exit()
if '-i' not in sys.argv:
    sys.exit()
dark = bytes(640 * 360 * 4)
bright = bytearray(dark)
for y in range(90, 200):
    bright[(640*y+220)*4:(640*y+330)*4] = bytes([255])*(110*4)
for i in range(200):
    sys.stdout.buffer.write(bright if i % 16 >= 8 else dark)
    sys.stdout.buffer.flush()
    time.sleep(.03)
""")
        self.ffmpeg.chmod(0o700)
        self.env = {**os.environ, "KILIX_RTSP_HOME": str(config.parent),
                    "KILIX_NVR_HOME": str(self.nvr), "KILIX_RTSP_FFMPEG": str(self.ffmpeg)}
        self.command("add", "cam1")

    def command(self, *args):
        return subprocess.run([BINARY, *args], env=self.env, text=True,
                              capture_output=True, check=True, timeout=20)

    def test_stills_from_motion_without_inference(self):
        self.command("set", "cam1", "record=stills", "detect=off")
        self.command("run", "--no-publish", "--seconds", "2")
        with sqlite3.connect(self.nvr / "state/events.db") as db:
            self.assertGreater(db.execute("SELECT count(*) FROM event").fetchone()[0], 0)
            rows = db.execute("SELECT path FROM media WHERE kind='still'").fetchall()
        self.assertEqual(len(rows), 1)
        with open(rows[0][0], "rb") as image:
            self.assertEqual(image.readline(), b"P6\n")
            self.assertEqual(image.readline(), b"640 360\n")
            self.assertEqual(image.readline(), b"255\n")
            self.assertEqual(len(image.read()), 640 * 360 * 3)


if __name__ == "__main__":
    unittest.main()

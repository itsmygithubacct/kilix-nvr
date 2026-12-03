"""Archive sweep CLI regression checks, with private state and local fixtures."""
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
# The recorder under test: the one the test recipe built, or the default.
COMMAND = Path(sys.argv.pop(1)).resolve() if len(sys.argv) > 1 else ROOT / "build/kilix-nvr"


class SweepTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.tool("ffprobe", "print('32x32')")
        self.tool("ffmpeg", "import sys\nsys.stdout.buffer.write(bytes(32*32*4))")
        self.env = dict(os.environ, PATH=str(self.bin) + ":" + os.environ["PATH"],
                        KILIX_NVR_HOME=temp.name, KILIX_DETECTOR_FAKE=str(ROOT / "tests/fake_detect.py"))
        self.cli("add", "cam1")
        self.cli("detector", "add", "cam1", "fake", "mode=sweep", "labels=parcel",
                 "interval=1", "repeat=0")
        self.cli("findings")
        self.db = sqlite3.connect(self.home / "state/events.db")
        self.addCleanup(self.db.close)
        self.segments = self.home / "segments/cam1"
        self.segments.mkdir(parents=True)

    def cli(self, *args, check=True):
        return subprocess.run([COMMAND, *args], env=self.env,
                              check=check, capture_output=True, text=True, timeout=20)

    def tool(self, name, body):
        if name == "ffmpeg":
            body = """import os,re,sys
match = re.search(r"file=/dev/fd/(\\d+)",sys.argv[sys.argv.index("-vf")+1])
stamp = os.fdopen(int(match[1]),"w") if match else None
sample = 0
def write_frame(data):
    global sample
    if stamp:
        stamp.write(f"frame:{sample} pts:{sample} pts_time:{sample}\\nkilix_sample=1\\n")
        stamp.flush()
    sample += 1
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()
""" + body.replace("sys.stdout.buffer.write(", "write_frame(")
        path = self.bin / name
        path.write_text("#!/usr/bin/env python3\n" + body + "\n")
        path.chmod(0o755)

    def segment(self, name):
        path = self.segments / name
        path.write_bytes(b"fixture")
        os.utime(path, (time.time()-180,)*2)
        return path

    def test_failed_finding_is_retried_exactly_once(self):
        self.segment("2026-01-01_00.00.00.mkv")
        self.db.execute("CREATE TRIGGER fail_finding BEFORE INSERT ON finding "
                        "BEGIN SELECT RAISE(ABORT,'fixture write failure'); END")
        self.db.commit()
        self.assertNotEqual(self.cli("sweep", check=False).returncode, 0)
        self.db.execute("DROP TRIGGER fail_finding")
        self.db.commit()
        self.assertIn("1 finding", self.cli("sweep").stdout)
        self.assertIn("0 frames", self.cli("sweep").stdout)
        self.assertEqual(self.db.execute("SELECT count(*) FROM finding").fetchone()[0], 1)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires ffmpeg")
    def test_observations_use_source_pts(self):
        (self.bin / "ffmpeg").unlink()
        (self.bin / "ffprobe").unlink()
        clip = self.segment("2026-01-01_00.00.00.mkv")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        "color=s=32x32:r=1:d=5", "-vf", "select='eq(n,0)+eq(n,1)+eq(n,4)'",
                        "-fps_mode", "vfr", "-c:v", "ffv1", clip], check=True)
        os.utime(clip, (time.time()-180,)*2)
        self.cli("detector","set","cam1","fake","interval=300")
        self.assertIn("1 frame", self.cli("sweep").stdout)
        self.db.execute("DELETE FROM swept")
        self.db.execute("DELETE FROM finding")
        self.db.commit()
        self.cli("detector","set","cam1","fake","interval=2")
        self.cli("sweep")
        times = [at for at, in self.db.execute("SELECT at FROM finding ORDER BY at")]
        self.assertEqual([t - times[0] for t in times], [0, 4])

    def test_attachment_score_below_provider_default(self):
        self.segment("2026-01-01_00.00.00.mkv")
        self.env["FAKE_DETECT_SCORE"] = "0.20"
        self.cli("detector","set","cam1","fake","min_score=0.10")
        self.assertIn("1 finding", self.cli("sweep").stdout)
        self.cli("detector","set","cam1","fake","min_score=0.30")
        self.db.execute("DELETE FROM swept")
        self.db.commit()
        self.assertIn("0 findings", self.cli("sweep").stdout)

    def test_large_archive(self):
        for i in range(4097):
            self.segment(f"{i:05d}.mkv")
        entries = os.listdir(self.segments)
        self.db.executemany("INSERT INTO swept (camera,detector,segment) VALUES ('cam1','fake',?)",
                            ((name,) for name in entries[:4096]))
        self.db.commit()
        self.assertIn("swept 1 segment", self.cli("sweep").stdout)

    def test_long_segment_yields_and_others_get_a_turn(self):
        self.segment("2026-01-01_00.00.00.mkv")
        self.segment("2026-01-01_00.01.00.mkv")
        self.tool("ffmpeg", """import sys, time
path = sys.argv[sys.argv.index('-i') + 1]
skip = int(sys.argv[sys.argv.index('-ss') + 1]) if '-ss' in sys.argv else 0
for i in range(skip, 8 if path.endswith('00.00.00.mkv') else 1):
    sys.stdout.buffer.write(bytes(32*32*4))
    sys.stdout.buffer.flush()
    time.sleep(.4)
""")
        start = time.monotonic()
        self.cli("sweep","--budget","1")
        self.assertLess(time.monotonic() - start, 2.6)
        self.cli("sweep","--budget","1")
        self.assertEqual(self.db.execute("SELECT count(*) FROM finding WHERE at >= strftime('%s','2026-01-01 00:01:00','utc')").fetchone()[0], 1)
        self.cli("sweep")
        self.assertEqual(self.db.execute("SELECT count(*) FROM finding").fetchone()[0], 9)


if __name__ == "__main__":
    unittest.main()

"""Range export through the CLI: plain and sped up, over synthetic segments."""
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

COMMAND = str(Path(sys.argv.pop(1)).resolve())
sys.path.insert(0, str(Path(COMMAND).parent / "display"))
import fast_export  # noqa: E402


def probe(path):
    data = subprocess.check_output([
        "ffprobe", "-v", "error", "-count_frames", "-show_entries",
        "format=duration:stream=codec_type,codec_name,width,height,nb_read_frames",
        "-of", "json", str(path)])
    info = json.loads(data)
    return float(info["format"]["duration"]), info["streams"]


class Export(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.scratch.cleanup)
        cls.root = Path(cls.scratch.name)
        cls.env = dict(os.environ, KILIX_NVR_HOME=str(cls.root / "nvr"),
                       KILIX_RTSP_HOME=str(cls.root / "rtsp"), TZ="UTC")
        cls.camera = "cam1"
        # Three 20-second segments, an hour old, keyframe every second.
        cls.at = (int(time.time()) - 3600) // 60 * 60
        folder = cls.root / "nvr/segments" / cls.camera
        folder.mkdir(parents=True)
        for i in range(3):
            name = dt.datetime.fromtimestamp(cls.at + 20 * i, dt.timezone.utc)
            subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                            "testsrc=s=64x48:d=20:r=10", "-f", "lavfi", "-i",
                            "sine=d=20:r=8000", "-c:v", "libx264", "-g", "10",
                            "-c:a", "aac", "-shortest",
                            str(folder / name.strftime("%Y-%m-%d_%H.%M.%S.mkv"))],
                           check=True)

    def export(self, *args, check=True):
        proc = subprocess.run([COMMAND, "export", self.camera, *args], env=self.env,
                              cwd=self.root, capture_output=True, text=True)
        if check:
            self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def test_sped_up(self):
        out = self.root / "fast.mp4"
        proc = self.export("--from", str(self.at + 5), "--until", str(self.at + 55),
                           "--speed", "10", "--fps", "10", "-o", str(out))
        self.assertIn("50s of footage at 10x", proc.stdout)
        seconds, streams = probe(out)
        self.assertAlmostEqual(seconds, 5, delta=0.6)
        self.assertEqual([s["codec_type"] for s in streams], ["video"])  # silent
        self.assertEqual((streams[0]["width"], streams[0]["height"]), (64, 48))
        self.assertAlmostEqual(int(streams[0]["nb_read_frames"]), 50, delta=6)
        self.assertEqual(out.stat().st_mode & 0o777, 0o600)
        self.assertEqual([p.name for p in self.root.glob(".kilix-export-*")], [])

    def test_every_frame_and_width(self):
        out = self.root / "every.mp4"
        self.export("--from", str(self.at), "--until", str(self.at + 60), "--speed", "60",
                    "--fps", "5", "--every-frame", "--width", "32", "-o", str(out))
        seconds, streams = probe(out)
        self.assertAlmostEqual(seconds, 1, delta=0.4)
        self.assertEqual((streams[0]["width"], streams[0]["height"]), (32, 24))

    def test_real_time_keeps_sound(self):
        out = self.root / "plain.mp4"
        self.export("--from", str(self.at + 18), "--until", str(self.at + 24), "-o", str(out))
        seconds, streams = probe(out)
        self.assertAlmostEqual(seconds, 6, delta=0.6)
        self.assertEqual(sorted(s["codec_type"] for s in streams), ["audio", "video"])

    def test_clock_times_on_a_date(self):
        start = dt.datetime.fromtimestamp(self.at + 30, dt.timezone.utc)
        out = self.root / "clock.mp4"
        self.export("--date", start.date().isoformat(), "--from", start.strftime("%H:%M:%S"),
                    "--until", (start + dt.timedelta(seconds=20)).strftime("%H:%M:%S"),
                    "--speed", "20", "--fps", "10", "-o", str(out))
        self.assertAlmostEqual(probe(out)[0], 1, delta=0.4)

    def test_refusals(self):
        for args, message in (
                (["--from", "100", "--until", "200"], "No retained footage"),
                (["--from", "200", "--until", "100"], "after"),
                (["--from", "noon", "--until", "200"], "not a time"),
                (["--from", str(self.at), "--until", str(self.at + 9), "--speed", "0"], "speed"),
                (["--from", str(self.at), "--until", str(self.at + 9), "--speed", "5000"], "speed"),
                (["--from", str(self.at), "--until", str(self.at + 9), "--speed", "2",
                  "--fps", "0"], "fps")):
            proc = self.export(*args, "-o", str(self.root / "refused.mp4"), check=False)
            self.assertNotEqual(proc.returncode, 0, args)
            self.assertIn(message, proc.stderr)
            self.assertNotIn("Traceback", proc.stderr)
        self.assertFalse((self.root / "refused.mp4").exists())
        proc = subprocess.run([COMMAND, "export", "../etc", "--from", "1", "--until", "2"],
                              env=self.env, capture_output=True, text=True)
        self.assertIn("no camera", proc.stderr)

    def test_parse_time(self):
        day = dt.date(2026, 12, 1)
        local = dt.datetime(2026, 12, 1, 8, 0).timestamp()
        self.assertEqual(fast_export.parse_time("08:00", day), local)
        self.assertEqual(fast_export.parse_time("2026-12-01T08:00"), local)
        self.assertEqual(fast_export.parse_time("2026-12-01 08:00"), local)
        self.assertEqual(fast_export.parse_time("1700000000"), 1700000000)
        for bad in ("", "nan", "-5", "25:00", "yesterday"):
            with self.assertRaises(ValueError):
                fast_export.parse_time(bad, day)


if __name__ == "__main__":
    unittest.main()

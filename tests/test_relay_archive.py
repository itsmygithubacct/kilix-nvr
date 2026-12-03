"""Slow loopback test for the shared decode and archive process."""
import json
import subprocess
import time
import unittest

from test_relay import RelayFixture, wait_for


class SharedArchiveTest(RelayFixture):
    # Drop audio packets for part of the first segment while video continues.
    # Bound the publisher's own interleave queue so the gap reaches the recorder.
    low_audio = ("-c:a", "pcm_alaw", "-ar", "8000", "-bsf:a", "noise=drop='between(pts*tb,17,50)'",
                 "-max_interleave_delta", "250000")

    def test_shared_audio_archive_rotates(self):
        self.cli("add", "cam1")
        cfg = self.home / "relay.json"
        cfg.touch(mode=0o600)
        cfg.write_text(json.dumps(dict(port=self.port)))
        cameras = [("cam-a", "test", "aac"), ("cam1", "low", "pcm_alaw")]
        self.sources.write_text("".join(f'[camera "{name}"]\nmain = rtsp://{self.origin}/{path}\n'
                                        for name, path, _ in cameras))
        for name, _, _ in cameras:
            self.cli("set", name, "audio=on")
        recorder = self.record()
        self.addCleanup(recorder.stdout.close)
        dirs = [self.home / "segments" / name for name, _, _ in cameras]
        wait_for(lambda: all(any(d.glob("*-000000.mkv")) for d in dirs))
        first = [next(d.glob("*-000000.mkv")) for d in dirs]
        # Sample the same files across the reported stall and up to rotation.
        for _ in range(5):
            sizes = [f.stat().st_size for f in first]
            time.sleep(10)
            for f, size in zip(first, sizes):
                self.assertGreater(f.stat().st_size, size, str(f))
        second = [f.with_name(f.name.replace("-000000.mkv", "-000001.mkv")) for f in first]
        wait_for(lambda: all(f.exists() for f in second), 30)
        sizes = [f.stat().st_size for f in second]
        wait_for(lambda: all(f.stat().st_size > size for f, size in zip(second, sizes)))
        recorder.terminate()
        self.assertEqual(recorder.wait(10), 0)
        summary = recorder.stdout.read()
        for (name, path, codec), a, b in zip(cameras, first, second):
            self.assertRegex(summary, rf"{name}: [1-9]\d* frames, [1-9]\d* with motion")
            self.assertEqual(self.readers(path), 1)
            for f in (a, b):
                probe = json.loads(subprocess.check_output([
                    "ffprobe", "-v", "error", "-show_packets", "-show_entries",
                    "stream=codec_name:packet=stream_index,pts_time", "-of", "json", f]))
                streams = probe["streams"]
                self.assertEqual([s["codec_name"] for s in streams], ["h264", codec])
                for index in range(2):
                    pts = [float(p["pts_time"]) for p in probe["packets"] if p["stream_index"] == index]
                    self.assertTrue(pts, (f, index))
                    if f == a:
                        self.assertGreater(max(pts) - min(pts), 57, (f, index))
                        if codec == "pcm_alaw" and index == 1:
                            self.assertGreater(max(y - x for x, y in zip(pts, pts[1:])), 25)


if __name__ == "__main__":
    unittest.main()

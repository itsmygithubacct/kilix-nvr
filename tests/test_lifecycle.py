"""One synthetic camera through the recorder, its clips and native review.

A finite local recording stands in for the camera. A moving box gives one
event; the fake detector sees a person in it. The recorder must own the
camera while it runs, rotate segments, index the event with its still,
snapshot and clip, release everything on SIGTERM, start again, and the
native review and replay screens must open what it recorded.
"""
import base64
from contextlib import closing
import fcntl
import os
from pathlib import Path
import pty
import re
import select
import shutil
import signal
import sqlite3
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
import zlib

BINARY = str(Path(sys.argv.pop(1)).resolve())
ROOT = Path(__file__).resolve().parents[1]
FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")


def wait_for(condition, seconds, what):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        time.sleep(.2)
    raise AssertionError(f"timed out waiting for {what}")


@unittest.skipUnless(FFMPEG and FFPROBE, "ffmpeg and ffprobe are required")
class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        # Rings are named after the camera, so a concurrent run of this
        # test must not share one.
        self.camera = f"cam1-{os.getpid()}"
        config = self.root / "rtsp/config"
        config.mkdir(mode=0o700, parents=True)
        config.parent.chmod(0o700)
        source = self.root / "source.mkv"
        # Twenty-five seconds of still colour bars, a box crossing from 3 to 6.
        subprocess.run([FFMPEG, "-nostdin", "-loglevel", "error",
                        "-f", "lavfi", "-i", "smptebars=s=320x240:r=10:d=25",
                        "-f", "lavfi", "-i", "color=c=white:s=60x60:r=10:d=25",
                        "-filter_complex",
                        "[0][1]overlay=x='20+(t-3)*60':y=90:enable='between(t,3,6)'",
                        "-c:v", "mpeg4", "-g", "5", "-y", str(source)], check=True)
        path = config / "cameras.conf"
        path.write_text(f'[camera "{self.camera}"]\nmain = {source}\n')
        path.chmod(0o600)
        # The real ffmpeg, with the recorder's minute-long segments cut to
        # two seconds so rotation happens inside the test, and every
        # invocation logged.
        self.calls = self.root / "ffmpeg-calls"
        wrapper = self.root / "ffmpeg"
        wrapper.write_text(f'''#!/bin/sh
printf '%s\\n' "$*" >> "{self.calls}"
previous=
for argument; do
    shift
    if [ "$previous" = -segment_time ]; then argument=2; fi
    set -- "$@" "$argument"
    previous=$argument
done
exec {FFMPEG} "$@"
''')
        wrapper.chmod(0o700)
        self.env = {**os.environ,
                    "KILIX_RTSP_HOME": str(config.parent),
                    "KILIX_NVR_HOME": str(self.root / "nvr"),
                    "KILIX_RTSP_FFMPEG": str(wrapper),
                    "KILIX_OBJECT_DETECTOR": f"{sys.executable} {ROOT / 'tests/fake_detect.py'}",
                    "KILIX_SOUND_CLASSIFIER": "/bin/false",
                    "KITTYFB_SKIP_PROBE": "1", "KITTYFB_TRANSPORT": "inline"}
        # Inside tmux the screens wrap graphics in passthrough sequences
        # that first_frame() does not parse; the fixture is a bare terminal.
        self.env.pop("TMUX", None)
        self.command("add", self.camera)
        self.command("set", self.camera, "record=clips", "detect=always",
                     "sound_events=off")
        self.state = self.root / "nvr/state"

    def tearDown(self):
        self.directory.cleanup()

    def command(self, *arguments, check=True):
        return subprocess.run([BINARY, *arguments], env=self.env, check=check,
                              capture_output=True, text=True, timeout=60)

    def events(self):
        with closing(sqlite3.connect(self.state / "events.db")) as db:
            return db.execute("SELECT id, started, ended FROM event WHERE camera = ?",
                              (self.camera,)).fetchall()

    def media(self, event):
        with closing(sqlite3.connect(self.state / "events.db")) as db:
            return dict(db.execute("SELECT kind, path FROM media WHERE event = ?",
                                   (event,)).fetchall())

    def lock_is_free(self):
        with open(self.state / f"{self.camera}.lock", "rb+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            fcntl.flock(lock, fcntl.LOCK_UN)
            return True

    def rings(self):
        # Whatever else the recorder puts in the name, it ends with the
        # camera's, which is unique to this process.
        return list(Path("/dev/shm").glob(f"kilix-rtsp-kilix-nvr.*{self.camera}"))

    def test_record_rotate_stop_restart_and_review(self):
        recorder = subprocess.Popen([BINARY, "run", self.camera, "--verbose"],
                                    env=self.env, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True,
                                    start_new_session=True)
        try:
            wait_for(lambda: (self.state / f"{self.camera}.lock").exists() and
                     not self.lock_is_free(), 20, "the recorder to claim the camera")
            wait_for(self.rings, 20, "the published ring")
            second = self.command("run", self.camera, "--seconds", "2", check=False)
            self.assertNotEqual(second.returncode, 0)
            self.assertIn("already being recorded", second.stderr)
            self.assertIn(f"by pid {recorder.pid}", second.stderr)

            def clipped():
                for event, _, ended in self.events():
                    if ended and "clip" in self.media(event):
                        return event
                return None
            event = wait_for(clipped, 60, "a closed event with a clip")
        finally:
            recorder.send_signal(signal.SIGTERM)
            output, _ = recorder.communicate(timeout=30)
        self.assertEqual(recorder.returncode, 0, output)
        self.assertIn(f"event {event} opened", output)
        self.assertIn(f"event {event} closed", output)

        # Rotated: more than one segment, each numbered within its session,
        # with the session's index beside them.
        folder = self.root / f"nvr/segments/{self.camera}"
        segments = sorted(folder.glob("*.mkv"))
        self.assertGreaterEqual(len(segments), 2, segments)
        for segment in segments:
            self.assertRegex(segment.name, r"^\d{8}T\d{6}Z-[0-9a-f]{8}-\d{6}\.mkv$")
            self.assertTrue((folder / f".{segment.name[:25]}.kseg").is_file())

        # Indexed with the frame that opened it, the best detection, and a
        # clip that is real video of roughly the event's length.
        started, ended = next((s, e) for i, s, e in self.events() if i == event)
        self.assertGreater(ended, started)
        media = self.media(event)
        still = Path(media["still"])
        self.assertRegex(still.read_bytes()[:20], rb"^P6\n\d+ \d+\n255\n")
        snapshot = Path(self.command("snapshot", str(event)).stdout.strip())
        self.assertTrue(snapshot.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
        clip = Path(self.command("play", str(event)).stdout.strip())
        self.assertEqual(clip, Path(media["clip"]))
        probe = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "v:0",
                                "-count_frames", "-show_entries",
                                "stream=codec_type,nb_read_frames", "-of", "csv=p=0",
                                str(clip)], capture_output=True, text=True, check=True)
        kind, frames = probe.stdout.strip().split(",")[:2]
        self.assertEqual(kind, "video")
        self.assertGreater(int(frames), 0)

        # Stopped: the camera is free and its ring is gone.
        self.assertTrue(self.lock_is_free())
        self.assertEqual(self.rings(), [])

        # And it starts again over the same state.
        again = self.command("run", self.camera, "--seconds", "2")
        self.assertRegex(again.stdout, rf"{self.camera} at \d+x\d+")
        self.assertTrue(self.lock_is_free())
        self.assertEqual(self.rings(), [])
        self.assertEqual([row[0] for row in self.events() if not row[2]], [])

        # Review shows the retained still: the bars' cyan and magenta are
        # colours the review screen itself never draws.
        frame = self.terminal(["review"], first_frame)
        self.assertGreater(count(frame, lambda r, g, b: r < 60 and g > 150 and b > 150), 500)
        self.assertGreater(count(frame, lambda r, g, b: r > 150 and g < 60 and b > 150), 500)

        # Replay of the camera's last event decodes its recorded footage:
        # the clip cut from it, or the segment it was cut from.
        footage = (f"-i {clip} ", f"-i {self.root}/nvr/segments/{self.camera}/")
        self.calls.write_text("")
        self.terminal(["view", self.camera, "--replay"],
                      lambda output: first_frame(output) and
                      any(f in self.calls.read_text() for f in footage))

    def terminal(self, arguments, ready):
        """Run a screen in a real PTY until ready(output) is true, then quit."""
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 800, 480))
        process = subprocess.Popen([BINARY, *arguments], env=self.env, stdin=slave,
                                   stdout=slave, stderr=slave, start_new_session=True)
        os.close(slave)
        output = bytearray()
        try:
            deadline = time.monotonic() + 15
            result = None
            while time.monotonic() < deadline and not result:
                if select.select([master], [], [], .1)[0]:
                    output.extend(os.read(master, 1 << 20))
                result = ready(bytes(output))
            self.assertTrue(result, f"{arguments} never showed what was expected")
            os.write(master, b"q")
            self.assertEqual(process.wait(timeout=10), 0, arguments)
            return result
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
            os.close(master)


def first_frame(output):
    """The first complete kitty graphics frame, as RGB rows, or None."""
    start = re.search(rb"\x1b_Ga=T,f=24,[^;]*s=(\d+),v=(\d+)[^;]*m=(\d);", output)
    if start is None:
        return None
    width, height, more = int(start[1]), int(start[2]), start[3] == b"1"
    at = start.end()
    payload = bytearray()
    while True:
        end = output.find(b"\x1b\\", at)
        if end < 0:
            return None
        payload.extend(output[at:end])
        if not more:
            break
        chunk = re.compile(rb"\x1b_Gm=(\d);").match(output, end + 2)
        if chunk is None:
            return None
        more, at = chunk[1] == b"1", chunk.end()
    pixels = zlib.decompress(base64.b64decode(bytes(payload)))
    assert len(pixels) == width * height * 3
    return pixels


def count(pixels, matches):
    return sum(1 for i in range(0, len(pixels), 3) if matches(*pixels[i:i + 3]))


if __name__ == "__main__":
    unittest.main()

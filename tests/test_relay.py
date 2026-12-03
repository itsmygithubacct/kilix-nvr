"""Loopback RTSP acceptance test. Requires ffmpeg, MediaMTX and Pillow."""
from contextlib import closing
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

BINARY = Path(sys.argv.pop(1)).resolve()
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "display"))
from relay import composite, configuration, stop


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for(predicate, seconds=15):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if predicate():
            return
        time.sleep(.1)
    raise AssertionError("Timed out waiting for " + predicate.__name__)


class BirdseyeTest(unittest.TestCase):
    def test_layout_and_expiry(self):
        from PIL import Image

        tiles = {b"yard": (5, Image.new("RGB", (256, 144), "blue")),
                 b"front": (5.5, Image.new("RGB", (256, 144), "red"))}

        def at(now):
            return Image.frombytes("RGB", (640, 360), composite(tiles, now))

        pair = at(5.5)
        self.assertEqual(pair.getpixel((160, 180)), (255, 0, 0))
        self.assertEqual(pair.getpixel((480, 180)), (0, 0, 255))
        self.assertEqual(at(6).getpixel((630, 350)), (255, 0, 0))
        self.assertIsNone(at(7).getbbox())


class ConfigurationTest(unittest.TestCase):
    def test_source_drops_client_fragment(self):
        conf, _, _ = configuration({}, [["front", "rtsp://cam.example/live#backchannel=0"]], False)
        self.assertEqual(conf["paths"]["front"]["source"], "rtsp://cam.example/live")


class RelayTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.origin = f"127.0.0.1:{port()}"
        self.rtsp = self.root / "rtsp"
        self.home = self.root / "recorder"
        self.env = dict(PATH=os.environ["PATH"], HOME=temp.name, KILIX_RTSP_HOME=str(self.rtsp),
                        KILIX_NVR_HOME=str(self.home),
                        KILIX_SOUND_CLASSIFIER=f"{sys.executable} tests/fake_listen.py")
        self.log = self.root / "origin.log"
        origin = self.root / "origin.yml"
        origin.write_text(json.dumps({"rtspAddress": self.origin, "rtspTransports": ["tcp"],
                                      "webrtc": False, "srt": False, "hls": False, "rtmp": False,
                                      "paths": {"test": {}, "low": {}}}))
        with self.log.open("wb") as log:
            self.spawn(["mediamtx", str(origin)], stdout=log, stderr=subprocess.STDOUT)
        wait_for(lambda: "listener opened" in self.log.read_text())
        self.port = port()
        for path, size in [("test", "320x180"), ("low", "160x90")]:
            self.spawn(["ffmpeg", "-nostdin", "-loglevel", "error", "-re", "-f", "lavfi", "-i",
                        # A small thing moving in a still scene: the motion detector reads a
                        # whole-frame change, such as testsrc2's, as a lighting change.
                        f"color=c=0x404040:s={size}:r=12[b];color=c=white:s=16x16:r=12[f];"
                        "[b][f]overlay=x='mod(t*80,W-16)':y=(H-16)/2", "-f", "lavfi", "-i", "sine=frequency=440",
                        "-c:a", "aac", "-threads", "1", "-c:v", "libx264", "-g", "12",
                        "-tune", "zerolatency", "-f", "rtsp", "-rtsp_transport", "tcp",
                        f"rtsp://{self.origin}/{path}"])
        wait_for(lambda: self.log.read_text().count("is publishing") == 2)
        self.rtsp.mkdir(mode=0o700)
        directory = self.rtsp / "config"
        directory.mkdir(mode=0o700)
        self.sources = directory / "cameras.conf"
        self.sources.touch(mode=0o600)
        self.cli("add", "cam-a")

    def spawn(self, args, **kwargs):
        child = subprocess.Popen(args, env=self.env, **kwargs)
        self.addCleanup(stop, child)
        return child

    def cli(self, *args):
        subprocess.run([BINARY, *args], env=self.env, check=True, stdout=subprocess.DEVNULL)

    def record(self):
        return self.spawn([BINARY, "run", "--no-publish"], stdout=subprocess.PIPE,
                          stderr=None, text=True)

    def readers(self, path):
        return self.log.read_text().count(f"is reading from path '{path}'")

    def test_one_session_without_public_relay(self):
        self.sources.write_text(f'[camera "cam-a"]\nmain = rtsp://{self.origin}/test\n')
        recorder = self.record()
        wait_for(lambda: self.readers("test") > 0)
        def moving():
            with closing(sqlite3.connect(self.home / "state/events.db")) as db:
                return (db.execute("SELECT max(motion) FROM pulse").fetchone()[0] or 0) > 0

        wait_for(moving)
        recorder.terminate()
        self.assertEqual(recorder.wait(10), 0)
        self.assertRegex(recorder.stdout.read(), r"[1-9]\d* frames")
        recorder.stdout.close()
        self.assertEqual(self.readers("test"), 1)
        self.check_segment()

    def test_sound_shares_private_upstream(self):
        self.sources.write_text(f'[camera "cam-a"]\nsub = rtsp://{self.origin}/test\n')
        self.cli("set", "cam-a", "sound_events=on")
        recorder = self.record()

        def heard():
            with closing(sqlite3.connect(self.home / "state/events.db")) as db:
                row = db.execute("SELECT max(audio) FROM pulse").fetchone()
                return (row[0] or 0) > 0

        wait_for(lambda: self.readers("test") > 0)
        wait_for(heard)
        recorder.terminate()
        self.assertEqual(recorder.wait(10), 0)
        recorder.stdout.close()
        self.assertEqual(self.readers("test"), 1)
        self.assertFalse(list((self.home / "state").glob("*-audio.ffconcat")))

    def check_segment(self):
        segment = next((self.home / "segments/cam-a").glob("*.mkv"))
        width = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0",
                                         "-show_entries", "stream=width", "-of", "csv=p=0", segment])
        self.assertEqual(width.strip(), b"320")

    def test_authenticated_fanout_and_birdseye(self):
        self.cli("add", "yard")
        self.cli("set", "cam-a", "sound_events=on", "audio=on")
        self.sources.write_text(f'[camera "cam-a"]\nmain = rtsp://{self.origin}/test\n'
                                f'sub = rtsp://{self.origin}/low\n'
                                f'[camera "yard"]\nmain = rtsp://{self.origin}/test\n')
        password = secrets.token_hex(16)
        cfg = self.home / "relay.json"
        cfg.touch(mode=0o600)
        cfg.write_text(json.dumps(dict(address="127.0.0.2", port=self.port, user="reader", password=password, birdseye=True)))
        recorder = self.record()
        wait_for(lambda: self.readers("test") and self.readers("low"))
        addr = f"127.0.0.2:{self.port}"
        base = f"rtsp://reader:{password}@{addr}"

        def probe(url):
            return subprocess.run(["ffprobe", "-v", "error", "-rtsp_transport", "tcp",
                                   "-select_streams", "v:0", "-show_entries", "stream=width",
                                   "-of", "csv=p=0", url], capture_output=True, timeout=15)

        denied = probe(f"rtsp://{addr}/cam-a")
        self.assertIn(b"401", denied.stderr)
        for name, width in [("cam-a", b"320"), ("cam-a/sub", b"160"), ("yard/sub", b"320")]:
            self.assertEqual(probe(f"{base}/{name}").stdout.strip(), width)

        packet = subprocess.check_output(["ffmpeg", "-loglevel", "error", "-rtsp_transport", "tcp",
                                          "-i", base + "/birdseye", "-frames:v", "1", "-threads", "1",
                                          "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], timeout=15)
        self.assertEqual(len(packet), 640 * 360 * 3)
        self.assertGreater(max(packet), 128)
        recorder.terminate()
        self.assertEqual(recorder.wait(15), 0)
        recorder.stdout.close()
        self.assertEqual(self.readers("test"), 1)
        self.assertEqual(self.readers("low"), 1)
        with self.assertRaises(ConnectionRefusedError):
            socket.create_connection(("127.0.0.2", self.port), timeout=1)
        self.check_segment()
        with closing(sqlite3.connect(self.home / "state/events.db")) as db:
            self.assertGreater(db.execute("SELECT max(audio) FROM pulse").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()

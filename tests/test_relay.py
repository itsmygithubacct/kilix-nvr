"""Loopback RTSP acceptance test. Requires ffmpeg, MediaMTX and Pillow."""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import secrets
import socket
import socketserver
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest

BINARY = Path(sys.argv.pop(1)).resolve()
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "display"))
from relay import Publisher, composite, configuration, mediamtx_version, stop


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


class AacMainOrigin(socketserver.StreamRequestHandler):
    """Carry AAC Main packets through the fixture's LC-only MediaMTX server.

    Change only the advertised object type on ANNOUNCE and DESCRIBE. The
    publisher encodes Main, and clients receive that original SDP and RTP.
    The server counts concurrent reading sessions (a DESCRIBE, as opposed
    to the fixture publisher's ANNOUNCE), as a camera that accepts only one
    would.
    """
    config = b"0A"

    @classmethod
    def serve(cls, test, upstream):
        server = socketserver.ThreadingTCPServer(("localhost", 0), cls)
        server.daemon_threads = True
        server.upstream = upstream
        server.lock = threading.Lock()
        server.sessions = server.peak = 0
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        test.addCleanup(server.server_close)
        test.addCleanup(thread.join)
        test.addCleanup(server.shutdown)
        return server

    def handle(self):
        self.reading = False
        try:
            self.relay()
        finally:
            with self.server.lock:
                self.server.sessions -= self.reading

    def request_seen(self, headers):
        if headers.startswith(b"PLAY "):
            with self.server.lock:
                self.server.reader = self.request
        if headers.startswith(b"DESCRIBE ") and not self.reading:
            self.reading = True
            with self.server.lock:
                self.server.sessions += 1
                self.server.peak = max(self.server.peak, self.server.sessions)

    def relay(self):
        def forward(reader, writer, old, new, seen=lambda headers: None):
            try:
                while first := reader.read(1):
                    if first == b"$":
                        header = reader.read(3)
                        if len(header) != 3:
                            break
                        packet = reader.read(int.from_bytes(header[1:], "big"))
                        writer.sendall(first + header + packet)
                        continue
                    headers = first + reader.readline()
                    while line := reader.readline():
                        headers += line
                        if line == b"\r\n":
                            break
                    seen(headers)
                    length = re.search(rb"(?im)^Content-Length: *(\d+)", headers)
                    body = reader.read(int(length[1])) if length else b""
                    body = re.sub(rb"(?i)(config=)" + old, rb"\g<1>" + new, body)
                    writer.sendall(headers + body)
            except OSError:
                pass
            finally:
                try:
                    writer.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        with socket.create_connection(self.server.upstream) as origin, origin.makefile("rb") as reply:
            downstream = threading.Thread(target=forward,
                                          args=(reply, self.request, b"12", self.config))
            downstream.start()
            forward(self.rfile, origin, self.config, b"12", self.request_seen)
            downstream.join()


class PublisherTest(unittest.TestCase):
    def test_stable_publisher_gets_one_prompt_retry(self):
        from io import StringIO
        from unittest.mock import Mock, patch

        def process():
            read, write = os.pipe()
            self.addCleanup(os.close, write)
            proc = Mock()
            proc.stdout = os.fdopen(read, "rb")
            self.addCleanup(proc.stdout.close)
            proc.poll.return_value = None
            return proc, write

        (first, a), (second, _), (third, c) = [process() for _ in range(3)]
        pub = Publisher("rtsp://cam.example/live", "rtsp://local.example/live", "timeout", "cam1")
        with patch("relay.sys.stderr", new_callable=StringIO) as log, \
                patch("relay.subprocess.Popen", side_effect=[first, second, third]) as spawn:
            pub.start()
            now = pub.last_progress
            os.write(a, b"frame=1\n")
            pub.tend(now)
            os.write(a, b"frame=80\n")
            now += pub.STABLE
            pub.tend(now)
            first.poll.return_value = 0  # A camera EOF can be a clean exit.
            pub.tend(now + 1)
            self.assertTrue(first.stdout.closed)
            self.assertIs(pub.child, second)
            self.assertIn("-analyzeduration", spawn.call_args.args[0])
            self.assertIn(b"option analyzeduration", second.stdin.write.call_args.args[0])
            second.poll.return_value = 1
            pub.tend(now + 2)
            pub.tend(now + 2 + pub.RETRY - .1)
            self.assertIsNone(pub.child)
            pub.tend(now + 2 + pub.RETRY)
            self.assertIs(pub.child, third)
            self.assertNotIn("-analyzeduration", spawn.call_args.args[0])
            third.stdin.write.assert_called_once_with(pub.manifest)
            os.write(c, b"frame=3\n")
            pub.tend(now + 3 + pub.RETRY)
            self.assertIn("cam1: relay publisher exited (0), retrying now", log.getvalue())
            self.assertEqual(log.getvalue().count("resumed video"), 1)
            self.assertNotIn(".example", log.getvalue())
            pub.close()

    def test_only_new_video_extends_the_deadline(self):
        from unittest.mock import Mock, patch
        read, write = os.pipe()
        self.addCleanup(os.close, write)
        child = Mock()
        child.stdout = os.fdopen(read, "rb")
        self.addCleanup(child.stdout.close)
        child.poll.return_value = None
        pub = Publisher("rtsp://example.invalid/test", "local", "timeout", "cam1")
        with patch("relay.subprocess.Popen", return_value=child):
            pub.start()
        now = pub.last_progress
        os.write(write, b"frame=1")
        pub.tend(now + 15)
        os.write(write, b"2\nprogress=continue\n")
        pub.tend(now + 20)
        self.assertEqual(pub.last_frame, 12)
        pub.tend(now + 31)
        self.assertTrue(pub.running())
        os.write(write, b"frame=12\nout_time_us=50000000\n")
        pub.tend(now + 32)
        child.terminate.assert_called_once()
        self.assertTrue(child.stdout.closed)
        with patch.object(pub, "start") as start:
            pub.tend(now + 34)
            start.assert_not_called()
            pub.tend(now + 35)
            start.assert_called_once()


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
    def test_late_listener_address(self):
        import errno
        from unittest.mock import patch

        from relay import wait_for_address
        for address, family in (("192.0.2.7", socket.AF_INET), ("2001:db8::7", socket.AF_INET6)):
            with self.subTest(address=address), patch("relay.socket.socket") as create, \
                    patch("relay.time.sleep") as pause:
                probe = create.return_value.__enter__.return_value
                probe.bind.side_effect = [OSError(errno.EADDRNOTAVAIL, "not assigned"), None]
                wait_for_address({"address": address})
                create.assert_called_once_with(family, socket.SOCK_DGRAM)
                probe.bind.assert_called_with((address, 0))
                self.assertEqual(probe.bind.call_count, 2)
                probe.connect.assert_not_called()
                pause.assert_called_once()

    def test_listener_wait_is_bounded_and_specific(self):
        import errno
        from unittest.mock import patch

        from relay import Problem, wait_for_address
        with patch("relay.socket.socket") as create, patch("relay.time.sleep") as pause:
            for cfg in ({}, {"address": "127.0.0.2"}, {"address": "::1"},
                        {"address": "0.0.0.0"}, {"address": "::"}):
                wait_for_address(cfg)
            create.assert_not_called()
            probe = create.return_value.__enter__.return_value
            probe.bind.side_effect = PermissionError(errno.EACCES, "denied")
            with self.assertRaises(PermissionError):
                wait_for_address({"address": "192.0.2.7"})
            pause.assert_not_called()
            probe.bind.side_effect = OSError(errno.EADDRNOTAVAIL, "not assigned")
            with patch("relay.time.monotonic", side_effect=[1, 1, 8]), \
                    self.assertRaisesRegex(Problem, "address"):
                wait_for_address({"address": "192.0.2.7"})
            pause.assert_called_once()

    def test_disable_moq_only_when_supported(self):
        for version in ((1, 12, 3), (1, 19, 0), (1, 22, 1)):
            with self.subTest(version=version):
                conf, _, _ = configuration({}, [], False, version=version)
                if version >= (1, 19, 0):
                    self.assertIs(conf["moq"], False)
                else:
                    self.assertNotIn("moq", conf)

    def test_source_drops_client_fragment(self):
        conf, _, _ = configuration({}, [["front", "rtsp://cam.example/live#backchannel=0"]], False)
        self.assertEqual(conf["paths"]["front"]["source"], "rtsp://cam.example/live")

    def test_converted_source_takes_one_local_publisher(self):
        odd, plain = "rtsp://cam1.example.invalid/live", "rtsp://cam2.example.invalid/live"
        secret = ("reader", "r" * 8, "writer", "w" * 8)
        conf, base, _ = configuration({}, [["cam1", odd], ["cam1/sub", odd], ["cam2", plain]],
                                      False, secret, {odd})
        paths = conf["paths"]
        self.assertEqual(paths["cam1"], {"source": "publisher", "overridePublisher": False})
        self.assertEqual(paths["cam1/sub"]["source"], f"{base}/cam1")
        self.assertEqual(paths["cam2"]["source"], plain)
        self.assertTrue(base.startswith("rtsp://reader:rrrrrrrr@"))
        writer, = [u for u in conf["authInternalUsers"] if u["user"] == "writer"]
        self.assertEqual(writer["permissions"], [{"action": "publish", "path": "cam1"}])
        self.assertEqual(writer["ips"], ["127.0.0.1"])


class RelayFixture(unittest.TestCase):
    low_audio = ("-c:a", "aac")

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
        extra = {"moq": False} if mediamtx_version() >= (1, 19, 0) else {}
        origin.write_text(json.dumps({**extra, "rtspAddress": self.origin, "rtspTransports": ["tcp"],
                                      "webrtc": False, "srt": False, "hls": False, "rtmp": False,
                                      "paths": {"test": {}, "low": {}, "odd": {}, "long": {}}}))
        with self.log.open("wb") as log:
            self.spawn(["mediamtx", str(origin)], stdout=log, stderr=subprocess.STDOUT)
        wait_for(lambda: re.search(r"\[RTSP\] (listener opened|started with listeners on)",
                                   self.log.read_text()))
        self.port = port()
        streams = [("test", "320x180", ("-c:a", "aac")), ("low", "160x90", self.low_audio)]
        for path, size, audio_args in streams:
            self.spawn(["ffmpeg", "-nostdin", "-loglevel", "error", "-re", "-f", "lavfi", "-i",
                        # A small thing moving in a still scene: the motion detector reads a
                        # whole-frame change, such as testsrc2's, as a lighting change.
                        f"color=c=0x404040:s={size}:r=12[b];color=c=white:s=16x16:r=12[f];"
                        "[b][f]overlay=x='mod(t*80,W-16)':y=(H-16)/2", "-f", "lavfi", "-i", "sine=frequency=440",
                        *audio_args, "-threads", "1", "-c:v", "libx264", "-g", "12",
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


class RelayTest(RelayFixture):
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

    def odd_camera(self, origin, source, *audio):
        server = origin.serve(self, ("localhost", int(self.origin.split(":")[1])))
        odd = f"rtsp://localhost:{server.server_address[1]}/odd"
        self.spawn(["ffmpeg", "-nostdin", "-loglevel", "error", "-re", *source, "-c:v", "copy",
                    "-c:a", "aac", *audio, "-ar", "44100", "-f", "rtsp", "-rtsp_transport",
                    "tcp", odd])
        wait_for(lambda: "is publishing to path 'odd'" in self.log.read_text())
        self.cli("add", "cam1")
        self.sources.write_text(f'[camera "cam-a"]\nmain = rtsp://{self.origin}/test\n'
                                f'[camera "cam1"]\nmain = {odd}\n')
        return server

    def active(self, cameras, column):
        database = self.home / "state/events.db"
        if not database.exists():
            return False
        with closing(sqlite3.connect(database)) as db:
            try:
                return len(db.execute(f"SELECT camera FROM pulse GROUP BY camera "
                                      f"HAVING max({column})>0").fetchall()) == cameras
            except sqlite3.OperationalError:
                return False

    def concurrent_readers(self, path):
        """Most sessions the origin served for `path` at one time."""
        sessions, peak = set(), 0
        for line in self.log.read_text().splitlines():
            session = re.search(r"\[session (\w+)\]", line)
            if not session:
                continue
            if f"is reading from path '{path}'" in line:
                sessions.add(session[1])
            elif "destroyed" in line:
                sessions.discard(session[1])
            peak = max(peak, len(sessions))
        return peak

    def slices(self, media):
        """Hashes of each H.264 packet's slice NAL units, parameter sets aside."""
        lines = subprocess.check_output(
            ["ffmpeg", "-loglevel", "error", "-i", media, "-map", "0:v", "-c", "copy",
             "-bsf:v", "filter_units=pass_types=1-5", "-f", "framemd5", "-"], text=True,
            stderr=subprocess.DEVNULL)
        return [line.rsplit(",", 1)[1].strip() for line in lines.splitlines()
                if line and not line.startswith("#")]

    def test_aac_main_camera_shares_relay(self):
        clip = self.root / "clip.mkv"
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                        "color=c=0x404040:s=160x90:r=12[b];color=c=white:s=16x16:r=12[f];"
                        "[b][f]overlay=x='mod(t*40,W-16)':y=(H-16)/2", "-f", "lavfi", "-i",
                        "sine=frequency=440", "-t", "4", "-threads", "1", "-c:v", "libx264",
                        "-g", "12", "-c:a", "aac", clip], check=True)
        server = self.odd_camera(AacMainOrigin, ["-stream_loop", "-1", "-i", clip],
                                 "-profile:a", "aac_main")
        self.cli("set", "cam1", "strict_decode=on")
        for name in ("cam1", "cam-a"):
            self.cli("set", name, "sound_events=on", "audio=on")
        with (self.root / "recorder.log").open("w+") as log:
            recorder = self.spawn([BINARY, "run", "--no-publish"], stderr=log,
                                  stdout=subprocess.DEVNULL)
            wait_for(lambda: self.active(2, "motion") and self.active(2, "audio"), 40)
            segments = self.home / "segments/cam1"
            wait_for(lambda: any(s.stat().st_size > 20000 for s in segments.glob("*.mkv")), 20)
            recorder.terminate()
            self.assertEqual(recorder.wait(10), 0)
            log.seek(0)
            text = log.read()
        self.assertNotIn("reading directly", text)
        self.assertEqual(text.count("cam1: relay converts audio to AAC-LC"), 1)
        # Decode, archive and sound share the converted stream: the camera
        # served one session, and never two at once.
        self.assertEqual(self.readers("odd"), 1)
        self.assertEqual(server.peak, 1)
        self.assertEqual(self.concurrent_readers("test"), 1)
        segment = next(segments.glob("*.mkv"))
        streams = json.loads(subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_data", "-show_entries",
             "stream=codec_name,extradata", "-of", "json", segment]))["streams"]
        self.assertEqual([s["codec_name"] for s in streams], ["h264", "aac"])
        # AudioSpecificConfig: AAC-LC, 44100 Hz, mono.
        self.assertIn("00000000: 1208", streams[1]["extradata"].lower())
        # The archive holds the camera's own coded pictures.
        archived, original = self.slices(segment), set(self.slices(clip))
        self.assertGreater(len(archived), 12)
        self.assertLessEqual(set(archived), original)

    def test_converted_camera_recovers_without_a_second_session(self):
        server = self.odd_camera(AacMainOrigin, ["-rtsp_transport", "tcp", "-i",
                                                 f"rtsp://{self.origin}/low"],
                                 "-profile:a", "aac_main")
        self.cli("set", "cam1", "sound_events=on", "audio=on")
        segments = self.home / "segments/cam1"
        with (self.root / "recorder.log").open("w+") as log:
            recorder = self.spawn([BINARY, "run", "--no-publish"], stderr=log,
                                  stdout=subprocess.DEVNULL)
            wait_for(lambda: any(s.stat().st_size > 20000 for s in segments.glob("*.mkv")), 40)
            time.sleep(Publisher.STABLE + 1)
            previous = set(segments.glob("*.mkv"))
            # Relay discovery can open the ordinary stream once before
            # replacing the server to handle a refused camera.
            other_readers = self.readers("test")
            self.assertGreater(other_readers, 0)
            self.assertEqual(self.readers("odd"), 1)
            with server.lock:
                server.reader.shutdown(socket.SHUT_RDWR)
            wait_for(lambda: self.readers("odd") == 2)
            wait_for(lambda: any(s.stat().st_size > 20000
                                 for s in set(segments.glob("*.mkv")) - previous), 20)
            recorder.terminate()
            self.assertEqual(recorder.wait(10), 0)
            log.seek(0)
            text = log.read()
        self.assertEqual(server.peak, 1)
        self.assertEqual(self.readers("odd"), 2)
        self.assertEqual(self.readers("test"), other_readers)
        self.assertEqual(self.concurrent_readers("test"), 1)
        self.assertRegex(text, r"cam1: relay publisher exited .*retrying now")
        self.assertIn("cam1: relay publisher resumed video", text)
        self.assertNotIn("rtsp://", text)
        self.assertNotIn("reading directly", text)

    def test_unservable_camera_falls_back_alone(self):
        class Undecodable(AacMainOrigin):
            # Object type 7 (TwinVQ): MediaMTX refuses it and FFmpeg cannot
            # decode it for conversion, but can still copy the stream.
            config = b"3A"

        server = self.odd_camera(Undecodable, ["-rtsp_transport", "tcp", "-i",
                                               f"rtsp://{self.origin}/low"])
        self.cli("set", "cam-a", "sound_events=on", "audio=on")
        self.cli("set", "cam1", "audio=on")
        with (self.root / "recorder.log").open("w+") as log:
            recorder = self.spawn([BINARY, "run", "--no-publish"], stderr=log,
                                  stdout=subprocess.DEVNULL)
            wait_for(lambda: self.active(2, "motion") and self.active(1, "audio"), 40)
            segments = self.home / "segments/cam1"
            wait_for(lambda: any(s.stat().st_size > 20000 for s in segments.glob("*.mkv")), 20)
            recorder.terminate()
            self.assertEqual(recorder.wait(10), 0)
            log.seek(0)
            text = log.read()
        self.assertEqual(text.count("cam1: reading directly"), 1)
        self.assertNotIn("converts audio", text)
        self.assertEqual(server.peak, 1)
        self.assertEqual(self.concurrent_readers("test"), 1)
        # The camera's audio stays as it came; ffprobe cannot open it.
        self.assertGreater(len(self.slices(next(segments.glob("*.mkv")))), 12)

    def test_tls_policy_with_public_relay(self):
        from tls_camera import CA, TlsCamera
        trusted, untrusted = TlsCamera("good"), TlsCamera("self")
        self.addCleanup(trusted.close)
        self.addCleanup(untrusted.close)
        self.cli("add", "cam1")
        self.sources.write_text(f'[camera "cam-a"]\nmain = {trusted.url()}\ntls_ca = {CA}\n'
                                f'[camera "cam1"]\nmain = {untrusted.url()}\ntls_ca = {CA}\n')
        cfg = self.home / "relay.json"
        cfg.touch(mode=0o600)
        cfg.write_text(json.dumps(dict(port=self.port)))
        recorder = self.spawn([BINARY, "run", "--no-publish"], stdout=subprocess.DEVNULL)
        wait_for(lambda: trusted.requests)
        refusal = f"TLS to localhost:{untrusted.port} refused: certificate rejected"
        wait_for(lambda: refusal in (self.home / "state/ffmpeg.log").read_text())
        for name in ("cam-a", "cam1"):
            with socket.create_connection(("localhost", self.port), timeout=3) as client:
                client.sendall(f"DESCRIBE rtsp://localhost:{self.port}/{name} RTSP/1.0\r\n"
                               "CSeq: 1\r\nAccept: application/sdp\r\n\r\n".encode())
                self.assertEqual(client.recv(1024).splitlines()[0], b"RTSP/1.0 400 Bad Request")
        recorder.terminate()
        self.assertEqual(recorder.wait(10), 0)
        self.assertEqual(untrusted.application_bytes, 0)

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

    def test_recording_through_a_cold_relay_keeps_its_first_writer(self):
        """The relay starts a camera's source on demand, and the first
        reader's first keyframe arrives with no timestamp; the archive
        writer used to abort on it ("Can't write packet with unknown
        timestamp") and lose the seconds until its restart, at every
        recorder start."""
        # A camera's usual shape: a keyframe every 2.67 s, so the writer
        # joins before the relay has passed one on.
        self.spawn(["ffmpeg", "-nostdin", "-loglevel", "error", "-re", "-f", "lavfi", "-i",
                    "testsrc2=s=320x180:r=15", "-f", "lavfi", "-i", "sine=frequency=440",
                    "-c:a", "aac", "-threads", "1", "-c:v", "libx264", "-g", "40", "-bf", "2",
                    "-f", "rtsp", "-rtsp_transport", "tcp", f"rtsp://{self.origin}/long"])
        wait_for(lambda: "is publishing to path 'long'" in self.log.read_text())
        self.sources.write_text(f'[camera "cam-a"]\nmain = rtsp://{self.origin}/long\n')
        self.cli("set", "cam-a", "sound_events=on", "audio=on", "record=continuous")
        recorder = self.record()
        segments = self.home / "segments/cam-a"
        wait_for(lambda: any(s.stat().st_size > 50000 for s in segments.glob("*.mkv")), 30)
        time.sleep(6)   # past the writer's restart delay
        recorder.terminate()
        self.assertEqual(recorder.wait(10), 0)
        recorder.stdout.close()
        self.assertEqual(self.readers("long"), 1)
        log = (self.home / "state/ffmpeg.log").read_text()
        self.assertNotIn("unknown timestamp", log)
        self.assertEqual(len(list(segments.glob(".*.kseg"))), 1, sorted(os.listdir(segments)))
        # The shorter frame rate probe must still discover the audio track.
        def check_tracks(media):
            info = subprocess.check_output([
                "ffprobe", "-v", "error", "-count_packets", "-show_entries",
                "stream=codec_type,nb_read_packets", "-of", "json", media], timeout=15)
            packets = {s["codec_type"]: int(s.get("nb_read_packets", 0))
                       for s in json.loads(info)["streams"]}
            self.assertGreater(packets["video"], 0)
            self.assertGreater(packets["audio"], 0)

        check_tracks(next(segments.glob("*.mkv")))
        # RTP can supply AAC without any key flags. The clip must copy
        # actual audio packets, even when the track header is present.
        index = next(segments.glob(".*.kseg")).read_text().splitlines()
        first = next(int(line.split()[2]) // 10**9 for line in index if line.startswith("done 0 "))
        with closing(sqlite3.connect(self.home / "state/events.db")) as db, db:
            saved = db.execute("INSERT INTO event(camera,started,ended) VALUES('cam-a',?,?)",
                               (first + 1, first + 5)).lastrowid
        cut = subprocess.check_output([BINARY, "clip", str(saved)], env=self.env,
                                      timeout=20, text=True)
        check_tracks(Path(cut.strip()))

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

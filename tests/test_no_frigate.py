"""Frigate is optional: without a frigate_url nothing connects to one.

A listener on a loopback port stands in for Frigate (on Frigate's own port
5000 when that is free), and every proxy variable points at it, so any HTTP
request from the wall, the browser interface or an export - to whatever host
- would arrive there. With frigate_url absent, empty or blank, it must see
no connection at all; with one configured, the same listener sees the
wall's requests, which shows it would have noticed.
"""

import datetime as dt
import http.client
import os
from contextlib import closing
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest

COMMAND = str(Path(sys.argv.pop(1)).resolve())
SCRATCH = tempfile.TemporaryDirectory()
ROOT = Path(SCRATCH.name)
# Before the display modules are imported: archive reads its root then.
os.environ.update(KILIX_NVR_HOME=str(ROOT / "nvr"), KILIX_RTSP_HOME=str(ROOT / "rtsp"),
                  HOME=str(ROOT), XDG_CONFIG_HOME=str(ROOT / "config"))
os.environ.pop("KILIX_NVR_FRIGATE_URL", None)
sys.path.insert(0, str(Path(COMMAND).parent / "display"))
import display  # noqa: E402
import export_media  # noqa: E402
from PIL import Image  # noqa: E402


class Listener:
    """Counts every TCP connection made to it, and answers none."""

    def __init__(self):
        self.socket = socket.socket()
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self.socket.bind(("127.0.0.1", 5000))
        except OSError:
            self.socket.bind(("127.0.0.1", 0))
        self.socket.listen(16)
        self.port = self.socket.getsockname()[1]
        self.connections = 0
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                peer, _ = self.socket.accept()
            except OSError:
                return
            self.connections += 1
            peer.close()


class NoFrigate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.addClassCleanup(SCRATCH.cleanup)
        cls.frigate = Listener()
        cls.addClassCleanup(cls.frigate.socket.close)
        proxy = f"http://127.0.0.1:{cls.frigate.port}"
        cls.proxies = {name: proxy for name in ("http_proxy", "https_proxy", "all_proxy",
                                                "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")}
        for name in ("no_proxy", "NO_PROXY"):
            os.environ.pop(name, None)
        os.environ.update(cls.proxies)
        cls.env = dict(os.environ)
        cls.run_command("events")
        rtsp = ROOT / "rtsp/config"
        rtsp.mkdir(parents=True, mode=0o700)
        rtsp.parent.chmod(0o700)
        (rtsp / "cameras.conf").touch(mode=0o600)
        (rtsp / "cameras.conf").write_text('[camera "cam1"]\nmain = rtsp://192.0.2.10/stream\n')
        cls.run_command("add", "cam1")
        cls.at = (int(time.time()) - 3600) // 60 * 60
        folder = ROOT / "nvr/segments/cam1"
        folder.mkdir(parents=True)
        name = dt.datetime.fromtimestamp(cls.at).strftime("%Y-%m-%d_%H.%M.%S.mkv")
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                        "testsrc=s=64x48:d=20:r=10", "-c:v", "libx264", "-g", "10",
                        str(folder / name)], check=True)
        snapshot = ROOT / "nvr/snapshots/cam1-1.png"
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (64, 48), "blue").save(snapshot)
        with closing(sqlite3.connect(ROOT / "nvr/state/events.db")) as db, db:
            db.execute("INSERT INTO event(id,camera,started,ended,best_label) "
                       "VALUES(1,'cam1',?,?,'person')", (cls.at + 5, cls.at + 9))
            db.execute("INSERT INTO detection(event,at,label,score,x,y,w,h) "
                       "VALUES(1,?,'person',0.9,1,1,8,8)", (cls.at + 6,))
            db.execute("INSERT INTO snapshot(event,camera,at,path) VALUES(1,'cam1',?,?)",
                       (cls.at + 6, str(snapshot)))

    @classmethod
    def run_command(cls, *args, **kwargs):
        return subprocess.run([COMMAND, *args], env=cls.env, check=True,
                              capture_output=True, text=True, **kwargs)

    def setUp(self):
        self.seen = self.frigate.connections

    def assertNoConnection(self, what):
        time.sleep(0.2)
        self.assertEqual(self.frigate.connections, self.seen, what)

    def test_wall_without_frigate_url(self):
        for settings in ({}, {"frigate_url": ""}, {"frigate_url": "  "},
                         {"frigate_url": None}):
            src = display.Sources(settings)
            self.assertEqual(src.api, "")
            wall = display.Wall(src)
            self.addCleanup(wall.pool.shutdown)
            for _ in range(20):
                wall.tick()
                time.sleep(0.05)
            self.assertEqual(wall.frigate, {})
            self.assertIn("cam1", wall.names)
            self.assertFalse([key for key in wall.errors if "Frigate" in str(key)])
            # Every path that used to build a Frigate request.
            event = ("cam1", self.at + 5, "person")
            self.assertEqual(src.frigate_cameras(), {})
            self.assertEqual(src.objects(), [])
            self.assertEqual(src.objects(True), [])
            self.assertEqual(src.recordings("cam1", 0), [])
            self.assertEqual(src.motion("cam1"), [])
            self.assertEqual(src.history("cam1", "Frigate"), [])
            self.assertTrue(src.history("cam1", "Kilix"))
            self.assertIsNotNone(src.thumbnail(event, False))
            try:
                src.snapshot("cam1", True)
            except (OSError, ValueError, subprocess.SubprocessError):
                pass   # no live frame here; what matters is where it looked
            with self.assertRaises(FileNotFoundError):
                src.frigate("/api/stats")
            # Exporting an event the wall did not list as its own.
            item = export_media.media_item(src, "cam1", ("event", event), set())
            self.assertEqual(item[0], "Kilix")
            out = ROOT / "export.mkv"
            export_media.copy_media(item, out, src)
            self.assertGreater(out.stat().st_size, 0)
            with self.assertRaises(FileNotFoundError):
                export_media.copy_media(("Frigate", "http://192.0.2.1/clip.mp4", ".mp4"),
                                        ROOT / "frigate.mp4", src)
            self.assertNoConnection(settings)

    def test_web_and_export_without_frigate(self):
        token = self.run_command("web", "token", "add", "check").stdout.strip()
        web = subprocess.Popen([COMMAND, "web", "--port", "0"], env=self.env,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.addCleanup(web.wait)
        self.addCleanup(web.terminate)
        self.addCleanup(web.stdout.close)
        port = int(web.stdout.readline().rsplit(b":", 1)[1])
        for path in ("/api/v1/cameras", "/api/v1/events", "/api/v1/events/1",
                     "/api/v1/events/1/snapshot.jpg", "/api/v1/events/1/clip.mp4",
                     "/api/v1/findings"):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
            conn.request("GET", path, headers={"Authorization": f"Bearer {token}"})
            response = conn.getresponse()
            response.read()
            conn.close()
            self.assertEqual(response.status, 200, path)
        out = ROOT / "range.mp4"
        self.run_command("export", "cam1", "--from", str(self.at + 2), "--until",
                         str(self.at + 12), "-o", str(out), "--speed", "2")
        self.assertGreater(out.stat().st_size, 0)
        self.assertNoConnection("web and export")

    def test_configured_frigate_is_reached(self):
        """The control: the same listener does see a configured Frigate."""
        before = self.frigate.connections
        src = display.Sources({"frigate_url": f"http://127.0.0.1:{self.frigate.port}"})
        with self.assertRaises(Exception):
            src.frigate_cameras()
        time.sleep(0.2)
        self.assertGreater(self.frigate.connections, before)


if __name__ == "__main__":
    unittest.main(verbosity=1)

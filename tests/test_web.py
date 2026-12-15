"""Browser API exercised through the built CLI, with synthetic local media."""
import ctypes as c
import datetime
import http.client
import json
import os
import secrets
import ssl
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from urllib.parse import urlencode

from PIL import Image

BINARY = Path(sys.argv.pop(1)).resolve()
sys.path.insert(0, str(Path(__file__).resolve().parent))


class WebTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.scratch.cleanup)
        cls.root = Path(cls.scratch.name)
        cls.env = dict(os.environ, HOME=str(cls.root), KILIX_NVR_HOME=str(cls.root/"archive"),
                       KILIX_RTSP_HOME=str(cls.root/"sources"), XDG_CONFIG_HOME=str(cls.root/"config"))
        cls.store = Path(cls.env["KILIX_NVR_HOME"])
        cls.password = secrets.token_urlsafe()
        cli = [BINARY, "web", "user", "operator"]
        subprocess.run(cli, input=(cls.password+"\n")*2, text=True, env=cls.env,
                       capture_output=True, check=True)
        subprocess.run([BINARY, "events"], env=cls.env, check=True, capture_output=True)
        cls.camera = "cam-" + secrets.token_hex(6)
        cls.at = int(time.time()) - 3600
        snapshots = cls.store/"snapshots"
        snapshots.mkdir()
        photo = snapshots/"sample.png"
        Image.new("RGB", (64,48), "blue").save(photo)
        with closing(sqlite3.connect(cls.store/"state/events.db")) as db, db:
            db.execute("INSERT INTO event(id,camera,started,ended) VALUES(1,?,?,?)",
                       (cls.camera, cls.at, cls.at+4))
            db.execute("""INSERT INTO detection(event,at,label,score,x,y,w,h,zone)
                VALUES(1,?,'car',0.9,1,1,8,8,'yard')""", (cls.at,))
            db.execute("INSERT INTO snapshot(event,camera,at,path) VALUES(1,?,?,?)",
                       (cls.camera, cls.at, str(photo)))
            db.execute("INSERT INTO finding(camera,detector,at,label,score) VALUES(?,'custom',?,'bird',1)",
                       (cls.camera, cls.at))
            # Review state: the store decides alert or detection from the
            # camera's own lists, and hides what detection_labels excludes.
            for ident, label, zone, extra in [
                    (2, "dog", "", {}),
                    (3, "person", "", {}),
                    (4, "dog", "yard", {"alert_labels": "dog"}),
                    (5, "cat", "", {"detection_labels": "dog", "review_visible": 0}),
                    (6, "dog", "", {})]:
                columns = ",".join(["id", "camera", "started", "ended", *extra])
                db.execute(f"INSERT INTO event({columns}) VALUES({','.join('?' * (4 + len(extra)))})",
                           (ident, cls.camera, cls.at + ident, cls.at + ident + 2, *extra.values()))
                db.execute("""INSERT INTO detection(event,at,label,score,x,y,w,h,zone)
                    VALUES(?,?,?,0.9,1,1,8,8,?)""", (ident, cls.at + ident, label, zone))
        # A mark the browser kept before the store held review state.
        with closing(sqlite3.connect(cls.store/"state/web.db")) as db, db:
            db.execute("INSERT INTO reviewed VALUES('event',6,?,?)", (cls.camera, cls.at + 6))
        folder = cls.store/"segments"/cls.camera
        folder.mkdir(parents=True)
        for delta, color in [(0, "red"), (2, "blue")]:
            name = datetime.datetime.fromtimestamp(cls.at+delta).strftime("%Y-%m-%d_%H.%M.%S.mkv")
            subprocess.run(["ffmpeg","-loglevel","error","-f","lavfi","-i",
                            "color="+color+":s=64x48:d=2:r=10","-c:v","libx264",folder/name], check=True)
        cls.proc = subprocess.Popen([BINARY,"web","--port","0","--required-zone","yard"],
                                    env=cls.env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        cls.addClassCleanup(cls.proc.stdout.close)
        cls.addClassCleanup(cls.proc.wait)
        cls.addClassCleanup(cls.proc.terminate)
        cls.port = int(cls.proc.stdout.readline().rsplit(b":", 1)[1])

    def request(self, path, post=None, auth=True, header=True):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        headers = {"Cookie":self.cookie} if auth else {}
        if header:
            headers["X-Kilix-Request"] = "1"
        conn.request("GET" if post is None else "POST", path,
                     json.dumps(post) if post is not None else None, headers)
        result = conn.getresponse()
        body = result.read()
        conn.close()
        return result, body

    def setUp(self):
        self.sign_in()

    def sign_in(self):
        res, _ = self.request("/api/login", {"name":"operator","password":self.password}, auth=False)
        self.assertEqual(res.status, 200)
        self.cookie = res.getheader("Set-Cookie").split(";")[0]
        self.assertIn("HttpOnly", res.getheader("Set-Cookie"))
        self.assertIn("SameSite=Strict", res.getheader("Set-Cookie"))

    def test_auth(self):
        for path in ["cameras","review","live","frame","export","play","recordings","thumbnail"]:
            self.assertEqual(self.request("/api/"+path, auth=False)[0].status, 401)
        self.assertEqual(self.request("/api/login", {"name":"operator","password":""}, auth=False)[0].status, 401)
        self.assertEqual(self.request("/api/logout", {}, header=False)[0].status, 403)
        self.assertEqual(self.request("/api/logout", {})[0].status, 200)
        self.assertEqual(self.request("/api/cameras")[0].status, 401)
        db = self.store/"state/web.db"
        self.assertEqual(db.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(self.password.encode(), db.read_bytes())
        self.sign_in()
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("UPDATE session SET expires=0")
        self.assertEqual(self.request("/api/cameras")[0].status, 401)
        self.sign_in()
        subprocess.run([BINARY, "web", "user", "operator"], input=(self.password+"\n")*2,
                       text=True, env=self.env, check=True, capture_output=True)
        self.assertEqual(self.request("/api/cameras")[0].status, 401)

    def test_review_and_media(self):
        self.assertEqual(json.loads(self.request("/api/cameras")[1]), [self.camera])
        date = datetime.date.fromtimestamp(self.at).isoformat()
        q = urlencode(dict(camera=self.camera,label="car",zone="yard",date=date))
        path = "/api/review?" + q
        item, = json.loads(self.request(path)[1])["items"]
        self.assertEqual(item["kind"], "alert")
        self.assertFalse(item["reviewed"])
        args = {k:str(item[k]) for k in ("at","id","kind","camera")}
        self.assertEqual(self.request("/api/reviewed", args)[0].status, 200)
        self.assertTrue(json.loads(self.request(path)[1])["items"][0]["reviewed"])
        self.assertFalse(json.loads(self.request(path+"&kind=detection")[1])["items"])
        finding, = json.loads(self.request("/api/review?kind=finding")[1])["items"]
        self.assertEqual(finding["detector"], "custom")
        for item in (item, finding):
            path = "/api/thumbnail?" + urlencode(dict(kind=item["kind"],id=item["id"]))
            self.assertTrue(self.request(path)[1].startswith(b"\xff\xd8"))
        self.assertEqual(self.request("/api/frame?camera=..")[0].status, 404)

    def test_review_state(self):
        def items(**filters):
            data = json.loads(self.request("/api/review?" + urlencode(filters))[1])
            return {r["id"]: r for r in data["items"] if r["kind"] != "finding"}
        def stored(ident):
            with closing(sqlite3.connect(self.store/"state/events.db")) as db, db:
                return db.execute("SELECT reviewed FROM event WHERE id=?", (ident,)).fetchone()[0]
        seen = items(camera=self.camera)
        self.assertNotIn(5, seen)                     # excluded by detection_labels
        self.assertEqual(seen[2]["kind"], "detection")
        self.assertEqual(seen[3]["kind"], "detection")  # person outside --required-zone
        self.assertEqual(seen[4]["kind"], "alert")      # the camera alerts on dogs
        self.assertTrue(seen[6]["reviewed"])            # migrated from web.db
        self.assertGreater(stored(6), 0)
        self.assertFalse(seen[2]["reviewed"])
        # The CLI and the browser share one mark.
        subprocess.run([BINARY, "reviewed", "2"], env=self.env, check=True, capture_output=True)
        self.assertTrue(items(camera=self.camera)[2]["reviewed"])
        args = {k: str(seen[3][k]) for k in ("at", "id", "kind", "camera")}
        self.assertEqual(self.request("/api/reviewed", args)[0].status, 200)
        self.assertGreater(stored(3), 0)
        self.assertNotIn(3, items(camera=self.camera, reviewed="new"))
        self.assertEqual(self.request("/api/reviewed", dict(args, reviewed="0"))[0].status, 200)
        self.assertEqual(stored(3), 0)
        self.assertIn(3, items(camera=self.camera, reviewed="new"))
        self.assertEqual(self.request("/api/reviewed", dict(args, at="1"))[0].status, 404)
        # Mark every new detection on the camera's day; alerts stay new.
        date = datetime.date.fromtimestamp(self.at).isoformat()
        res, body = self.request("/api/reviewed-all",
                                 dict(camera=self.camera, date=date, kind="detection"))
        self.assertEqual(res.status, 200)
        self.assertGreaterEqual(json.loads(body)["marked"], 1)
        self.assertGreater(stored(3), 0)
        self.assertFalse(items(camera=self.camera)[4]["reviewed"])
        self.assertEqual(stored(4), 0)
        self.assertEqual(self.request("/api/reviewed-all", dict(kind="bogus"))[0].status, 400)

    def test_timeline_play_export(self):
        q = urlencode(dict(camera=self.camera,date=datetime.date.fromtimestamp(self.at).isoformat()))
        items = json.loads(self.request("/api/recordings?"+q)[1])
        self.assertIn(self.at, [r["start"] for r in items])
        self.assertEqual(self.request("/api/play?"+q+f"&start={self.at}&source=segment")[0].status, 200)
        path = "/api/export?"+q+f"&start={self.at+1}&end={self.at+3}"
        res, data = self.request(path)
        self.assertEqual(res.status, 200, data[:200])
        self.assertIn("attachment", res.getheader("Content-Disposition"))
        movie = self.root/"export.mp4"
        movie.write_bytes(data)
        frames = subprocess.check_output(["ffmpeg","-loglevel","error","-i",movie,"-vf","scale=1:1",
                                          "-f","rawvideo","-pix_fmt","rgb24","-"])
        self.assertEqual(len(frames), 20*3)
        self.assertGreater(frames[0], 200)
        self.assertGreater(frames[-1], 200)
        # Sped up: four seconds at 2x is two seconds of silent 30 fps video.
        res, data = self.request(path.replace(f"start={self.at+1}&end={self.at+3}",
                                              f"start={self.at}&end={self.at+4}") + "&speed=2")
        self.assertEqual(res.status, 200, data[:200])
        self.assertIn("timelapse-x2.mp4", res.getheader("Content-Disposition"))
        movie.write_bytes(data)
        frames = subprocess.check_output(["ffmpeg","-loglevel","error","-i",movie,"-vf","scale=1:1",
                                          "-f","rawvideo","-pix_fmt","rgb24","-"])
        self.assertAlmostEqual(len(frames) / 3, 60, delta=6)
        self.assertEqual(self.request(path + "&speed=0")[0].status, 400)
        self.assertEqual(self.request("/api/export?"+q+"&start=0&end=10")[0].status, 404)
        self.assertEqual(self.request("/api/export?"+q+"&start=1&end=0")[0].status, 400)

    def test_timeline_seek_uses_the_file_clock_including_preroll(self):
        day = datetime.date.fromtimestamp(self.at) - datetime.timedelta(days=13)
        base = int(datetime.datetime.combine(day, datetime.time(12)).timestamp())
        folder = self.store / "segments" / self.camera
        # Two H.264 rotations, red then blue. Retain just the real worker's
        # output so a surviving source segment cannot hide a bad clock.
        work = self.store / "colors"
        parts = work / "segments" / self.camera
        parts.mkdir(parents=True)
        (work / "clips").mkdir()
        session = "20260101T010203Z-0000aabb"
        index = f"kilix-segments 1 {session}\n"
        for i, delta in enumerate((0, 2)):
            name = datetime.datetime.fromtimestamp(self.at + delta).strftime("%Y-%m-%d_%H.%M.%S.mkv")
            (parts / f"{session}-{i:06d}.mkv").write_bytes((folder / name).read_bytes())
            index += f"done {i} {base + delta}250000000 {base + delta + 2}250000000\n"
        (parts / f".{session}.kseg").write_text(index)
        subprocess.run([BINARY, "--clip-worker", self.camera, "31", str(base + 1), str(base + 5)],
                       env={**self.env, "KILIX_NVR_HOME": str(work)}, check=True)
        clip = work / "clips" / f"{self.camera}-31.mkv"
        with closing(sqlite3.connect(self.store / "state/events.db")) as db:
            with db:
                ident = db.execute("INSERT INTO event(camera,started,ended) VALUES(?,?,?)",
                                   (self.camera, base + 1, base + 5)).lastrowid
                db.execute("INSERT INTO media(event,path,kind) VALUES(?,?,'clip')", (ident, str(clip)))
            try:
                route = "/api/play?" + urlencode(dict(camera=self.camera, source="clip", start=base+1))
                for query, channel in [("", 0), (f"&at={base + 2.25}", 2)]:
                    res, data = self.request(route + query)
                    self.assertEqual(res.status, 200, data[:200])
                    movie = self.root / "color-play.mp4"
                    movie.write_bytes(data)
                    first = subprocess.check_output([
                        "ffmpeg", "-loglevel", "error", "-i", movie, "-frames:v", "1",
                        "-vf", "scale=1:1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"])
                    self.assertGreater(first[channel], 200)
                self.assertEqual(self.request(route + f"&at={base + 4.25}")[0].status, 404)
                self.assertEqual(self.request(route + "&at=nan")[0].status, 400)
            finally:
                with db:
                    db.execute("DELETE FROM media WHERE event=?", (ident,))
                    db.execute("DELETE FROM event WHERE id=?", (ident,))

    def test_partial_playback_uses_the_video_clock(self):
        day = datetime.date.fromtimestamp(self.at) - datetime.timedelta(days=12)
        base = int(datetime.datetime.combine(day, datetime.time(12)).timestamp())
        name = datetime.datetime.fromtimestamp(self.at).strftime("%Y-%m-%d_%H.%M.%S.mkv")
        source = self.store / "segments" / self.camera / name
        clip = self.store / "short.partial.mkv"
        packet = subprocess.check_output([
            "ffprobe", "-v", "error", "-select_streams", "v:0", "-read_intervals", "%+#1",
            "-show_data_hash", "sha256", "-show_entries", "packet=data_hash",
            "-of", "csv=p=0", source], text=True).strip()
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", source, "-c", "copy",
                        "-metadata", f"kilix_anchor={base}.25|{packet}", clip], check=True)
        with closing(sqlite3.connect(self.store / "state/events.db")) as db:
            with db:
                ident = db.execute("INSERT INTO event(camera,started,ended) VALUES(?,?,?)",
                                   (self.camera, base + 1, base + 9)).lastrowid
                db.execute("INSERT INTO media(event,path,kind) VALUES(?,?,'partial')",
                           (ident, str(clip)))
            try:
                q = urlencode(dict(camera=self.camera, date=day.isoformat()))
                rows = json.loads(self.request("/api/recordings?" + q)[1])
                self.assertEqual(rows, [dict(start=base + .25, end=base + 2.25, source="partial")])
                res, data = self.request(f"/api/play?{q}&source=partial&start={base}.25")
                self.assertEqual(res.status, 200, data[:200])
                self.assertIn(b"ftyp", data[:16])
                res, _ = self.request(f"/api/export?{q}&start={base+3}&end={base+8}")
                self.assertEqual(res.status, 404)
            finally:
                with db:
                    db.execute("DELETE FROM media WHERE event=?", (ident,))
                    db.execute("DELETE FROM event WHERE id=?", (ident,))

    def test_recording_bounds_and_interrupted_files(self):
        day = datetime.date.fromtimestamp(self.at) - datetime.timedelta(days=2)
        base = int(datetime.datetime.combine(day, datetime.time(12)).timestamp())
        directory = self.store / "segments" / self.camera
        rows = []
        # The first file has a longer media clock than its indexed span.
        # The two interrupted files have equal start and end times.
        for i, (start, end, frames) in enumerate([
                (0, 2, 30), (5, 5, 0), (10, 10, 1), (15, 17, 0), (20, 22, 0), (30, 32, 20)]):
            session = f"20260101T010203Z-{i:08x}"
            path = directory / f"{session}-000000.mkv"
            if frames:
                subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                                "color=red:s=64x48:r=10", "-frames:v", str(frames),
                                "-c:v", "libx264", path], check=True)
                rows.append((base + start, base + end if end > start else base + start + 0.1))
            else:
                path.write_bytes(b"incomplete recording" * (1000 if start == 20 else 1))
            (directory / f".{session}.kseg").write_text(
                f"kilix-segments 1 {session}\n"
                f"done 0 {base + start}000000000 {base + end}000000000\n")
        q = urlencode(dict(camera=self.camera, date=day.isoformat()))
        items = json.loads(self.request("/api/recordings?" + q)[1])
        # A larger file with an ordinary indexed span is only probed on play.
        self.assertEqual([(r["start"], r["end"]) for r in items],
                         sorted(rows + [(base + 20, base + 22)]))
        for delta in (5, 15, 20):
            res, _ = self.request(f"/api/play?{q}&source=segment&start={base + delta}")
            self.assertEqual(res.status, 404)
        res, _ = self.request(f"/api/play?{q}&source=segment&start={base + 10}")
        self.assertEqual(res.status, 200)
        # An unreadable file must not prevent the other parts from exporting.
        res, data = self.request(f"/api/export?{q}&start={base}&end={base + 32}")
        self.assertEqual(res.status, 200, data[:200])
        movie = self.root / "bounded.mp4"
        movie.write_bytes(data)
        frames = subprocess.check_output(["ffprobe", "-v", "error", "-count_frames",
                                          "-select_streams", "v:0", "-show_entries",
                                          "stream=nb_read_frames", "-of", "csv=p=0", movie])
        self.assertEqual(int(frames), 41)
        res, _ = self.request(f"/api/export?{q}&start={base + 2}&end={base + 10}")
        self.assertEqual(res.status, 404)

    def test_short_recording_without_container_duration(self):
        day = datetime.date.fromtimestamp(self.at) - datetime.timedelta(days=3)
        at = int(datetime.datetime.combine(day, datetime.time(12)).timestamp())
        directory = self.store / "segments" / self.camera
        session = "20260101T010203Z-0000eeee"
        path = directory / f"{session}-000000.mkv"
        # The streaming Matroska muxer does not write a final duration.
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                        "color=black:s=64x48:r=10", "-frames:v", "5", "-c:v", "libx264",
                        "-bf", "0", "-live", "1", path], check=True)
        (directory / f".{session}.kseg").write_text(
            f"kilix-segments 1 {session}\ndone 0 {at}000000000 {at}500000000\n")
        q = urlencode(dict(camera=self.camera, date=day.isoformat()))
        item, = json.loads(self.request("/api/recordings?" + q)[1])
        self.assertEqual((item["start"], item["end"]), (at, at + .5))
        res, data = self.request(f"/api/export?{q}&start={at}&end={at + 1}")
        self.assertEqual(res.status, 200, data[:200])
        movie = self.root / "short.mp4"
        movie.write_bytes(data)
        frames = subprocess.check_output(["ffprobe", "-v", "error", "-count_frames",
                                          "-select_streams", "v:0", "-show_entries",
                                          "stream=nb_read_frames", "-of", "csv=p=0", movie])
        self.assertEqual(int(frames), 5)

    def test_first_video_packet_precedes_reported_start(self):
        day = datetime.date.fromtimestamp(self.at) - datetime.timedelta(days=4)
        at = int(datetime.datetime.combine(day, datetime.time(12)).timestamp())
        directory = self.store / "segments" / self.camera
        session = "20260101T010203Z-0000aaaa"
        path = directory / f"{session}-000000.mkv"
        # With one picture and delayed audio, Matroska can report the audio
        # start as the beginning of the entire file. Seeking to it loses video.
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "color=c=blue:s=64x48:r=10:d=0.1", "-itsoffset", "1.5",
                        "-f", "lavfi", "-i", "sine=sample_rate=8000:duration=0.5",
                        "-c:v", "libx264", "-c:a", "pcm_s16le", "-bf", "0", path], check=True)
        (directory / f".{session}.kseg").write_text(
            f"kilix-segments 1 {session}\ndone 0 {at}000000000 {at}040000000\n")
        q = urlencode(dict(camera=self.camera, date=day.isoformat(), start=at))
        for route in (f"/api/play?{q}&source=segment", f"/api/export?{q}&end={at + 1}"):
            res, data = self.request(route)
            self.assertEqual(res.status, 200, data[:200])
            movie = self.root / "first.mp4"
            movie.write_bytes(data)
            frame = subprocess.check_output(["ffmpeg", "-v", "error", "-i", movie,
                                             "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                                             "-f", "rawvideo", "-"])
            self.assertEqual(len(frame), 3)
            self.assertGreater(frame[2], 200)

    def test_live_ring(self):
        lib = c.CDLL(str(BINARY.parent/"display/frames.so"))
        p = c.c_void_p()
        name = c.create_string_buffer(256)
        # The recorder's own name for the ring, under the server's home.
        saved = os.environ.get("KILIX_NVR_HOME")
        os.environ["KILIX_NVR_HOME"] = self.env["KILIX_NVR_HOME"]
        try:
            self.assertTrue(lib.knvr_run_ring_name(self.camera.encode(), name, 256))
        finally:
            if saved is None:
                os.environ.pop("KILIX_NVR_HOME")
            else:
                os.environ["KILIX_NVR_HOME"] = saved
        lib.krtsp_frame_init_shared.argtypes = [c.POINTER(c.c_void_p),c.c_char_p,c.c_int,c.c_int,c.c_int]
        self.assertTrue(lib.krtsp_frame_init_shared(c.byref(p),name.value,640,360,2))
        self.addCleanup(lib.krtsp_frame_free,p)
        lib.krtsp_frame_back.restype = c.c_void_p
        c.memset(lib.krtsp_frame_back(p),127,640*360*4)
        lib.krtsp_frame_publish(p,None)
        self.assertTrue(self.request("/api/frame?camera="+self.camera)[1].startswith(b"\xff\xd8"))
        conn = http.client.HTTPConnection("127.0.0.1",self.port,timeout=5)
        conn.request("GET","/api/live?camera="+self.camera,headers={"Cookie":self.cookie})
        res = conn.getresponse()
        self.assertEqual(res.readline(), b"--frame\r\n")
        self.assertIn("multipart",res.getheader("Content-Type"))
        res.close()
        conn.close()

    def api(self, path, token=None, cookie=False, method="GET"):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        headers = {"Authorization": "Bearer " + token} if token else {}
        if cookie:
            headers["Cookie"] = self.cookie
        conn.request(method, path, headers=headers)
        result = conn.getresponse()
        body = result.read()
        conn.close()
        return result, body

    def token(self, change, name, check=True):
        return subprocess.run([BINARY, "web", "token", change, name], env=self.env, text=True,
                              capture_output=True, check=check).stdout.strip()

    def test_api(self):
        res, _ = self.api("/api/v1/events")
        self.assertEqual(res.status, 401)
        self.assertIn("Bearer", res.getheader("WWW-Authenticate"))
        token = self.token("add", "home-assistant")
        self.assertGreaterEqual(len(token), 40)
        self.assertNotIn(token.encode(), (self.store/"state/web.db").read_bytes())
        listed = subprocess.run([BINARY, "web", "token", "list"], env=self.env, text=True,
                                capture_output=True, check=True).stdout
        self.assertIn("home-assistant", listed)
        self.assertNotIn(token, listed)
        self.assertEqual(self.api("/api/v1/events", token+"x")[0].status, 401)
        self.assertEqual(self.api("/api/v1/events", method="POST", token=token)[0].status, 405)
        self.assertEqual(self.api("/api/cameras", token)[0].status, 401)

        cameras = json.loads(self.api("/api/v1/cameras", token)[1])
        self.assertEqual(cameras, [dict(name=self.camera,
                                        latest_url=f"/api/v1/cameras/{self.camera}/latest.jpg")])
        # Event 1 alone: the review-state events follow it from at+2.
        only = f"before={self.at+2}"
        listing = json.loads(self.api("/api/v1/events?"+only, token)[1])
        self.assertFalse(listing["more"])
        event, = listing["items"]
        self.assertEqual((event["id"], event["camera"], event["label"], event["kind"],
                          event["zones"], event["start_time"], event["end_time"],
                          event["has_snapshot"]),
                         ("1", self.camera, "car", "object", ["yard"], self.at, self.at+4, True))
        for query, count in [("camera=other", 0), ("label=car", 1), ("label=bus", 0),
                             ("zone=yard", 1), (f"after={self.at+1}", 0),
                             (f"before={self.at+1}", 1), ("limit=1", 1)]:
            if not query.startswith("before="):
                query += "&" + only
            items = json.loads(self.api("/api/v1/events?"+query, token)[1])["items"]
            self.assertEqual(len(items), count, query)
        for query in ("limit=0", "limit=1001", "offset=-1", "after=x"):
            self.assertEqual(self.api("/api/v1/events?"+query, token)[0].status, 400, query)
        # Review state, as the CLI, terminal review and browser set it.
        self.assertEqual((event["reviewed"], event["reviewed_at"]), (False, None))
        for query, count in [("reviewed=false", 1), ("reviewed=true", 0)]:
            items = json.loads(self.api(f"/api/v1/events?{query}&{only}", token)[1])["items"]
            self.assertEqual(len(items), count, query)
        def mark(when):
            with closing(sqlite3.connect(self.store/"state/events.db")) as db, db:
                db.execute("UPDATE event SET reviewed=? WHERE id=1", (when,))
        mark(self.at + 60)
        self.addCleanup(mark, 0)
        for query, count in [("reviewed=true", 1), ("reviewed=1", 1), ("reviewed=FALSE", 0),
                             ("reviewed=0", 0)]:
            items = json.loads(self.api(f"/api/v1/events?{query}&{only}", token)[1])["items"]
            self.assertEqual(len(items), count, query)
            if items:
                self.assertEqual((items[0]["reviewed"], items[0]["reviewed_at"]),
                                 (True, self.at + 60))
        detail = json.loads(self.api("/api/v1/events/1", token)[1])
        self.assertEqual((detail["reviewed"], detail["reviewed_at"]), (True, self.at + 60))
        self.assertEqual(self.api("/api/v1/events?reviewed=maybe", token)[0].status, 400)
        mark(0)
        self.assertEqual(json.loads(self.api("/api/v1/events?"+only, cookie=True)[1])["items"][0]["id"], "1")
        self.assertEqual(len(json.loads(self.api("/api/v1/events", token)[1])["items"]), 6)

        detail = json.loads(self.api("/api/v1/events/1", token)[1])
        self.assertEqual(detail["snapshot_url"], "/api/v1/events/1/snapshot.jpg")
        self.assertEqual(self.api("/api/v1/events/999", token)[0].status, 404)
        self.assertEqual(self.api("/api/v1/events/1/other", token)[0].status, 404)
        res, picture = self.api("/api/v1/events/1/snapshot.jpg", token)
        self.assertEqual(res.getheader("Content-Type"), "image/jpeg")
        out = self.root/"api-snapshot.jpg"
        out.write_bytes(picture)
        with Image.open(out) as image:
            self.assertEqual(image.size, (64, 48))
        finding, = json.loads(self.api("/api/v1/findings?detector=custom", token)[1])["items"]
        self.assertEqual((finding["label"], finding["sub_label"]), ("bird", "custom"))
        self.assertFalse(json.loads(self.api("/api/v1/findings?label=cat", token)[1])["items"])
        res, picture = self.api(finding["snapshot_url"], token)
        self.assertEqual(res.status, 200)
        self.assertTrue(picture.startswith(b"\xff\xd8"))
        res, movie = self.api("/api/v1/events/1/clip.mp4", token)
        self.assertEqual((res.status, res.getheader("Content-Type")), (200, "video/mp4"))
        self.assertIn(b"ftyp", movie[:32])
        self.assertEqual(self.api("/api/v1/cameras/..%2F/latest.jpg", token)[0].status, 404)

        self.token("remove", "home-assistant")
        self.assertEqual(self.api("/api/v1/events", token)[0].status, 401)
        self.assertNotEqual(subprocess.run([BINARY, "web", "token", "remove", "home-assistant"],
                                           env=self.env, capture_output=True).returncode, 0)

    def serve(self, *options):
        proc = subprocess.Popen([BINARY, "web", "--port", "0", *options], env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.terminate)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.stderr.close)
        line = proc.stdout.readline()
        return line, int(line.rsplit(b":", 1)[1])

    def test_listener_choices(self):
        for options, words in [
            (["--bind", "192.0.2.1"], "needs --tls-cert"),
            (["--bind", "localhost"], "IP address"),
            (["--bind", "192.0.2.1", "--api-without-token", "--tls-cert", "c", "--tls-key", "k"],
             "only for a loopback"),
            (["--tls-cert", "c"], "go together"),
        ]:
            run = subprocess.run([BINARY, "web", *options], env=self.env, text=True,
                                 capture_output=True)
            self.assertNotEqual(run.returncode, 0, options)
            self.assertIn(words, run.stderr, options)

        _, port = self.serve("--api-without-token")
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        conn.request("GET", "/api/v1/cameras")
        self.assertEqual(conn.getresponse().status, 200)
        conn.request("GET", "/api/cameras")
        self.assertEqual(conn.getresponse().status, 401)
        conn.close()

        from tls_camera import CA, FIXTURES
        token = self.token("add", "tls-client")
        self.addCleanup(self.token, "remove", "tls-client", False)
        line, port = self.serve("--tls-cert", str(FIXTURES/"good.pem"),
                                "--tls-key", str(FIXTURES/"good.key"))
        self.assertTrue(line.startswith(b"Listening at https://127.0.0.1:"))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cafile=str(CA))
        conn = http.client.HTTPSConnection("localhost", port, timeout=15, context=context)
        conn.request("GET", "/api/v1/cameras", headers={"Authorization": "Bearer "+token})
        self.assertEqual(conn.getresponse().status, 200)
        conn.close()
        plain = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        with self.assertRaises((http.client.HTTPException, OSError)):
            plain.request("GET", "/api/v1/cameras")
            plain.getresponse()
        plain.close()
        login = http.client.HTTPSConnection("localhost", port, timeout=15, context=context)
        login.request("POST", "/api/login", json.dumps({"name": "operator", "password": self.password}),
                      {"X-Kilix-Request": "1"})
        self.assertIn("Secure", login.getresponse().getheader("Set-Cookie"))
        login.close()

    def test_service(self):
        stub = self.root/"systemctl"
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o700)
        env = dict(self.env, PATH=str(self.root)+":"+self.env["PATH"])
        subprocess.run([BINARY,"web","--secure-cookie","--api-without-token","install-service"],
                       env=env,check=True)
        unit = self.root/"config/systemd/user/kilix-nvr-web.service"
        self.assertIn("--secure-cookie",unit.read_text())
        self.assertIn('"--bind" "127.0.0.1"',unit.read_text())
        self.assertIn('"--api-without-token"',unit.read_text())
        self.assertIn(str(self.store),unit.read_text())


if __name__ == "__main__":
    unittest.main()

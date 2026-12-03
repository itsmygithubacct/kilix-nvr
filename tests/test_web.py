"""Browser API exercised through the built CLI, with synthetic local media."""
import ctypes as c
import datetime
import http.client
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import urlencode

from PIL import Image

BINARY = Path(sys.argv.pop(1)).resolve()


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
        with sqlite3.connect(cls.store/"state/events.db") as db:
            db.execute("INSERT INTO event(id,camera,started,ended) VALUES(1,?,?,?)",
                       (cls.camera, cls.at, cls.at+4))
            db.execute("""INSERT INTO detection(event,at,label,score,x,y,w,h,zone)
                VALUES(1,?,'car',0.9,1,1,8,8,'yard')""", (cls.at,))
            db.execute("INSERT INTO snapshot(event,camera,at,path) VALUES(1,?,?,?)",
                       (cls.camera, cls.at, str(photo)))
            db.execute("INSERT INTO finding(camera,detector,at,label,score) VALUES(?,'custom',?,'bird',1)",
                       (cls.camera, cls.at))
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
        with sqlite3.connect(db) as con:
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
        self.assertEqual(self.request("/api/export?"+q+"&start=0&end=10")[0].status, 404)
        self.assertEqual(self.request("/api/export?"+q+"&start=1&end=0")[0].status, 400)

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

    def test_service(self):
        stub = self.root/"systemctl"
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o700)
        env = dict(self.env, PATH=str(self.root)+":"+self.env["PATH"])
        subprocess.run([BINARY,"web","--secure-cookie","install-service"],env=env,check=True)
        unit = self.root/"config/systemd/user/kilix-nvr-web.service"
        self.assertIn("--secure-cookie",unit.read_text())
        self.assertIn(str(self.store),unit.read_text())


if __name__ == "__main__":
    unittest.main()

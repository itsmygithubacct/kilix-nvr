"""Authenticated, local browser interface to the running recorder."""
import argparse
import getpass
import hashlib
import hmac
import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import archive
import web_archive as media
import web_live

ASSETS = Path(__file__).resolve().parent
FILES = {"/": ("web.html", "text/html"), "/web.js": ("web.js", "text/javascript"),
         "/web.css": ("web.css", "text/css")}
LIFETIME = 12 * 3600


def database():
    return sqlite3.connect(archive.ROOT / "state/web.db", timeout=10)


def initialize():
    if not archive.ROOT.is_absolute():
        raise ValueError("KILIX_NVR_HOME must be absolute")
    (archive.ROOT / "state").mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(database()) as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS user(name TEXT PRIMARY KEY,salt BLOB,hash BLOB);
            CREATE TABLE IF NOT EXISTS session(token BLOB PRIMARY KEY,name TEXT,expires INTEGER);
            CREATE TABLE IF NOT EXISTS reviewed(type TEXT,id INTEGER,camera TEXT,at INTEGER,
                PRIMARY KEY(type,id,camera,at));
        """)


def derive(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=1, maxmem=64<<20)


def set_user(name, password):
    if not name.strip() or not password or len(name) > 128 or len(password.encode()) > 1024:
        raise ValueError("Enter a username and password within the size limits")
    salt = secrets.token_bytes(16)
    digest = derive(password, salt)
    with closing(database()) as db, db:
        db.execute("INSERT OR REPLACE INTO user VALUES(?,?,?)", (name, salt, digest))
        db.execute("DELETE FROM session WHERE name=?", (name,))


def token_hash(token):
    return hashlib.sha256(token.encode()).digest()


def login(name, password):
    with closing(database()) as db, db:
        row = db.execute("SELECT salt,hash FROM user WHERE name=?", (name,)).fetchone()
        digest = derive(password, row[0] if row else bytes(16))
        if not row or not hmac.compare_digest(row[1], digest):
            return None
        token = secrets.token_urlsafe(32)
        db.execute("DELETE FROM session WHERE expires<=?", (time.time(),))
        inserted = db.execute("""INSERT INTO session SELECT ?,name,? FROM user
            WHERE name=? AND hash=?""", (token_hash(token), time.time()+LIFETIME, name, digest))
        return token if inserted.rowcount else None


class Server(ThreadingHTTPServer):
    def __init__(self, address, secure=False, zones=()):
        self.inventory_lock = threading.Lock()
        self.inventory = []
        self.inventory_expires = 0
        self.secure = secure
        self.zones = set(zones)
        self.encoders = threading.BoundedSemaphore(2)
        self.logins = threading.BoundedSemaphore(2)
        super().__init__(address, Handler)

    def cameras(self):
        with self.inventory_lock:
            if time.monotonic() >= self.inventory_expires:
                self.inventory = media.cameras()
                self.inventory_expires = time.monotonic() + 5
            return self.inventory


class Handler(BaseHTTPRequestHandler):
    timeout = 15

    def headers_for(self, status, mime, length=None, **headers):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; media-src 'self' blob:; "
                         "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        if length is not None:
            self.send_header("Content-Length", str(length))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()

    def reply(self, data, mime="application/json", status=200, **headers):
        if mime == "application/json":
            data = json.dumps(data).encode()
        self.headers_for(status, mime, len(data), **headers)
        self.wfile.write(data)

    def token(self):
        jar = SimpleCookie()
        jar.load(self.headers.get("Cookie", ""))
        cookie = jar.get("kilix_session")
        return token_hash(cookie.value if cookie else "")

    def signed_in(self):
        with closing(database()) as db:
            return db.execute("SELECT name FROM session WHERE token=? AND expires>?",
                              (self.token(), time.time())).fetchone()

    def cookie(self, value, age):
        return (f"kilix_session={value}; Path=/; Max-Age={age}; HttpOnly; SameSite=Strict"
                + ("; Secure" if self.server.secure else ""))

    def sign_in(self, q):
        if not self.server.logins.acquire(False):
            return self.reply("Login busy", status=429)
        try:
            token = login(q["name"], q["password"])
        finally:
            self.server.logins.release()
        if not token:
            return self.reply("Invalid credentials", status=401)
        return self.reply(True, **{"Set-Cookie": self.cookie(token, LIFETIME)})

    def mark_reviewed(self, q):
        finding = q["kind"] == "finding"
        table, stamp = ("finding", "at") if finding else ("event", "started")
        key = (int(q["id"]), q["camera"], int(q["at"]))
        with media.index() as idx:
            if not idx or not idx.execute(
                    f"SELECT 1 FROM {table} WHERE id=? AND camera=? AND {stamp}=?", key).fetchone():
                raise FileNotFoundError
        with closing(database()) as db, db:
            db.execute("INSERT OR IGNORE INTO reviewed VALUES(?,?,?,?)", (table, *key))
        return self.reply(True)

    def review(self, q):
        rows = media.review(q, self.server.zones)
        with closing(database()) as db:
            for r in rows[:100]:
                key = ("finding" if r["kind"] == "finding" else "event", r["id"], r["camera"], r["at"])
                r["reviewed"] = bool(db.execute("""SELECT 1 FROM reviewed WHERE
                    type=? AND id=? AND camera=? AND at=?""", key).fetchone())
        return self.reply(dict(items=rows[:100], more=len(rows) > 100))

    def live(self, route, camera):
        with web_live.reader(camera) as frame:
            first = frame()
            if route == "/api/frame":
                return self.reply(first, "image/jpeg")
            self.headers_for(200, "multipart/x-mixed-replace; boundary=frame")
            try:
                while self.signed_in():
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                     + str(len(first)).encode() + b"\r\n\r\n" + first + b"\r\n")
                    time.sleep(.25)
                    first = frame()
            except FileNotFoundError:
                pass
            return

    def recording(self, route, camera, q):
        if not self.server.encoders.acquire(False):
            return self.reply("Another export is running. Try again shortly.", status=429)
        try:
            with tempfile.TemporaryDirectory(dir=archive.ROOT / "state") as tmp:
                at = float(q["start"])
                source = q["source"] if route == "/api/play" else ""
                end = at + 1 if route == "/api/play" else float(q["end"])
                output = media.export(camera, at, end, Path(tmp), source)
                disposition = "inline" if route == "/api/play" else 'attachment; filename="recording.mp4"'
                with output.open("rb") as f:
                    self.headers_for(200, "video/mp4", output.stat().st_size,
                                     **{"Content-Disposition": disposition})
                    shutil.copyfileobj(f, self.wfile)
                return
        finally:
            self.server.encoders.release()

    def dispatch(self, post):
        path = urlsplit(self.path)
        q = dict(parse_qsl(path.query, max_num_fields=16))
        route = path.path
        if not post and route in FILES:
            file, mime = FILES[route]
            return self.reply((ASSETS / file).read_bytes(), mime)
        if post:
            if self.headers.get("X-Kilix-Request") != "1":
                return self.reply("Request header required", status=403)
            length = int(self.headers.get("Content-Length", 0))
            if not 0 <= length <= 8192:
                return self.reply("Request too large", status=413)
            q = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(q, dict) or not all(isinstance(v, str) for v in q.values()):
                raise ValueError
            if route == "/api/login":
                return self.sign_in(q)
        if not self.signed_in():
            return self.reply("Sign in required", status=401)
        if post:
            if route == "/api/logout":
                with closing(database()) as db, db:
                    db.execute("DELETE FROM session WHERE token=?", (self.token(),))
                return self.reply(True, **{"Set-Cookie": self.cookie("", 0)})
            if route == "/api/reviewed":
                return self.mark_reviewed(q)
        elif route == "/api/cameras":
            return self.reply(self.server.cameras())
        elif route == "/api/review":
            return self.review(q)
        elif route == "/api/thumbnail":
            return self.reply(media.thumbnail(q["kind"], int(q["id"])), "image/jpeg")
        elif route in ("/api/live", "/api/frame", "/api/recordings", "/api/play", "/api/export"):
            camera = q["camera"]
            if camera not in self.server.cameras():
                raise FileNotFoundError
            if route in ("/api/live", "/api/frame"):
                return self.live(route, camera)
            if route == "/api/recordings":
                start, end = media.day_bounds(q["date"])
                return self.reply([dict(start=at, end=stop, source=kind)
                                   for at, stop, kind, _ in media.recordings(camera, start, end)
                                   if stop > start])
            return self.recording(route, camera, q)
        self.reply("Unknown endpoint", status=404)

    def handle_api(self, post):
        try:
            self.dispatch(post)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except FileNotFoundError:
            self.reply("Media unavailable", status=404)
        except (KeyError, ValueError, OverflowError, CookieError):
            self.reply("Invalid request", status=400)
        except (OSError, sqlite3.Error, subprocess.SubprocessError):
            self.reply("Recorder data unavailable", status=503)

    def do_GET(self):
        self.handle_api(False)

    def do_POST(self):
        self.handle_api(True)


def install(args):
    units = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "systemd/user"
    units.mkdir(parents=True, exist_ok=True)
    def word(value):
        if any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError("Control character in service configuration")
        return '"' + value.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%') + '"'

    command = [os.environ["KILIX_NVR_EXECUTABLE"], "web", "--port", str(args.port)]
    if args.secure_cookie:
        command.append("--secure-cookie")
    for zone in args.required_zone:
        command.extend(["--required-zone", zone])
    unit = units / "kilix-nvr-web.service"
    env = "".join("Environment="+word(k+"="+os.environ[k])+"\n"
                  for k in ("KILIX_NVR_HOME", "KILIX_RTSP_HOME") if k in os.environ)
    unit.write_text("[Unit]\nDescription=Kilix recorder web interface\n[Service]\n" + env +
                    "ExecStart=:"+" ".join(map(word, command))+"\nRestart=on-failure\n"
                    "UMask=0077\n[Install]\nWantedBy=default.target\n")
    for action in (["daemon-reload"], ["enable", unit.name], ["restart", unit.name]):
        subprocess.run(["systemctl", "--user", *action], check=True)


def main():
    p = argparse.ArgumentParser(prog="kilix-nvr web")
    p.add_argument("--port", type=int, default=8971)
    p.add_argument("--secure-cookie", action="store_true", help="HTTPS reverse proxy")
    p.add_argument("--required-zone", action="append", default=[], help="restrict person/car alerts")
    sub = p.add_subparsers(dest="action")
    sub.add_parser("user", help="create user or reset password").add_argument("name")
    sub.add_parser("install-service", help="enable the loopback web user service")
    args = p.parse_args()
    os.umask(0o077)
    initialize()
    if args.action == "user":
        password = getpass.getpass()
        if password != getpass.getpass("Confirm password: "):
            raise ValueError("Passwords differ")
        set_user(args.name, password)
        return
    with closing(database()) as db:
        if not db.execute("SELECT 1 FROM user LIMIT 1").fetchone():
            raise ValueError("Create a local login with kilix-nvr web user NAME")
    if args.action == "install-service":
        return install(args)
    with Server(("127.0.0.1", args.port), args.secure_cookie, args.required_zone) as server:
        print(f"Listening at http://127.0.0.1:{server.server_port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
    except KeyboardInterrupt:
        pass

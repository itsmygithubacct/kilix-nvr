"""Authenticated, local browser interface to the running recorder."""
import argparse
import getpass
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import shutil
import socket
import sqlite3
import ssl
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
import fast_export
import web_api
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
            CREATE TABLE IF NOT EXISTS token(name TEXT PRIMARY KEY,digest BLOB UNIQUE,
                created INTEGER);
        """)


def migrate_marks():
    """Move review marks the browser kept privately into the event store,
    where the CLI, terminal review and camera wall read them too."""
    with closing(database()) as web:
        marks = web.execute("SELECT type,id,camera,at FROM reviewed").fetchall()
        if not marks or not (archive.ROOT / "state/events.db").exists():
            return
        with media.writable() as db:
            for kind, ident, camera, at in marks:
                media.set_reviewed(db, kind, ident, camera, at, True, time.time())
        with web:
            web.execute("DELETE FROM reviewed")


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


def add_token(name):
    """A new API token for `name`, shown once; only its digest is kept."""
    if not name.strip() or len(name) > 128 or any(ord(c) < 32 for c in name):
        raise ValueError("Name the token with up to 128 printable characters")
    token = secrets.token_urlsafe(32)
    with closing(database()) as db, db:
        db.execute("INSERT OR REPLACE INTO token VALUES(?,?,?)",
                   (name, token_hash(token), int(time.time())))
    return token


def remove_token(name):
    with closing(database()) as db, db:
        if not db.execute("DELETE FROM token WHERE name=?", (name,)).rowcount:
            raise ValueError(f"No token named {name}")


def tokens():
    with closing(database()) as db:
        return db.execute("SELECT name,created FROM token ORDER BY name").fetchall()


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


def loopback(host):
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        raise ValueError("--bind takes an IP address") from None


class Server(ThreadingHTTPServer):
    def __init__(self, address, secure=False, zones=(), tls=None, open_api=False):
        self.inventory_lock = threading.Lock()
        self.inventory = []
        self.inventory_expires = 0
        self.secure = secure or tls is not None
        self.zones = set(zones)
        self.encoders = threading.BoundedSemaphore(2)
        self.logins = threading.BoundedSemaphore(2)
        self.open_api = open_api
        self.address_family = socket.AF_INET6 if ":" in address[0] else socket.AF_INET
        super().__init__(address, Handler)
        if tls is not None:
            # The handshake runs in the request's thread, under its timeout,
            # so a client that never finishes it cannot hold up accept().
            self.socket = tls.wrap_socket(self.socket, server_side=True,
                                          do_handshake_on_connect=False)

    def handle_error(self, request, client_address):
        # A client that drops or fails the TLS handshake is not a server fault.
        if not isinstance(sys.exc_info()[1], (ssl.SSLError, ConnectionError, TimeoutError)):
            super().handle_error(request, client_address)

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

    def api_client(self):
        """A bearer token, a browser session or, when the operator chose
        it, any client of a loopback listener."""
        if self.server.open_api:
            return True
        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        if scheme.lower() == "bearer" and token.strip():
            with closing(database()) as db:
                return db.execute("SELECT 1 FROM token WHERE digest=?",
                                  (token_hash(token.strip()),)).fetchone() is not None
        return self.signed_in() is not None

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
        reviewed = q.get("reviewed", "1")
        if reviewed not in ("0", "1"):
            raise ValueError
        with media.writable() as db:
            if not media.set_reviewed(db, q["kind"], int(q["id"]), q["camera"], int(q["at"]),
                                      reviewed == "1", time.time()):
                raise FileNotFoundError
        return self.reply(True)

    def mark_all_reviewed(self, q):
        """Every new item the same filters would list."""
        rows = media.review(dict(q, reviewed="new", offset="0"), self.server.zones, limit=None)
        now = time.time()
        with media.writable() as db:
            marked = sum(media.set_reviewed(db, r["kind"], r["id"], r["camera"], r["at"], True, now)
                         for r in rows)
        return self.reply(dict(marked=marked))

    def review(self, q):
        rows = media.review(q, self.server.zones)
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
        at = float(q["start"])
        source = q["source"] if route == "/api/play" else ""
        end = at + 1 if route == "/api/play" else float(q["end"])
        speed = 1.0 if route == "/api/play" else float(q.get("speed", "1"))
        name = "recording.mp4" if speed == 1 else f"timelapse-x{speed:g}.mp4"
        disposition = "inline" if route == "/api/play" else f'attachment; filename="{name}"'
        moment = float(q["at"]) if route == "/api/play" and "at" in q else None
        return self.send_export(camera, at, end, source, disposition, speed, moment)

    def send_export(self, camera, at, end, source, disposition, speed=1.0, moment=None):
        if not self.server.encoders.acquire(False):
            return self.reply("Another export is running. Try again shortly.", status=429)
        try:
            with tempfile.TemporaryDirectory(dir=archive.ROOT / "state") as tmp:
                if speed == 1:
                    output = media.export(camera, at, end, Path(tmp), source, moment)
                else:
                    output = Path(tmp) / "timelapse.mp4"
                    fast_export.render(camera, at, end, speed, output)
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
        if route.startswith("/api/v1/"):
            if post:
                return self.reply("The API is read-only", status=405, Allow="GET")
            if not self.api_client():
                return self.reply("Token required", status=401,
                                  **{"WWW-Authenticate": 'Bearer realm="kilix-nvr"'})
            return web_api.dispatch(self, route, q)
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
            if route == "/api/reviewed-all":
                return self.mark_all_reviewed(q)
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
        except (BrokenPipeError, ConnectionResetError, TimeoutError, ssl.SSLError):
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

    command = [os.environ["KILIX_NVR_EXECUTABLE"], "web", "--port", str(args.port),
               "--bind", args.bind]
    if args.secure_cookie:
        command.append("--secure-cookie")
    if args.tls_cert:
        command += ["--tls-cert", str(Path(args.tls_cert).resolve()),
                    "--tls-key", str(Path(args.tls_key).resolve())]
    if args.api_without_token:
        command.append("--api-without-token")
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
    p.add_argument("--bind", default="127.0.0.1", help="listen address (default 127.0.0.1)")
    p.add_argument("--tls-cert", help="serve HTTPS with this certificate chain")
    p.add_argument("--tls-key", help="private key for --tls-cert")
    p.add_argument("--api-without-token", action="store_true",
                   help="let loopback clients read /api/v1/ without a token")
    sub = p.add_subparsers(dest="action")
    sub.add_parser("user", help="create user or reset password").add_argument("name")
    token = sub.add_parser("token", help="manage read-only API tokens")
    token.add_argument("change", choices=["add", "remove", "list"])
    token.add_argument("name", nargs="?")
    sub.add_parser("install-service", help="enable the web user service")
    args = p.parse_args()
    os.umask(0o077)
    initialize()
    if args.action == "user":
        password = getpass.getpass()
        if password != getpass.getpass("Confirm password: "):
            raise ValueError("Passwords differ")
        set_user(args.name, password)
        return
    if args.action == "token":
        if args.change == "list":
            for name, created in tokens():
                print(f"{name}\t{time.strftime('%Y-%m-%d %H:%M', time.localtime(created))}")
            return
        if not args.name:
            raise ValueError(f"kilix-nvr web token {args.change} NAME")
        if args.change == "add":
            print(add_token(args.name))
        else:
            remove_token(args.name)
        return
    with closing(database()) as db:
        if not db.execute("SELECT 1 FROM user UNION ALL SELECT 1 FROM token LIMIT 1").fetchone():
            raise ValueError("Create a local login with kilix-nvr web user NAME "
                             "or an API token with kilix-nvr web token add NAME")
    if bool(args.tls_cert) != bool(args.tls_key):
        raise ValueError("--tls-cert and --tls-key go together")
    local = loopback(args.bind)
    if not local and not args.tls_cert:
        raise ValueError("Listening beyond loopback needs --tls-cert and --tls-key")
    if args.api_without_token and not local:
        raise ValueError("--api-without-token is only for a loopback --bind")
    tls = None
    if args.tls_cert:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(args.tls_cert, args.tls_key)
    if args.action == "install-service":
        return install(args)
    migrate_marks()
    with Server((args.bind, args.port), args.secure_cookie, args.required_zone, tls,
                args.api_without_token) as server:
        host = f"[{args.bind}]" if ":" in args.bind else args.bind
        print(f"Listening at {'https' if tls else 'http'}://{host}:{server.server_port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
    except KeyboardInterrupt:
        pass

"""A local TLS "camera" for certificate tests.

It answers each RTSP request with 404 and counts what reaches it: the
property under test is that nothing - no request, no credential - reaches
a server whose certificate fails the configured check.  The certificates
are kilix-rtsp's synthetic fixtures: a test CA, a server certificate it
signed for localhost and 127.0.0.1 ("good"), one it signed for another
name ("wronghost") and a self-signed one ("self").
"""
import atexit
import hashlib
import os
from pathlib import Path
import socket
import shutil
import ssl
import subprocess
import tempfile
import threading

def _fixtures():
    """Synthetic certificates, generated per test run and never committed."""
    given = os.environ.get("KRTSP_TLS_FIXTURES")
    if given:
        return Path(given)
    folder = Path(tempfile.mkdtemp(prefix="knvr-tls-"))
    atexit.register(shutil.rmtree, folder, True)
    script = (Path(__file__).resolve().parent.parent
              / "third_party/kilix-rtsp/tests/tls/make-fixtures.sh")
    subprocess.run(["sh", str(script), str(folder)], check=True,
                   stdout=subprocess.DEVNULL)
    return folder


FIXTURES = _fixtures()
CA = FIXTURES / "ca.pem"


def fingerprint(stem):
    der = ssl.PEM_cert_to_DER_cert((FIXTURES / f"{stem}.pem").read_text())
    return "sha256:" + ":".join("%02X" % b for b in hashlib.sha256(der).digest())


class TlsCamera:
    def __init__(self, stem):
        self.stem = stem
        self.lock = threading.Lock()
        self.handshakes = 0
        self.requests = []
        self.application_bytes = 0
        self.listener = socket.socket()
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(8)
        self.listener.settimeout(0.05)
        self.port = self.listener.getsockname()[1]
        self.stopping = False
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def url(self, host="localhost", credentials="cam1:fixture-secret@"):
        return f"rtsps://{credentials}{host}:{self.port}/stream"

    def serve(self):
        while not self.stopping:
            try:
                raw, _ = self.listener.accept()
            except OSError:
                continue
            raw.settimeout(5)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(FIXTURES / f"{self.stem}.pem",
                                    FIXTURES / f"{self.stem}.key")
            try:
                tls = context.wrap_socket(raw, server_side=True)
            except (ssl.SSLError, OSError):
                raw.close()
                continue
            with self.lock:
                self.handshakes += 1
            threading.Thread(target=self.answer, args=(tls,), daemon=True).start()

    def answer(self, tls):
        buffer = b""
        try:
            while True:
                data = tls.recv(4096)
                if not data:
                    return
                with self.lock:
                    self.application_bytes += len(data)
                buffer += data
                while b"\r\n\r\n" in buffer:
                    request, _, buffer = buffer.partition(b"\r\n\r\n")
                    lines = request.decode(errors="replace").split("\r\n")
                    cseq = next((line.split(":", 1)[1].strip() for line in lines
                                 if line.lower().startswith("cseq:")), "0")
                    with self.lock:
                        self.requests.append(lines[0])
                    tls.sendall(f"RTSP/1.0 404 Not Found\r\nCSeq: {cseq}\r\n\r\n".encode())
        except (OSError, ssl.SSLError):
            return
        finally:
            tls.close()

    def close(self):
        self.stopping = True
        self.thread.join(timeout=5)
        self.listener.close()


FAKE_FFMPEG = r'''#!/usr/bin/env python3
"""ffmpeg stand-in: one RTSP OPTIONS to a plain rtsp:// input, then output."""
import os, re, socket, sys, time
from urllib.parse import urlsplit
args = sys.argv[1:]
if "-version" in args:
    print("libavformat 61.0.0")
    sys.exit()
if "-h" in args:
    print("Segment muxer AVOptions:\n  -strftime  <boolean>\n  -strftime_mkdir  <boolean>")
    sys.exit()
if "-i" not in args:
    sys.exit()
source = args[args.index("-i") + 1]
if source in ("/dev/stdin", "pipe:0"):
    match = re.search(r"^file '(.*)'$", sys.stdin.read(), re.M)
    source = match.group(1).replace("'\\''", "'") if match else ""
whitelist = args[args.index("-protocol_whitelist") + 1] if "-protocol_whitelist" in args else "-"
role = ("audio" if "s16le" in args else "decode" if "rawvideo" in args
        else "snapshot" if "image2pipe" in args else "record")
with open(os.environ["TLS_FFMPEG_LOG"], "a") as log:
    if not source.startswith("rtsp://"):
        log.write(f"{role} input {source.split(':')[0]} {whitelist}\n")
        sys.exit(1)
    parts = urlsplit(source)
    try:
        with socket.create_connection((parts.hostname, parts.port), timeout=5) as s:
            s.sendall(f"OPTIONS {source} RTSP/1.0\r\nCSeq: 1\r\n\r\n".encode())
            reply = s.recv(4096).decode(errors="replace").split("\r\n")[0]
    except OSError as exc:
        reply = f"error {exc}"
    log.write(f"{role} {reply} {whitelist}\n")
if role == "decode":
    size = re.search(r"scale=(\d+):(\d+)", " ".join(args))
    frame = bytes(int(size[1]) * int(size[2]) * 4) if size else bytes(640 * 360 * 4)
    for _ in range(100):
        sys.stdout.buffer.write(frame)
        sys.stdout.buffer.flush()
        time.sleep(0.05)
elif role == "audio":
    for _ in range(100):
        sys.stdout.buffer.write(bytes(3200))
        sys.stdout.buffer.flush()
        time.sleep(0.1)
elif role == "record":
    time.sleep(5)
'''

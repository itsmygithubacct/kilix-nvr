"""Recorder-owned RTSP fan-out and activity mosaic."""
import asyncio
import base64
from contextlib import contextmanager
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import secrets
import select
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

from camera_config import Problem, read_private


def settings(path):
    if path == "-":
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            return {"port": probe.getsockname()[1]}
    cfg = json.loads(read_private(Path(path)))
    if not isinstance(cfg, dict) or cfg.keys() - {"address", "port", "user", "password", "birdseye"}:
        raise Problem("Unknown relay setting.")
    if type(cfg.get("birdseye", False)) is not bool:
        raise Problem("birdseye must be true or false.")
    port = cfg.get("port", 8554)
    if type(port) is not int or not 1 <= port <= 65535:
        raise Problem("Invalid relay port.")
    for key in ("user", "password"):
        if key in cfg and (not isinstance(cfg[key], str) or not cfg[key] or
                           not cfg[key].isprintable() or cfg[key].startswith(("sha256:", "argon2:"))):
            raise Problem("Invalid relay credentials.")
    if ("user" in cfg) != ("password" in cfg) or cfg.get("user") == "any":
        raise Problem("Set both relay credentials and use a named reader.")
    return cfg


def endpoint(ip, port):
    return f"[{ip}]:{port}" if ip.version == 6 else f"{ip}:{port}"


def configuration(cfg, streams, public):
    address = cfg.get("address", "127.0.0.1")
    if not isinstance(address, str):
        raise Problem("Relay address must be an IP address.")
    bind = ipaddress.ip_address(address)
    local = bind
    if bind.is_unspecified:
        local = ipaddress.ip_address("::1" if bind.version == 6 else "127.0.0.1")
    port = cfg.get("port", 8554)
    server = endpoint(local, port)
    # An alias such as 127.0.0.2 can receive local clients from 127.0.0.1.
    # Ask the kernel which source address it selects without sending a packet.
    family = socket.AF_INET6 if bind.version == 6 else socket.AF_INET
    with socket.socket(family, socket.SOCK_DGRAM) as route:
        route.connect((str(local), port))
        client_ip = route.getsockname()[0]
    login = secrets.token_hex(12)
    password = secrets.token_hex(24)
    base = f"rtsp://{login}:{password}@{server}"
    readers = [{"user": login, "pass": password, "ips": [client_ip],
                "permissions": [{"action": "read"}]}]
    if public:
        readers.append({"user": cfg.get("user", "any"), "pass": cfg.get("password", ""),
                        "permissions": [{"action": "read"}]})
    paths = {}
    canonical = {}
    for path, url in streams:
        if not re.fullmatch(r"[A-Za-z0-9_-]+(?:/sub)?", path):
            raise Problem("Unsupported RTSP path name.")
        # Aliases pull locally, including main/sub configured with the same URL.
        # MediaMTX assigns special meaning to these literal config keys.
        key = f"~^{path}$" if path in {"all", "all_others"} else path
        # A "#option=value" suffix is for RTSP clients that read one; it is
        # never sent to the camera, and MediaMTX rejects it as a source.
        paths[key] = {"source": f"{base}/{canonical[url]}" if url in canonical
                      else url.split("#", 1)[0],
                       "sourceOnDemand": True, "rtspTransport": "tcp"}
        canonical.setdefault(url, path)
    bird = cfg.get("birdseye", False)
    if bird:
        if "birdseye" in paths:
            raise Problem("The birdseye path is already used by a camera.")
        paths["birdseye"] = {"source": "publisher", "overridePublisher": False}
        readers.append({"user": "any", "ips": [client_ip],
                        "permissions": [{"action": "publish", "path": "birdseye"}]})
    conf = {"rtspAddress": endpoint(bind, port), "rtspTransports": ["tcp"],
            "rtmp": False, "hls": False, "webrtc": False, "srt": False,
            "api": False, "metrics": False, "pprof": False, "playback": False,
            "authInternalUsers": readers, "paths": paths}
    return conf, base, f"rtsp://{server}/birdseye" if bird else None


def stop(child):
    if child.poll() is None:
        child.terminate()
    try:
        child.wait(2)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()


@contextmanager
def serve(conf):
    # Pass camera credentials in an anonymous file. A killed recorder cannot
    # leave a server configuration containing its camera inventory on disk.
    with os.fdopen(os.memfd_create("relay.yml"), "w") as config:
        json.dump(conf, config)
        config.flush()
        fd = config.fileno()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("MTX_", "RTSP_"))}
        try:
            child = subprocess.Popen(["mediamtx", f"/proc/self/fd/{fd}"], pass_fds=(fd,),
                                     stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, env=env)
        except FileNotFoundError:
            raise Problem("Install mediamtx on the recorder's PATH.") from None
    ready = threading.Event()
    listening = False

    def drain():
        nonlocal listening
        # Source diagnostics can include private URLs. Keep only readiness.
        for line in child.stdout:
            if b"[RTSP] listener opened" in line:
                listening = True
                ready.set()
        ready.set()

    thread = threading.Thread(target=drain, daemon=True)
    thread.start()
    try:
        if not ready.wait(5) or not listening or child.poll() is not None:
            raise Problem("MediaMTX could not open the configured listener.")
        yield child
    finally:
        stop(child)
        thread.join()
        child.stdout.close()


def composite(tiles, now):
    from PIL import Image
    images = [image for key, (at, image) in sorted(tiles.items()) if now - at < 1]
    canvas = Image.new("RGB", (640, 360))
    if images:
        cols = math.ceil(math.sqrt(len(images)))
        rows = math.ceil(len(images) / cols)
        w, h = 640 // cols, 360 // cols
        for i, image in enumerate(images):
            row, col = divmod(i, cols)
            in_row = min(cols, len(images) - row * cols)
            x = (640 - in_row * w) // 2 + col * w
            y = (360 - rows * h) // 2 + row * h
            canvas.paste(image.resize((w, h)), (x, y))
    return canvas.tobytes()


def start_encoder(bird):
    encoder = subprocess.Popen(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "rawvideo",
         "-pix_fmt", "rgb24", "-s", "640x360", "-r", "5", "-i", "pipe:0",
         "-threads", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
         "-tune", "zerolatency", "-g", "5", "-f", "rtsp", "-rtsp_transport", "tcp", bird],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    os.set_blocking(encoder.stdin.fileno(), False)
    return encoder


def forward(channel, child, bird):
    if bird:
        from PIL import Image
    encoder = None
    tiles = {}
    pending = memoryview(b"")
    due = 0
    try:
        while child.poll() is None:
            now = time.monotonic()
            if bird and encoder is None and now >= due:
                encoder = start_encoder(bird)
            if encoder and encoder.poll() is not None:
                print("kilix-nvr: Birdseye encoder exited; retrying in 5 seconds", file=sys.stderr)
                encoder.stdin.close()
                encoder = None
                pending = memoryview(b"")
                due = now + 5
            if encoder and now >= due and not pending:
                pending = memoryview(composite(tiles, now))
                due = now + 0.2
            timeout = max(0, due - now) if encoder and not pending else 1
            readers, writers, _ = select.select([channel], [encoder.stdin] if pending else [],
                                                 [], timeout)
            if readers:
                packet = channel.recv(128 * 1024)
                if not packet:
                    return
                name, rgb = packet.split(b"\0", 1)
                tiles[name] = (time.monotonic(), Image.frombytes("RGB", (256, 144), rgb))
            if writers:
                try:
                    pending = pending[os.write(encoder.stdin.fileno(), pending):]
                except BrokenPipeError:
                    stop(encoder)
        raise Problem("MediaMTX exited.")
    finally:
        if encoder:
            encoder.stdin.close()
            stop(encoder)


async def source_readiness(base, streams):
    """DESCRIBE each distinct source through its local, on-demand path."""
    server = urlsplit(base)
    auth = base64.b64encode(f"{server.username}:{server.password}".encode()).decode()

    async def describe(path):
        reader, writer = await asyncio.open_connection(server.hostname, server.port)
        try:
            address = server.netloc.rsplit("@", 1)[1]
            writer.write(f"DESCRIBE rtsp://{address}/{path} RTSP/1.0\r\nCSeq: 1\r\n"
                         f"Authorization: Basic {auth}\r\nAccept: application/sdp\r\n\r\n".encode())
            await writer.drain()
            return (await reader.readline()).startswith(b"RTSP/1.0 200 ")
        finally:
            writer.close()

    async def ready(path):
        try:
            return await asyncio.wait_for(describe(path), timeout=5)
        except (OSError, asyncio.TimeoutError):
            return False

    sources = {}
    for path, url in streams:
        sources.setdefault(url, path)
    results = dict(zip(sources, await asyncio.gather(*(ready(p) for p in sources.values()))))
    cameras = {}
    for path, url in streams:
        camera = path.split("/", 1)[0]
        cameras[camera] = cameras.get(camera, True) and results[url]
    return cameras


def main(path):
    with socket.socket(fileno=0) as channel:
        streams = []
        while True:
            packet = channel.recv(4096)
            if not packet:
                return
            if packet == b".":
                break
            streams.append(packet.decode().split("\n", 1))
        conf, base, bird = configuration(settings(path), streams, path != "-")
        with serve(conf) as child:
            channel.sendall((("1" if bird else "0") + base).encode())
            for ready in asyncio.run(source_readiness(base, streams)).values():
                channel.sendall(b"1" if ready else b"0")
            forward(channel, child, bird)


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Problem as exc:
        sys.exit(f"kilix-nvr: {exc}")
    except (ValueError, TypeError, OSError, ImportError, IndexError) as exc:
        # Parser and OS exceptions may include camera credentials.
        sys.exit(f"kilix-nvr: relay setup or stream failed ({type(exc).__name__})")

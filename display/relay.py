"""Recorder-owned RTSP fan-out and activity mosaic."""
import asyncio
import base64
from contextlib import contextmanager
import errno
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


def credentials():
    return (secrets.token_hex(12), secrets.token_hex(24),
            secrets.token_hex(12), secrets.token_hex(24))


def endpoint(ip, port):
    return f"[{ip}]:{port}" if ip.version == 6 else f"{ip}:{port}"


def mediamtx_version():
    try:
        result = subprocess.run(["mediamtx", "--version"], capture_output=True,
                                text=True, timeout=5)
    except FileNotFoundError:
        raise Problem("Install mediamtx on the recorder's PATH.") from None
    except subprocess.TimeoutExpired:
        raise Problem("MediaMTX version check timed out.") from None
    match = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", result.stdout.strip())
    if result.returncode or not match:
        raise Problem("Could not identify the MediaMTX release.")
    version = tuple(map(int, match.groups()))
    if version < (1, 12, 3):
        raise Problem("The relay requires MediaMTX v1.12.3 or newer.")
    return version


def listener_address(cfg):
    address = cfg.get("address", "127.0.0.1")
    if not isinstance(address, str):
        raise Problem("Relay address must be an IP address.")
    return ipaddress.ip_address(address)


def wait_for_address(cfg):
    """A user service can start before the system assigns its LAN address."""
    bind = listener_address(cfg)
    if bind.is_loopback or bind.is_unspecified:
        return
    # Stay inside the recorder's ten-second setup timeout. A local bind to
    # port zero checks address assignment without contacting a camera or
    # taking the relay's listening port.
    deadline = time.monotonic() + 7
    family = socket.AF_INET6 if bind.version == 6 else socket.AF_INET
    with socket.socket(family, socket.SOCK_DGRAM) as probe:
        while True:
            try:
                probe.bind((str(bind), 0))
                return
            except OSError as exc:
                if exc.errno != errno.EADDRNOTAVAIL:
                    raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Problem("Relay address is still unavailable.")
            time.sleep(min(.25, remaining))


def configuration(cfg, streams, public, secret=None, publish=frozenset(), *, version=(1, 12, 3)):
    """MediaMTX settings, the private reader base URL and the Birdseye URL.

    `secret` keeps the private reader and publisher logins across restarts.
    Sources in `publish` take a local FFmpeg publisher instead of a pull.
    """
    bind = listener_address(cfg)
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
    login, password, publisher, publisher_password = secret or credentials()
    base = f"rtsp://{login}:{password}@{server}"
    readers = [{"user": login, "pass": password, "ips": [client_ip],
                "permissions": [{"action": "read"}]}]
    if public:
        readers.append({"user": cfg.get("user", "any"), "pass": cfg.get("password", ""),
                        "permissions": [{"action": "read"}]})
    paths = {}
    canonical = {}
    published = []
    for path, url in streams:
        if not re.fullmatch(r"[A-Za-z0-9_-]+(?:/sub)?", path):
            raise Problem("Unsupported RTSP path name.")
        # Aliases pull locally, including main/sub configured with the same URL.
        # MediaMTX assigns special meaning to these literal config keys.
        key = f"~^{path}$" if path in {"all", "all_others"} else path
        # A "#option=value" suffix is for RTSP clients that read one; it is
        # never sent to the camera, and MediaMTX rejects it as a source.
        if url in publish and url not in canonical:
            paths[key] = {"source": "publisher", "overridePublisher": False}
            published.append({"action": "publish", "path": path})
        else:
            paths[key] = {"source": f"{base}/{canonical[url]}" if url in canonical
                          else url.split("#", 1)[0],
                          "sourceOnDemand": True, "rtspTransport": "tcp"}
        canonical.setdefault(url, path)
    if published:
        # Only this host's FFmpeg publishers, and only on converted paths.
        readers.append({"user": publisher, "pass": publisher_password, "ips": [client_ip],
                        "permissions": published})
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
    if version >= (1, 19, 0):
        conf["moq"] = False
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
            if b"[RTSP] listener opened" in line or b"[RTSP] started with listeners on" in line:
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


async def describe(base, path):
    """True if the relay answers a DESCRIBE for `path` with a stream."""
    server = urlsplit(base)
    auth = base64.b64encode(f"{server.username}:{server.password}".encode()).decode()
    reader, writer = await asyncio.open_connection(server.hostname, server.port)
    try:
        address = server.netloc.rsplit("@", 1)[1]
        writer.write(f"DESCRIBE rtsp://{address}/{path} RTSP/1.0\r\nCSeq: 1\r\n"
                     f"Authorization: Basic {auth}\r\nAccept: application/sdp\r\n\r\n".encode())
        await writer.drain()
        return (await reader.readline()).startswith(b"RTSP/1.0 200 ")
    finally:
        writer.close()


def sources(streams):
    """Each distinct upstream URL with the path that owns its connection."""
    owners = {}
    for path, url in streams:
        owners.setdefault(url, path)
    return owners


async def source_readiness(base, streams):
    """DESCRIBE each distinct source through its local, on-demand path."""
    async def ready(path):
        try:
            return await asyncio.wait_for(describe(base, path), timeout=5)
        except (OSError, asyncio.TimeoutError):
            return False

    owners = sources(streams)
    return dict(zip(owners, await asyncio.gather(*(ready(p) for p in owners.values()))))


def camera_readiness(streams, ready):
    """A camera uses the relay only if every tier it reads is served."""
    cameras = {}
    for path, url in streams:
        camera = path.split("/", 1)[0]
        cameras[camera] = cameras.get(camera, True) and ready[url]
    return cameras


def ffmpeg_timeout_option():
    """RTSP socket timeout name: FFmpeg before libavformat 59 says stimeout."""
    try:
        version = subprocess.run(["ffmpeg", "-hide_banner", "-version"], capture_output=True,
                                 text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return "timeout"
    major = re.search(r"(?m)^libavformat\s+(\d+)", version)
    return "stimeout" if major and int(major[1]) < 59 else "timeout"


class Publisher:
    """FFmpeg that copies a camera's video and converts its audio to AAC-LC.

    MediaMTX refuses some cameras' SDP outright, e.g. AAC Main audio
    ("unsupported object type: 1"), while FFmpeg reads them. The video
    packets pass through untouched, so archives keep the camera's bytes.
    The camera URL goes through a private ffconcat manifest on stdin, never
    the command line; diagnostics, which can echo URLs, are discarded.
    """
    RETRY = 3
    STABLE = 10
    # Allow time for the first keyframe on startup. Once video is flowing,
    # recover from an audio-only stall close to the socket timeout.
    STARTUP = 30
    STALL = 12

    def __init__(self, source, target, timeout_option, path):
        quoted = "'" + source.split("#", 1)[0].replace("'", "'\\''") + "'"
        self.manifest = (f"ffconcat version 1.0\nfile {quoted}\noption rtsp_transport tcp\n"
                         f"option {timeout_option} 10000000\n").encode()
        self.target = target
        # Only the already validated camera path is safe for diagnostics.
        self.path = path
        self.child = None
        self.due = 0
        self.outage = None

    def start(self, quick=False):
        # On the first retry of a known working stream, shorten both probes
        # (the concat demuxer opens a second input). Keep probe packets for
        # stream copy, including the first keyframe. A failed retry goes
        # back to the full probe on the ordinary retry interval.
        manifest = self.manifest
        probe = []
        if quick:
            manifest += b"option analyzeduration 500000\n"
            probe = ["-analyzeduration", "500000"]
        self.child = subprocess.Popen(
            ["ffmpeg", "-nostdin", "-loglevel", "quiet", "-progress", "pipe:1",
             *probe, "-f", "concat", "-safe", "0",
             "-protocol_whitelist", "file,rtsp,tcp,udp,rtp", "-i", "/dev/stdin",
             "-map", "0:v", "-map", "0:a?", "-c:v", "copy", "-c:a", "aac", "-threads", "1",
             "-f", "rtsp", "-rtsp_transport", "tcp", self.target],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        os.set_blocking(self.child.stdout.fileno(), False)
        self.last_frame = 0
        self.first_video = None
        self.last_progress = time.monotonic()
        self.pending = b""
        try:
            self.child.stdin.write(manifest)
        except BrokenPipeError:
            pass
        finally:
            self.child.stdin.close()

    def running(self):
        return self.child is not None and self.child.poll() is None

    def tend(self, now):
        """Restart after the camera or the relay drops the stream."""
        if self.running():
            # An open RTSP connection can carry audio but no new video.
            # FFmpeg emits cumulative frame counts even in that state.
            chunk = os.read(self.child.stdout.fileno(), 65536) if select.select(
                [self.child.stdout], [], [], 0)[0] else b""
            *lines, self.pending = (self.pending + chunk).split(b"\n")
            for line in lines:
                key, _, value = line.partition(b"=")
                if key == b"frame" and value.strip().isdigit() and int(value) > self.last_frame:
                    if self.first_video is None:
                        self.first_video = now
                        if self.outage is not None:
                            print(f"kilix-nvr: {self.path}: relay publisher resumed video "
                                  f"after {now - self.outage:.1f}s", file=sys.stderr)
                            self.outage = None
                    self.last_frame = int(value)
                    self.last_progress = now
            if now - self.last_progress < (self.STALL if self.last_frame else self.STARTUP):
                return
        if self.child is not None:
            # Give a stable publisher one immediate retry. A brief burst of
            # frames on a failing camera must not reset the retry delay.
            quick = (self.first_video is not None and
                     self.last_progress - self.first_video >= self.STABLE)
            if self.outage is None:
                self.outage = now
                code = self.child.poll()
                reason = "stalled" if code is None else f"exited ({code})"
                delay = "now" if quick else f"in {self.RETRY}s"
                print(f"kilix-nvr: {self.path}: relay publisher {reason}, retrying {delay}",
                      file=sys.stderr)
            self.close()
            if quick:
                self.start(quick=True)
                return
            self.due = now + self.RETRY
        if now >= self.due:
            self.start()

    def close(self):
        if self.child is not None:
            stop(self.child)
            self.child.stdout.close()
            self.child = None


async def publisher_readiness(base, publishers, seconds=10):
    """Wait until each converted path serves a stream, or its FFmpeg gives up."""
    async def ready(path, publisher):
        until = time.monotonic() + seconds
        while time.monotonic() < until and publisher.running():
            try:
                if await asyncio.wait_for(describe(base, path), timeout=2):
                    return True
            except (OSError, asyncio.TimeoutError):
                pass
            await asyncio.sleep(.2)
        return False

    return list(await asyncio.gather(*(ready(p, pub) for p, pub in publishers)))


def forward(channel, child, bird, publishers=()):
    if bird:
        from PIL import Image
    encoder = None
    tiles = {}
    pending = memoryview(b"")
    due = 0
    try:
        while child.poll() is None:
            now = time.monotonic()
            for publisher in publishers:
                publisher.tend(now)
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
            if publishers:
                # Notice a disconnected publisher promptly even without tiles.
                timeout = min(timeout, .25)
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


def report(channel, streams, ready):
    for ok in camera_readiness(streams, ready).values():
        channel.sendall(b"1" if ok else b"0")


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
        cfg, public, secret = settings(path), path != "-", credentials()
        version = mediamtx_version()
        wait_for_address(cfg)
        conf, base, bird = configuration(cfg, streams, public, secret, version=version)
        with serve(conf) as child:
            channel.sendall((("1" if bird else "0") + base).encode())
            ready = asyncio.run(source_readiness(base, streams))
            refused = {url for url, ok in ready.items() if not ok}
            if not refused:
                report(channel, streams, ready)
                forward(channel, child, bird)
                return
        # MediaMTX keeps retrying a refused on-demand source for its start
        # timeout. Its exit closes those connections and every other
        # upstream session, so each publisher becomes its camera's only
        # client. The new instance reuses the port and logins already sent.
        converted = configuration(cfg, streams, public, secret, refused, version=version)[0]
        target = base.replace(f"{secret[0]}:{secret[1]}@", f"{secret[2]}:{secret[3]}@", 1)
        option = ffmpeg_timeout_option()
        owners = sources(streams)
        # A line break would end the private manifest's file entry early.
        publishers = {url: Publisher(url, f"{target}/{owners[url]}", option, owners[url])
                      for url in refused if url.isprintable()}
        try:
            with serve(converted) as child:
                for publisher in publishers.values():
                    publisher.start()
                results = asyncio.run(publisher_readiness(
                    base, [(owners[url], pub) for url, pub in publishers.items()]))
                ready.update(zip(publishers, results))
                cameras = camera_readiness(streams, ready)
                used = {url for p, url in streams if cameras[p.split("/", 1)[0]]}
                for url in list(publishers):
                    if url not in used:
                        # The camera falls back to its own clients.
                        publishers.pop(url).close()
                for camera in dict.fromkeys(p.split("/", 1)[0] for p, url in streams
                                            if url in publishers):
                    if cameras[camera]:
                        print(f"kilix-nvr: {camera}: relay converts audio to AAC-LC; "
                              "MediaMTX refused the camera's stream", file=sys.stderr)
                report(channel, streams, ready)
                forward(channel, child, bird, publishers.values())
        finally:
            for publisher in publishers.values():
                publisher.close()


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Problem as exc:
        sys.exit(f"kilix-nvr: {exc}")
    except (ValueError, TypeError, OSError, ImportError, IndexError) as exc:
        # Parser and OS exceptions may include camera credentials.
        sys.exit(f"kilix-nvr: relay setup or stream failed ({type(exc).__name__})")

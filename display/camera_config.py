"""Manage cameras belonging to this Kilix NVR recorder."""

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
from urllib.parse import urlsplit

NAME = re.compile(r"[a-zA-Z0-9_-]{1,63}")
HEADER = re.compile(r'^\s*\[\s*(camera|group)\s+"([^"]+)"\s*\]\s*$')
FIELDS = {
    "record": ("Recording", ("off", "stills", "clips", "continuous", "motion")),
    "detect": ("Object detection", ("off", "always", "on-view")),
    "motion": ("Motion detection", ("off", "on")),
    "audio": ("Record audio", ("off", "on")),
    "sound_events": ("Sound detection", ("off", "on")),
    "retain_days": ("Clip retention days (0 = unlimited)", ()),
    "snapshot_days": ("Snapshot retention days (0 = unlimited)", ()),
    "min_score": ("Minimum detection score (0-1)", ()),
    "threshold": ("Object threshold (0-1)", ()),
    "objects": ("Objects to keep (comma list, empty = all)", ()),
    "video_days": ("Full video retention days with clips (0 = pre-roll only)", ()),
    "retain_mode": ("Segment retention", ("all", "motion", "active_objects")),
    "alert_labels": ("Alert labels", ()),
    "alert_zones": ("Required alert zones", ()),
    "detection_labels": ("Detection labels (empty = all)", ()),
    "sound_labels": ("Sound labels heard (empty = all)", ()),
    "sound_thresholds": ("Sound thresholds (label:score,...)", ()),
    "strict_decode": ("Strict video decoding", ("off", "on")),
    "car_repeat_seconds": ("Repeat car alert interval in seconds (0 = off)", ()),
}
# Free-text fields that are whole numbers of days, for a spin box.
DAY_FIELDS = ("retain_days", "snapshot_days", "video_days")
CONFIG_MESSAGE = "Saved. Apply changes to reload an active recorder."


class Problem(Exception):
    pass


def valid_stream(value):
    if not value:
        return
    try:
        u = urlsplit(value)
        if (
            u.scheme in ("rtsp", "rtsps")
            and u.hostname
            and u.port != 0
            and not u.fragment
            and len(value.encode()) < 512
            and all(ord(ch) >= 33 and ord(ch) != 127 for ch in value)
        ):
            return
    except ValueError:
        pass
    raise Problem(
        "Enter an RTSP or RTSPS URL with a hostname. Percent-encode spaces and reserved password characters."
    )


def read_private(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return ""
    with os.fdopen(fd) as f:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise Problem(
                f"{path.name} must be a private file owned by this account (mode 0600)."
            )
        return f.read()


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_private(path, text, validate=None):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
            if validate:
                validate(temp)
            os.replace(temp, path)
            sync_dir(path.parent)
        finally:
            temp.unlink(missing_ok=True)


def sections(text):
    """Keep unrelated comments, groups and stream definitions byte-for-byte."""
    chunks = []
    lines = []
    section = ("", "")
    for line in text.splitlines(keepends=True):
        header = HEADER.fullmatch(line.rstrip("\r\n"))
        if header:
            chunks.append((*section, lines))
            section, lines = header.groups(), []
        lines.append(line)
    chunks.append((*section, lines))
    return chunks


# How the camera's certificate is checked (kilix-rtsp README, "Secure
# streams").  Not edited here, and never dropped by a URL edit.
TLS_KEYS = ("tls", "tls_ca", "tls_pin")


def substitute(text, name, urls):
    chunks = []
    tls = []
    for kind, title, lines in sections(text):
        if kind == "camera" and title == name:
            tls = [line if line.endswith("\n") else line + "\n"
                   for line in lines[1:]
                   if line.partition("=")[1] and line.partition("=")[0].strip() in TLS_KEYS]
            continue
        if urls is None and kind == "group":
            kept, members, changed = [], 0, False
            for line in lines:
                key, sep, value = line.partition("=")
                if sep and key.strip() == "cameras":
                    names = [n.strip() for n in value.split(",")]
                    if name in names:
                        changed = True
                        names.remove(name)
                        line = key + "= " + ", ".join(names) + "\n" if names else ""
                    members += len(names)
                kept.append(line)
            if changed and not members:
                continue
            lines = kept
        chunks.extend(lines)
    if urls:
        chunks.append(f'\n[camera "{name}"]\n')
        chunks.extend(
            f"{key} = {url}\n" for key, url in zip(("main", "sub"), urls) if url
        )
        chunks.extend(tls)
    return "".join(chunks)


class Manager:
    def __init__(self):
        self.binary = os.environ.get("KILIX_NVR_EXECUTABLE", "kilix-nvr")
        home = Path(
            os.environ.get(
                "KILIX_RTSP_HOME", Path.home() / ".local/gpu_terminal/kilix-rtsp"
            )
        )
        if not home.is_absolute():
            raise Problem("KILIX_RTSP_HOME must be absolute.")
        self.directory = home / "config"
        self.path = self.directory / "cameras.conf"
        self.pending = self.directory / ".kilix-nvr-camera.pending"

    def native(self, *args):
        p = subprocess.run(
            [self.binary, *map(str, args)], capture_output=True, text=True
        )
        if p.returncode:
            raise Problem(
                p.stderr.strip() or p.stdout.strip() or "Camera command failed."
            )
        return p.stdout.rstrip("\n")

    def policies(self):
        rows = {}
        for line in self.native("cameras", "--settings").splitlines():
            name, *values = line.split("\t")
            # A recorder older than video_days prints one field fewer.
            if len(values) == 10:
                values.append("0")
            if len(values) == 11:
                values.extend(("all", "person,car", "", ""))
            if len(values) == 15:
                values.extend(("", ""))
            if len(values) == 17:
                values.append("off")
            if len(values) == 18:
                values.append("0")
            rows[name] = dict(zip(FIELDS, values, strict=True))
        return rows

    @contextmanager
    def locked(self):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with os.fdopen(
            os.open(
                self.directory / ".kilix-nvr-camera.lock",
                os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
                0o600,
            ),
            "r+",
        ) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            intent = read_private(self.pending)
            if intent:
                self.finish(json.loads(intent))
            yield

    def finish(self, intent):
        # Replay after an interruption between the RTSP file and the policy DB.
        text = read_private(self.path)
        if text != intent["text"]:
            if hashlib.sha256(text.encode()).hexdigest() != intent["before"]:
                raise Problem(
                    "Camera definitions changed outside the manager during an interrupted edit. Reconcile cameras.conf and the private pending edit before continuing."
                )
            write_private(
                self.path, intent["text"], lambda p: self.native("validate-streams", p)
            )
        name = intent["name"]
        policies = self.policies()
        if intent["action"] == "add" and name not in policies:
            self.native("add", name)
        if intent["action"] == "remove" and name in policies:
            self.native("remove", name)
        self.pending.unlink()
        sync_dir(self.directory)

    def list(self):
        with self.locked():
            policies = self.policies()
            sources = {
                n for k, n, _ in sections(read_private(self.path)) if k == "camera"
            }
            return {
                n: {"stream": n in sources, "policy": policies.get(n)}
                for n in sorted(sources | policies.keys())
            }

    def change(self, action, name, urls=None):
        if not NAME.fullmatch(name):
            raise Problem(
                "Use 1–63 letters, digits, hyphens or underscores for the camera name."
            )
        if urls is not None:
            if not any(urls):
                raise Problem("Enter at least one stream URL.")
            for url in urls:
                valid_stream(url)
        with self.locked():
            old = read_private(self.path)
            groups = {(k, n) for k, n, _ in sections(old)}
            policy = name in self.policies()
            stream = ("camera", name) in groups
            if action == "add" and stream and policy:
                raise Problem("Camera already exists. Use Configure or Edit streams.")
            if action != "add" and not (stream or policy):
                raise Problem("Unknown camera.")
            if action == "add" and stream and urls:
                raise Problem(
                    "A stream definition already exists. Add with --existing to keep it."
                )
            if action == "add" and not stream and not urls:
                raise Problem("No existing stream definition for this camera.")
            new = old if action == "add" and stream else substitute(old, name, urls)
            # Refuse invalid input before creating durable work to replay.
            with tempfile.NamedTemporaryFile("w", dir=self.directory) as candidate:
                candidate.write(new)
                candidate.flush()
                self.native("validate-streams", candidate.name)
            intent = {
                "action": action,
                "name": name,
                "text": new,
                "before": hashlib.sha256(old.encode()).hexdigest(),
            }
            write_private(self.pending, json.dumps(intent))
            self.finish(intent)
        if action == "add" and not policy:
            return "Continuous recording and motion enabled, kept 14 days. " + CONFIG_MESSAGE
        return CONFIG_MESSAGE

    def configure(self, name, settings):
        if not settings:
            raise Problem("Choose at least one setting.")
        with self.locked():
            self.native("set", name, *settings)
        return CONFIG_MESSAGE

    def detectors(self, name):
        """A camera's custom detectors as dicts (docs/custom-detectors.md)."""
        keys = ("camera", "name", "mode", "min_score", "interval", "labels", "repeat")
        rows = []
        for line in self.native("detector", "list", name, "--tsv").splitlines():
            values = line.split("\t")
            if len(values) == len(keys):
                rows.append(dict(zip(keys, values)))
        return rows

    def detector(self, verb, name, detector, settings=()):
        if verb not in ("add", "set", "remove"):
            raise Problem("Detector changes are add, set or remove.")
        with self.locked():
            output = self.native("detector", verb, name, detector, *settings)
        return output + "\n" + CONFIG_MESSAGE

    def check(self, name):
        return self.native("check", name, "--seconds", "10")

    def apply(self):
        with self.locked():
            return self._reload()

    def _reload(self):
        # try-restart leaves a deliberately stopped service stopped.
        cmd = ["systemctl", "--user"]
        state = subprocess.run(
            cmd + ["is-active", "kilix-nvr.service"], capture_output=True, text=True
        )
        if state.stdout.strip() in ("inactive", "unknown"):
            return "Settings saved. Recorder is stopped; they take effect next time it starts."
        if state.stdout.strip() != "active":
            raise Problem(
                "Recorder is unavailable. Check systemctl --user status kilix-nvr.service."
            )
        subprocess.run(cmd + ["try-restart", "kilix-nvr.service"], check=True)
        subprocess.run(cmd + ["is-active", "--quiet", "kilix-nvr.service"], check=True)
        return "Shared recorder restarted with the saved settings."

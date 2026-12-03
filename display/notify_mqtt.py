"""MQTT for `kilix-nvr notify`: Frigate-style topics and Home Assistant discovery.

Topics under the configured prefix (default "kilix"):

    <prefix>/available                  online / offline (retained, last will)
    <prefix>/events                     {"type": new|update|end, "before", "after"}
    <prefix>/<camera>/<label>           count of tracked objects now (retained)
    <prefix>/<camera>/all               all tracked objects now (retained)
    <prefix>/<camera>/<label>/snapshot  the best snapshot of the latest event (retained)
    <prefix>/<camera>/motion            ON while the camera has an open event (retained)
    <prefix>/<camera>/audio/<class>     ON while the class was heard recently (retained)

Camera names and labels are written into topics with characters other than
letters, digits, "_", "-" and "." replaced by "_".
"""
import io
import json
import re
import time
from collections import deque
from pathlib import Path

import mqtt

SOUND_CLASSES = ("speech", "shout", "dog", "glass", "alarm", "siren", "gunshot",
                 "vehicle", "knock")
KEYS = {"host", "port", "tls", "ca_file", "cert_file", "key_file", "username",
        "password_file", "client_id", "topic_prefix", "qos", "keepalive", "snapshots",
        "discovery", "discovery_prefix", "node_id", "labels", "active_seconds"}
SNAPSHOT_MAX = 8 << 20
QUEUE_MAX = 200
SAFE = re.compile(r"[^A-Za-z0-9_.-]")


def part(name):
    """A camera name or label as one topic level."""
    return SAFE.sub("_", name) or "_"


def object_id(*names):
    return re.sub(r"[^A-Za-z0-9_-]", "_", "_".join(names))


def parse(raw, error, private_file):
    """Validated MQTT settings; error(message) raises the caller's error."""
    if not isinstance(raw, dict):
        error("mqtt must be an object")
    unknown = set(raw) - KEYS
    if unknown:
        error(f"mqtt: unknown setting {sorted(unknown)[0]}")
    host = raw.get("host")
    if not isinstance(host, str) or not host or any(c.isspace() for c in host):
        error("mqtt.host must name the broker")
    tls = raw.get("tls", False)
    if not isinstance(tls, bool):
        error("mqtt.tls must be true or false")
    port = raw.get("port", 8883 if tls else 1883)
    if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
        error("mqtt.port must be a port number")
    settings = dict(host=host, port=port, tls=tls, password=None)
    for key, default in (("client_id", "kilix-nvr"), ("topic_prefix", "kilix"),
                         ("discovery_prefix", "homeassistant"), ("node_id", "kilix_nvr"),
                         ("username", None), ("ca_file", None), ("cert_file", None),
                         ("key_file", None), ("password_file", None)):
        value = raw.get(key, default)
        if value is not None and (not isinstance(value, str) or not value):
            error(f"mqtt.{key} must be a non-empty string")
        settings[key] = value
    for key in ("ca_file", "cert_file", "key_file", "password_file"):
        if settings[key]:
            settings[key] = str(Path(settings[key]).expanduser())
    for key in ("topic_prefix", "discovery_prefix"):
        try:
            mqtt.check_topic(settings[key] + "/x")
        except ValueError:
            error(f"mqtt.{key} must be a topic without + or #")
        if settings[key].startswith("/") or settings[key].endswith("/"):
            error(f"mqtt.{key} must not start or end with /")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", settings["node_id"]):
        error("mqtt.node_id may use letters, digits, _ and - only")
    if (settings["ca_file"] or settings["cert_file"]) and not tls:
        error("mqtt.ca_file and mqtt.cert_file need \"tls\": true")
    if settings["key_file"] and not settings["cert_file"]:
        error("mqtt.key_file needs mqtt.cert_file")
    if settings["password_file"]:
        if settings["username"] is None:
            error("mqtt.password_file needs mqtt.username")
        private_file(settings["password_file"], "MQTT password file", secret=True)
        try:
            text = Path(settings["password_file"]).read_text()
        except (OSError, UnicodeDecodeError):
            error("cannot read the MQTT password file")
        settings["password"] = text[:-1] if text.endswith("\n") else text
    if settings["key_file"]:
        private_file(settings["key_file"], "MQTT client key", secret=True)
    qos = raw.get("qos", 0)
    if qos not in (0, 1) or isinstance(qos, bool):
        error("mqtt.qos must be 0 or 1")
    keepalive = raw.get("keepalive", 60)
    if isinstance(keepalive, bool) or not isinstance(keepalive, int) or not 5 <= keepalive <= 3600:
        error("mqtt.keepalive must be whole seconds from 5 to 3600")
    active = raw.get("active_seconds", 5)
    if isinstance(active, bool) or not isinstance(active, (int, float)) or not 1 <= active <= 600:
        error("mqtt.active_seconds must be from 1 to 600")
    labels = raw.get("labels", ["person", "car"])
    if not isinstance(labels, list) or not all(isinstance(v, str) and v for v in labels):
        error("mqtt.labels must be a list of labels")
    for key in ("snapshots", "discovery"):
        if not isinstance(raw.get(key, True), bool):
            error(f"mqtt.{key} must be true or false")
    settings.update(qos=qos, keepalive=keepalive, active_seconds=float(active), labels=labels,
                    snapshots=raw.get("snapshots", True), discovery=raw.get("discovery", True))
    return settings


def describe(settings):
    return (f"MQTT broker {settings['host']}:{settings['port']}"
            f"{' over TLS' if settings['tls'] else ''}"
            f"{', user ' + settings['username'] if settings['username'] else ''}"
            f"{' with a password' if settings['password'] is not None else ''};"
            f" topics under {settings['topic_prefix']}/"
            + (f"; discovery under {settings['discovery_prefix']}/" if settings["discovery"] else ""))


def jpeg(data):
    """Snapshot bytes as JPEG when Pillow is available; else as they are."""
    try:
        from PIL import Image
    except ImportError:
        return data
    try:
        with Image.open(io.BytesIO(data)) as image:
            out = io.BytesIO()
            image.convert("RGB").save(out, "JPEG", quality=85)
            return out.getvalue()
    except (OSError, ValueError):
        return None


class Publisher:
    def __init__(self, settings, root, cameras, log, clock=time.monotonic, client=None):
        self.settings = settings
        self.root = Path(root).resolve()
        self.cameras = cameras          # callable: configured camera names
        self.log = log
        self.clock = clock
        self.prefix = settings["topic_prefix"]
        self.available = f"{self.prefix}/available"
        tls = None
        if settings["tls"]:
            tls = mqtt.tls_context(settings["ca_file"], settings["cert_file"], settings["key_file"])
        self.client = client or mqtt.Client(
            settings["host"], settings["port"], settings["client_id"], settings["username"],
            settings["password"], tls, settings["keepalive"],
            will=(self.available, b"offline", 0, True))
        self.retry_at = 0.0
        self.backoff = 1.0
        self.problem = None
        self.queue = deque(maxlen=QUEUE_MAX)
        self.state = {}                 # topic -> payload last published
        self.announced = set()          # discovery topics published
        self.snapshots = {}             # event id -> snapshot signature
        self.labels = {}                # camera -> labels with a count topic
        self.sounds = {}                # camera -> sound classes with a topic

    # -------------------------------------------------------------- link
    def connect(self):
        now = self.clock()
        if self.client.connected or now < self.retry_at:
            return self.client.connected
        try:
            self.client.connect()
        except mqtt.MqttError as exc:
            self.fail(exc)
            return False
        self.log(f"connected to the MQTT broker at {self.settings['host']}:{self.settings['port']}")
        self.problem = None
        self.backoff = 1.0
        self.state.clear()
        self.announced.clear()
        self.send(self.available, b"online", retain=True)
        return True

    def fail(self, exc):
        self.client.close()
        if str(exc) != self.problem:
            self.problem = str(exc)
            self.log(f"MQTT: {exc}; retrying")
        self.retry_at = self.clock() + self.backoff
        self.backoff = min(self.backoff * 2, 60.0)

    def send(self, topic, payload, retain=False, qos=None):
        if isinstance(payload, str):
            payload = payload.encode()
        self.client.publish(topic, payload, self.settings["qos"] if qos is None else qos, retain)

    def put(self, topic, payload):
        """Publish retained state only when it changed."""
        if self.state.get(topic) != payload:
            self.send(topic, payload, retain=True)
            self.state[topic] = payload

    # -------------------------------------------------------------- step
    def step(self, changes, db, now):
        for change in changes:
            self.queue.append(change)
        if not self.connect():
            return
        try:
            self.publish_state(db, now)
            while self.queue:
                kind, before, after = self.queue[0]
                self.send(f"{self.prefix}/events", json.dumps(
                    dict(type=kind, before=before, after=after), separators=(",", ":")))
                self.queue.popleft()
                if self.settings["snapshots"] and after.get("has_snapshot") and db is not None:
                    self.snapshot(db, after)
            self.client.service()
        except mqtt.MqttError as exc:
            self.fail(exc)

    def publish_state(self, db, now):
        cameras = set(self.cameras())
        counts, motion, heard = {}, set(), set()
        if db is not None:
            for camera, label, count in db.execute(
                    """SELECT o.camera, o.label, COUNT(*) FROM event e
                       JOIN object o ON o.event=e.id WHERE e.ended=0 AND o.last_seen>=?
                       GROUP BY o.camera, o.label""", (int(now - self.settings["active_seconds"]),)):
                counts[camera, label] = count
            motion = {c for c, in db.execute("SELECT DISTINCT camera FROM event WHERE ended=0")}
            heard = {(camera, label) for camera, label in db.execute(
                """SELECT DISTINCT e.camera, d.label FROM event e JOIN detection d ON d.event=e.id
                   WHERE e.ended=0 AND d.at>=? AND d.w=0 AND d.track=0""",
                (int(now - 2 * self.settings["active_seconds"]),))}
        cameras |= {c for c, _ in counts} | motion | {c for c, _ in heard}
        for camera in sorted(cameras):
            labels = self.labels.setdefault(camera, set(self.settings["labels"]))
            labels |= {label for c, label in counts if c == camera}
            sounds = self.sounds.setdefault(camera, set())
            sounds |= {label for c, label in heard if c == camera and label in SOUND_CLASSES}
            self.discover(camera, labels, sounds)
            base = f"{self.prefix}/{part(camera)}"
            for label in sorted(labels):
                self.put(f"{base}/{part(label)}", str(counts.get((camera, label), 0)).encode())
            self.put(f"{base}/all", str(sum(n for (c, _), n in counts.items() if c == camera)).encode())
            self.put(f"{base}/motion", b"ON" if camera in motion else b"OFF")
            for sound in sorted(sounds):
                self.put(f"{base}/audio/{part(sound)}",
                         b"ON" if (camera, sound) in heard else b"OFF")

    def snapshot(self, db, after):
        row = db.execute("SELECT at, score, path, bytes, label FROM snapshot WHERE event=?",
                         (int(after["id"]),)).fetchone()
        if row is None:
            return
        at, score, path, size, label = row
        signature = (at, score, path, size)
        if self.snapshots.get(after["id"]) == signature:
            return
        self.snapshots[after["id"]] = signature
        while len(self.snapshots) > 1000:
            self.snapshots.pop(next(iter(self.snapshots)))
        try:
            file = Path(path).resolve()
            if not file.is_relative_to(self.root) or not file.is_file() or \
                    file.stat().st_size > SNAPSHOT_MAX:
                return
            data = jpeg(file.read_bytes())
        except OSError:
            return
        if data:
            camera = after["camera"]
            topic = f"{self.prefix}/{part(camera)}/{part(label or after['label'])}/snapshot"
            self.send(topic, data, retain=True)

    # ----------------------------------------------------------- discovery
    def discover(self, camera, labels, sounds):
        if not self.settings["discovery"]:
            return
        node = self.settings["node_id"]
        base = f"{self.prefix}/{part(camera)}"
        device = dict(identifiers=[object_id(node, camera)], name=camera,
                      manufacturer="Kilix", model="kilix-nvr camera")
        common = dict(availability_topic=self.available, payload_available="online",
                      payload_not_available="offline", device=device)
        entities = [("binary_sensor", "motion", dict(
            name="Motion", state_topic=f"{base}/motion", payload_on="ON", payload_off="OFF",
            device_class="motion"))]
        for label in sorted(labels):
            entities.append(("sensor", f"{label}_count", dict(
                name=f"{label.capitalize()} count", state_topic=f"{base}/{part(label)}",
                state_class="measurement", icon="mdi:counter")))
            if self.settings["snapshots"]:
                entities.append(("camera", f"{label}_snapshot", dict(
                    name=f"{label.capitalize()} snapshot", topic=f"{base}/{part(label)}/snapshot")))
        for sound in sorted(sounds):
            entities.append(("binary_sensor", f"sound_{sound}", dict(
                name=f"{sound.capitalize()} sound", state_topic=f"{base}/audio/{part(sound)}",
                payload_on="ON", payload_off="OFF", device_class="sound")))
        for component, name, config in entities:
            unique = object_id(node, camera, name)
            topic = f"{self.settings['discovery_prefix']}/{component}/{node}/{unique}/config"
            if topic in self.announced:
                continue
            self.send(topic, json.dumps(dict(common, unique_id=unique, **config),
                                        separators=(",", ":")), retain=True)
            self.announced.add(topic)

    def close(self):
        if self.client.connected:
            try:
                self.send(self.available, b"offline", retain=True)
            except mqtt.MqttError:
                pass
            self.client.disconnect()

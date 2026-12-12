"""Event notifications: the follower, rules and cooldowns, and the command."""
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

BINARY = Path(sys.argv.pop(1)).resolve()
HERE = Path(__file__).resolve().parent
SCRATCH = tempfile.TemporaryDirectory()
ROOT = Path(SCRATCH.name)
ENV = dict(os.environ, HOME=str(ROOT), KILIX_NVR_HOME=str(ROOT / "nvr"),
           KILIX_RTSP_HOME=str(ROOT / "sources"), XDG_CONFIG_HOME=str(ROOT / "config"))
os.environ["KILIX_NVR_HOME"] = ENV["KILIX_NVR_HOME"]
sys.path.insert(0, str(HERE.parent / "display"))
sys.path.insert(0, str(HERE))

import event_json  # noqa: E402
import notify  # noqa: E402
import notify_mqtt  # noqa: E402
from fake_mqtt_broker import Broker  # noqa: E402


def fresh_store(folder):
    """An event index with the recorder's own schema and triggers."""
    env = dict(ENV, KILIX_NVR_HOME=str(folder))
    subprocess.run([BINARY, "events"], env=env, check=True, capture_output=True)
    return folder / "state/events.db"


def write(db_path, sql, *args):
    with closing(sqlite3.connect(db_path)) as db, db:
        return db.execute(sql, args).lastrowid


def open_event(db_path, camera, at, trigger=0):
    return write(db_path, """INSERT INTO event(camera,started,trigger,severity)
                             VALUES(?,?,?,'detection')""", camera, at, trigger)


def detect(db_path, event, at, label, score, zone="", boxed=True):
    write(db_path, """INSERT INTO detection(event,at,label,score,x,y,w,h,track,zone)
                      VALUES(?,?,?,?,1,1,?,?,?,?)""", event, at, label, score,
          8 if boxed else 0, 8 if boxed else 0, 1 if boxed else 0, zone)


def rule(**settings):
    return notify.parse_rule(dict({"command": ["true"]}, **settings), 0)


class FollowerTests(unittest.TestCase):
    def setUp(self):
        folder = Path(tempfile.mkdtemp(dir=ROOT))
        self.db = fresh_store(folder)
        self.state = folder / "state/cursor.json"
        self.now = time.time()
        self.follower = notify.Follower(self.db, self.state, catch_up=600)

    def poll(self):
        return self.follower.poll(self.now)

    def test_partial_clip_is_distinct_from_complete_media(self):
        event = open_event(self.db, "cam1", self.now)
        write(self.db, "INSERT INTO media(event,kind,path) VALUES(?, 'partial', 'part.mkv')", event)
        with closing(sqlite3.connect(self.db)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM event WHERE id=?", (event,)).fetchone()
            item = event_json.summarize(db, row)
            self.assertTrue(item["has_partial_clip"])
            self.assertFalse(item["has_clip"])

    def test_history_is_not_news(self):
        old = open_event(self.db, "cam1", self.now - 30)
        detect(self.db, old, self.now - 30, "person", 0.9)
        self.assertEqual(self.poll(), ([], []))
        detect(self.db, old, self.now - 20, "car", 0.8)
        changes, occurrences = self.poll()
        self.assertEqual([(o["kind"], o["label"]) for o in occurrences], [("object", "car")])
        self.assertEqual([c[0] for c in changes], ["update"])

    def test_every_kind(self):
        self.poll()
        event = open_event(self.db, "cam1", self.now)
        detect(self.db, event, self.now, "person", 0.5)
        detect(self.db, event, self.now, "person", 0.8, zone="yard")
        detect(self.db, event, self.now, "dog", 0.7, boxed=False)
        detect(self.db, event, self.now, "loiter", 0.9, zone="yard")
        changes, occurrences = self.poll()
        found = {(o["kind"], o["label"], o["zone"]) for o in occurrences}
        self.assertEqual(found, {("motion", "motion", ""), ("object", "person", ""),
                                 ("zone", "person", "yard"), ("sound", "dog", "")})
        person, = (o for o in occurrences if o["kind"] == "object")
        self.assertAlmostEqual(person["score"], 0.8)
        self.assertEqual(person["severity"], "alert")
        (kind, before, after), = changes
        self.assertEqual((kind, before), ("new", None))
        self.assertEqual((after["label"], after["kind"], after["labels"], after["sounds"],
                          after["zones"], after["end_time"]),
                         ("person", "object", ["person"], ["dog"], ["yard"], None))
        self.assertEqual(self.poll(), ([], []))
        write(self.db, "UPDATE event SET ended=? WHERE id=?", int(self.now) + 5, event)
        changes, occurrences = self.poll()
        self.assertEqual(occurrences, [])
        self.assertEqual([c[0] for c in changes], ["update", "end"])
        self.assertEqual(changes[-1][2]["end_time"], int(self.now) + 5)
        self.assertEqual(self.poll(), ([], []))

    def test_sound_and_custom(self):
        self.poll()
        heard = open_event(self.db, "cam2", self.now, trigger=1)
        detect(self.db, heard, self.now, "glass", 0.6, boxed=False)
        write(self.db, """INSERT INTO finding(camera,detector,at,label,score,mode)
                          VALUES('cam2','plates',?,'plate',0.9,'live')""", self.now)
        write(self.db, """INSERT INTO finding(camera,detector,at,label,score,mode)
                          VALUES('cam2','plates',?,'plate',0.9,'sweep')""", self.now)
        changes, occurrences = self.poll()
        self.assertEqual([(o["kind"], o["label"]) for o in occurrences],
                         [("sound", "glass"), ("custom", "plate")])
        self.assertEqual(occurrences[1]["detector"], "plates")
        self.assertEqual([(c[0], c[2]["kind"]) for c in changes],
                         [("new", "sound"), ("new", "custom"), ("end", "custom")])

    def test_cursor_resumes_and_skips_stale(self):
        self.poll()
        first = open_event(self.db, "cam1", self.now)
        self.poll()
        self.follower.save_cursor()
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)
        stale = open_event(self.db, "cam1", self.now - 4000)
        fresh = open_event(self.db, "cam1", self.now)
        detect(self.db, first, self.now, "cat", 0.9)
        follower = notify.Follower(self.db, self.state, catch_up=600)
        changes, occurrences = follower.poll(self.now)
        self.assertEqual({(o["event"], o["kind"]) for o in occurrences},
                         {(first, "object"), (fresh, "motion")})
        self.assertNotIn(stale, {o["event"] for o in occurrences})
        # The open event continues where it was, not as a new event.
        self.assertEqual([(c[0], c[2]["id"]) for c in changes],
                         [("update", str(first)), ("new", str(fresh))])
        # Without the saved state an open event is followed from now on.
        follower.save_cursor()
        self.state.write_text(json.dumps(dict(json.loads(self.state.read_text()), open={})))
        detect(self.db, first, self.now, "dog", 0.9)
        follower = notify.Follower(self.db, self.state, catch_up=600)
        self.assertEqual(follower.poll(self.now), ([], []))

    def test_pruned_open_event(self):
        self.poll()
        event = open_event(self.db, "cam1", self.now)
        self.poll()
        write(self.db, "DELETE FROM event WHERE id=?", event)
        self.assertEqual(self.poll(), ([], []))
        self.assertEqual(self.follower.open, {})


class NotifierTests(unittest.TestCase):
    def item(self, **fields):
        return dict(dict(kind="object", camera="cam1", label="person", score=0.9, at=1,
                         event=1, finding="", detector="", mode="", zone="",
                         severity="alert", snapshot=""), **fields)

    def test_filters(self):
        cases = [
            (rule(kinds=["sound"]), self.item(), False),
            (rule(cameras=["cam2"]), self.item(), False),
            (rule(cameras="cam1"), self.item(), True),
            (rule(labels=["car"]), self.item(), False),
            (rule(zones=["yard"]), self.item(), False),
            (rule(zones=["yard"]), self.item(kind="zone", zone="yard"), True),
            (rule(severity="alert"), self.item(severity="detection"), False),
            (rule(min_score=0.95), self.item(), False),
            (rule(min_score=0.9), self.item(), True),
        ]
        for settings, item, expected in cases:
            self.assertEqual(notify.Notifier.matches(settings, item), expected, (settings, item))

    def test_cooldown_and_once_per_event(self):
        clock = [100.0]
        runs = []
        notifier = notify.Notifier([rule(cooldown=60)], clock=lambda: clock[0])
        notifier.run = lambda r, item: runs.append((item["event"], item["label"]))
        notifier.handle([self.item(), self.item(score=0.95)])
        notifier.handle([self.item(event=2)])
        notifier.handle([self.item(event=2, label="car")])
        clock[0] += 61
        notifier.handle([self.item(event=1), self.item(event=3)])
        self.assertEqual(runs, [(1, "person"), (2, "car"), (3, "person")])

    def test_hook_runs_with_environment_and_timeout(self):
        out = ROOT / "hook-env.json"
        script = ROOT / "hook.py"
        script.write_text("import json, os, sys\n"
                          "json.dump({k: v for k, v in os.environ.items() if k.startswith('KNVR_')},"
                          " open(sys.argv[1], 'w'))\n")
        notifier = notify.Notifier([rule(command=[sys.executable, str(script), str(out)])])
        notifier.handle([self.item(kind="zone", zone="yard", snapshot="/tmp/s.png")])
        deadline = time.monotonic() + 10
        while notifier.running and time.monotonic() < deadline:
            notifier.reap()
            time.sleep(0.02)
        seen = json.loads(out.read_text())
        self.assertEqual({k: seen[k] for k in ("KNVR_KIND", "KNVR_CAMERA", "KNVR_LABEL",
                                               "KNVR_SCORE", "KNVR_ZONE", "KNVR_EVENT",
                                               "KNVR_SEVERITY", "KNVR_SNAPSHOT", "KNVR_AT")},
                         dict(KNVR_KIND="zone", KNVR_CAMERA="cam1", KNVR_LABEL="person",
                              KNVR_SCORE="0.90", KNVR_ZONE="yard", KNVR_EVENT="1",
                              KNVR_SEVERITY="alert", KNVR_SNAPSHOT="/tmp/s.png", KNVR_AT="1"))
        slow = notify.Notifier([rule(command=["sleep", "30"], timeout=1)])
        slow.handle([self.item()])
        process = slow.running[0][0]
        slow.running[0] = (process, 0, "0")
        slow.reap()
        self.assertEqual(slow.running, [])
        self.assertIsNotNone(process.poll())
        missing = notify.Notifier([rule(command=[str(ROOT / "absent")])])
        missing.handle([self.item()])
        self.assertEqual(missing.running, [])


class ConfigTests(unittest.TestCase):
    def config(self, data, mode=0o600):
        path = Path(tempfile.mkdtemp(dir=ROOT)) / "notify.json"
        path.write_text(json.dumps(data) if not isinstance(data, str) else data)
        path.chmod(mode)
        return path

    def test_valid(self):
        config = notify.load_config(self.config(
            {"poll_seconds": 0.5, "notify": [{"command": "notify-send 'a b'", "kinds": "custom"}]}))
        self.assertEqual(config["rules"][0]["command"], ["notify-send", "a b"])
        self.assertEqual(config["rules"][0]["kinds"], ["custom"])
        self.assertEqual(config["poll"], 0.5)

    def test_refused(self):
        for data, mode, words in [
            ({}, 0o620, "mode"),
            ("{", 0o600, "not JSON"),
            ({"notfiy": []}, 0o600, "unknown setting notfiy"),
            ({"notify": [{"command": []}]}, 0o600, "command"),
            ({"notify": [{"command": "x", "kinds": ["smell"]}]}, 0o600, "unknown kind smell"),
            ({"notify": [{"command": "x", "min_score": 2}]}, 0o600, "min_score"),
            ({"notify": [{"command": "x", "severity": "loud"}]}, 0o600, "severity"),
            ({"notify": [{"command": "x", "colour": 1}]}, 0o600, "unknown setting colour"),
        ]:
            with self.assertRaises(notify.ConfigError) as caught:
                notify.load_config(self.config(data, mode))
            self.assertIn(words, str(caught.exception))


class CommandTests(unittest.TestCase):
    def test_runs_hooks_for_new_events(self):
        db = fresh_store(Path(ENV["KILIX_NVR_HOME"]))
        out = ROOT / "command-hook.log"
        hook = ROOT / "command-hook.sh"
        hook.write_text(f'#!/bin/sh\nprintf "%s %s %s\\n" "$KNVR_KIND" "$KNVR_CAMERA" '
                        f'"$KNVR_LABEL" >> "{out}"\n')
        hook.chmod(0o700)
        config = ROOT / "config/kilix-nvr/notify.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"poll_seconds": 0.1, "notify": [
            {"name": "people", "command": [str(hook)], "kinds": ["object"],
             "labels": ["person"], "cooldown": 0}]}))
        config.chmod(0o600)
        check = subprocess.run([BINARY, "notify", "check"], env=ENV, capture_output=True,
                               text=True, check=True)
        self.assertIn("people: object", check.stdout)
        process = subprocess.Popen([BINARY, "notify"], env=ENV, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 10
            while not (ROOT / "nvr/state/notify-cursor.json").exists() and \
                    time.monotonic() < deadline:
                time.sleep(0.05)
            event = open_event(db, "cam1", int(time.time()))
            detect(db, event, int(time.time()), "car", 0.9)
            detect(db, event, int(time.time()), "person", 0.9)
            while not out.exists() and time.monotonic() < deadline + 10:
                time.sleep(0.05)
            time.sleep(0.3)
        finally:
            process.terminate()
            _, errors = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 0, errors)
        self.assertTrue(out.exists(), errors)
        self.assertEqual(out.read_text(), "object cam1 person\n")

    def test_install_service(self):
        stub = ROOT / "bin/systemctl"
        stub.parent.mkdir(exist_ok=True)
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o700)
        config = ROOT / "service-notify.json"
        config.write_text("{}")
        config.chmod(0o600)
        env = dict(ENV, PATH=str(stub.parent) + ":" + ENV["PATH"])
        subprocess.run([BINARY, "notify", "--config", str(config), "install-service"],
                       env=env, check=True)
        unit = (ROOT / "config/systemd/user/kilix-nvr-notify.service").read_text()
        self.assertIn(f'"--config" "{config}"', unit)
        self.assertIn(ENV["KILIX_NVR_HOME"], unit)
        config.chmod(0o666)
        refused = subprocess.run([BINARY, "notify", "--config", str(config), "check"],
                                 env=env, capture_output=True, text=True)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("must have mode", refused.stderr)


def mqtt_settings(port, **extra):
    raw = dict({"host": "127.0.0.1", "port": port}, **extra)
    return notify_mqtt.parse(raw, lambda m: (_ for _ in ()).throw(notify.ConfigError(m)),
                             notify.private_file)


class PublisherTests(unittest.TestCase):
    def setUp(self):
        folder = Path(tempfile.mkdtemp(dir=ROOT))
        self.root = folder
        self.db = fresh_store(folder)
        self.broker = Broker()
        self.addCleanup(self.broker.stop)
        self.logged = []
        self.clock = [1000.0]
        self.now = time.time()
        self.follower = notify.Follower(self.db, folder / "state/cursor.json")
        self.publisher = notify_mqtt.Publisher(
            # QoS 1: each publish returns once the broker has it, so the
            # broker's state can be checked straight after a step.
            mqtt_settings(self.broker.port, labels=["person"], qos=1), folder,
            lambda: {"cam1", "cam 2"}, self.logged.append, clock=lambda: self.clock[0])
        self.addCleanup(self.publisher.client.close)

    def step(self):
        changes, _ = self.follower.poll(self.now)
        db = self.follower.connect()
        try:
            self.publisher.step(changes, db, self.now)
        finally:
            db.close()
        return changes

    def events(self):
        return [json.loads(m[1]) for m in self.broker.published("kilix/events")]

    def test_topics_and_discovery(self):
        self.step()
        retained = self.broker.retained
        self.assertTrue(self.broker.wait(lambda b: "kilix/cam_2/motion" in b.retained))
        self.assertEqual(retained["kilix/available"], b"online")
        self.assertEqual(retained["kilix/cam1/person"], b"0")
        self.assertEqual(retained["kilix/cam1/motion"], b"OFF")
        config = json.loads(retained["homeassistant/binary_sensor/kilix_nvr/kilix_nvr_cam1_motion/config"])
        self.assertEqual((config["state_topic"], config["availability_topic"], config["device_class"]),
                         ("kilix/cam1/motion", "kilix/available", "motion"))
        self.assertEqual(config["device"]["name"], "cam1")
        count = json.loads(retained["homeassistant/sensor/kilix_nvr/kilix_nvr_cam1_person_count/config"])
        self.assertEqual(count["state_topic"], "kilix/cam1/person")
        camera = json.loads(retained["homeassistant/camera/kilix_nvr/kilix_nvr_cam1_person_snapshot/config"])
        self.assertEqual(camera["topic"], "kilix/cam1/person/snapshot")

        picture = self.root / "snapshots/shot.png"
        picture.parent.mkdir()
        from PIL import Image
        Image.new("RGB", (32, 24), "green").save(picture)
        event = open_event(self.db, "cam1", self.now)
        detect(self.db, event, self.now, "person", 0.9)
        detect(self.db, event, self.now, "dog", 0.8, boxed=False)
        write(self.db, """INSERT INTO object(event,track,camera,label,score,first_seen,last_seen)
                          VALUES(?,1,'cam1','person',0.9,?,?)""", event, self.now, self.now)
        write(self.db, """INSERT INTO object(event,track,camera,label,score,first_seen,last_seen)
                          VALUES(?,2,'cam1','cat',0.7,?,?)""", event, self.now, self.now)
        write(self.db, "INSERT INTO snapshot(event,camera,at,label,score,path) VALUES(?,?,?,?,?,?)",
              event, "cam1", self.now, "person", 0.9, str(picture))
        self.step()
        self.assertEqual(retained["kilix/cam1/person"], b"1")
        self.assertEqual(retained["kilix/cam1/cat"], b"1")
        self.assertEqual(retained["kilix/cam1/all"], b"2")
        self.assertEqual(retained["kilix/cam1/motion"], b"ON")
        self.assertEqual(retained["kilix/cam1/audio/dog"], b"ON")
        self.assertIn("homeassistant/sensor/kilix_nvr/kilix_nvr_cam1_cat_count/config", retained)
        self.assertIn("homeassistant/binary_sensor/kilix_nvr/kilix_nvr_cam1_sound_dog/config", retained)
        self.assertTrue(retained["kilix/cam1/person/snapshot"].startswith(b"\xff\xd8"))
        new, = self.events()
        self.assertEqual((new["type"], new["before"], new["after"]["id"], new["after"]["label"],
                          new["after"]["has_snapshot"]), ("new", None, str(event), "person", True))
        snapshots = len(self.broker.published("kilix/cam1/person/snapshot"))
        published = len(self.broker.published())
        self.step()
        self.assertEqual(len(self.broker.published()), published)

        write(self.db, "UPDATE event SET ended=? WHERE id=?", int(self.now) + 4, event)
        self.step()
        self.assertEqual([e["type"] for e in self.events()], ["new", "update", "end"])
        self.assertEqual(retained["kilix/cam1/person"], b"0")
        self.assertEqual(retained["kilix/cam1/motion"], b"OFF")
        self.assertEqual(retained["kilix/cam1/audio/dog"], b"OFF")
        self.assertEqual(len(self.broker.published("kilix/cam1/person/snapshot")), snapshots)

        outside = ROOT / "outside.png"
        Image.new("RGB", (8, 8)).save(outside)
        other = open_event(self.db, "cam1", self.now)
        detect(self.db, other, self.now, "person", 0.9)
        write(self.db, "INSERT INTO snapshot(event,camera,at,label,score,path) VALUES(?,?,?,?,?,?)",
              other, "cam1", self.now, "person", 0.9, str(outside))
        self.step()
        self.assertEqual(len(self.broker.published("kilix/cam1/person/snapshot")), snapshots)

        self.publisher.close()
        self.assertTrue(self.broker.wait(lambda b: b.disconnects == 1))
        self.assertEqual(retained["kilix/available"], b"offline")

    def test_reconnects_and_keeps_events(self):
        self.step()
        self.broker.drop_clients()
        event = open_event(self.db, "cam1", self.now)
        deadline = time.monotonic() + 5
        while self.publisher.client.connected and time.monotonic() < deadline:
            self.step()
            time.sleep(0.02)
        self.assertFalse(self.publisher.client.connected)
        self.assertEqual(self.logged[-1].split(";")[0], "MQTT: lost the connection to the broker")
        self.clock[0] += 1
        self.step()
        self.assertTrue(self.publisher.client.connected)
        self.assertTrue(self.broker.wait(lambda b: len(b.connects) == 2))
        self.assertEqual([e["after"]["id"] for e in self.events()], [str(event)])
        topics = [m[0] for m in self.broker.published()]
        self.assertEqual(topics.count("kilix/available"), 2)
        self.assertEqual(topics.count("kilix/cam1/motion"), 2)

    def test_unreachable_broker_backs_off(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        publisher = notify_mqtt.Publisher(mqtt_settings(port), self.root, set, self.logged.append,
                                          clock=lambda: self.clock[0])
        for _ in range(3):
            publisher.step([("new", None, {"id": "1"})], None, self.now)
        self.assertEqual(len(self.logged), 1)
        self.assertEqual(publisher.backoff, 2.0)
        self.assertEqual(len(publisher.queue), 3)


class MqttConfigTests(unittest.TestCase):
    def config(self, mqtt, secret="hunter2-secret", secret_mode=0o600):
        folder = Path(tempfile.mkdtemp(dir=ROOT))
        password = folder / "password"
        password.write_text(secret + "\n")
        password.chmod(secret_mode)
        mqtt = {k: (str(password) if v == "PASSWORD" else v) for k, v in mqtt.items()}
        path = folder / "notify.json"
        path.write_text(json.dumps({"mqtt": mqtt}))
        path.chmod(0o600)
        return path

    def test_password_file(self):
        path = self.config({"host": "broker.example.invalid", "tls": True, "username": "nvr",
                            "password_file": "PASSWORD"})
        config = notify.load_config(path)
        self.assertEqual(config["mqtt"]["password"], "hunter2-secret")
        self.assertEqual(config["mqtt"]["port"], 8883)
        shown = subprocess.run([BINARY, "notify", "--config", str(path), "check"], env=ENV,
                               capture_output=True, text=True, check=True).stdout
        self.assertIn("MQTT broker broker.example.invalid:8883 over TLS, user nvr with a password",
                      shown)
        self.assertNotIn("hunter2", shown)

    def test_home_relative_files(self):
        secret = ROOT / ".config/kilix-nvr/mqtt-password"
        secret.parent.mkdir(parents=True, exist_ok=True)
        secret.write_text("from-home\n")
        secret.chmod(0o600)
        path = self.config({"host": "b", "username": "nvr",
                            "password_file": "~/.config/kilix-nvr/mqtt-password"})
        shown = subprocess.run([BINARY, "notify", "--config", str(path), "check"], env=ENV,
                               capture_output=True, text=True)
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertIn("with a password", shown.stdout)

    def test_refused(self):
        for mqtt, mode, words in [
            ({"host": "b", "username": "nvr", "password_file": "PASSWORD"}, 0o640, "mode 0600"),
            ({"host": "b", "password_file": "PASSWORD"}, 0o600, "needs mqtt.username"),
            ({"port": 1883}, 0o600, "mqtt.host"),
            ({"host": "b", "topic_prefix": "a/#"}, 0o600, "topic_prefix"),
            ({"host": "b", "ca_file": "/etc/ssl/ca.pem"}, 0o600, "tls"),
            ({"host": "b", "qos": 2}, 0o600, "qos"),
            ({"host": "b", "pasword_file": "x"}, 0o600, "unknown setting pasword_file"),
        ]:
            with self.assertRaises(notify.ConfigError) as caught:
                notify.load_config(self.config(mqtt, secret_mode=mode))
            self.assertIn(words, str(caught.exception))
            self.assertNotIn("hunter2", str(caught.exception))


class MqttCommandTests(unittest.TestCase):
    def run_command(self, port, subscribe=None):
        home = Path(tempfile.mkdtemp(dir=ROOT))
        env = dict(ENV, KILIX_NVR_HOME=str(home / "nvr"))
        db = fresh_store(home / "nvr")
        password = home / "password"
        password.write_text("s3cret-for-broker\n")
        password.chmod(0o600)
        config = home / "notify.json"
        config.write_text(json.dumps({"poll_seconds": 0.1, "mqtt": {
            "host": "127.0.0.1", "port": port, "username": "nvr",
            "password_file": str(password), "keepalive": 5}}))
        config.chmod(0o600)
        process = subprocess.Popen([BINARY, "notify", "--config", str(config)], env=env,
                                   stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 10
            while not (home / "nvr/state/notify-cursor.json").exists() and \
                    time.monotonic() < deadline:
                time.sleep(0.05)
            if subscribe:
                subscribe()
            event = open_event(db, "cam1", int(time.time()))
            detect(db, event, int(time.time()), "person", 0.9)
            return process, event
        except BaseException:
            process.kill()
            raise

    def stop(self, process):
        process.terminate()
        _, errors = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 0, errors)
        self.assertNotIn("s3cret", errors)
        return errors

    def test_publishes_through_the_command(self):
        broker = Broker(users={"nvr": "s3cret-for-broker"})
        self.addCleanup(broker.stop)
        process, event = self.run_command(broker.port)
        try:
            self.assertTrue(broker.wait(lambda b: any(m[0] == "kilix/events" for m in b.messages)))
        finally:
            errors = self.stop(process)
        self.assertIn("connected to the MQTT broker", errors)
        self.assertEqual(json.loads(broker.published("kilix/events")[0][1])["after"]["id"], str(event))
        self.assertEqual(broker.retained["kilix/available"], b"offline")
        self.assertEqual(broker.disconnects, 1)
        self.assertEqual(broker.connects[0]["will"], ("kilix/available", b"offline", True))

    @unittest.skipUnless(shutil.which("mosquitto") and shutil.which("mosquitto_sub"),
                         "mosquitto is not installed")
    def test_real_broker(self):
        folder = Path(tempfile.mkdtemp(dir=ROOT))
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        (folder / "m.conf").write_text(f"listener {port} 127.0.0.1\nallow_anonymous true\n")
        broker = subprocess.Popen(["mosquitto", "-c", str(folder / "m.conf")],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(broker.wait)
        self.addCleanup(broker.terminate)
        deadline = time.monotonic() + 10
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)
        listener = []

        def subscribe():
            listener.append(subprocess.Popen(
                ["mosquitto_sub", "-h", "127.0.0.1", "-p", str(port), "-t", "kilix/events",
                 "-C", "1", "-W", "15"], stdout=subprocess.PIPE, text=True))
            time.sleep(0.5)
        process, event = self.run_command(port, subscribe)
        try:
            line = listener[0].communicate(timeout=20)[0]
        finally:
            self.stop(process)
        self.assertEqual(json.loads(line)["after"]["id"], str(event))


if __name__ == "__main__":
    try:
        unittest.main()
    finally:
        SCRATCH.cleanup()

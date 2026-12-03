"""Event notifications: the follower, rules and cooldowns, and the command."""
import json
import os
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

import notify  # noqa: E402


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
        person = max((o for o in occurrences if o["kind"] == "object"), key=lambda o: o["score"])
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


if __name__ == "__main__":
    try:
        unittest.main()
    finally:
        SCRATCH.cleanup()

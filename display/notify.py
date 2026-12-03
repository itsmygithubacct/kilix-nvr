"""Deliver recorder events to hooks (and MQTT): `kilix-nvr notify`.

It follows the recorder's event index read-only, so it can stop, restart or
fail without the recorder noticing.  Every event kind becomes an occurrence:
motion when an event opens, each object label, each object label in a zone,
each sound class and each custom detector finding.  Rules in the
configuration file choose occurrences by kind, camera, label, zone, severity
and score, and run a command with the same KNVR_* environment the
recorder's KILIX_NVR_NOTIFY hook receives, with a per-label cooldown.
docs/integrations.md describes the file.
"""
import argparse
import json
import os
import shlex
import signal
import sqlite3
import subprocess
import sys
import time
from collections import OrderedDict
from pathlib import Path

import archive
import notify_mqtt

KINDS = ("motion", "object", "zone", "sound", "custom")
RULE_KEYS = {"name", "command", "kinds", "cameras", "labels", "zones", "severity",
             "min_score", "cooldown", "timeout"}
TOP_KEYS = {"poll_seconds", "catch_up_seconds", "notify", "mqtt"}
HOOKS_MAX = 4


def log(message):
    print(f"kilix-nvr notify: {message}", file=sys.stderr, flush=True)


class ConfigError(ValueError):
    pass


def default_config():
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "kilix-nvr/notify.json"


def private_file(path, what, secret=False):
    """Refuse a file another account could change (or, for a secret, read)."""
    try:
        info = os.stat(path)
    except OSError as exc:
        raise ConfigError(f"cannot read {what} {path}: {exc.strerror}") from None
    if info.st_uid != os.geteuid():
        raise ConfigError(f"{what} {path} must belong to this account")
    if info.st_mode & (0o077 if secret else 0o022):
        raise ConfigError(f"{what} {path} must have mode {'0600' if secret else '0644 or stricter'}")


def strings(value, where):
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ConfigError(f"{where} must be a list of names")
    return value


def number(value, where, low=0.0, high=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < low or \
            (high is not None and value > high):
        raise ConfigError(f"{where} must be a number of at least {low}"
                          + (f" and at most {high}" if high is not None else ""))
    return float(value)


def parse_rule(raw, index):
    where = f"notify[{index}]"
    if not isinstance(raw, dict):
        raise ConfigError(f"{where} must be an object")
    unknown = set(raw) - RULE_KEYS
    if unknown:
        raise ConfigError(f"{where}: unknown setting {sorted(unknown)[0]}")
    command = raw.get("command")
    if isinstance(command, str):
        command = shlex.split(command)
    if not isinstance(command, list) or not command or \
            not all(isinstance(word, str) and word for word in command):
        raise ConfigError(f"{where}.command must be a command line or a list of words")
    rule = dict(name=str(raw.get("name", index)), command=command,
                kinds=strings(raw.get("kinds", list(KINDS)), where + ".kinds"),
                cameras=strings(raw["cameras"], where + ".cameras") if "cameras" in raw else None,
                labels=strings(raw["labels"], where + ".labels") if "labels" in raw else None,
                zones=strings(raw["zones"], where + ".zones") if "zones" in raw else None,
                severity=raw.get("severity"),
                min_score=number(raw.get("min_score", 0), where + ".min_score", 0, 1),
                cooldown=number(raw.get("cooldown", 60), where + ".cooldown"),
                timeout=number(raw.get("timeout", 30), where + ".timeout", 1))
    bad = set(rule["kinds"]) - set(KINDS)
    if bad:
        raise ConfigError(f"{where}.kinds: unknown kind {sorted(bad)[0]}; use {', '.join(KINDS)}")
    if rule["severity"] not in (None, "alert", "detection"):
        raise ConfigError(f"{where}.severity must be alert or detection")
    return rule


def load_config(path):
    path = Path(path)
    private_file(path, "configuration")
    try:
        raw = json.loads(path.read_text())
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"cannot read configuration {path}: {exc}") from None
    except json.JSONDecodeError as exc:
        raise ConfigError(f"configuration {path} is not JSON: {exc.msg} at line {exc.lineno}") from None
    if not isinstance(raw, dict):
        raise ConfigError("the configuration must be a JSON object")
    unknown = set(raw) - TOP_KEYS
    if unknown:
        raise ConfigError(f"unknown setting {sorted(unknown)[0]}")
    rules = raw.get("notify", [])
    if not isinstance(rules, list):
        raise ConfigError("notify must be a list of rules")
    config = dict(poll=number(raw.get("poll_seconds", 1), "poll_seconds", 0.05, 60),
                  catch_up=number(raw.get("catch_up_seconds", 600), "catch_up_seconds"),
                  rules=[parse_rule(rule, i) for i, rule in enumerate(rules)], mqtt=None)
    if raw.get("mqtt") is not None:
        def error(message):
            raise ConfigError(message)
        config["mqtt"] = notify_mqtt.parse(raw["mqtt"], error, private_file)
    return config


# ------------------------------------------------------------------ follower

class Follower:
    """Turns the event index into event changes and occurrences.

    poll() returns (changes, occurrences).  A change is (type, before,
    after) with type new, update or end, as Frigate's events topic has
    them.  An occurrence is something a rule may notify about."""

    def __init__(self, db_path, state_path, catch_up=600):
        self.db_path = Path(db_path)
        self.state_path = Path(state_path)
        self.catch_up = catch_up
        self.cursor = None              # {"event": id, "finding": id}
        self.open = {}                  # event id -> tracked state
        self.saved = None

    def connect(self):
        if not self.db_path.exists():
            return None
        db = sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    def load_cursor(self, db, now):
        try:
            saved = json.loads(self.state_path.read_text())
            cursor = {k: int(saved[k]) for k in ("event", "finding")}
            remembered = saved.get("open")
            remembered = remembered if isinstance(remembered, dict) else {}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            cursor, remembered = None, {}
        if cursor is None:
            # First run: what is already there is history, not news.
            cursor = dict(event=db.execute("SELECT IFNULL(MAX(id),0) FROM event").fetchone()[0],
                          finding=db.execute("SELECT IFNULL(MAX(id),0) FROM finding").fetchone()[0])
        # Events still open at the cursor are followed to their end from
        # what was last delivered about them, or from now when that is lost.
        for row in db.execute("SELECT * FROM event WHERE ended=0 AND id<=? AND started>=?",
                              (cursor["event"], now - self.catch_up)).fetchall():
            try:
                memory = remembered[str(row["id"])]
                self.open[row["id"]] = dict(
                    seen={(k, label, zone): float(score)
                          for k, label, zone, score in memory["seen"]},
                    after=memory["after"])
            except (KeyError, TypeError, ValueError):
                self.track(db, row, now, quiet=True)
        self.cursor = cursor

    def state(self):
        return dict(self.cursor, open={
            str(ident): dict(seen=[[*key, score] for key, score in tracked["seen"].items()],
                             after=tracked["after"])
            for ident, tracked in self.open.items()})

    def save_cursor(self):
        if self.cursor is None:
            return
        state = self.state()
        if state == self.saved:
            return
        self.state_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = self.state_path.with_name(self.state_path.name + ".tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as file:
            json.dump(state, file)
        os.replace(temporary, self.state_path)
        self.saved = state

    def poll(self, now=None):
        now = time.time() if now is None else now
        db = self.connect()
        if db is None:
            return [], []
        try:
            if self.cursor is None:
                self.load_cursor(db, now)
            changes, occurrences = [], []
            for ident in list(self.open):
                row = db.execute("SELECT * FROM event WHERE id=?", (ident,)).fetchone()
                if row is None:            # pruned before it ended
                    del self.open[ident]
                    continue
                self.refresh(db, row, now, changes, occurrences)
            for row in db.execute("SELECT * FROM event WHERE id>? ORDER BY id LIMIT 1000",
                                  (self.cursor["event"],)).fetchall():
                self.cursor["event"] = row["id"]
                if row["started"] < now - self.catch_up:
                    continue
                self.track(db, row, now, changes=changes, occurrences=occurrences)
            for row in db.execute("""SELECT f.*, IFNULL(e.severity,'') AS severity
                    FROM finding f LEFT JOIN event e ON e.id=f.event AND f.event<>0
                    WHERE f.id>? ORDER BY f.id LIMIT 1000""", (self.cursor["finding"],)).fetchall():
                self.cursor["finding"] = row["id"]
                if row["at"] < now - self.catch_up or row["mode"] == "sweep":
                    continue
                finding = finding_payload(row)
                changes.append(("new", None, finding))
                changes.append(("end", finding, finding))
                occurrences.append(dict(kind="custom", camera=row["camera"], label=row["label"],
                                        score=row["score"], at=row["at"], event=row["event"] or "",
                                        finding=row["id"], detector=row["detector"],
                                        mode=row["mode"], zone="", severity=row["severity"],
                                        snapshot=""))
            return changes, occurrences
        finally:
            db.close()

    def track(self, db, row, now, quiet=False, changes=None, occurrences=None):
        self.open[row["id"]] = dict(seen={}, after=None)
        if quiet:
            self.refresh(db, row, now, [], [])
            return
        if row["trigger"] == 0:
            occurrences.append(self.occurrence(row, "motion", "motion", 0.0, "", None))
        self.refresh(db, row, now, changes, occurrences)

    def occurrence(self, row, kind, label, score, zone, snapshot):
        return dict(kind=kind, camera=row["camera"], label=label, score=score,
                    at=row["started"], event=row["id"], finding="", detector="", mode="",
                    zone=zone, severity=row["severity"] if "severity" in row.keys() else "",
                    snapshot=snapshot or "")

    def refresh(self, db, row, now, changes, occurrences):
        state = self.open[row["id"]]
        objects, sounds = {}, {}
        snapshot = db.execute("SELECT path FROM snapshot WHERE event=?", (row["id"],)).fetchone()
        snapshot = snapshot[0] if snapshot else None
        for found in db.execute("""SELECT label, zone, MAX(score) AS score,
                (track>0 OR w>0) AS boxed FROM detection WHERE event=? AND label<>'loiter'
                GROUP BY label, zone, (track>0 OR w>0)""", (row["id"],)):
            label, zone, score = found["label"], found["zone"], found["score"]
            target = objects if found["boxed"] else sounds
            target[label] = max(score, target.get(label, 0.0))
            keys = [("object" if found["boxed"] else "sound", label, "")]
            if found["boxed"] and zone:
                keys.append(("zone", label, zone))
            for key in keys:
                if score > state["seen"].get(key, -1.0):
                    state["seen"][key] = score
                    occurrences.append(self.occurrence(row, key[0], label, score, key[2], snapshot))
        after = event_payload(db, row, objects, sounds, snapshot)
        before = state["after"]
        if before is None:
            changes.append(("new", None, after))
        elif after != before:
            changes.append(("update", before, after))
        state["after"] = after
        if row["ended"]:
            changes.append(("end", after, after))
            del self.open[row["id"]]


def event_payload(db, row, objects, sounds, snapshot):
    """Frigate's event fields where they have a meaning here."""
    keys = row.keys()
    zones = sorted({z for z, in db.execute(
        "SELECT DISTINCT zone FROM detection WHERE event=? AND zone<>''", (row["id"],))})
    if objects:
        label = max(objects, key=objects.get)
        kind = "object"
    elif sounds:
        label = max(sounds, key=sounds.get)
        kind = "sound"
    elif row["trigger"] == 2:
        found = db.execute("SELECT label FROM finding WHERE event=? ORDER BY score DESC LIMIT 1",
                           (row["id"],)).fetchone()
        label, kind = (found[0] if found else "custom"), "custom"
    else:
        label, kind = "motion", "motion"
    clip = db.execute("SELECT 1 FROM media WHERE event=? AND kind='clip'", (row["id"],)).fetchone()
    score = max([*objects.values(), *sounds.values(), 0.0])
    return dict(id=str(row["id"]), camera=row["camera"], label=label, sub_label=None,
                kind=kind, score=score, top_score=score,
                start_time=row["started"], end_time=row["ended"] or None,
                labels=sorted(objects), sounds=sorted(sounds),
                zones=zones, entered_zones=zones, current_zones=[],
                severity=row["severity"] if "severity" in keys else None,
                has_snapshot=bool(snapshot), has_clip=bool(clip), false_positive=False)


def finding_payload(row):
    return dict(id=f"finding-{row['id']}", camera=row["camera"], label=row["label"],
                sub_label=row["detector"], kind="custom", score=row["score"],
                top_score=row["score"], start_time=row["at"], end_time=row["at"],
                labels=[row["label"]], sounds=[], zones=[], entered_zones=[], current_zones=[],
                severity=row["severity"] or None, event=row["event"] or None,
                has_snapshot=False, has_clip=False, false_positive=False)


# ------------------------------------------------------------------ notifier

class Notifier:
    """Runs rule commands for matching occurrences, at most once per rule,
    event and subject, and not again for a camera and label within the
    rule's cooldown."""

    def __init__(self, rules, clock=time.monotonic):
        self.rules = rules
        self.clock = clock
        self.fired = OrderedDict()
        self.last = {}
        self.running = []

    @staticmethod
    def matches(rule, item):
        return (item["kind"] in rule["kinds"]
                and (rule["cameras"] is None or item["camera"] in rule["cameras"])
                and (rule["labels"] is None or item["label"] in rule["labels"])
                and (rule["zones"] is None or item["zone"] in rule["zones"])
                and (rule["severity"] is None or item["severity"] == rule["severity"])
                and float(item["score"] or 0) >= rule["min_score"])

    def handle(self, occurrences):
        for item in occurrences:
            for index, rule in enumerate(self.rules):
                if not self.matches(rule, item):
                    continue
                once = (index, item["event"], item["finding"], item["kind"], item["label"],
                        item["zone"])
                if once in self.fired:
                    continue
                cool = (index, item["camera"], item["label"])
                now = self.clock()
                if cool in self.last and now - self.last[cool] < rule["cooldown"]:
                    continue
                self.fired[once] = True
                while len(self.fired) > 10000:
                    self.fired.popitem(last=False)
                self.last[cool] = now
                self.run(rule, item)

    def run(self, rule, item):
        self.reap()
        if len(self.running) >= HOOKS_MAX:
            log(f"rule {rule['name']}: {HOOKS_MAX} hooks still running; "
                f"skipped {item['kind']} {item['label']} on {item['camera']}")
            return
        environment = dict(os.environ, KNVR_KIND=item["kind"], KNVR_CAMERA=item["camera"],
                           KNVR_LABEL=item["label"], KNVR_SCORE=f"{float(item['score'] or 0):.2f}",
                           KNVR_AT=str(int(item["at"])), KNVR_EVENT=str(item["event"]),
                           KNVR_FINDING=str(item["finding"]), KNVR_ZONE=item["zone"],
                           KNVR_SEVERITY=item["severity"] or "", KNVR_DETECTOR=item["detector"],
                           KNVR_MODE=item["mode"], KNVR_SNAPSHOT=item["snapshot"],
                           KNVR_RULE=rule["name"])
        try:
            process = subprocess.Popen(rule["command"], env=environment, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       start_new_session=True)
        except OSError as exc:
            log(f"rule {rule['name']}: cannot run {rule['command'][0]}: {exc.strerror}")
            return
        self.running.append((process, self.clock() + rule["timeout"], rule["name"]))

    def reap(self):
        still = []
        for process, deadline, name in self.running:
            if process.poll() is not None:
                continue
            if self.clock() >= deadline:
                log(f"rule {name}: hook still running after its timeout; stopped it")
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except OSError:
                    pass
                process.wait()
                continue
            still.append((process, deadline, name))
        self.running = still


# ------------------------------------------------------------------ service

def service_word(value):
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("Control character in service configuration")
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%') + '"'


def install(config_path):
    units = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd/user"
    units.mkdir(parents=True, exist_ok=True)
    command = [os.environ["KILIX_NVR_EXECUTABLE"], "notify", "--config",
               str(Path(config_path).resolve())]
    env = "".join("Environment=" + service_word(k + "=" + os.environ[k]) + "\n"
                  for k in ("KILIX_NVR_HOME", "KILIX_RTSP_HOME") if k in os.environ)
    unit = units / "kilix-nvr-notify.service"
    unit.write_text("[Unit]\nDescription=Kilix recorder notifications and MQTT\n"
                    "[Service]\n" + env + "ExecStart=:" + " ".join(map(service_word, command))
                    + "\nRestart=on-failure\nRestartSec=5\nUMask=0077\n"
                    "[Install]\nWantedBy=default.target\n")
    for action in (["daemon-reload"], ["enable", unit.name], ["restart", unit.name]):
        subprocess.run(["systemctl", "--user", *action], check=True)


def describe(config):
    lines = [f"{len(config['rules'])} notification rule(s)"]
    for rule in config["rules"]:
        lines.append(f"  {rule['name']}: {', '.join(rule['kinds'])} -> {rule['command'][0]}")
    lines.append(notify_mqtt.describe(config["mqtt"]) if config["mqtt"] else "MQTT off")
    return "\n".join(lines)


class CameraNames:
    """Configured cameras, read at most once a minute."""

    def __init__(self):
        self.names, self.expires, self.problem = set(), 0.0, None

    def __call__(self):
        if time.monotonic() >= self.expires:
            self.expires = time.monotonic() + 60
            try:
                self.names = set(archive.cameras())
                self.problem = None
            except (OSError, ValueError) as exc:
                if str(exc) != self.problem:
                    self.problem = str(exc)
                    log(f"camera definitions unavailable: {exc}")
        return self.names


class Service:
    def __init__(self, config):
        self.config = config
        self.follower = Follower(archive.ROOT / "state/events.db",
                                 archive.ROOT / "state/notify-cursor.json", config["catch_up"])
        self.notifier = Notifier(config["rules"])
        self.publisher = None
        if config["mqtt"]:
            self.publisher = notify_mqtt.Publisher(config["mqtt"], archive.ROOT, CameraNames(), log)
        self.stopping = False

    def step(self):
        now = time.time()
        changes, occurrences = self.follower.poll(now)
        self.notifier.handle(occurrences)
        self.notifier.reap()
        if self.publisher:
            db = self.follower.connect()
            try:
                self.publisher.step(changes, db, now)
            finally:
                if db is not None:
                    db.close()
        self.follower.save_cursor()
        return changes

    def run(self):
        for signum in (signal.SIGTERM, signal.SIGINT):
            signal.signal(signum, lambda *_: setattr(self, "stopping", True))
        log("following " + str(self.follower.db_path) + "; " + describe(self.config).splitlines()[0])
        problem = None
        while not self.stopping:
            try:
                self.step()
                problem = None
            except sqlite3.Error as exc:
                if str(exc) != problem:     # once per distinct outage, not per poll
                    problem = str(exc)
                    log(f"event index unavailable: {problem}")
            time.sleep(self.config["poll"])
        if self.publisher:
            self.publisher.close()


def main():
    parser = argparse.ArgumentParser(prog="kilix-nvr notify",
                                     description="Send recorder events to hooks and MQTT")
    parser.add_argument("--config", default=str(default_config()), help="settings file")
    parser.add_argument("action", nargs="?", default="run", choices=["run", "check", "install-service"])
    args = parser.parse_args()
    os.umask(0o077)
    config = load_config(args.config)
    if args.action == "check":
        print(describe(config))
        return
    if args.action == "install-service":
        return install(args.config)
    Service(config).run()


if __name__ == "__main__":
    try:
        main()
    except (ConfigError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(f"kilix-nvr notify: {exc}")
    except KeyboardInterrupt:
        pass

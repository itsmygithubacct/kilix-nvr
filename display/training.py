"""Training projects for custom detectors (docs/custom-detectors.md).

The workflow, one step per section below:

  frames    pulled from the recorder (motion clips, detections, findings,
            full video) or imported, stored once by content hash;
  labels    boxes per class, confirmed negatives, and the current model's
            proposals accepted or rejected - the review loop;
  datasets  frozen COCO exports with a sha256, split by capture date so
            validation stays untouched, rare classes oversampled in
            training only;
  jobs      train / evaluate / export / video review, run in the
            background on this machine or a configured GPU host, with
            progress;
  models    each version kept with its hashes, metrics and a note of why
            it was selected;
  install   a chosen model packaged as a kilix-detect-NAME command and
            attached to cameras.

Everything a project holds - pictures of the owner's property, pets and
people - lives under the private training home, never in a repository.
This module holds no GUI code: train_ui.py drives it, and so do the tests.
"""

import datetime
import fcntl
import hashlib
from functools import lru_cache
import io
import json
import os
import re
import shlex
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,30}")
CLASS = re.compile(r"[^\s,]{1,40}")
VALIDATION_SHARE = 0.2
IMAGE_FIELDS = ("id", "file", "width", "height", "camera", "captured", "source", "hint",
                "negative", "done")
JOB_KINDS = ("train", "evaluate", "export", "review")
# What kilix-coral-export adds to a model that the recorder needs.
CORAL_FILES = ("model_edgetpu.tflite", "coral.json")


@lru_cache(maxsize=32)
def export_digest(path, inode, size, changed):
    # Keyed by file identity and change time so refreshing the picker does
    # not rehash every checkpoint.
    return file_sha256(path)


def ready_export(directory):
    graph = directory / "model.onnx"
    try:
        info = graph.stat()
        manifest = json.loads((directory / "manifest.json").read_text())
        if not graph.is_file() or not isinstance(manifest, dict):
            return False
        expected = manifest.get("onnx_sha256")
        # Other trainer implementations can omit this optional digest.
        return expected is None or expected == export_digest(graph, info.st_ino, info.st_size, info.st_ctime_ns)
    except (OSError, ValueError):
        return False


class Problem(Exception):
    """A refusal to show the user as it is."""


def validate_class(name):
    if not CLASS.fullmatch(name or ""):
        raise Problem("A class name is 1-40 characters with no spaces or commas.")


def home():
    root = Path(os.environ.get("KILIX_TRAIN_HOME",
                               "~/.local/share/kilix-nvr/training")).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    return root


def settings_path():
    base = Path(os.environ.get("XDG_CONFIG_HOME", "~/.config")).expanduser()
    return base / "kilix-nvr" / "training.json"


DEFAULT_SETTINGS = {
    # Where training runs: "" is this machine, else an ssh destination
    # (a host alias from ~/.ssh/config).  Nothing is hardcoded.
    "train_host": "",
    "remote_dir": "~/.cache/kilix-nvr-train",
    # The trainer contract (docs/custom-detectors.md): a command taking
    # train | evaluate | export.  Split on spaces.
    "trainer": "kilix-train-yolox",
    # Python with onnxruntime and numpy, used to run models here (proposals,
    # video review) and on the recorder once installed.
    "runtime_python": "python3",
    # Where the recorder runs: "" here, else ssh destination.  The camera
    # wall's recorder_ssh is used when this is unset.
    "recorder_ssh": None,
    # Python with numpy + onnxruntime on the recorder, when it differs from
    # runtime_python here.
    "recorder_python": "",
    # Automatic retraining (kilix-nvr train --auto): how long verdicts must
    # be quiet before a round starts, epochs of fine-tuning per round, and
    # whether to restart the recorder so an accepted model takes effect.
    "auto_quiet_minutes": 10,
    "auto_epochs": 30,
    "restart_recorder": True,
    # How often to pull verdicts, and the least time between automatic
    # rounds; a retrain asked for from the wall skips both.
    "auto_pull_minutes": 20,
    "auto_round_minutes": 60,
    # Run where the recorder is after restarting it, e.g. to restart a
    # camera wall so it reads the recorder afresh.
    "after_restart": "",
    # Build an Edge TPU copy after each export (tools/kilix-coral-export,
    # split on spaces, given MODEL_DIR DATASET_DIR), e.g. "PYTHON
    # kilix-coral-export --compiler PATH".  Empty: CPU only.  The recorder
    # uses it only when coral.json says it scored close to model.onnx.
    "coral_export": "",
}


def load_settings():
    values = dict(DEFAULT_SETTINGS)
    try:
        saved = json.loads(settings_path().read_text())
        if not isinstance(saved, dict):
            raise ValueError("expected a settings object")
        values.update(saved)
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        raise Problem(f"Cannot read training settings at {settings_path()}.") from exc
    if values.get("recorder_ssh") is None:
        wall = settings_path().with_name("display.json")
        try:
            values["recorder_ssh"] = json.loads(wall.read_text()).get("recorder_ssh") or ""
        except (OSError, ValueError):
            values["recorder_ssh"] = ""
    return values


def save_settings(values):
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    keep = {k: values.get(k, v) for k, v in DEFAULT_SETTINGS.items()}
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as stream:
        stage = Path(stream.name)
        try:
            json.dump(keep, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(stage, path)
        finally:
            stage.unlink(missing_ok=True)



def sha256(data):
    return hashlib.sha256(data).hexdigest()


def file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def png_size(data):
    if len(data) < 33 or data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        raise Problem("Frames must be PNG images.")
    try:
        from PIL import Image
    except ImportError:
        # PNG import also works on headless recorders without Pillow.
        decoded = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-xerror",
                                  "-f", "image2pipe", "-c:v", "png", "-i", "pipe:0",
                                  "-frames:v", "1", "-f", "null", "-"],
                                 input=data, capture_output=True, timeout=30)
        if decoded.returncode or decoded.stderr:
            raise Problem("The PNG frame could not be decoded.")
    else:
        try:
            with Image.open(io.BytesIO(data)) as frame:
                frame.verify()
            with Image.open(io.BytesIO(data)) as frame:
                frame.load()
        except (OSError, SyntaxError, ValueError, struct.error, Image.DecompressionBombError) as exc:
            raise Problem("The PNG frame could not be decoded.") from exc
    return struct.unpack(">II", data[16:24])


def projects():
    return sorted(p.name for p in home().iterdir()
                  if (p / "project.db").is_file())


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS class (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS image (
  id INTEGER PRIMARY KEY,
  sha256 TEXT NOT NULL UNIQUE,
  file TEXT NOT NULL,
  width INTEGER NOT NULL, height INTEGER NOT NULL,
  camera TEXT NOT NULL DEFAULT '',
  captured REAL NOT NULL,
  source TEXT NOT NULL DEFAULT '',
  hint TEXT NOT NULL DEFAULT '',
  negative INTEGER NOT NULL DEFAULT 0,
  done INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS box (
  id INTEGER PRIMARY KEY,
  image INTEGER NOT NULL REFERENCES image(id) ON DELETE CASCADE,
  class INTEGER NOT NULL REFERENCES class(id),
  x REAL NOT NULL, y REAL NOT NULL, w REAL NOT NULL, h REAL NOT NULL,
  origin TEXT NOT NULL DEFAULT 'drawn'
);
CREATE TABLE IF NOT EXISTS proposal (
  id INTEGER PRIMARY KEY,
  image INTEGER NOT NULL REFERENCES image(id) ON DELETE CASCADE,
  model TEXT NOT NULL,
  class INTEGER NOT NULL,
  score REAL NOT NULL,
  x REAL NOT NULL, y REAL NOT NULL, w REAL NOT NULL, h REAL NOT NULL,
  state TEXT NOT NULL DEFAULT 'pending'
);
CREATE TABLE IF NOT EXISTS split (day TEXT PRIMARY KEY, part TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS verdict_import (
  finding INTEGER PRIMARY KEY,      -- the recorder's finding id
  decided REAL NOT NULL,            -- when the verdict was given
  image INTEGER NOT NULL,
  box INTEGER NOT NULL DEFAULT 0,
  proposal INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS source_verdict (
  identity TEXT PRIMARY KEY, decided REAL NOT NULL,
  image INTEGER NOT NULL REFERENCES image(id) ON DELETE CASCADE,
  box INTEGER REFERENCES box(id) ON DELETE SET NULL,
  proposal INTEGER REFERENCES proposal(id) ON DELETE SET NULL
);
"""


class Project:
    """One detector's training data, datasets, jobs and models."""

    def __init__(self, name, create=False, classes=()):
        if not NAME.fullmatch(name or ""):
            raise Problem("Project names are lower-case letters, digits, - and _ (up to 31).")
        self.name = name
        self.root = home() / name
        exists = (self.root / "project.db").is_file()
        if not exists and not create:
            raise Problem(f"No training project {name}.")
        if exists and create:
            raise Problem(f"Training project {name} already exists.")
        classes = list(classes)
        for label in classes:
            validate_class(label)
        for sub in ("", "images", "datasets", "models", "jobs"):
            (self.root / sub).mkdir(exist_ok=True)
        os.chmod(self.root, 0o700)
        self.db = sqlite3.connect(self.root / "project.db", check_same_thread=False)
        self.lock = threading.RLock()
        with self.lock, self.db:
            self.db.executescript(SCHEMA)
            self.db.execute("PRAGMA foreign_keys=ON")
            columns = {r[1] for r in self.db.execute("PRAGMA table_info(source_verdict)")}
            if "decision" not in columns:
                self.db.execute("ALTER TABLE source_verdict ADD COLUMN decision TEXT")
            self.db.executemany("INSERT OR IGNORE INTO class(name) VALUES (?)",
                                ((label,) for label in classes))
        self.jobs = {}
        self._job_index_time = None
        self._job_dirs = []
        self._finished_status = {}

    def close(self):
        self.db.close()

    # ------------------------------------------------------------- classes

    def classes(self):
        """Class names in id order: index i is class i to the detector."""
        with self.lock:
            return [n for (n,) in self.db.execute("SELECT name FROM class ORDER BY id")]

    def add_class(self, name):
        validate_class(name)
        with self.lock, self.db:
            self.db.execute("INSERT OR IGNORE INTO class(name) VALUES (?)", (name,))
        return self.classes().index(name)

    def rename_class(self, old, new):
        validate_class(new)
        with self.lock, self.db:
            if self.db.execute("UPDATE class SET name=? WHERE name=?", (new, old)).rowcount != 1:
                raise Problem(f"No class {old}.")

    def class_id(self, name):
        with self.lock:
            row = self.db.execute("SELECT id FROM class WHERE name=?", (name,)).fetchone()
        if not row:
            raise Problem(f"No class {name}.")
        return row[0]

    # -------------------------------------------------------------- frames

    def add_frame(self, data, camera="", captured=None, source="", hint=""):
        """Store a PNG once; returns (image id, True if new)."""
        width, height = png_size(data)
        digest = sha256(data)
        with self.lock, self.db:
            row = self.db.execute("SELECT id FROM image WHERE sha256=?", (digest,)).fetchone()
            if row:
                return row[0], False
            name = digest[:20] + ".png"
            path = self.root / "images" / name
            path.write_bytes(data)
            os.chmod(path, 0o600)
            cursor = self.db.execute(
                """INSERT INTO image(sha256, file, width, height, camera, captured, source, hint)
                VALUES (?,?,?,?,?,?,?,?)""",
                (digest, name, width, height, camera,
                 time.time() if captured is None else float(captured), source, hint))
            return cursor.lastrowid, True

    def pull(self, sources, camera, start, end, kinds="motion+detection+finding+recording",
             limit=50, step=30, progress=None, cancel=None):
        """Fetch candidate frames from the recorder through `sources`
        (display.Sources or anything with its archive())."""
        rows = sources.archive("candidates", camera, f"{start},{end},{kinds},{limit},{step}")
        added = 0
        for index, row in enumerate(rows):
            if cancel and cancel.is_set():
                break
            data = sources.archive("frame", camera, "%.3f|%s" % (row["offset"], row["path"]))
            if data:
                _, new = self.add_frame(data, camera, row["at"], row["kind"], row.get("label", ""))
                added += new
            if progress:
                progress((index + 1) / max(1, len(rows)), f"{index + 1}/{len(rows)} frames")
        return added, len(rows)

    def import_files(self, paths, camera=""):
        added = 0
        for path in paths:
            data = Path(path).read_bytes()
            if data[:8] != b"\x89PNG\r\n\x1a\n":
                data = to_png(path)
            _, new = self.add_frame(data, camera, Path(path).stat().st_mtime, "import",
                                    Path(path).name)
            added += new
        return added

    def images(self, state="all", camera=None):
        """Image rows as dicts.  state: all, todo, labelled, negative, review."""
        where, args = [], []
        if camera:
            where.append("camera=?")
            args.append(camera)
        if state == "todo":
            where.append("done=0")
        elif state == "labelled":
            where.append("done=1 AND negative=0")
        elif state == "negative":
            where.append("negative=1")
        elif state == "review":
            where.append("EXISTS (SELECT 1 FROM proposal p WHERE p.image=image.id AND p.state='pending')")
        query = "SELECT " + ", ".join(IMAGE_FIELDS) + " FROM image"
        if where:
            query += " WHERE " + " AND ".join(where)
        with self.lock:
            return [dict(zip(IMAGE_FIELDS, r)) for r in self.db.execute(query + " ORDER BY captured, id", args)]

    def image(self, image_id):
        with self.lock:
            row = self.db.execute("SELECT " + ", ".join(IMAGE_FIELDS) + " FROM image WHERE id=?",
                                  (image_id,)).fetchone()
        if row is None:
            raise Problem("That frame is gone.")
        return dict(zip(IMAGE_FIELDS, row))

    def image_path(self, image_id):
        return self.root / "images" / self.image(image_id)["file"]

    def remove_image(self, image_id):
        path = self.image_path(image_id)
        with self.lock, self.db:
            self.db.execute("DELETE FROM image WHERE id=?", (image_id,))
        path.unlink(missing_ok=True)

    # -------------------------------------------------------------- labels

    def boxes(self, image_id):
        names = self.classes()
        with self.lock:
            rows = self.db.execute(
                """SELECT b.id, c.name, b.x, b.y, b.w, b.h, b.origin FROM box b
                JOIN class c ON c.id=b.class WHERE b.image=? ORDER BY b.id""", (image_id,))
            return [{"id": i, "label": n, "class": names.index(n), "box": [x, y, w, h],
                     "origin": o} for i, n, x, y, w, h, o in rows]

    def _clip(self, image_id, box):
        image = self.image(image_id)
        x, y, w, h = (float(v) for v in box)
        if w < 0:
            x, w = x + w, -w
        if h < 0:
            y, h = y + h, -h
        right, bottom = min(x + w, image["width"]), min(y + h, image["height"])
        x, y = max(0.0, x), max(0.0, y)
        w, h = right - x, bottom - y
        if w < 2 or h < 2:
            raise Problem("A box must be at least 2 pixels each way inside the frame.")
        return x, y, w, h

    def add_box(self, image_id, label, box, origin="drawn"):
        x, y, w, h = self._clip(image_id, box)
        if label not in self.classes():
            self.add_class(label)
        cid = self.class_id(label)
        with self.lock, self.db:
            cursor = self.db.execute(
                "INSERT INTO box(image, class, x, y, w, h, origin) VALUES (?,?,?,?,?,?,?)",
                (image_id, cid, x, y, w, h, origin))
            self.db.execute("UPDATE image SET negative=0, done=1 WHERE id=?", (image_id,))
            return cursor.lastrowid

    def move_box(self, box_id, box=None, label=None):
        with self.lock, self.db:
            row = self.db.execute("SELECT image FROM box WHERE id=?", (box_id,)).fetchone()
            if not row:
                raise Problem("That box is gone.")
            if box is not None:
                x, y, w, h = self._clip(row[0], box)
                self.db.execute("UPDATE box SET x=?, y=?, w=?, h=? WHERE id=?", (x, y, w, h, box_id))
            if label is not None:
                if label not in self.classes():
                    self.add_class(label)
                self.db.execute("UPDATE box SET class=? WHERE id=?", (self.class_id(label), box_id))

    def remove_box(self, box_id):
        with self.lock, self.db:
            row = self.db.execute("SELECT image FROM box WHERE id=?", (box_id,)).fetchone()
            self.db.execute("DELETE FROM box WHERE id=?", (box_id,))
            if row and not self.db.execute("SELECT 1 FROM box WHERE image=?", row).fetchone():
                self.db.execute("UPDATE image SET done=0 WHERE id=?", row)

    def mark_negative(self, image_id, negative=True):
        """A confirmed negative: none of the classes is in this frame."""
        with self.lock, self.db:
            if negative:
                self.db.execute("DELETE FROM box WHERE image=?", (image_id,))
                self.db.execute(
                    "UPDATE proposal SET state='rejected' WHERE image=? AND state='pending'",
                    (image_id,))
            self.db.execute("UPDATE image SET negative=?, done=? WHERE id=?",
                            (int(negative), int(negative), image_id))

    def skip(self, image_id):
        """Leave a frame out of datasets without calling it negative."""
        with self.lock, self.db:
            self.db.execute("UPDATE image SET done=0, negative=0 WHERE id=?", (image_id,))
            self.db.execute("DELETE FROM box WHERE image=?", (image_id,))

    # ------------------------------------------------------- review loop

    def proposals(self, image_id, state="pending"):
        with self.lock:
            rows = self.db.execute(
                """SELECT id, model, class, score, x, y, w, h, state FROM proposal
                WHERE image=? AND (?='' OR state=?) ORDER BY score DESC""",
                (image_id, state, state)).fetchall()
        names = self.classes()
        return [{"id": i, "model": m, "class": c,
                 "label": names[c] if 0 <= c < len(names) else f"class {c}",
                 "score": s, "box": [x, y, w, h], "state": st}
                for i, m, c, s, x, y, w, h, st in rows]

    def add_proposals(self, image_id, model, detections):
        """detections: (class, score, x, y, w, h) in pixels."""
        with self.lock, self.db:
            self.db.execute("DELETE FROM proposal WHERE image=? AND model=? AND state='pending'",
                            (image_id, model))
            for c, s, x, y, w, h in detections:
                self.db.execute(
                    """INSERT INTO proposal(image, model, class, score, x, y, w, h)
                    VALUES (?,?,?,?,?,?,?,?)""", (image_id, model, int(c), s, x, y, w, h))

    def accept(self, proposal_id, label=None):
        """The model was right (optionally about another class): keep it as a box."""
        with self.lock:
            row = self.db.execute(
                "SELECT image, class, x, y, w, h FROM proposal WHERE id=?", (proposal_id,)).fetchone()
        if not row:
            raise Problem("That proposal is gone.")
        image_id, c, x, y, w, h = row
        names = self.classes()
        if label is None:
            if not 0 <= c < len(names):
                raise Problem("Name the class before accepting this box.")
            label = names[c]
        box = self.add_box(image_id, label, (x, y, w, h), origin="accepted")
        with self.lock, self.db:
            self.db.execute("UPDATE proposal SET state='accepted' WHERE id=?", (proposal_id,))
        return box

    def reject(self, proposal_id):
        """The model was wrong.  A frame whose every proposal is rejected and
        that has no boxes becomes a negative - a hard one, which is the
        most useful kind."""
        with self.lock, self.db:
            row = self.db.execute("SELECT image FROM proposal WHERE id=?", (proposal_id,)).fetchone()
            if not row:
                raise Problem("That proposal is gone.")
            self.db.execute("UPDATE proposal SET state='rejected' WHERE id=?", (proposal_id,))
            pending = self.db.execute(
                "SELECT 1 FROM proposal WHERE image=? AND state='pending'", row).fetchone()
            boxed = self.db.execute("SELECT 1 FROM box WHERE image=?", row).fetchone()
            if not pending and not boxed:
                self.db.execute("UPDATE image SET negative=1, done=1 WHERE id=?", row)

    def propose(self, model, image_ids, settings=None, floor=0.25, progress=None, cancel=None):
        """Run a model version over frames and store its boxes as proposals."""
        settings = settings or load_settings()
        directory = self.model_dir(model)
        done = 0
        for image_id in image_ids:
            if cancel and cancel.is_set():
                break
            path = self.image_path(image_id)
            found = run_model(directory, path, settings, floor)
            self.add_proposals(image_id, model, found)
            done += 1
            if progress:
                progress(done / max(1, len(image_ids)), f"{done}/{len(image_ids)} frames")
        return done

    def forget_import(self, image_id, box, proposal):
        """Undo only annotations still owned by this verdict."""
        with self.lock:
            removed = self.db.execute("DELETE FROM box WHERE id=? AND image=?",
                                      (box, image_id)).rowcount
            removed += self.db.execute("DELETE FROM proposal WHERE id=? AND image=?",
                                       (proposal, image_id)).rowcount
            if removed and not self.db.execute("SELECT 1 FROM box WHERE image=?", (image_id,)).fetchone():
                rejected = self.db.execute(
                    "SELECT 1 FROM proposal WHERE image=? AND state='rejected'", (image_id,)).fetchone()
                pending = self.db.execute(
                    "SELECT 1 FROM proposal WHERE image=? AND state='pending'", (image_id,)).fetchone()
                negative = int(bool(rejected and not pending))
                self.db.execute("UPDATE image SET done=?, negative=? WHERE id=?",
                                (negative, negative, image_id))

    @staticmethod
    def verdict_identity(recorder, row):
        fields = ("id", "camera", "detector", "at", "mode", "label", "x", "y", "w", "h")
        return json.dumps([getattr(recorder, "host", ""), *[row[key] for key in fields]])

    def migrate_verdict(self, row, identity):
        # Historical imports predate source identities. Only claim an annotation
        # when both its frame provenance and its recorded origin still agree.
        with self.lock, self.db:
            old = self.db.execute("""
                SELECT v.decided, i.id, b.id, p.id FROM verdict_import v
                JOIN image i ON i.id=v.image
                LEFT JOIN box b ON b.id=v.box AND b.image=i.id AND b.origin IN ('agreed','corrected')
                LEFT JOIN proposal p ON p.id=v.proposal AND p.image=i.id AND p.model='wall'
                WHERE v.finding=? AND i.camera=? AND i.captured=? AND i.source='verdict'
                AND substr(i.hint,1,?)=?""", (row["id"], row["camera"], row["at"],
                    len(row["detector"]) + 2, row["detector"] + ": ")).fetchone()
            if old:
                self.db.execute("INSERT OR IGNORE INTO source_verdict(identity,decided,image,box,proposal) VALUES (?,?,?,?,?)",
                                (identity, *old))
                self.db.execute("DELETE FROM verdict_import WHERE finding=?", (row["id"],))
            return old

    def import_verdicts(self, recorder, detector=None, progress=None, cancel=None):
        """Turn verdicts given on the camera wall into labels.

        Right: the finding's box becomes a box of its class.  "It is X": a
        box of class X.  Wrong: the box becomes a rejected proposal, so a
        frame with nothing else labelled is a hard negative.  A verdict
        changed since the last import replaces what the old one added.
        Returns counts by outcome."""
        rows = recorder.archive("verdicts", detector or self.name) or []
        outcome = Counter()
        with self.lock:
            done = {f: (d, i, b, p) for f, d, i, b, p in
                    self.db.execute("SELECT identity, decided, image, box, proposal FROM source_verdict")}
        # A verdict cleared on the wall takes back what it added.  Only
        # findings that still exist without a verdict count: one that aged
        # out of retention keeps its label, since the label is the point.
        try:
            unjudged = recorder.archive("unjudged", detector or self.name) or []
            cleared = set()
            for row in unjudged:
                if not isinstance(row, dict):
                    continue  # bare legacy IDs cannot safely identify a retraction
                key = self.verdict_identity(recorder, row)
                if key not in done:
                    old = self.migrate_verdict(row, key)
                    if old:
                        done[key] = old
                if key in done:
                    cleared.add(key)
        except Problem:
            cleared = set()             # an older recorder: nothing to take back
        for finding in cleared:
            with self.lock, self.db:
                self.db.execute("BEGIN IMMEDIATE")
                current = self.db.execute("SELECT decided,image,box,proposal FROM source_verdict WHERE identity=?",
                                          (finding,)).fetchone()
                snapshot = done.pop(finding)
                if not current or current[0] != snapshot[0]:
                    continue
                self.forget_import(*current[1:])
                self.db.execute("DELETE FROM source_verdict WHERE identity=?", (finding,))
            outcome["cleared"] += 1
        for index, row in enumerate(rows):
            if cancel and cancel.is_set():
                break
            identity = self.verdict_identity(recorder, row)
            previous = done.get(identity) or self.migrate_verdict(row, identity)
            decision = json.dumps([row["verdict"], row["correct"], row["label"]])
            with self.lock:
                known = self.db.execute("SELECT decided,decision FROM source_verdict WHERE identity=?",
                                        (identity,)).fetchone()
            if known and (known[0] > row["decided"] or known == (row["decided"], decision)):
                outcome["unchanged"] += 1
                continue
            label = row["correct"] or row["label"]
            if not CLASS.fullmatch(label):
                outcome["invalid class"] += 1
                continue
            if previous and self.image_path(previous[1]).is_file():
                image_id = previous[1]
            else:
                try:
                    stamp = f"{row['id']}|{row['at']}"
                    data = recorder.archive("finding_frame", row["camera"], stamp)
                except Problem:
                    outcome["video expired"] += 1
                    continue
                said = (f"confirmed {label}" if row["verdict"] == "agree" else
                        f"{label}, not {row['label']}" if row["correct"] else f"not {label}")
                image_id, _ = self.add_frame(data, row["camera"], row["at"], "verdict",
                                             f"{row['detector']}: {said}")
            box = None
            if row.get("frame_w") and row.get("frame_h") and row["w"] > 0 and row["h"] > 0:
                image = self.image(image_id)
                sx, sy = image["width"] / row["frame_w"], image["height"] / row["frame_h"]
                try:
                    box = self._clip(image_id, (row["x"] * sx, row["y"] * sy, row["w"] * sx, row["h"] * sy))
                except Problem:
                    outcome["invalid box"] += 1
                    continue
            with self.lock, self.db:
                self.db.execute("BEGIN IMMEDIATE")
                current = self.db.execute(
                    "SELECT decided,image,box,proposal,decision FROM source_verdict WHERE identity=?",
                    (identity,)).fetchone()
                if current and (current[0] > row["decided"] or
                                (current[0] == row["decided"] and current[4] == decision)):
                    outcome["unchanged"] += 1
                    continue
                if current:
                    self.forget_import(*current[1:4])
                box_id = proposal_id = None
                result = "needs a box drawn"
                if box:
                    self.db.execute("INSERT OR IGNORE INTO class(name) VALUES (?)", (label,))
                    if row["verdict"] == "agree" or row["correct"]:
                        result = "agreed" if row["verdict"] == "agree" else "corrected"
                        box_id = self.db.execute(
                            "INSERT INTO box(image,class,x,y,w,h,origin) VALUES (?,?,?,?,?,?,?)",
                            (image_id, self.class_id(label), *box, result)).lastrowid
                        self.db.execute("UPDATE image SET negative=0,done=1 WHERE id=?", (image_id,))
                    else:
                        result = "rejected"
                        proposal_id = self.db.execute("""
                            INSERT INTO proposal(image,model,class,score,x,y,w,h,state)
                            VALUES (?,'wall',?,?,?,?,?,?,'rejected')""",
                            (image_id, self.classes().index(label), row["score"], *box)).lastrowid
                        self.db.execute("""UPDATE image SET negative=1,done=1 WHERE id=? AND
                            NOT EXISTS (SELECT 1 FROM box WHERE image=?) AND NOT EXISTS
                            (SELECT 1 FROM proposal WHERE image=? AND state='pending')""",
                            (image_id, image_id, image_id))
                self.db.execute("""INSERT OR REPLACE INTO source_verdict
                    (identity,decided,image,box,proposal,decision) VALUES (?,?,?,?,?,?)""",
                    (identity, row["decided"], image_id, box_id, proposal_id, decision))
            outcome[result] += 1
            if progress:
                progress((index + 1) / max(1, len(rows)), f"{index + 1}/{len(rows)} verdicts")
        return dict(outcome)

    def counts(self):
        """What the labels add up to: per class boxes and images, negatives."""
        names = self.classes()
        boxes, images = Counter(), Counter()
        with self.lock:
            for name, n, m in self.db.execute(
                    """SELECT c.name, COUNT(*), COUNT(DISTINCT b.image) FROM box b
                    JOIN class c ON c.id=b.class GROUP BY c.name"""):
                boxes[name], images[name] = n, m
            totals = self.db.execute(
                """SELECT COUNT(*), SUM(done=1 AND negative=0), SUM(negative=1), SUM(done=0)
                FROM image""").fetchone()
            pending = self.db.execute(
                "SELECT COUNT(DISTINCT image) FROM proposal WHERE state='pending'").fetchone()[0]
        return {"classes": {n: {"boxes": boxes[n], "images": images[n]} for n in names},
                "images": totals[0] or 0, "labelled": totals[1] or 0,
                "negatives": totals[2] or 0, "todo": totals[3] or 0, "review": pending}

    # ------------------------------------------------------------ datasets

    def _day(self, captured):
        return datetime.datetime.fromtimestamp(captured).strftime("%Y-%m-%d")

    def splits(self, rows):
        """Assign each capture day to train or val, once and for good.

        A day already used for validation stays validation in every later
        dataset, so a model is never scored on frames an earlier version
        trained on.  New days are drawn in a stable hashed order until about
        a fifth of the frames validate, then any class still missing from
        validation borrows the smallest new day that has it.
        """
        with self.lock:
            fixed = dict(self.db.execute("SELECT day, part FROM split"))
        by_day = defaultdict(list)
        for row in rows:
            by_day[self._day(row["captured"])].append(row)
        parts = {d: fixed[d] for d in by_day if d in fixed}
        fresh = sorted((d for d in by_day if d not in fixed), key=lambda d: sha256(d.encode()))
        val = sum(len(by_day[d]) for d, p in parts.items() if p == "val")
        total = sum(len(v) for v in by_day.values())
        for index, day in enumerate(fresh):
            can_hold_out = index + 1 < len(fresh) or "train" in parts.values()
            if val < VALIDATION_SHARE * total and can_hold_out:
                parts[day] = "val"
                val += len(by_day[day])
            else:
                parts[day] = "train"
        for name in self.classes():
            has = {d for d, rs in by_day.items() if any(name in r["labels"] for r in rs)}
            if any(parts[d] == "val" for d in has):
                continue
            movable = sorted((d for d in has if d not in fixed and parts[d] == "train"),
                             key=lambda d: len(by_day[d]))
            # Only if training keeps the class too.
            if len([d for d in has if parts[d] == "train"]) > 1 and movable:
                parts[movable[0]] = "val"
        return parts

    def freeze(self, note="", repeat_cap=8):
        """Freeze the labelled frames into the next dataset version.

        Writes datasets/dNNN/ with COCO train/val annotations, the images,
        a manifest of every image's sha256, a balanced training file and an
        audit; then a zip of it and that zip's sha256, the identity a model
        records.  Refuses when there is nothing to validate on.
        """
        names = self.classes()
        if not names:
            raise Problem("Name at least one class first.")
        rows = []
        for image in self.images():
            if not image["done"]:
                continue
            image["labels"] = {b["label"] for b in self.boxes(image["id"])}
            image["boxes"] = self.boxes(image["id"])
            rows.append(image)
        if not any(r["labels"] for r in rows):
            raise Problem("Label some frames first.")
        directory = self.root / "datasets"
        # Serialize the allocation and the publication of all version artifacts.
        lock = os.open(directory, os.O_DIRECTORY)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            parts = self.splits(rows)
            version = next_version(directory, "d")
            with tempfile.TemporaryDirectory(prefix=".freeze-", dir=directory) as staging:
                out = Path(staging) / version
                audit = self._export_dataset(out, names, rows, parts, note, repeat_cap)
                published = []
                try:
                    for suffix in (".zip", ".zip.sha256"):
                        target = directory / (version + suffix)
                        os.replace(out.with_suffix(suffix), target)
                        published.append(target)
                    os.replace(out, directory / version)
                except OSError:
                    for target in published:
                        target.unlink(missing_ok=True)
                    raise
                with self.lock, self.db:
                    self.db.executemany("INSERT OR IGNORE INTO split(day, part) VALUES (?,?)", parts.items())
            return version, audit
        finally:
            os.close(lock)

    def _export_dataset(self, out, names, rows, parts, note, repeat_cap):
        version = out.name
        out.mkdir()
        (out / "images").mkdir()
        (out / "annotations").mkdir()
        coco = {p: {"images": [], "annotations": [],
                    "categories": [{"id": i + 1, "name": n} for i, n in enumerate(names)]}
                for p in ("train", "val")}
        manifest = []
        ann_id = 1
        for row in rows:
            part = parts[self._day(row["captured"])]
            shutil.copyfile(self.root / "images" / row["file"], out / "images" / row["file"])
            entry = {"id": row["id"], "file_name": row["file"], "width": row["width"],
                     "height": row["height"], "camera": row["camera"],
                     "captured": row["captured"], "negative": bool(row["negative"])}
            coco[part]["images"].append(entry)
            for b in row["boxes"]:
                coco[part]["annotations"].append({
                    "id": ann_id, "image_id": row["id"], "category_id": b["class"] + 1,
                    "bbox": [round(v, 2) for v in b["box"]], "area": b["box"][2] * b["box"][3],
                    "iscrowd": 0})
                ann_id += 1
            manifest.append({"id": row["id"], "file": "images/" + row["file"],
                             "sha256": file_sha256(out / "images" / row["file"]),
                             "day": self._day(row["captured"]), "split": part})
        if not coco["val"]["images"] or not coco["train"]["images"]:
            shutil.rmtree(out)
            raise Problem("Frames from at least two different days are needed, "
                          "so one can be held out for validation.")
        audit = {"version": version, "classes": names, "note": note,
                 "created": datetime.datetime.now().isoformat(timespec="seconds"),
                 "days": {p: sorted({m["day"] for m in manifest if m["split"] == p})
                          for p in ("train", "val")},
                 "splits": {}, "warnings": []}
        for part, data in coco.items():
            counted = Counter(a["category_id"] - 1 for a in data["annotations"])
            audit["splits"][part] = {
                "images": len(data["images"]),
                "negatives": sum(i["negative"] for i in data["images"]),
                "boxes": {n: counted[i] for i, n in enumerate(names)}}
            (out / "annotations" / f"instances_{part}.json").write_text(json.dumps(data))
        for name in names:
            for part in ("train", "val"):
                if not audit["splits"][part]["boxes"][name]:
                    audit["warnings"].append(f"{name} has no {part} boxes")
        # Oversample rare classes in training only: images holding a class
        # are repeated until it has about as many boxes as the commonest,
        # capped, so imbalance costs exposures, not invented examples.
        train = coco["train"]
        counted = audit["splits"]["train"]["boxes"]
        top = max(counted.values()) if counted else 0
        repeats = {n: (min(repeat_cap, max(1, round(top / c))) if c else 1)
                   for n, c in counted.items()}
        balanced = json.loads(json.dumps(train))
        by_image = defaultdict(list)
        for a in train["annotations"]:
            by_image[a["image_id"]].append(a)
        next_image = max([i["id"] for i in train["images"]] + [0]) + 1
        next_ann = ann_id
        for image in train["images"]:
            labels = {names[a["category_id"] - 1] for a in by_image[image["id"]]}
            times = max([repeats[n] for n in labels] + [1])
            for _ in range(times - 1):
                balanced["images"].append({**image, "id": next_image, "source_image_id": image["id"]})
                for a in by_image[image["id"]]:
                    balanced["annotations"].append({**a, "id": next_ann, "image_id": next_image})
                    next_ann += 1
                next_image += 1
        audit["repeat"] = repeats
        audit["effective_training_images"] = len(balanced["images"])
        (out / "annotations" / "instances_train_balanced.json").write_text(json.dumps(balanced))
        (out / "manifest.jsonl").write_text("".join(json.dumps(m) + "\n" for m in manifest))
        (out / "audit.json").write_text(json.dumps(audit, indent=2) + "\n")
        (out / "labels.txt").write_text("\n".join(names) + "\n")
        archive = out.with_suffix(".zip")
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as z:
            for path in sorted(out.rglob("*")):
                if path.is_file():
                    info = zipfile.ZipInfo(str(path.relative_to(out)), (1980, 1, 1, 0, 0, 0))
                    z.writestr(info, path.read_bytes())
        digest = file_sha256(archive)
        archive.with_suffix(".zip.sha256").write_text(f"{digest}  {archive.name}\n")
        audit["sha256"] = digest
        (out / "audit.json").write_text(json.dumps(audit, indent=2) + "\n")
        make_private(out)
        return audit

    def datasets(self):
        rows = []
        for path in sorted((self.root / "datasets").glob("d*/audit.json")):
            if path.parent.with_suffix(".zip.sha256").is_file() and path.parent.with_suffix(".zip").is_file():
                rows.append(json.loads(path.read_text()))
        return rows

    def verify_dataset(self, version):
        """True when the frozen zip still has the hash it was frozen with
        and every image still matches the manifest."""
        out = self.root / "datasets" / version
        try:
            archive = out.with_suffix(".zip")
            recorded = out.with_suffix(".zip.sha256").read_text().split()[0]
            if file_sha256(archive) != recorded:
                return False
            with zipfile.ZipFile(archive) as frozen:
                for entry in frozen.infolist():
                    path = out / entry.filename
                    with frozen.open(entry) as original:
                        if entry.filename == "audit.json":
                            audit = json.loads(path.read_text())
                            if audit.pop("sha256", None) != recorded or audit != json.load(original):
                                return False
                        else:
                            with path.open("rb") as current:
                                while block := original.read(1 << 20):
                                    if current.read(len(block)) != block:
                                        return False
                                if current.read(1):
                                    return False
        except (OSError, ValueError, IndexError, zipfile.BadZipFile):
            return False
        return True

    # -------------------------------------------------------------- models

    def model_dir(self, version):
        path = self.root / "models" / version
        if not path.is_dir():
            raise Problem(f"No model {version}.")
        return path

    def adopt(self, checkpoint, size, note):
        """Bring in a checkpoint trained elsewhere (same classes, YOLOX-s) as
        the next model version, so later rounds can start from it."""
        target = next_version(self.root / "models", "m")
        path = self.root / "models" / target
        path.mkdir()
        shutil.copyfile(checkpoint, path / "checkpoint.pth")
        (path / "labels.txt").write_text("\n".join(self.classes()) + "\n")
        (path / "train.json").write_text(json.dumps({
            "dataset": None, "adopted": note, "size": list(size),
            "checkpoint_sha256": file_sha256(path / "checkpoint.pth")}, indent=2) + "\n")
        make_private(path)
        return target

    def models(self):
        rows = []
        for path in sorted((self.root / "models").glob("m*")):
            info = {"version": path.name}
            for name in ("manifest.json", "evaluation.json", "selection.json", "review.json"):
                try:
                    info[name.split(".")[0]] = json.loads((path / name).read_text())
                except (OSError, ValueError):
                    pass
            info["onnx"] = ready_export(path)
            rows.append(info)
        return rows

    def select(self, version, note):
        """Record that this version is the one to use, and why."""
        if not note.strip():
            raise Problem("Say why this model was selected; it is the record later versions are judged against.")
        path = self.model_dir(version)
        if not ready_export(path):
            raise Problem("Export the model before selecting it.")
        selection = {"selected": datetime.datetime.now().isoformat(timespec="seconds"),
                     "reason": note.strip(), "onnx_sha256": file_sha256(path / "model.onnx")}
        for name in ("manifest", "evaluation"):
            try:
                selection[name] = json.loads((path / f"{name}.json").read_text())
            except (OSError, ValueError):
                pass
        (path / "selection.json").write_text(json.dumps(selection, indent=2) + "\n")
        with self.lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES ('selected', ?)", (version,))
        return selection

    def selected(self):
        with self.lock:
            row = self.db.execute("SELECT value FROM meta WHERE key='selected'").fetchone()
        return row[0] if row else None

    # ---------------------------------------------------------------- jobs

    def start_job(self, kind, settings=None, dataset=None, model=None, base=None,
                  epochs=60, videos=(), confidence=0.3, sources=None, arch=None, size=None):
        """Start a background job; returns its Job.  Kinds:

        train    dataset -> new model version (from COCO weights or `base`)
        evaluate model on its dataset's held-out validation images
        export   model -> model.onnx, checked against the trained weights
        review   model over recorded video, here, for a person to look at
        """
        if kind not in JOB_KINDS:
            raise Problem(f"Unknown job {kind}.")
        settings = settings or load_settings()
        if any(j.running() for j in self.jobs.values() if j.kind != "review") and kind != "review":
            raise Problem("A training job is already running for this project.")
        if kind == "train":
            if dataset is None:
                raise Problem("Pick a dataset to train on.")
            if not self.verify_dataset(dataset):
                raise Problem(f"Dataset {dataset} no longer matches its hash; freeze a new one.")
        elif model is None:
            raise Problem("Pick a model.")
        else:
            self.model_dir(model)
        stamp = time.strftime("%Y%m%d-%H%M%S-")
        for n in range(1000):
            job_id = stamp + kind + (f"-{n}" if n else "")
            directory = self.root / "jobs" / job_id
            try:
                directory.mkdir()
                break
            except FileExistsError:
                continue
        if kind == "train":
            target = next_version(self.root / "models", "m")
            (self.root / "models" / target).mkdir()
            if base:
                arch = model_arch(self.root / "models" / base)
            info = {"dataset": dataset, "base": base, "epochs": int(epochs), "arch": arch or "s",
                    "dataset_sha256": json.loads((self.root / "datasets" / dataset /
                                                  "audit.json").read_text())["sha256"]}
            (self.root / "models" / target / "train.json").write_text(json.dumps(info, indent=2))
            model = target
        job = Job(self, job_id, kind, directory, settings, arch=arch, size=size,
                  dataset=dataset, model=model, base=base, epochs=int(epochs),
                  videos=list(videos), confidence=confidence, sources=sources)
        self.jobs[job_id] = job
        job.start()
        return job

    def job_history(self, limit=None):
        folder = self.root / "jobs"
        stamp = folder.stat().st_mtime_ns
        if self._job_index_time != stamp:
            self._job_dirs = sorted((d for d in folder.iterdir() if d.is_dir()), reverse=True)
            self._job_index_time = stamp
            self._finished_status = {d: self._finished_status[d] for d in self._job_dirs
                                     if d in self._finished_status}
        rows = []
        for directory in self._job_dirs:
            if limit is not None and len(rows) >= limit:
                break
            status = self._finished_status.get(directory)
            if status is None:
                try:
                    status = json.loads((directory / "status.json").read_text())
                except (FileNotFoundError, ValueError):
                    continue
                if status["state"] in ("done", "failed", "cancelled"):
                    self._finished_status[directory] = status
            rows.append(status.copy())
        return rows

    # ------------------------------------------------------------- install

    def install(self, version, detector, cameras, settings=None, recorder=None, min_score=None):
        """Package a model as kilix-detect-<detector> where the recorder
        runs and attach it.  `cameras` maps camera -> mode.  Returns the
        text to show."""
        settings = settings or load_settings()
        if not NAME.fullmatch(detector):
            raise Problem("Detector names are lower-case letters, digits, - and _.")
        source = self.model_dir(version)
        if not ready_export(source):
            raise Problem("Export the model before installing it.")
        staging = Path(tempfile.mkdtemp(prefix="kilix-detector-"))
        try:
            package = staging / detector
            package.mkdir()
            for name in ("model.onnx", "labels.txt", "manifest.json", "selection.json") + CORAL_FILES:
                if (source / name).is_file():
                    shutil.copyfile(source / name, package / name)
            if not ready_export(package):
                raise Problem("The exported graph and manifest changed during packaging.")
            if not (package / "labels.txt").is_file():
                (package / "labels.txt").write_text("\n".join(self.classes()) + "\n")
            shutil.copyfile(runtime_script(), package / "kilix-yolox-detect")
            (package / "installed.json").write_text(json.dumps({
                "project": self.name, "model": version,
                "onnx_sha256": file_sha256(package / "model.onnx"),
                "installed": datetime.datetime.now().isoformat(timespec="seconds")}, indent=2))
            host = settings.get("recorder_ssh") or ""
            python = settings.get("recorder_python") or settings.get("runtime_python") or "python3"
            interpreter = shlex.join(shlex.split(python))
            script = f"""
set -eu
umask 077
D="$HOME/.local/share/kilix-nvr/detectors"
B="$HOME/.local/bin"
mkdir -p "$D" "$B"
exec 9<"$D"
flock -x 9
stage=$(mktemp -d "$D/.install.XXXXXX")
launcher=$(mktemp "$B/.launcher.XXXXXX")
target="$D/{detector}"
trap 'rm -rf "$stage"; rm -f "$launcher"' EXIT
tar -C "$stage" -xf -
{interpreter} -I "$stage/{detector}/kilix-yolox-detect" --model "$stage/{detector}" --labels
printf '%s\\n' '#!/bin/sh' {shlex.quote('exec ' + interpreter + ' -I "$HOME/.local/share/kilix-nvr/detectors/' + detector + '/kilix-yolox-detect" --model "$HOME/.local/share/kilix-nvr/detectors/' + detector + '" "$@"')} > "$launcher"
chmod 700 "$launcher"
[ ! -d "$target" ] || mv "$target" "$stage/previous"
if ! mv "$stage/{detector}" "$target" || ! mv -f "$launcher" "$B/kilix-detect-{detector}"; then
    rm -rf "$target"
    [ ! -d "$stage/previous" ] || mv "$stage/previous" "$target"
    exit 1
fi
"""
            tar = subprocess.run(["tar", "-C", str(staging), "-cf", "-", detector],
                                 capture_output=True, check=True).stdout
            cmd = (["ssh", "-oBatchMode=yes", "--", host, script] if host else ["sh", "-c", script])
            done = subprocess.run(cmd, input=tar, capture_output=True, timeout=120)
            if done.returncode != 0:
                raise Problem("Installing the detector failed: "
                              + done.stderr.decode(errors="replace").strip()[-400:])
            labels = done.stdout.decode().split()
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        lines = [f"Installed {detector} ({version}) " + (f"on {host}" if host else "here")
                 + f"; classes: {', '.join(labels)}."]
        recorder = recorder or Recorder(host)
        for camera, mode in cameras.items():
            attached = any(d["name"] == detector for d in recorder.detectors(camera))
            if mode == "off":
                if attached:
                    recorder.cli("detector", "remove", camera, detector)
                    lines.append(f"{camera}: removed")
                continue
            values = [f"mode={mode}"]
            if min_score is not None:
                values.append(f"min_score={min_score:.2f}")
            recorder.cli("detector", "set" if attached else "add", camera, detector, *values)
            lines.append(f"{camera}: {mode}")
        with self.lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES ('installed', ?)",
                            (json.dumps({"detector": detector, "model": version}),))
        lines.append("Apply changes in the camera manager to start it.")
        return "\n".join(lines)


class Recorder:
    """The recorder, here or over ssh: its archive (archive.py, piped to the
    host's python as the camera wall does) and its kilix-nvr command."""

    def __init__(self, host=""):
        self.host = host or ""
        self.ssh = ["ssh", "-oBatchMode=yes", "-oConnectTimeout=6", "--", self.host] if self.host else []
        self.script = (HERE / "archive.py").read_bytes()

    def archive(self, action, camera="", stamp=""):
        args = [action] + ([camera] if camera or stamp else []) + ([str(stamp)] if stamp else [])
        cmd = self.ssh + [shlex.join(["python3", "-I", "-", *args])] if self.host else \
            [sys.executable, "-I", "-", *args]
        done = subprocess.run(cmd, input=self.script, capture_output=True, timeout=60)
        if done.returncode != 0:
            raise Problem(f"Recorder {action} failed: " + done.stderr.decode(errors="replace").strip()[-300:])
        if action in ("frame", "snapshot", "thumbnail", "finding_frame", "finding_thumbnail"):
            return done.stdout
        return json.loads(done.stdout or b"null")

    def cli(self, *argv):
        """Run kilix-nvr where the recorder is; returns its output."""
        if self.host:
            cmd = self.ssh + ['PATH="$HOME/.local/bin:$PATH" ' + shlex.join(["kilix-nvr", *argv])]
        else:
            cmd = [os.environ.get("KILIX_NVR_EXECUTABLE", "kilix-nvr"), *argv]
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if done.returncode != 0:
            raise Problem((done.stderr or done.stdout).strip()[-400:] or f"kilix-nvr {argv[0]} failed")
        return done.stdout

    def restart(self, after=""):
        """Restart the recorder service so a newly installed detector runs;
        a stopped recorder stays stopped.  `after` is a shell command run
        there afterwards."""
        script = "systemctl --user try-restart kilix-nvr.service" + (f" && {after}" if after else "")
        cmd = self.ssh + [script] if self.host else ["sh", "-c", script]
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if done.returncode != 0:
            raise Problem("Restarting the recorder failed: " + (done.stderr or "").strip()[-300:])

    def detectors(self, camera):
        keys = ("camera", "name", "mode", "min_score", "interval", "labels", "repeat")
        return [dict(zip(keys, line.split("\t")))
                for line in self.cli("detector", "list", camera, "--tsv").splitlines()
                if line.count("\t") == len(keys) - 1]


def better_or_equal(new, old, overall=0.02, per_class=0.05):
    """Whether a candidate's held-out results are no worse than the current
    model's on the same images: AP50 within `overall`, and each class's
    AP50 and recall at 0.3 within `per_class`.  Returns (ok, reason)."""
    if not old:
        return True, "no current model to compare with"
    if not new:
        return False, "the candidate was not evaluated"
    worse = []
    if new.get("AP50", 0) < old.get("AP50", 0) - overall:
        worse.append(f"AP50 {new.get('AP50', 0):.2f} < {old.get('AP50', 0):.2f}")
    for name, values in (old.get("per_class") or {}).items():
        mine = (new.get("per_class") or {}).get(name, {})
        if mine.get("AP50", 0) < values.get("AP50", 0) - per_class:
            worse.append(f"{name} AP50 {mine.get('AP50', 0):.2f} < {values.get('AP50', 0):.2f}")
        then = ((old.get("operating_points") or {}).get("0.3") or {}).get(name, {}).get("recall")
        now = ((new.get("operating_points") or {}).get("0.3") or {}).get(name, {}).get("recall")
        if then is not None and (now or 0) < then - per_class:
            worse.append(f"{name} recall {now or 0:.2f} < {then:.2f}")
    if worse:
        return False, "worse than the current model: " + "; ".join(worse)
    return True, (f"AP50 {new.get('AP50', 0):.2f} vs {old.get('AP50', 0):.2f} "
                  "for the current model on the same held-out frames")


class Auto:
    """Automatic rounds: verdicts from the wall in, a better model out.

    step() is one look: import new verdicts; once some have arrived and the
    wall has been quiet for auto_quiet_minutes, freeze a dataset, fine-tune
    the selected model on it, evaluate both models on its held-out frames,
    export, and select and install the candidate only if it is no worse.
    Each round's outcome is appended to auto.jsonl in the project."""

    def __init__(self, project, settings=None, recorder=None, detector=None, log=print):
        self.project = project
        self.settings = settings or load_settings()
        self.recorder = recorder or Recorder(self.settings.get("recorder_ssh") or "")
        self.detector = detector or project.name
        self.say = log

    def state(self):
        with self.project.lock:
            row = self.project.db.execute("SELECT value FROM meta WHERE key='auto'").fetchone()
        return json.loads(row[0]) if row else {"pending": 0, "last_verdict": 0}

    def save(self, state):
        with self.project.lock, self.project.db:
            self.project.db.execute("INSERT OR REPLACE INTO meta VALUES ('auto', ?)",
                                    (json.dumps(state),))

    def record(self, outcome):
        outcome["at"] = datetime.datetime.now().isoformat(timespec="seconds")
        with open(self.project.root / "auto.jsonl", "a") as stream:
            stream.write(json.dumps(outcome) + "\n")
        self.say(json.dumps(outcome))

    def run_job(self, kind, **args):
        job = self.project.start_job(kind, self.settings, **args)
        job.thread.join()
        if job.status["state"] != "done":
            raise Problem(f"{kind} {job.status['state']}: {job.status['message']}")
        return job

    def step(self, now=None):
        now = time.time() if now is None else now
        state = self.state()
        asked = float(self.recorder.archive("retrain", self.detector) or 0)
        manual = asked > state.get("asked", 0)
        pull = float(self.settings.get("auto_pull_minutes", 20)) * 60
        if manual or now - state.get("pulled", 0) >= pull:
            outcome = self.project.import_verdicts(self.recorder, self.detector)
            state["pulled"] = now
            fresh = sum(n for k, n in outcome.items() if k in ("agreed", "corrected", "rejected", "cleared"))
            if fresh:
                state["pending"] = state.get("pending", 0) + fresh
                state["last_verdict"] = now
                self.say(f"imported {fresh} new verdicts ({state['pending']} waiting)")
            self.save(state)
        if manual:
            state["asked"] = asked
            self.save(state)
            self.say("retraining: asked for from the camera wall")
            return self.round(state, now)
        quiet = float(self.settings.get("auto_quiet_minutes", 10)) * 60
        spacing = float(self.settings.get("auto_round_minutes", 60)) * 60
        if not state.get("pending") or now - state.get("last_verdict", 0) < quiet \
                or ("last_round" in state and now - state["last_round"] < spacing):
            return "waiting" if state.get("pending") else "idle"
        return self.round(state, now)

    def round(self, state, now=None):
        project = self.project
        current = project.selected()
        state["pending"] = max(1, state.get("pending", 0))
        state["last_round"] = time.time() if now is None else now
        self.save(state)
        result = {"current": current}
        try:
            version, _ = project.freeze(f"auto: {state['pending']} new verdicts from the wall")
            result["dataset"] = version
            job = self.run_job("train", dataset=version, base=current,
                               epochs=int(self.settings.get("auto_epochs", 30)))
            candidate = job.args["model"]
            result["candidate"] = candidate
            self.run_job("evaluate", model=candidate)
            self.run_job("export", model=candidate, dataset=version)
            new = json.loads((project.model_dir(candidate) / "evaluation.json").read_text())
            old = None
            if current:
                self.run_job("evaluate", model=current, dataset=version)
                old = json.loads((project.model_dir(current) / f"evaluation-{version}.json").read_text())
            ok, why = better_or_equal(new, old)
            result["accepted"], result["reason"] = ok, why
            if ok:
                result["installed"] = project.install(candidate, self.detector, {}, self.settings,
                                                      self.recorder)
                project.select(candidate, f"auto round on {version}: {why}")
                if self.settings.get("restart_recorder", True):
                    self.recorder.restart(self.settings.get("after_restart") or "")
                    result["recorder"] = "restarted"
            state["pending"] = 0
            self.save(state)
        except Problem as exc:
            result["accepted"], result["error"] = False, str(exc)
        self.record(result)
        return "installed" if result.get("installed") else "kept"

    def loop(self, every=120, stop=None):
        while not (stop and stop.is_set()):
            try:
                self.step()
            except (Problem, OSError, ValueError) as exc:
                self.say(f"auto: {exc}")
            if stop:
                stop.wait(every)
            else:
                time.sleep(every)


def next_version(directory, prefix):
    numbers = [int(p.name[len(prefix):]) for p in directory.glob(prefix + "*")
               if p.is_dir() and p.name[len(prefix):].isascii() and p.name[len(prefix):].isdigit()]
    return f"{prefix}{max(numbers + [0]) + 1:03d}"


def make_private(path):
    for p in [path, *path.rglob("*")]:
        os.chmod(p, 0o700 if p.is_dir() else 0o600)


def to_png(path):
    try:
        from PIL import Image
    except ImportError:
        raise Problem("Only PNG frames can be imported without Pillow.")
    out = io.BytesIO()
    Image.open(path).convert("RGB").save(out, "PNG")
    return out.getvalue()


def model_arch(model_dir):
    """YOLOX size a version was trained as (train.json "arch"; older: s)."""
    try:
        return json.loads((Path(model_dir) / "train.json").read_text()).get("arch") or "s"
    except (OSError, ValueError):
        return "s"


def runtime_script():
    for candidate in (HERE / "kilix-yolox-detect", HERE.parent / "tools" / "kilix-yolox-detect",
                      HERE.parent / "libexec" / "kilix-nvr" / "kilix-yolox-detect"):
        if candidate.is_file():
            return candidate
    raise Problem("kilix-yolox-detect is missing; rebuild or reinstall kilix-nvr.")


def trainer_script():
    for candidate in (HERE / "kilix-train-yolox", HERE.parent / "tools" / "kilix-train-yolox"):
        if candidate.is_file():
            return candidate
    return None


def run_model(directory, image_path, settings, floor=0.25):
    """Run an exported model over one PNG here; (class, score, x, y, w, h)."""
    python = shlex.split(settings.get("runtime_python") or "python3")
    done = subprocess.run(
        [*python, str(runtime_script()), "--model", str(directory), "--image", str(image_path),
         "--floor", str(floor)], capture_output=True, text=True, timeout=120)
    if done.returncode != 0:
        raise Problem("The model would not run: " + done.stderr.strip()[-300:])
    return [tuple(row) for row in json.loads(done.stdout)]


class Job:
    """One background job.  The trainer reports `progress FRACTION TEXT`
    lines; everything it prints is kept in the job's log."""

    def __init__(self, project, job_id, kind, directory, settings, **args):
        self.project, self.id, self.kind, self.dir = project, job_id, kind, directory
        self.settings, self.args = settings, args
        self.status = {"id": job_id, "kind": kind, "state": "queued", "progress": 0.0,
                       "message": "", "started": time.time(), "ended": None,
                       **{k: v for k, v in args.items() if k in ("dataset", "model", "base", "epochs")}}
        self.cancel_event = threading.Event()
        self.process = None
        self.process_lock = threading.Lock()
        self.thread = threading.Thread(target=self.run, daemon=True, name="train-" + job_id)

    def start(self):
        self.save()
        self.thread.start()

    def running(self):
        return self.thread.is_alive()

    def cancel(self):
        with self.process_lock:
            self.cancel_event.set()
            if self.process and self.process.poll() is None:
                self.process.terminate()

    def check_cancelled(self):
        if self.cancel_event.is_set():
            raise Problem("cancelled")

    def save(self):
        (self.dir / "status.json").write_text(json.dumps(self.status, indent=2))

    def report(self, fraction, message):
        self.status["progress"] = max(0.0, min(1.0, float(fraction)))
        self.status["message"] = message
        self.save()

    def log(self, text):
        with open(self.dir / "log.txt", "a") as stream:
            stream.write(text if text.endswith("\n") else text + "\n")

    def run(self):
        self.status["state"] = "running"
        self.save()
        try:
            self.check_cancelled()
            if self.kind == "review":
                self.review()
            else:
                self.trainer()
            if self.cancel_event.is_set():
                raise Problem("cancelled")
            self.status["state"] = "done"
            self.status["progress"] = 1.0
        except Exception as exc:  # the job record is the place to report it
            self.status["state"] = "cancelled" if self.cancel_event.is_set() else "failed"
            self.status["message"] = str(exc)[-500:]
            self.log(f"{type(exc).__name__}: {exc}")
            if self.kind == "train":
                # No half-trained version: the log keeps what happened.
                model_dir = self.project.root / "models" / self.args["model"]
                if not (model_dir / "checkpoint.pth").is_file():
                    shutil.rmtree(model_dir, ignore_errors=True)
        self.status["ended"] = time.time()
        self.save()

    # The trainer contract: `TRAINER train DATASET OUT [--base CKPT] [--epochs N]`,
    # `TRAINER evaluate MODEL DATASET`, `TRAINER export MODEL`.  The model
    # directory holds checkpoint.pth, then evaluation.json, then model.onnx,
    # labels.txt and manifest.json.  Remotely, the dataset and model
    # directories are copied to remote_dir first and the model directory back.
    def trainer(self):
        project = self.project.root
        model_dir = project / "models" / self.args["model"]
        dataset = self.args.get("dataset")
        if dataset is None:
            dataset = json.loads((model_dir / "train.json").read_text())["dataset"]
        if not isinstance(dataset, str) or not re.fullmatch(r"d[0-9]{3,}", dataset):
            raise Problem("Expected a frozen dataset version in this project.")
        dataset_dir = project / "datasets" / dataset
        if (dataset_dir.is_symlink() or not dataset_dir.is_dir()
                or dataset_dir.resolve().parent != project.resolve() / "datasets"):
            raise Problem("Dataset directory lies outside the project or is missing.")
        words = shlex.split(self.settings.get("trainer") or "kilix-train-yolox")
        host = self.settings.get("train_host") or ""
        if not host and words == ["kilix-train-yolox"] and not shutil.which(words[0]) and trainer_script():
            words = [sys.executable, str(trainer_script())]
        if host:
            remote = self.settings.get("remote_dir") or "~/.cache/kilix-nvr-train"
            # Expand a leading home shorthand on the trainer. The operator's
            # remaining directory text and the project name are literal data.
            if remote == "~" or remote.startswith("~/"):
                folder = '"$HOME"' + shlex.quote(remote[1:])
            else:
                folder = shlex.quote(remote)
            setup = (f"set -e; umask 077; d={folder}; base=$d/{shlex.quote(self.project.name)}; "
                     'mkdir -p -- "$base/datasets" "$base/models"; chmod 700 -- "$d" "$base"; '
                     'CDPATH= cd -- "$base" && pwd -P')
            base = self.sync(["ssh", "-oBatchMode=yes", "--", host, setup]).rstrip("\n")
            if not base.startswith("/") or "\n" in base:
                raise Problem("Trainer returned an invalid work directory.")
            self.sync(["rsync", "-a", "--protect-args", "--", str(dataset_dir), f"{host}:{base}/datasets/"])
            self.sync(["rsync", "-a", "--protect-args", "--", str(model_dir), f"{host}:{base}/models/"])
            d_arg, m_arg = f"{base}/datasets/{dataset}", f"{base}/models/{model_dir.name}"
        else:
            d_arg, m_arg = str(dataset_dir), str(model_dir)
        if self.kind == "train":
            argv = words + ["train", d_arg, m_arg, "--epochs", str(self.args["epochs"])]
            if self.args.get("base"):
                base_model = project / "models" / self.args["base"] / "checkpoint.pth"
                if host:
                    self.sync(["rsync", "-a", "--protect-args", "--", str(base_model),
                               f"{host}:{m_arg}/base.pth"])
                    argv += ["--base", f"{m_arg}/base.pth"]
                else:
                    argv += ["--base", str(base_model)]
                # Fine-tuning keeps the base model's input size, so the
                # detector costs the recorder what it did before.
                try:
                    size = json.loads((base_model.parent / "train.json").read_text()).get("size")
                except (OSError, ValueError):
                    size = None
                if size:
                    argv += ["--size", f"{int(size[0])}x{int(size[1])}"]
            elif self.args.get("size"):  # from COCO at a chosen input size (H, W)
                argv += ["--size", "%dx%d" % tuple(self.args["size"])]
            arch = model_arch(project / "models" / self.args["base"]) if self.args.get("base") \
                else self.args.get("arch") or "s"
            if arch != "s":  # trainers without --arch still work for YOLOX-s
                argv += ["--arch", arch]
        elif self.kind == "evaluate":
            argv = words + ["evaluate", m_arg, d_arg]
        else:
            argv = words + ["export", m_arg, d_arg]
        own = None
        try:
            own = json.loads((model_dir / "train.json").read_text()).get("dataset")
        except (OSError, ValueError):
            pass
        foreign = self.kind == "evaluate" and dataset != own
        kept = (model_dir / "evaluation.json").read_bytes() \
            if foreign and (model_dir / "evaluation.json").is_file() else None
        if host:
            argv = ["ssh", "-oBatchMode=yes", "--", host, shlex.join(argv)]
        self.log("$ " + shlex.join(argv))
        self.spawn(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                   stdin=subprocess.DEVNULL, text=True, bufsize=1)
        with self.process.stdout as output:
            for line in output:
                self.log(line.rstrip("\n"))
                if line.startswith("progress "):
                    parts = line.split(maxsplit=2)
                    try:
                        self.report(float(parts[1]), parts[2].strip() if len(parts) > 2 else "")
                    except ValueError:
                        pass
        code = self.process.wait()
        if host:
            self.sync(["rsync", "-a", "--protect-args", "--", f"{host}:{m_arg}/", str(model_dir) + "/"])
        if foreign and code == 0:
            # Scored on another version's dataset: keep it beside, not over,
            # the model's own evaluation.
            os.replace(model_dir / "evaluation.json", model_dir / f"evaluation-{dataset}.json")
            if kept is not None:
                (model_dir / "evaluation.json").write_bytes(kept)
        if code != 0:
            raise Problem(f"{self.kind} exited with status {code}; see {self.dir / 'log.txt'}")
        if self.kind == "export":
            self.coral(model_dir, dataset_dir)
        make_private(model_dir)

    def coral(self, model_dir, dataset_dir):
        """The Edge TPU build, when coral_export is set.  A failure leaves
        the model CPU-only rather than failing the export."""
        for name in CORAL_FILES + ("model_int8.tflite",):
            (model_dir / name).unlink(missing_ok=True)
        words = shlex.split(self.settings.get("coral_export") or "")
        if not words:
            return
        argv = words + [str(model_dir), str(dataset_dir)]
        self.log("$ " + shlex.join(argv))
        done = subprocess.run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        for line in (done.stdout + done.stderr).splitlines():
            if line.startswith(("progress", "rewrite", "layout", "edge tpu", "{", "kilix-coral-export")):
                self.log(line)
        if done.returncode != 0:
            self.log("Edge TPU build failed; the model stays CPU-only")
            for name in CORAL_FILES + ("model_int8.tflite",):
                (model_dir / name).unlink(missing_ok=True)

    def spawn(self, argv, **options):
        with self.process_lock:
            self.check_cancelled()
            self.process = subprocess.Popen(argv, **options)
            return self.process

    def sync(self, argv):
        self.check_cancelled()
        self.log("$ " + shlex.join(argv))
        proc = self.spawn(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          stdin=subprocess.DEVNULL, text=True)
        try:
            stdout, stderr = proc.communicate(timeout=3600)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise
        self.check_cancelled()
        if proc.returncode:
            raise Problem(f"{argv[0]} failed: {stderr.strip()[-300:]}")
        return stdout

        return done.stdout

    def review(self):
        """Run the model over frames of recorded video here and keep what it
        saw: counts per class and the best frame of each, a person's check
        that held-out images cannot give."""
        sources = self.args.get("sources")
        project = self.project
        model_dir = project.model_dir(self.args["model"])
        videos = self.args["videos"]
        if not videos:
            raise Problem("Pick recorded video to review.")
        out = self.dir / "review"
        out.mkdir()
        counts, best, frames = Counter(), {}, []
        threshold = float(self.args.get("confidence") or 0.3)
        names = (model_dir / "labels.txt").read_text().split()
        for index, item in enumerate(videos):
            if self.cancel_event.is_set():
                break
            path = Path(item["png"]) if "png" in item else None
            if path is None:
                data = sources.archive("frame", item["camera"], "%.3f|%s" % (item["offset"], item["path"]))
                path = out / f"frame-{index:05d}.png"
                path.write_bytes(data)
            found = [d for d in run_model(model_dir, path, self.settings, threshold)]
            labels = {names[int(c)] if int(c) < len(names) else f"class {int(c)}" for c, *_ in found}
            for c, s, *_ in found:
                label = names[int(c)] if int(c) < len(names) else f"class {int(c)}"
                if s > best.get(label, (0, ""))[0]:
                    best[label] = (s, str(path))
            counts.update(labels)
            frames.append({"at": item.get("at"), "camera": item.get("camera"),
                           "detections": found, "frame": str(path)})
            self.report((index + 1) / len(videos), f"{index + 1}/{len(videos)} frames")
        report = {"model": self.args["model"], "confidence": threshold,
                  "sampled_frames": len(frames), "frames_with": dict(counts),
                  "best": {k: {"score": v[0], "frame": v[1]} for k, v in best.items()},
                  "note": "Counts are predictions on real recorded video, not accuracy; "
                          "look at the frames.", "frames": frames}
        (out / "review.json").write_text(json.dumps(report, indent=2) + "\n")
        (model_dir / "review.json").write_text(json.dumps(
            {k: v for k, v in report.items() if k != "frames"}, indent=2) + "\n")

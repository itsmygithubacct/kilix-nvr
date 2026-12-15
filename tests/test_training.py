"""The training workflow: frames, labels, review, datasets, jobs, models,
install, the recorder's candidate frames, and a GUI smoke test.

Usage: test_training.py [KILIX_NVR_BINARY]
"""

import datetime
import io
import json
import shutil
import os
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "display"))
temp = Path(tempfile.mkdtemp(prefix="kilix-training-"))
os.environ["KILIX_TRAIN_HOME"] = str(temp / "train")
os.environ["XDG_CONFIG_HOME"] = str(temp / "config")
import training  # noqa: E402
from training import Problem, Project  # noqa: E402
from PIL import Image  # noqa: E402

binary = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else None


def refused(fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except Problem as exc:
        return str(exc)
    raise AssertionError(f"{fn.__name__} should have refused")


def png(seed, size=(160, 90)):
    out = io.BytesIO()
    Image.new("RGB", size, (seed * 37 % 256, seed * 11 % 256, seed * 5 % 256)).save(out, "PNG")
    return out.getvalue()


def day(n, hour=12):
    return datetime.datetime(2026, 11, 1 + n, hour).timestamp()


def wait(job, seconds=30):
    job.thread.join(seconds)
    assert not job.running(), job.status
    return job.status


# ------------------------------------------------------------- projects

refused(Project, "Bad Name", create=True)
refused(Project, "nothing")
project = Project("pets", create=True, classes=["cat", "dog"])
refused(Project, "pets", create=True)
assert training.projects() == ["pets"]
assert (temp / "train").stat().st_mode & 0o077 == 0
assert project.classes() == ["cat", "dog"]
refused(project.add_class, "two words")

# --------------------------------------------------------------- frames

ids = []
for n in range(5):            # five days, four frames each
    for k in range(4):
        image_id, new = project.add_frame(png(n * 4 + k), "yard", day(n, 8 + k), "motion")
        assert new
        ids.append(image_id)
assert project.add_frame(png(0), "yard", day(0), "motion") == (ids[0], False)  # stored once
refused(project.add_frame, b"not a png")
assert project.image(ids[0])["width"] == 160
assert len(project.images("todo")) == 20

# --------------------------------------------------------------- labels

refused(project.add_box, ids[0], "cat", (10, 10, 1, 1))
box = project.add_box(ids[0], "cat", (150, 80, 40, 40))           # clipped to the frame
assert project.boxes(ids[0])[0]["box"] == [150, 80, 10, 10]
project.move_box(box, (5, 5, 50, 40), label="dog")
assert project.boxes(ids[0])[0]["label"] == "dog"
project.add_box(ids[1], "bird", (0, 0, 20, 20))                    # names a new class
assert project.classes() == ["cat", "dog", "bird"]
project.rename_class("bird", "hen")
assert project.boxes(ids[1])[0]["label"] == "hen"
project.remove_box(project.boxes(ids[1])[0]["id"])
assert project.image(ids[1])["done"] == 0
project.mark_negative(ids[2])
assert project.image(ids[2])["negative"] == 1

# The review loop: accept turns a proposal into a box, rejecting every
# proposal on an unboxed frame makes it a (hard) negative.
project.add_proposals(ids[3], "m000", [(0, 0.8, 1, 1, 30, 30), (1, 0.6, 50, 10, 30, 30)])
first, second = project.proposals(ids[3])
project.accept(first["id"])
project.reject(second["id"])
assert [b["origin"] for b in project.boxes(ids[3])] == ["accepted"]
assert project.image(ids[3])["negative"] == 0
project.add_proposals(ids[4], "m000", [(1, 0.7, 1, 1, 30, 30)])
assert project.images("review")[0]["id"] == ids[4]
project.reject(project.proposals(ids[4])[0]["id"])
assert project.image(ids[4])["negative"] == 1
project.add_proposals(ids[5], "m000", [(9, 0.7, 1, 1, 30, 30)])    # a class the project lacks
refused(project.accept, project.proposals(ids[5])[0]["id"])
project.accept(project.proposals(ids[5])[0]["id"], label="cat")

# Label the rest: cats on most days, dogs only on day 4.
for n in range(5):
    for k in range(4):
        image_id = ids[n * 4 + k]
        if project.image(image_id)["done"]:
            continue
        if n == 4:
            project.add_box(image_id, "dog", (20, 20, 30, 30))
        else:
            project.add_box(image_id, "cat", (10, 10, 30, 30))
counts = project.counts()
assert counts["negatives"] == 2 and counts["todo"] == 0, counts

# ------------------------------------------------------------- datasets

lonely = Project("lonely", create=True, classes=["cat"])
only = lonely.add_frame(png(99), "yard", day(0))[0]
lonely.add_box(only, "cat", (1, 1, 20, 20))
assert "two different days" in refused(lonely.freeze)
assert not list((lonely.root / "datasets").iterdir())

version, audit = project.freeze("first")
assert version == "d001"
splits = audit["splits"]
assert splits["val"]["images"] and splits["train"]["images"]
assert splits["train"]["images"] + splits["val"]["images"] == 20
assert not set(audit["days"]["train"]) & set(audit["days"]["val"])
assert audit["splits"]["train"]["negatives"] + audit["splits"]["val"]["negatives"] == 2
assert project.verify_dataset("d001")
assert (project.root / "datasets" / "d001.zip.sha256").read_text().split()[0] == audit["sha256"]
balanced = json.loads((project.root / "datasets/d001/annotations/instances_train_balanced.json").read_text())
train = json.loads((project.root / "datasets/d001/annotations/instances_train.json").read_text())
rare = min((c for c in audit["repeat"] if splits["train"]["boxes"][c]),
           key=lambda c: splits["train"]["boxes"][c])
if audit["repeat"][rare] > 1:
    assert len(balanced["images"]) > len(train["images"])
val = json.loads((project.root / "datasets/d001/annotations/instances_val.json").read_text())
assert {i["id"] for i in val["images"]}.isdisjoint({i.get("source_image_id") for i in balanced["images"]})
first_val_days = set(audit["days"]["val"])
assert (project.root / "datasets" / "d001").stat().st_mode & 0o077 == 0

# Validation days stay held out when the dataset grows.
for n in range(5, 9):
    image_id = project.add_frame(png(100 + n), "yard", day(n))[0]
    project.add_box(image_id, "dog", (5, 5, 30, 30))
version, audit2 = project.freeze("more dogs")
assert version == "d002"
assert first_val_days <= set(audit2["days"]["val"])
assert not first_val_days & set(audit2["days"]["train"])
assert [d["version"] for d in project.datasets()] == ["d001", "d002"]

# Tampering is noticed.
tampered = project.root / "datasets/d001" / json.loads(
    (project.root / "datasets/d001/manifest.jsonl").read_text().splitlines()[0])["file"]
os.chmod(tampered, 0o600)
tampered.write_bytes(png(250))
assert not project.verify_dataset("d001")

# ----------------------------------------------------------------- jobs

trainer = f"{sys.executable} {HERE / 'fake_trainer.py'}"
settings = dict(training.DEFAULT_SETTINGS, trainer=trainer, recorder_ssh="",
                runtime_python=f"{sys.executable} {HERE / 'fake_runtime.py'}")
assert "no longer matches" in refused(project.start_job, "train", settings, dataset="d001")
refused(project.start_job, "train", settings)
job = project.start_job("train", settings, dataset="d002", epochs=4)
assert job.args["model"] == "m001"
status = wait(job)
assert status["state"] == "done", status
assert "epoch 4/4" in (job.dir / "log.txt").read_text()
assert json.loads((project.root / "models/m001/train.json").read_text())["dataset"] == "d002"
assert wait(project.start_job("evaluate", settings, model="m001"))["state"] == "done"
refused(project.select, "m001", "good")                       # not exported yet
assert wait(project.start_job("export", settings, model="m001"))["state"] == "done"
refused(project.select, "m001", " ")
project.select("m001", "first model that sees both")
assert project.selected() == "m001"
info = project.models()[0]
assert info["selection"]["reason"] == "first model that sees both"
assert info["evaluation"]["AP50"] == 0.5 and info["onnx"]
m001 = project.root / "models/m001"
assert not (m001 / "coral.json").exists()                     # no coral_export: CPU only

# An Edge TPU build follows the export when coral_export is set; a failed
# one leaves the model CPU-only, not half-built, and the export still done.
coral = dict(settings, coral_export=f"{sys.executable} {HERE / 'fake_coral_export.py'}")
os.environ["FAKE_CORAL_FAIL"] = "1"
assert wait(project.start_job("export", coral, model="m001"))["state"] == "done"
del os.environ["FAKE_CORAL_FAIL"]
assert not any((m001 / n).exists() for n in ("coral.json", "model_edgetpu.tflite", "model_int8.tflite"))
assert wait(project.start_job("export", coral, model="m001"))["state"] == "done"
assert json.loads((m001 / "coral.json").read_text()) == {"usable": True, "dataset": "d002"}
assert (m001 / "model_edgetpu.tflite").read_bytes() == b"edgetpu"
import train_ui  # noqa: E402
assert "dog AP50 0.50 recall@0.3 0.75" in train_ui.model_summary(info)

# A YOLOX-tiny version says so to the trainer, and a fine-tune of it stays tiny.
tiny = project.start_job("train", settings, dataset="d002", epochs=1, arch="tiny")
assert wait(tiny)["state"] == "done"
assert "--arch tiny" in (tiny.dir / "log.txt").read_text()
assert training.model_arch(project.root / "models" / tiny.args["model"]) == "tiny"
again = project.start_job("train", settings, dataset="d002", base=tiny.args["model"], epochs=1)
assert wait(again)["state"] == "done"
assert "--arch tiny" in (again.dir / "log.txt").read_text()
assert training.model_arch(project.root / "models" / again.args["model"]) == "tiny"
assert "--arch" not in (job.dir / "log.txt").read_text()            # YOLOX-s: as before
for version in (tiny.args["model"], again.args["model"]):            # later checks count versions
    shutil.rmtree(project.root / "models" / version)

os.environ["FAKE_TRAINER_FAIL"] = "train"
failed = wait(project.start_job("train", settings, dataset="d002", base="m001", epochs=2))
del os.environ["FAKE_TRAINER_FAIL"]
assert failed["state"] == "failed" and "status 3" in failed["message"], failed
assert [s["state"] for s in project.job_history()][:1] == ["failed"]

# Proposals and video review through the runtime command.
project.propose("m001", [ids[6]], settings)
assert [p["label"] for p in project.proposals(ids[6])] == ["cat", "dog"]
frames = [{"png": str(project.image_path(i)), "at": day(0), "camera": "yard"} for i in ids[:3]]
review = wait(project.start_job("review", settings, model="m001", videos=frames))
assert review["state"] == "done", review
report = json.loads((project.root / "models/m001/review.json").read_text())
assert report["sampled_frames"] == 3 and report["frames_with"] == {"cat": 3, "dog": 3}

# Training on another host: the dataset goes there, the model comes back.
fakebin = HERE / "fakebin"
os.environ["PATH"] = f"{fakebin}{os.pathsep}{os.environ['PATH']}"
os.environ["FAKE_SSH_LOG"] = str(temp / "ssh.log")
remote = dict(settings, train_host="gpu-box", remote_dir=str(temp / "remote"))
status = wait(project.start_job("train", remote, dataset="d002", base="m001", epochs=2))
assert status["state"] == "done", (status, (project.root / "jobs" / status["id"] / "log.txt").read_text())
assert (temp / "remote/pets/datasets/d002/audit.json").is_file()
assert (project.root / "models/m002/checkpoint.pth").read_bytes().endswith(b"base")
log = (temp / "ssh.log").read_text()
assert "fake_trainer.py train" in log and "--base" in log

# ------------------------------------------------------------- install

if binary:
    env_home = temp / "home"
    env_home.mkdir()
    os.environ.update(HOME=str(env_home), KILIX_RTSP_HOME=str(temp / "rtsp"),
                      KILIX_NVR_HOME=str(temp / "nvr"), KILIX_NVR_EXECUTABLE=str(binary))
    subprocess.run([binary, "camera", "add", "yard", "--stdin"], input="rtsp://example.invalid/v\n",
                   text=True, check=True, capture_output=True)
    subprocess.run([binary, "camera", "add", "gate", "--stdin"], input="rtsp://example.invalid/w\n",
                   text=True, check=True, capture_output=True)
    (project.root / "models/m001/labels.txt").write_text("cat\ndog\n")
    real = dict(settings, runtime_python=sys.executable)
    refused(project.install, "m001", "Bad", {"yard": "motion"}, real)
    text = project.install("m001", "pets", {"yard": "motion", "gate": "off"}, real, min_score=0.4)
    assert "classes: cat, dog" in text and "yard: motion" in text, text
    launcher = env_home / ".local/bin/kilix-detect-pets"
    assert launcher.stat().st_mode & 0o077 == 0
    assert subprocess.run([launcher, "--labels"], capture_output=True, text=True).stdout.split() == ["cat", "dog"]
    package = env_home / ".local/share/kilix-nvr/detectors/pets"
    assert json.loads((package / "installed.json").read_text())["model"] == "m001"
    assert (package / "model_edgetpu.tflite").read_bytes() == b"edgetpu"   # the Edge TPU build goes too
    assert json.loads((package / "coral.json").read_text())["usable"]
    assert not (package / "model_int8.tflite").exists()                 # the recorder has no use for it
    recorder = training.Recorder("")
    attached = recorder.detectors("yard")
    assert [(d["name"], d["mode"], d["min_score"]) for d in attached] == [("pets", "motion", "0.40")]
    assert recorder.detectors("gate") == []
    project.install("m001", "pets", {"yard": "off", "gate": "sweep"}, real)   # reinstall, move
    assert recorder.detectors("yard") == []
    assert recorder.detectors("gate")[0]["mode"] == "sweep"

# ---------------------------------------------- recorder candidate frames

import archive  # noqa: E402

nvr = temp / "nvr-archive"
archive.ROOT = nvr
seg_dir = nvr / "segments" / "yard"
seg_dir.mkdir(parents=True)
start = time.time() - 3600
start -= start % 60
segment = seg_dir / (datetime.datetime.fromtimestamp(start).strftime("%Y-%m-%d_%H.%M.%S") + ".mkv")
subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                "testsrc=size=320x180:rate=5", "-t", "60", "-c:v", "libx264", "-g", "5", str(segment)],
               check=True)
clip = nvr / "clips" / "yard-1.mp4"
clip.parent.mkdir()
subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                "testsrc=size=320x180:rate=5", "-t", "8", "-c:v", "libx264", str(clip)], check=True)
(nvr / "state").mkdir()
with closing(sqlite3.connect(nvr / "state/events.db")) as con, con:
    con.executescript("""
        CREATE TABLE event (id INTEGER PRIMARY KEY, camera TEXT, started INTEGER, ended INTEGER);
        CREATE TABLE media (event INTEGER, kind TEXT, path TEXT, bytes INTEGER);
        CREATE TABLE detection (event INTEGER, at INTEGER, label TEXT, score REAL,
                                x INTEGER, y INTEGER, w INTEGER, h INTEGER);
        CREATE TABLE finding (camera TEXT, detector TEXT, at INTEGER, label TEXT);""")
    clip_start = int(start) + 600
    con.execute("INSERT INTO event VALUES (1, 'yard', ?, ?)", (clip_start, clip_start + 8))
    con.execute("INSERT INTO media VALUES (1, 'clip', ?, 1)", (str(clip),))
    for offset in (10, 11, 30):
        con.execute("INSERT INTO detection VALUES (1, ?, 'person', 0.9, 0, 0, 9, 9)", (int(start) + offset,))
    con.execute("INSERT INTO detection VALUES (1, ?, 'dog', 0.9, 0, 0, 9, 9)", (clip_start + 3,))
    con.execute("INSERT INTO finding VALUES ('yard', 'pets', ?, 'cat')", (int(start) + 40,))
rows = archive.read_archive("candidates", "yard", f"{start - 10},{start + 700}")
kinds = [r["kind"] for r in rows]
assert kinds.count("motion") == 1 and kinds.count("finding") == 1, rows
assert kinds.count("detection") == 3, rows            # person at 10 and 30, dog in the clip
assert kinds.count("recording") == 2, rows            # every 30 s of the segment
dog = [r for r in rows if r["label"] == "dog"][0]
assert dog["path"] == str(clip) and abs(dog["offset"] - 3) < 1e-6
assert len(archive.read_archive("candidates", "yard", f"{start - 10},{start + 700},recording,5,5")) == 5
for bad in (f"{start},{start - 5}", f"{start},{start + 5},faces"):
    try:
        archive.read_archive("candidates", "yard", bad)
    except ValueError:
        pass
    else:
        raise AssertionError(bad)
picture = subprocess.run([sys.executable, str(HERE.parent / "display/archive.py"), "frame", "yard",
                          f"12.5|{segment}"], capture_output=True, env=dict(os.environ, KILIX_NVR_HOME=str(nvr)))
assert picture.stdout[:8] == b"\x89PNG\r\n\x1a\n", picture.stderr
assert training.png_size(picture.stdout) == (320, 180)
outside = subprocess.run([sys.executable, str(HERE.parent / "display/archive.py"), "frame", "yard",
                          f"0|{HERE / 'fake_runtime.py'}"], capture_output=True,
                         env=dict(os.environ, KILIX_NVR_HOME=str(nvr)))
assert outside.returncode != 0 and not outside.stdout


class LocalRecorder:
    def archive(self, action, camera="", spec=""):
        if action == "frame":
            return subprocess.run([sys.executable, str(HERE.parent / "display/archive.py"), action,
                                   camera, spec], capture_output=True, check=True,
                                  env=dict(os.environ, KILIX_NVR_HOME=str(nvr))).stdout
        return archive.read_archive(action, camera, spec)


progress = []
added, offered = project.pull(LocalRecorder(), "yard", start - 10, start + 700, "recording+finding",
                              10, 30, lambda f, t: progress.append(f))
assert offered == 3 and 1 <= added <= 3 and progress[-1] == 1.0
assert {r["source"] for r in project.images("todo")} <= {"recording", "finding"}

# ------------------------------------------------ verdicts from the wall

with closing(sqlite3.connect(":memory:")) as con, con:
    con.executescript("""
        CREATE TABLE finding (id INTEGER PRIMARY KEY, camera TEXT, detector TEXT, at INTEGER,
            label TEXT, score REAL, x INTEGER, y INTEGER, w INTEGER, h INTEGER, mode TEXT,
            event INTEGER DEFAULT 0, frame_w INTEGER DEFAULT 0, frame_h INTEGER DEFAULT 0);
        CREATE TABLE verdict (finding INTEGER PRIMARY KEY, verdict TEXT, label TEXT, at INTEGER);
        INSERT INTO finding VALUES (1, 'yard', 'pets', 100, 'dog', 0.8, 10, 10, 20, 20, 'motion', 0, 0, 0);
        INSERT INTO finding VALUES (2, 'yard', 'pets', 200, 'dog', 0.8, 40, 20, 20, 20, 'motion', 0, 80, 45);
        INSERT INTO verdict VALUES (1, 'disagree', '', 300);
        INSERT INTO finding VALUES (3, 'yard', 'cars', 200, 'car', 0.8, 1, 1, 9, 9, 'live', 0, 0, 0);
        INSERT INTO verdict VALUES (3, 'agree', '', 300);""")
    said = archive.verdicts(con, "pets")
    assert [v["id"] for v in said] == [1]
    assert (said[0]["frame_w"], said[0]["frame_h"], said[0]["frame_size_borrowed"]) == (80, 45, True)
    assert archive.verdicts(con, "cars")[0]["frame_w"] == 0     # nothing to borrow from


class WallVerdicts:
    """What the recorder reports: verdicts, and the frame of each finding."""
    def __init__(self):
        self.rows = []
        self.unjudged = []

    def archive(self, action, camera="", spec=""):
        if action == "verdicts":
            return [dict(r) for r in self.rows]
        if action == "unjudged":
            return list(self.unjudged)
        if action == "finding_frame":
            spec = str(spec).split("|")[-1]
            if float(spec) < 0:
                raise Problem("no retained video at that moment")
            return png(150 + int(float(spec)) % 50, (160, 90))
        raise AssertionError(action)


def verdict_row(finding, verdict, correct="", decided=1.0, at=None, frame=(80, 45), label="dog"):
    return {"id": finding, "camera": "yard", "detector": "pets", "at": at if at is not None else finding * 10.0,
            "label": label, "score": 0.7, "x": 10, "y": 5, "w": 20, "h": 10, "mode": "motion",
            "frame_w": frame[0], "frame_h": frame[1], "verdict": verdict, "correct": correct,
            "decided": decided}


wall = WallVerdicts()
wall.rows = [verdict_row(1, "agree"), verdict_row(2, "disagree", "cat"), verdict_row(3, "disagree"),
             verdict_row(4, "agree", frame=(0, 0)), verdict_row(5, "agree", at=-1)]
outcome = project.import_verdicts(wall, "pets")
assert outcome == {"agreed": 1, "corrected": 1, "rejected": 1, "needs a box drawn": 1,
                   "video expired": 1}, outcome
by_time = {r["captured"]: r for r in project.images() if r["source"] == "verdict"}
agreed = by_time[10.0]
assert agreed["hint"] == "pets: confirmed dog"
assert by_time[40.0]["done"] == 0              # no frame size: waits in Label for a box
assert [(b["label"], b["box"], b["origin"]) for b in project.boxes(agreed["id"])] == \
    [("dog", [20.0, 10.0, 40.0, 20.0], "agreed")]               # scaled 80x45 -> 160x90
corrected = by_time[20.0]
assert [b["label"] for b in project.boxes(corrected["id"])] == ["cat"]
wrong = by_time[30.0]
assert wrong["negative"] == 1 and project.proposals(wrong["id"], "rejected")
assert agreed["done"] == 1
assert project.import_verdicts(wall, "pets") == {"unchanged": 4, "video expired": 1}
# Changing your mind replaces what the earlier verdict added.
wall.rows[2] = verdict_row(3, "agree", decided=2.0)
assert project.import_verdicts(wall, "pets")["agreed"] == 1
wrong = project.image(wrong["id"])
assert wrong["negative"] == 0 and [b["label"] for b in project.boxes(wrong["id"])] == ["dog"]
assert not project.proposals(wrong["id"], "")
# Clearing a verdict on the wall takes its label back...
wall.rows = [r for r in wall.rows if r["id"] != 1]
wall.unjudged = [verdict_row(1, "agree")]
assert project.import_verdicts(wall, "pets")["cleared"] == 1
assert project.boxes(agreed["id"]) == [] and project.image(agreed["id"])["done"] == 0
# ...but a finding retention removed (no verdict, no finding) keeps its label.
wall.rows = [r for r in wall.rows if r["id"] != 2]
wall.unjudged = []
assert "cleared" not in project.import_verdicts(wall, "pets")
assert [b["label"] for b in project.boxes(corrected["id"])] == ["cat"]

# ------------------------------------------------------- the PNG reader

runtime = subprocess.run([sys.executable, "-I", "-c", """
import importlib.util, sys
from importlib.machinery import SourceFileLoader
loader = SourceFileLoader("rt", sys.argv[1])
spec = importlib.util.spec_from_loader("rt", loader)
rt = importlib.util.module_from_spec(spec); loader.exec_module(rt)
from PIL import Image
import numpy as np
a = rt.read_png(sys.argv[2]); b = np.asarray(Image.open(sys.argv[2]).convert("RGB"))[:, :, ::-1]
assert a.shape == b.shape and (a == b).all(), "png reader disagrees with Pillow"
print("same")
""", str(HERE.parent / "tools/kilix-yolox-detect"), str(project.image_path(project.images()[-1]["id"]))],
    capture_output=True, text=True)
assert runtime.stdout.strip() == "same", runtime.stderr

# ------------------------------------------------------------ GUI smoke

try:
    import tkinter as tk
    root = tk.Tk()
except Exception:  # no display here: the logic above is the substance
    root = None
if root is not None:
    root.withdraw()
    app = train_ui.App(root, "pets")
    root.update()
    assert app.project.name == "pets"
    app.filter_var.set("all")
    app.refresh()
    app.image_id = ids[7]
    root.update()
    app.show()

    class Event:
        def __init__(self, x, y):
            self.x, self.y = x, y
    before = len(project.boxes(ids[7]))
    s = app.scale              # draw clear of the frame's existing box
    app.press(Event(60 * s, 50 * s))
    app.motion(Event(150 * s, 85 * s))
    app.release(Event(150 * s, 85 * s))
    assert len(project.boxes(ids[7])) == before + 1
    app.choose_class(1)                       # relabels the new box
    assert project.boxes(ids[7])[-1]["label"] == "dog"
    app.delete_selected()
    assert len(project.boxes(ids[7])) == before
    assert app.models_tree.get_children() == ("m001", "m002")
    root.destroy()

project.close()
lonely.close()
# ------------------------------------------------ automatic rounds

good = {"AP50": 0.6, "per_class": {"dog": {"AP50": 0.6}},
        "operating_points": {"0.3": {"dog": {"recall": 0.8}}}}
assert training.better_or_equal(good, None)[0]
assert training.better_or_equal(dict(good, AP50=0.59), good)[0]          # within noise
assert not training.better_or_equal(dict(good, AP50=0.5), good)[0]
worse_recall = dict(good, operating_points={"0.3": {"dog": {"recall": 0.6}}})
ok, why = training.better_or_equal(worse_recall, good)
assert not ok and "dog recall" in why

project = Project("pets")
installed = []
project.install = lambda version, detector, cameras, settings=None, recorder=None: \
    installed.append((version, detector)) or "installed"
auto_log = []
wall.asked = 0
wall_archive = WallVerdicts.archive
WallVerdicts.archive = lambda self, action, camera="", spec="": \
    self.asked if action == "retrain" else wall_archive(self, action, camera, spec)
auto = training.Auto(project, dict(settings, auto_quiet_minutes=10, auto_epochs=2,
                                   auto_pull_minutes=0, restart_recorder=False),
                     recorder=wall, detector="pets", log=auto_log.append)
assert auto.step(now=1000) == "idle"                 # everything already imported
wall.rows.append(verdict_row(6, "agree", at=60.0, decided=3.0))
assert auto.step(now=1000) == "waiting"              # new verdict: wait for quiet
assert auto.state()["pending"] == 1
assert auto.step(now=1300) == "waiting"
before = project.selected()
assert auto.step(now=1000 + 601) == "installed"
rounds = [json.loads(line) for line in (project.root / "auto.jsonl").read_text().splitlines()]
assert rounds[-1]["accepted"] and rounds[-1]["current"] == before, rounds[-1]
assert project.selected() == rounds[-1]["candidate"] != before
assert installed == [(rounds[-1]["candidate"], "pets")]
adopted = project.adopt(project.model_dir(before) / "checkpoint.pth", (224, 320), "old run")
assert json.loads((project.model_dir(adopted) / "train.json").read_text())["size"] == [224, 320]
wait(project.start_job("train", settings, dataset=rounds[-1]["dataset"], base=adopted, epochs=1))
assert "--size 224x320" in max((project.root / "jobs").glob("*train*"),
                               key=lambda p: p.stat().st_mtime).joinpath("log.txt").read_text()
assert (project.model_dir(before) / f"evaluation-{rounds[-1]['dataset']}.json").is_file()
assert auto.step(now=5000) == "idle"                 # nothing new: no round
# At most one automatic round an hour, however many verdicts arrive...
wall.rows.append(verdict_row(7, "agree", at=70.0, decided=4.0))
auto.save(dict(auto.state(), last_round=5000))
result = auto.step(now=5000 + 1200); assert result == "waiting", (result, auto.state())
# ...but a retrain asked for from the wall runs at once.
wall.asked = 9999
assert auto.step(now=5000 + 1300) in ("installed", "kept")
assert auto.step(now=5000 + 1400) == "idle"     # the same request is not rerun
project.close()

print("ok training: frames, labels, review loop, frozen datasets, jobs here and remote, "
      "install, candidate frames" + (", gui" if root is not None else ""))

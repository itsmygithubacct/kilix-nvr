"""Regression cases for camera management and detector training."""
import io
import json
import os
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
# The recorder under test: the one the test recipe built, or the default.
COMMAND = Path(sys.argv.pop(1)).resolve() if len(sys.argv) > 1 else ROOT / "build/kilix-nvr"
sys.path.insert(0, str(ROOT / "display"))
import archive
import training
import train_ui


def picture(color=0):
    data = io.BytesIO()
    Image.new("RGB", (32, 32), (color, 0, 0)).save(data, "PNG")
    return data.getvalue()


class Regression(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        env = patch.dict(os.environ, HOME=temporary.name,
                         KILIX_TRAIN_HOME=str(self.base / "train"),
                         XDG_CONFIG_HOME=str(self.base / "config"),
                         KILIX_RTSP_HOME=str(self.base / "rtsp"),
                         KILIX_NVR_HOME=str(self.base / "nvr"))
        env.start()
        self.addCleanup(env.stop)

    def project(self, name="pets"):
        p = training.Project(name, create=True, classes=["dog"])
        self.addCleanup(p.close)
        return p

    def test_sightings_filter_before_limiting(self):
        subprocess.run([COMMAND, "events"], check=True, capture_output=True)
        db = sqlite3.connect(self.base / "nvr/state/events.db")
        self.addCleanup(db.close)
        with db:
            db.executemany("INSERT INTO finding(camera,at,detector,label) VALUES(?,?,?,?)",
                           [("a", 1, "rare", "item"), ("b", 1, "rare", "item")] +
                           [("b", t, "busy", "item") for t in range(2, 2004)])
        recorder = training.Recorder()
        self.assertEqual(len(recorder.archive("findings", "", "rare")), 2)
        self.assertEqual([r[0] for r in recorder.archive("findings", "a", "rare")], ["a"])

    def test_switch_and_filter(self):
        p = self.project("second")
        app = train_ui.App.__new__(train_ui.App)
        app.project, app.task, app.selected = None, None, ("box", 1)
        app.drag, app.image_id = ("move",), 1
        app.project_var, app.detector_var = Mock(), Mock()
        app.mode_vars, app.refresh, app.refresh_install = {}, Mock(), Mock()
        app.sight_tree = Mock()
        app.sight_tree.get_children.return_value = ()
        app.open(p.name)
        self.addCleanup(app.project.close)
        self.assertIsNone(app.selected)
        app.detector_var.set.assert_called_with("second")
        i, _ = p.add_frame(picture())
        j, _ = p.add_frame(picture(1))
        p.mark_negative(i)
        app.image_id, app.selected = i, ("box", 1)
        app.image_list, app.filter_var = Mock(), Mock()
        app.filter_var.get.return_value = "todo"
        app.show = Mock()
        app.refresh_images()
        self.assertEqual(app.image_id, j)
        self.assertIsNone(app.selected)
        p.mark_negative(j)
        app.refresh_images()
        self.assertIsNone(app.image_id)

    def test_install_preserves_unedited_cameras(self):
        app = train_ui.App.__new__(train_ui.App)
        project = Mock()
        app.need_project = lambda: project
        app.models_tree = Mock()
        app.models_tree.selection.return_value = ("m001",)
        app.detector_var, app.confidence_var = Mock(), Mock()
        app.detector_var.get.return_value, app.confidence_var.get.return_value = "pets", 0.5
        app.settings, app.recorder = {}, Mock()
        app.camera_modes, app.tk, app.ttk = Mock(), Mock(), Mock()
        app.camera_modes.winfo_children.return_value = ()
        def variable(value):
            v = Mock()
            v.get.return_value = value
            return v
        app.tk.StringVar.side_effect = variable
        app.cameras, app.mode_vars = ["cam1", "cam2"], {}
        app.refresh_install()
        app.mode_vars["cam1"].get.return_value = "live"
        app.background = lambda name, fn, done: fn(None, None)
        app.install()
        self.assertEqual(project.install.call_args.args[2], {"cam1": "live"})

    def test_archive_configuration_diagnostic(self):
        path = Path(os.environ["KILIX_RTSP_HOME"]) / "config/cameras.conf"
        path.parent.mkdir(parents=True)
        path.write_text("fixture invalid line before section\n")
        path.chmod(0o600)
        proc = subprocess.run([sys.executable, str(ROOT / "display/archive.py"), "cameras"],
                              capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("fixture invalid line", proc.stderr)
        with self.assertRaises(training.Problem) as ctx:
            training.Recorder().archive("cameras")
        self.assertNotIn("fixture invalid line", str(ctx.exception))
        self.assertIn("line 1", str(ctx.exception))

    def test_trainer_closes_finished_pipes(self):
        p = self.project()
        model = p.root / "models/m001"
        model.mkdir()
        (model / "train.json").write_text('{"dataset":"d001"}')
        before = len(list(Path("/proc/self/fd").iterdir()))
        for i in range(12):
            command = "/bin/true" if i % 2 else "/bin/false"
            job = p.start_job("evaluate", {"trainer": command}, model="m001")
            job.thread.join(10)
            self.assertFalse(job.running())
        self.assertLessEqual(len(list(Path("/proc/self/fd").iterdir())), before + 1)

    def test_failed_upgrades_preserve_the_installed_selection(self):
        p = self.project()
        for version in ("m001", "m002"):
            model = p.root / "models" / version
            model.mkdir()
            (model / "model.onnx").write_text(version)
            (model / "manifest.json").write_text(json.dumps({
                "onnx_sha256": training.file_sha256(model / "model.onnx")}))
            (model / "labels.txt").write_text("dog")
            (model / "evaluation.json").write_text('{"AP50": 1}')
        old = p.model_dir("m001")
        (old / "evaluation-d002.json").write_text('{"AP50": 1}')
        p.select("m001", "existing")
        settings = dict(training.DEFAULT_SETTINGS, recorder_ssh="")
        p.install("m001", "pets", {}, settings)
        bad = dict(settings, recorder_python="missing-fixture-interpreter")
        with self.assertRaises(training.Problem):
            p.install("m002", "pets", {}, bad)
        package = Path.home() / ".local/share/kilix-nvr/detectors/pets"
        self.assertEqual((package / "model.onnx").read_text(), "m001")
        launcher = Path.home() / ".local/bin/kilix-detect-pets"
        self.assertEqual(subprocess.check_output([launcher, "--labels"], text=True).strip(), "dog")
        auto = training.Auto(p, bad, recorder=Mock(), log=lambda text: None)
        with patch.object(p, "freeze", return_value=("d002", {})), patch.object(
                auto, "run_job", return_value=SimpleNamespace(args={"model": "m002"})):
            self.assertEqual(auto.round({"pending": 1}), "kept")
        self.assertEqual(p.selected(), "m001")

    def test_import_ownership_survives_reuse_and_shared_frames(self):
        project = self.project()
        def finding(n, moment):
            return dict(id=n, camera="cam1", detector="pets", at=moment, label="dog", score=1,
                        x=1, y=1, w=8, h=8, frame_w=32, frame_h=32, mode="motion",
                        verdict="disagree", correct="", decided=1)
        a, b = finding(1, 100), finding(2, 100)
        rows, unjudged = [a, b], []
        def read(action, *args):
            return {"verdicts": rows, "unjudged": unjudged, "finding_frame": picture()}[action]
        recorder = SimpleNamespace(archive=read, host="")
        project.import_verdicts(recorder)
        rows.remove(a)
        unjudged.append(a)
        project.import_verdicts(recorder)
        self.assertEqual(project.image(1)["negative"], 1)
        rows.clear()
        unjudged[:] = [finding(2, 200)]
        project.import_verdicts(recorder)
        self.assertEqual(len(project.proposals(1, "rejected")), 1)
        a.update(verdict="agree", decided=2)
        rows.append(a)
        project.import_verdicts(recorder)
        imported = project.boxes(1)[0]["id"]
        project.remove_box(imported)
        project.add_box(1, "dog", (4, 4, 8, 8))
        rows.clear()
        unjudged[:] = [a]
        project.import_verdicts(recorder)
        self.assertEqual([b["origin"] for b in project.boxes(1)], ["drawn"])

    def test_exact_clip_and_manual_sighting(self):
        import datetime
        import time
        recorder = training.Recorder()
        exe = COMMAND
        nvr = Path(os.environ["KILIX_NVR_HOME"])
        start = int(time.time()) - 3600
        segment = nvr / "segments/cam1" / datetime.datetime.fromtimestamp(start).strftime("%Y-%m-%d_%H.%M.%S.mkv")
        segment.parent.mkdir(parents=True)
        subprocess.run(["ffmpeg", "-v", "error", "-f", "rawvideo", "-pix_fmt", "gray",
                        "-s", "32x32", "-r", "1", "-i", "pipe:0", "-c:v", "ffv1", "-g", "12", str(segment)],
                       input=b"".join(bytes([n]) * 1024 for n in range(50)), check=True)
        subprocess.run([exe, "events"], check=True, capture_output=True)
        with closing(sqlite3.connect(nvr / "state/events.db")) as db, db:
            db.execute("INSERT INTO event(id,camera,started,ended) VALUES (1,'cam1',?,?)",
                       (start+30, start+35))
            for i, mode in [(1, "motion"), (2, "motion"), (3, "manual")]:
                db.execute("""INSERT INTO finding(id,camera,detector,at,label,mode)
                           VALUES (?,'cam1','pets',?,'dog',?)""", (i,start+29+i,mode))
        subprocess.run([exe, "clip", "1"], check=True, capture_output=True)
        segment.unlink()
        def pixel(spec):
            data = recorder.archive("finding_frame", "cam1", spec)
            return Image.open(io.BytesIO(data)).convert("L").getpixel((0, 0))
        self.assertEqual(pixel(start+30), 30)
        (nvr / "labels").mkdir(exist_ok=True)
        (nvr / "labels" / f"cam1-{start+32}.png").write_bytes(picture(255))
        self.assertEqual(pixel(f"2|{start+31}"), 31)
        self.assertEqual(pixel(f"3|{start+32}"), 76)
        project = self.project()
        app = train_ui.App.__new__(train_ui.App)
        app.need_project, app.recorder = lambda: project, recorder
        app.sight_tree = Mock()
        app.sight_tree.selection.return_value = ("second", "manual")
        app.sight_tree.item.side_effect = lambda i: {"tags": [json.dumps(
            ["cam1", start+31, 2, "dog"] if i == "second" else ["cam1", start+32, 3, "dog"])]}
        app.background = lambda name, fn, done: fn(lambda *args: None, threading.Event())
        app.pull_sightings()
        self.assertEqual([row["captured"] for row in project.images()], [start+31, start+32])

    def test_two_day_split(self):
        p = self.project()
        for seed in range(12):
            times = [(100 + seed + i) * 86400 for i in (0, 1)]
            times.sort(key=lambda at: training.sha256(p._day(at).encode()))
            rows = [{"captured": times[int(i != 0)], "labels": {"dog"}} for i in range(10)]
            self.assertEqual(set(p.splits(rows).values()), {"train", "val"})

    def test_partial_settings_keep_last_complete_destinations(self):
        settings = dict(training.DEFAULT_SETTINGS, train_host="gpu.example.invalid",
                        recorder_ssh="recorder.example.invalid")
        training.save_settings(settings)
        with patch("os.replace", side_effect=OSError("write interrupted")):
            with self.assertRaises(OSError):
                training.save_settings(dict(settings, recorder_ssh=""))
        restored = training.load_settings()
        self.assertEqual(restored["train_host"], settings["train_host"])
        self.assertEqual(restored["recorder_ssh"], settings["recorder_ssh"])
        training.settings_path().write_text("{")
        with self.assertRaises(training.Problem):
            training.load_settings()

    def test_versions_above_999(self):
        p = self.project()
        folder = p.root / "models"
        for name in ("m999", "m1000"):
            (folder / name).mkdir()
        (folder / "m3000.zip").touch()
        checkpoint = self.base / "weights"
        checkpoint.touch()
        versions = [p.adopt(checkpoint, (32, 32), "import") for _ in range(2)]
        self.assertEqual(versions, ["m1001", "m1002"])
        self.assertTrue(all((folder / v / "train.json").exists() for v in versions))

    def test_verdict_revisions_continue_after_an_unusable_row(self):
        project = self.project()
        def finding(i):
            return dict(id=i, camera="cam1", detector="pets", at=i, label="dog", correct="",
                        verdict="agree", decided=10, mode="motion", score=1, x=1, y=1, w=8,
                        h=8, frame_w=32, frame_h=32)
        rows = [finding(1)]
        def fetch(action, cam, stamp=None):
            if action == "verdicts":
                return rows
            if action == "unjudged":
                return []
            stamp = int(str(stamp).split("|")[-1])
            if stamp in (1, 2) and len(rows) > 1:
                raise training.Problem("expired")
            return picture(stamp)
        recorder = SimpleNamespace(archive=fetch, host="")
        project.import_verdicts(recorder)
        rows[0].update(verdict="disagree", correct="cat")
        rows.extend([finding(2), finding(3)])
        project.import_verdicts(recorder)
        self.assertEqual(project.boxes(1)[0]["label"], "cat")
        rows[0].update(correct="two words", decided=11)
        rows.append(finding(4))
        result = project.import_verdicts(recorder)
        self.assertEqual(result["invalid class"], 1)
        self.assertEqual(result["agreed"], 1)
        self.assertEqual(project.boxes(1)[0]["label"], "cat")
        rows[:] = [dict(rows[0], correct="fox", decided=12)]
        project.db.execute("""CREATE TRIGGER stop_update BEFORE INSERT ON source_verdict
                              BEGIN SELECT RAISE(ABORT, 'fixture interruption'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            project.import_verdicts(recorder)
        self.assertEqual(project.boxes(1)[0]["label"], "cat")

    def test_frozen_inputs_and_interrupted_export(self):
        p = self.project()
        for day in range(2):
            i, _ = p.add_frame(picture(day), captured=86400 * day)
            p.add_box(i, "dog", (0, 0, 8, 8))
        version, _ = p.freeze()
        for filename in ["annotations/instances_train_balanced.json", "labels.txt", "manifest.jsonl"]:
            path = p.root / "datasets" / version / filename
            original = path.read_bytes()
            path.write_bytes(b"changed")
            self.assertFalse(p.verify_dataset(version))
            path.write_bytes(original)
        with patch("zipfile.ZipFile", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                p.freeze()
        self.assertEqual([d["version"] for d in p.datasets()], [version])
        rename = os.replace
        def interrupt(source, target):
            if str(target).endswith(".zip.sha256"):
                raise OSError("cannot publish checksum")
            rename(source, target)
        with patch("os.replace", side_effect=interrupt):
            with self.assertRaises(OSError):
                p.freeze()
        self.assertFalse(list((p.root / "datasets").glob("d002*")))
        self.assertEqual(p.freeze()[0], "d002")

    def test_remote_default_root(self):
        p = self.project()
        for day in range(2):
            i, _ = p.add_frame(picture(day), captured=day * 86400)
            p.add_box(i, "dog", (1, 1, 8, 8))
        version, _ = p.freeze()
        env = dict(PATH=str(ROOT / "tests/fakebin") + os.pathsep + os.environ["PATH"],
                   FAKE_SSH_LOG=str(self.base / "transport.log"))
        settings = dict(training.DEFAULT_SETTINGS, train_host="example.invalid",
                        trainer=f"{sys.executable} {ROOT / 'tests/fake_trainer.py'}")
        from contextlib import chdir
        with patch.dict(os.environ, env), chdir(self.base):
            job = p.start_job("train", settings, dataset=version, epochs=1)
            job.thread.join(20)
        self.assertEqual(job.status["state"], "done")
        self.assertTrue((self.base / ".cache/kilix-nvr-train/pets/models/m001/checkpoint.pth").exists())

    def test_native_stream_sections_in_archive(self):
        from camera_config import Manager
        path = Manager().path
        path.parent.mkdir(parents=True)
        path.write_text('[ camera  "cam1" ]\nmain = rtsp://example.invalid/a\n'
                        '[camera "cam2"]\nmain = rtsp://example.invalid/b\n'
                        '[group "pair"]\ncameras=cam1\ncameras=cam2\n')
        path.chmod(0o600)
        subprocess.run([COMMAND, "validate-streams", path], check=True)
        self.assertEqual(archive.read_archive("cameras"), ["cam1", "cam2"])
        with patch.object(archive, "ROOT", self.base), patch.object(
                archive, "cameras", side_effect=AssertionError("unrelated config access")):
            self.assertEqual(archive.read_archive("verdicts", "pets"), [])

    def test_auto_retries_and_preparation_cancels(self):
        p = self.project()
        recorder = Mock()
        recorder.archive.return_value = 0
        settings = dict(training.DEFAULT_SETTINGS, auto_pull_minutes=0)
        auto = training.Auto(p, settings, recorder=recorder, log=lambda msg: None)
        with patch.object(p, "import_verdicts", return_value={"cleared": 1}):
            self.assertEqual(auto.step(1000), "waiting")
        with patch.object(p, "freeze", return_value=("d001", {})), patch.object(
                auto, "run_job", side_effect=training.Problem("interrupted")):
            auto.round(auto.state(), 2000)
        self.assertEqual(auto.state()["pending"], 1)
        model = p.root / "models/m001"
        model.mkdir()
        (model / "train.json").write_text('{"dataset":"d001"}')
        (p.root / "datasets/d001").mkdir(parents=True, exist_ok=True)
        folder = p.root / "jobs/test"
        folder.mkdir()
        job = training.Job(p, "test", "evaluate", folder, dict(settings, trainer="/bin/true"),
                           model="m001", dataset="d001")
        def cancel_after_preparation(message):
            if message.startswith("$ "):
                job.cancel()
        with patch.object(job, "log", side_effect=cancel_after_preparation), patch(
                "subprocess.Popen", wraps=subprocess.Popen) as spawn:
            job.run()
        spawn.assert_not_called()
        self.assertEqual(job.status["state"], "cancelled")
        # Ownership may change while an automatic importer is fetching clear decisions.
        row = dict(id=1, camera="cam1", detector="pets", at=12, mode="motion",
                   label="dog", correct="", verdict="agree", decided=1,
                   score=1, x=1, y=1, w=8, h=8, frame_w=32, frame_h=32)
        def read(action, *args):
            if action == "verdicts":
                return [row]
            return [] if action == "unjudged" else picture()
        wall = SimpleNamespace(host="", archive=read)
        p.import_verdicts(wall)
        def cleared(action, *args):
            if action == "verdicts":
                return []
            p.remove_box(p.boxes(1)[0]["id"])
            p.add_box(1, "dog", (4, 4, 8, 8))
            return [row]
        wall.archive = cleared
        self.assertEqual(p.import_verdicts(wall), {"cleared": 1})
        self.assertEqual([box["origin"] for box in p.boxes(1)], ["drawn"])

    def test_apply_recovers_policy_before_restart(self):
        from camera_config import Manager, Problem
        mgr = Manager()
        mgr.binary = str(COMMAND)
        native = mgr.native
        def interrupt(*args):
            if args[0] == "add":
                raise Problem("interrupted")
            return native(*args)
        with patch.object(mgr, "native", side_effect=interrupt):
            with self.assertRaises(Problem):
                mgr.change("add", "cam1", ["rtsp://example.invalid/live", ""])
        self.assertTrue(mgr.pending.is_file())
        real_run = subprocess.run
        def run(argv, **kw):
            if argv[0] == "systemctl":
                self.assertFalse(mgr.pending.exists())
                self.assertIn("cam1", mgr.policies())
                return SimpleNamespace(stdout="active", returncode=0)
            return real_run(argv, **kw)
        with patch("subprocess.run", side_effect=run):
            mgr.apply()
        self.assertTrue(mgr.list()["cam1"]["stream"])

    def test_switch_waits_for_active_pull(self):
        p = self.project()
        q = self.project("second")
        app = train_ui.App.__new__(train_ui.App)
        app.project = training.Project(p.name)
        app.project_var, app.detector_var, app.sight_tree = Mock(), Mock(), Mock()
        app.sight_tree.get_children.return_value = ()
        app.mode_vars, app.refresh_install, app.refresh = {}, Mock(), Mock()
        app.root = Mock()
        captured = app.project
        entered, release = threading.Event(), threading.Event()
        def fetch(action, *args):
            if action == "candidates":
                return [dict(offset=0, path="sample", at=1, kind="motion")]
            entered.set()
            release.wait(5)
            return picture()
        worker = threading.Thread(target=captured.pull, args=(SimpleNamespace(archive=fetch), "cam1", 0, 2))
        app.task = (worker, threading.Event(), "pull")
        worker.start()
        try:
            self.assertTrue(entered.wait(5))
            app.open(q.name)
            self.assertIs(app.project, captured)
        finally:
            release.set()
            worker.join()
        app.root.after.call_args.args[1]()
        self.addCleanup(app.project.close)
        self.assertEqual(app.project.name, q.name)
        self.assertEqual(len(p.images()), 1)
        self.assertEqual(len(q.images()), 0)

    def test_decode_before_import_and_clip_corners(self):
        p = self.project()
        path = self.base / "partial.png"
        path.write_bytes(picture()[:24])
        with self.assertRaises(training.Problem):
            p.import_files([path])
        self.assertFalse(p.images())
        i, _ = p.add_frame(picture())
        p.add_box(i, "dog", (-5, -3, 12, 9))
        self.assertEqual(p.boxes(i)[0]["box"], [0, 0, 7, 6])
        with self.assertRaises(training.Problem):
            p.add_box(i, "dog", (-10, 0, 8, 8))
        p.image_path(i).write_bytes(path.read_bytes())
        app = train_ui.App.__new__(train_ui.App)
        app.project, app.image_id = p, i
        app.canvas, app.frame_info = Mock(), {}
        app.canvas.winfo_width.return_value = app.canvas.winfo_height.return_value = 64
        app.show()
        self.assertIn("Remove frame", app.frame_info["text"])
        self.assertEqual(app.image_id, i)

    def test_new_project_and_delayed_error_dialog(self):
        with self.assertRaises(training.Problem):
            training.Project("new", create=True, classes=["dog", "bad class"])
        self.assertFalse((training.home() / "new").exists())
        app = train_ui.App.__new__(train_ui.App)
        app.task, app.root, app.error, app.refresh = None, Mock(), Mock(), Mock()
        callbacks = []
        app.root.after.side_effect = lambda delay, callback: callbacks.append(callback)
        def fail(*args):
            raise training.Problem("fixture unavailable")
        app.background("pull", fail)
        app.task[0].join(5)
        for callback in callbacks:
            callback()
        self.assertEqual(str(app.error.call_args.args[0]), "fixture unavailable")

    def test_image_and_idle_job_reads_are_bounded(self):
        p = self.project()
        for i in range(64):
            p.add_frame(picture(i))
        rows = []
        def count(cursor, row):
            rows.append(row)
            return row
        p.db.row_factory = count
        self.assertEqual(p.image(32)["id"], 32)
        self.assertEqual(len(rows), 1)
        for i in range(120):
            folder = p.root / "jobs" / f"job-{i:03}"
            folder.mkdir()
            (folder / "status.json").write_text(json.dumps(dict(
                id=folder.name, kind="evaluate", model="m001", state="done", progress=1)))
        app = train_ui.App.__new__(train_ui.App)
        app.project, app.jobs_tree, app.refresh_models = p, Mock(), Mock()
        app.jobs_tree.selection.return_value = app.jobs_tree.get_children.return_value = ()
        reads = []
        original = Path.read_text
        def read(path):
            reads.append(path)
            return original(path)
        with patch.object(Path, "read_text", read):
            app.refresh_jobs()
            self.assertLessEqual(len(reads), 50)
            reads.clear()
            app.refresh_jobs()
            self.assertFalse(reads)

if __name__ == "__main__":
    unittest.main()

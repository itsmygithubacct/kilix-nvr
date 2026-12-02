"""Regression cases for camera management and detector training."""
import io
import json
import os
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

if __name__ == "__main__":
    unittest.main()

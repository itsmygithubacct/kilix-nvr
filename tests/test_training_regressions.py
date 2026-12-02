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
        app.mode_vars, app.refresh = {}, Mock()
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

if __name__ == "__main__":
    unittest.main()

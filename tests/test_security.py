import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "display"))
import display
import training


class SecurityTests(unittest.TestCase):
    def test_archive_imports(self):
        probe = b'''import configparser, json, os, sys
print(json.dumps([os.getcwd() in map(os.path.abspath, sys.path),
                  configparser.__file__]))'''
        wall = display.Sources({})
        wall.archive_script = probe
        trainer = training.Recorder("")
        trainer.script = probe
        with tempfile.TemporaryDirectory() as folder:
            previous = os.getcwd()
            try:
                os.chdir(folder)
                for client, action in ((wall, "frame"), (trainer, "snapshot")):
                    cwd_on_path, origin = json.loads(client.archive(action))
                    self.assertFalse(cwd_on_path, "working directory in helper imports")
                    self.assertFalse(Path(origin).is_relative_to(folder))
            finally:
                os.chdir(previous)


if __name__ == "__main__":
    unittest.main()

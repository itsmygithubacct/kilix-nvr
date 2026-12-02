"""Offline checks for the bundled trainer."""
import importlib.machinery
import importlib.util
import io
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    loader = importlib.machinery.SourceFileLoader(name, str(ROOT / "tools" / name))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class TrainerTests(unittest.TestCase):
    def test_mismatching_release_weights_never_start_training(self):
        trainer = load("kilix-train-yolox")
        for cached in (True, False):
            with self.subTest(cached=cached), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                cache = root / ".cache/kilix-nvr-train"
                cache.mkdir(parents=True)
                path = cache / "yolox_tiny.pth"
                if cached:
                    path.write_bytes(b"incomplete")
                data = root / "data"
                data.mkdir()
                (data / "labels.txt").write_text("parcel\n")
                args = SimpleNamespace(dataset=data, model=root/"model", base=None, arch="tiny",
                                       size=(32,32), epochs=2, batch=1)
                with patch.dict(os.environ, {"HOME":folder}, clear=True), \
                     patch.object(trainer.urllib.request, "urlopen", return_value=io.BytesIO(b"incomplete")), \
                     patch.object(trainer.subprocess, "Popen") as launch:
                    with self.assertRaisesRegex(SystemExit, "SHA-256"):
                        trainer.train(args)
                    launch.assert_not_called()
                if not cached:
                    self.assertEqual(list(cache.iterdir()), [])


if __name__ == "__main__":
    unittest.main()

"""The Coral adapter's class table, label mapping and the installer's pins."""
import importlib.machinery
import importlib.util
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "tools/kilix-coral-install"


def adapter():
    loader = importlib.machinery.SourceFileLoader(
        "kilix_coral_detect", str(ROOT / "tools/kilix-coral-detect"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class CoralTests(unittest.TestCase):
    def test_class_table_is_the_recorders(self):
        source = (ROOT / "third_party/kilix-rtsp/src/krtsp_detect.c").read_text()
        table = re.search(r"COCO\[\] = \{(.*?)\};", source, re.S).group(1)
        self.assertEqual(tuple(re.findall(r'"([^"]+)"', table)),
                         adapter().KILIX_CLASSES)

    def test_names_its_classes_for_the_recorder(self):
        result = subprocess.run(["python3", str(ROOT / "tools/kilix-coral-detect"), "--labels"],
                                capture_output=True, text=True, check=True)
        self.assertEqual(tuple(result.stdout.splitlines()), adapter().KILIX_CLASSES)

    def test_labels_map_by_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            labels = Path(tmp) / "labels.txt"
            labels.write_text("0  person\n2  car\n7  truck\n11  street sign\n")
            mapped = adapter().label_map(labels)
        self.assertEqual(mapped, {0: 0, 2: 2, 7: 7})

    def test_every_pin_is_complete(self):
        pins = subprocess.run([str(INSTALLER), "--print-pins"], check=True,
                              capture_output=True, text=True).stdout.split("\n")
        rows = [row.split() for row in pins if row.strip()]
        self.assertEqual(len(rows), 10)
        for name, series, sha, size, url in rows:
            self.assertRegex(sha, r"^[0-9a-f]{64}$", name)
            self.assertGreater(int(size), 0, name)
            self.assertTrue(url.startswith("https://"), name)
            self.assertIn(series, {"any", "3.11", "3.12"}, name)
        for wheel in ("tflite_runtime.whl", "numpy.whl", "pillow.whl"):
            self.assertEqual({r[1] for r in rows if r[0] == wheel}, {"3.11", "3.12"})

    def test_refuses_root_and_relative_homes(self):
        result = subprocess.run([str(INSTALLER)], env={"PATH": "/usr/bin:/bin",
                                "HOME": "/nonexistent", "KILIX_CORAL_HOME": "relative"},
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must be absolute", result.stderr)


if __name__ == "__main__":
    unittest.main()

"""The Coral adapter's class table, label mapping and the installer's pins;
the shared Edge TPU server (kilix-coral-serve) against a stand-in
tflite_runtime; and kilix-yolox-detect's letterbox, decoding and choice
between the Edge TPU and the CPU."""
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "tools/kilix-coral-install"


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def adapter():
    return load("kilix_coral_detect", ROOT / "tools/kilix-coral-detect")


def yolox():
    return load("kilix_yolox_detect", ROOT / "tools/kilix-yolox-detect")


# A tflite_runtime whose "Edge TPU" adds one to every byte of a 2x2x3
# uint8 input and reports it as two outputs, so the server's plumbing can
# be checked without a Coral.
FAKE_TFLITE = """
import numpy as np, os
class Interpreter:
    def __init__(self, model_content, experimental_delegates=None, num_threads=None):
        self.data = model_content
        if self.data not in (b"model", b"model2"):
            raise ValueError("not a model")
        self.value = None
    def allocate_tensors(self):
        pass
    def get_input_details(self):
        return [{"name": "images", "index": 0, "shape": np.array([1, 2, 2, 3]),
                 "dtype": np.uint8, "quantization": (1.0, 0)}]
    def get_output_details(self):
        return [{"name": "PartitionedCall:%d" % i, "index": 1 + i, "shape": np.array([1, 2, 2, 3]),
                 "dtype": np.uint8, "quantization": (0.5, 1)} for i in range(2)]
    def set_tensor(self, index, value):
        self.value = value
    def invoke(self):
        pass
    def get_tensor(self, index):
        return self.value + index + (10 if self.data == b"model2" else 0)
def load_delegate(path, options):
    if os.environ.get("FAKE_NO_TPU"):
        raise ValueError("Failed to load delegate from libedgetpu.so.1")
    return object()
"""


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

    def test_privileged_rule_uses_verified_package(self):
        # Exercise the privileged branch with a private destination and no sudo.
        script = INSTALLER.read_text().split('if [ "$udev" = 1 ]; then', 1)[1]
        script = script.split('elif [ ! -e "$UDEV_RULE" ]; then', 1)[0]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            rule = "60-libedgetpu1-std.rules"
            (root / rule).write_text("# changed after staging")
            package = root / "package"
            (package / "DEBIAN").mkdir(parents=True)
            (package / "DEBIAN").chmod(0o755)
            (package / "DEBIAN/control").write_text(
                "Package: fixture\nVersion: 1\nArchitecture: all\n"
                "Maintainer: Test <test@example.invalid>\nDescription: test rule\n")
            rules = package / "usr/lib/udev/rules.d"
            rules.mkdir(parents=True)
            (rules / rule).write_text("# approved")
            deb = root / "runtime.deb"
            subprocess.run(["dpkg-deb", "--build", str(package), str(deb)],
                           capture_output=True, check=True)
            import hashlib
            pin = hashlib.sha256(deb.read_bytes()).hexdigest()
            target = root / "installed"
            env = dict(os.environ, PREFIX=str(root), deb=str(deb), UDEV_RULE=str(target),
                       PINS="libedgetpu.deb any " + pin, USER="fixture")
            simulated = ('set -eu; sudo() { if [ "$1" != udevadm ]; then "$@"; fi; }; '
                         'log() { :; }; ' + script)
            subprocess.run(["bash", "-c", simulated], env=env, check=True)
            self.assertEqual(target.read_text(), "# approved")
            deb.write_bytes(b"changed")
            self.assertNotEqual(subprocess.run(["bash", "-c", simulated], env=env,
                                               capture_output=True).returncode, 0)
            self.assertEqual(target.read_text(), "# approved")

    def test_only_replace_and_remove_installed_runtimes(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            prefix = root / "runtime"
            backup = root / "runtime.old"
            stage = root / "stage"
            for tree in (prefix, backup, stage):
                tree.mkdir()
            (prefix / "keep").touch()
            (backup / "keep").touch()
            env = dict(os.environ, HOME=str(root), KILIX_CORAL_HOME=str(prefix))
            # Keep both the user service and the network outside this fixture.
            for command in ("systemctl", "curl"):
                stub = root / command
                stub.write_text("#!/bin/sh\nexit 1\n")
                stub.chmod(0o755)
            env["PATH"] = folder + os.pathsep + os.environ["PATH"]
            for args in ([], ["--uninstall"]):
                result = subprocess.run([INSTALLER, *args], env=env, capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue((prefix / "keep").exists())
                self.assertTrue((backup / "keep").exists())
            (prefix / ".kilix-coral-runtime").write_text("kilix-coral-runtime-v1\n")
            (stage / ".kilix-coral-runtime").write_text("kilix-coral-runtime-v1\n")
            (stage / "new").touch()
            subprocess.run(["bash", "-c", 'source "$1"; publish_runtime "$2"',
                            "bash", INSTALLER, stage], env=env, check=True)
            self.assertTrue((prefix / "new").is_file())
            self.assertTrue((backup / "keep").is_file())
            subprocess.run([INSTALLER, "--uninstall"], env=env, check=True)
            self.assertFalse(prefix.exists())
            self.assertTrue((backup / "keep").is_file())

    def test_refuses_root_and_relative_homes(self):
        result = subprocess.run([str(INSTALLER)], env={"PATH": "/usr/bin:/bin",
                                "HOME": "/nonexistent", "KILIX_CORAL_HOME": "relative"},
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must be absolute", result.stderr)


class SharedTpuTests(unittest.TestCase):
    """kilix-coral-serve, run as installed (serve.py in a runtime with
    pylib/) against FAKE_TFLITE."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kilix-coral-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        runtime = self.tmp / "runtime"
        (runtime / "pylib/tflite_runtime").mkdir(parents=True)
        (runtime / "lib").mkdir()
        (runtime / "pylib/tflite_runtime/__init__.py").write_text("")
        (runtime / "pylib/tflite_runtime/interpreter.py").write_text(FAKE_TFLITE)
        shutil.copyfile(ROOT / "tools/kilix-coral-serve", runtime / "serve.py")
        serve = runtime / "serve"
        serve.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$(dirname "$0")/serve.py" --idle 2 "$@"\n')
        serve.chmod(0o755)
        (self.tmp / "model.tflite").write_bytes(b"model")
        self.runtime = runtime
        self.env = {"KILIX_CORAL_SOCKET": str(self.tmp / "run" / "sock"),
                    "KILIX_CORAL_HOME": str(runtime), "KILIX_CORAL_SERVE": str(serve)}
        self.saved = {k: os.environ.get(k) for k in list(self.env) + ["FAKE_NO_TPU"]}
        os.environ.update(self.env)
        self.addCleanup(self.restore)
        self.serve = load("kilix_coral_serve", ROOT / "tools/kilix-coral-serve")

    def restore(self):
        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        # Let an idle server exit before the directory goes.
        deadline = time.monotonic() + 10
        while (self.tmp / "run" / "sock").exists() and time.monotonic() < deadline:
            time.sleep(0.2)

    def test_starts_on_demand_and_serves_two_clients(self):
        first = self.serve.Client()
        second = self.serve.Client()
        info = first.open(self.tmp / "model.tflite")
        again = second.open(self.tmp / "model.tflite")
        self.assertEqual(info["handle"], again["handle"])  # one interpreter, shared
        self.assertEqual(info["inputs"][0]["shape"], [1, 2, 2, 3])
        self.assertEqual(info["outputs"][1]["scale"], 0.5)
        data = bytes(range(12))
        outputs = second.invoke(info["handle"], data)
        self.assertEqual([list(o) for o in outputs],
                         [[b + 1 for b in data], [b + 2 for b in data]])
        self.assertEqual(stat_mode(self.tmp / "run" / "sock"), 0o600)
        first.close()
        second.close()

    def test_model_generations_are_pinned_to_open_clients(self):
        path = self.tmp / "model.tflite"
        first = self.serve.Client()
        second = self.serve.Client()
        self.addCleanup(first.close)
        self.addCleanup(second.close)
        old = first.open(path)["handle"]
        replacement = path.with_suffix(".new")
        replacement.write_bytes(b"model2")
        replacement.replace(path)
        new = second.open(path)["handle"]
        self.assertNotEqual(old, new)
        self.assertEqual(first.invoke(old, bytes(12))[0], bytes([1])*12)
        self.assertEqual(second.invoke(new, bytes(12))[0], bytes([11])*12)
        first.close()
        for index in range(4):
            other = self.tmp / f"other{index}.tflite"
            other.write_bytes(b"model")
            transient = self.serve.Client()
            transient.open(other)
            transient.close()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            status, _ = second.call({"op":"status"})
            if status["clients"] == 1:
                break
            time.sleep(.01)
        self.assertEqual(status["models"], [str(path)])
        self.assertEqual(second.invoke(new, bytes(12))[0], bytes([11])*12)

    def test_wrong_input_size_is_an_error_not_a_crash(self):
        client = self.serve.Client()
        handle = client.open(self.tmp / "model.tflite")["handle"]
        with self.assertRaises(self.serve.Unavailable):
            client.invoke(handle, b"short")
        self.assertEqual(len(client.invoke(handle, bytes(12))), 2)  # still serving
        client.close()

    def test_no_device_is_reported_to_the_client(self):
        os.environ["FAKE_NO_TPU"] = "1"
        client = self.serve.Client()
        with self.assertRaisesRegex(self.serve.Unavailable, "cannot be opened"):
            client.open(self.tmp / "model.tflite")
        client.close()

    def test_rejects_foreign_peer_before_sending(self):
        (self.tmp / "run").mkdir(mode=0o700)
        with patch.object(self.serve.socket, "socket") as factory:
            sock = factory.return_value
            sock.getsockopt.return_value = self.serve.struct.pack("3i", 1, os.getuid() + 1, 0)
            with self.assertRaisesRegex(self.serve.Unavailable, "owner"):
                self.serve.Client(start=False)
            sock.sendall.assert_not_called()
            sock.close.assert_called_once()

    def test_no_runtime_means_unavailable(self):
        os.environ["KILIX_CORAL_SERVE"] = str(self.tmp / "missing")
        with self.assertRaises(self.serve.Unavailable):
            self.serve.Client(wait=0.5)


def stat_mode(path):
    return path.stat().st_mode & 0o777


class YoloxTests(unittest.TestCase):
    def test_letterbox_matches_bilinear_reference(self):
        d = yolox()
        rng = np.random.default_rng(1)
        image = rng.integers(0, 256, (36, 64, 3), np.uint8)
        canvas, ratio = d.Letterbox(32, 32)(image)
        self.assertEqual(ratio, 0.5)
        self.assertTrue((canvas[18:] == 114).all())
        # cv2.INTER_LINEAR at exactly half size averages each 2x2 block.
        blocks = image.reshape(18, 2, 32, 2, 3).astype(float).mean((1, 3))
        self.assertLessEqual(np.abs(canvas[:18].astype(float) - blocks).max(), 0.5 + 1e-6)
        same, _ = d.Letterbox(36, 64)(np.dstack([image, np.zeros((36, 64), np.uint8)]))
        self.assertTrue((same == image).all())  # BGRA in, alpha dropped, no resampling

    def test_decoding_logits_and_probabilities_agree(self):
        d = yolox()
        rng = np.random.default_rng(2)
        heads = {}
        for stride, n in ((8, 8), (16, 4), (32, 2)):
            heads[f"reg_s{stride}"] = rng.normal(0, 0.5, (4, n, n)).astype(np.float32)
            heads[f"obj_s{stride}"] = rng.normal(-3, 2, (1, n, n)).astype(np.float32)
            heads[f"cls_s{stride}"] = rng.normal(0, 2, (2, n, n)).astype(np.float32)
        logits = d.Decoder(["a", "b"], (64, 64))(heads, 1.0, (64, 64, 3), 0.05)
        probs = {k: (d.sigmoid(v) if not k.startswith("reg") else v) for k, v in heads.items()}
        same = d.Decoder(["a", "b"], (64, 64), probabilities=True)(probs, 1.0, (64, 64, 3), 0.05)
        self.assertTrue(logits)
        self.assertEqual(len(logits), len(same))
        for x, y in zip(logits, same):
            self.assertEqual(x[0], y[0])
            self.assertTrue(np.allclose(x[1:], y[1:], atol=1e-4))

    def test_padding_candidates_do_not_consume_output_slots(self):
        d = yolox()
        heads = {}
        for stride in d.STRIDES:
            for kind, channels in (("reg",4), ("cls",1), ("obj",1)):
                heads[f"{kind}_s{stride}"] = np.zeros((channels,384//stride,640//stride), np.float32)
        for row in range(d.SLOTS):
            heads["cls_s8"][0,row,65] = .95
            heads["obj_s8"][0,row,65] = 1
        heads["cls_s8"][0,5,7] = .85
        heads["obj_s8"][0,5,7] = 1
        decoder = d.Decoder(["parcel"], (384,640), probabilities=True)
        boxes = decoder(heads, 1., (384,384,3), .25)
        self.assertEqual(len(boxes), 1)
        self.assertAlmostEqual(boxes[0][1], .85)

    def test_converter_output_names_map_to_heads(self):
        d = yolox()
        order = ["reg_s8", "obj_s8", "cls_s8"]
        self.assertEqual(d.head_name("PartitionedCall:2", order), "cls_s8")
        self.assertEqual(d.head_name("obj_s8", order), "obj_s8")
        self.assertEqual(d.head_name("StatefulPartitionedCall:9", order), "StatefulPartitionedCall:9")

    def test_uses_the_edge_tpu_only_for_a_usable_build(self):
        d = yolox()
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            self.assertIn("coral.json", d.coral_usable(tmp))
            (tmp / "coral.json").write_text(json.dumps({"usable": False, "reason": "AP50 0.70 vs 0.90"}))
            (tmp / "model_edgetpu.tflite").write_bytes(b"x")
            self.assertIn("AP50 0.70", d.coral_usable(tmp))
            (tmp / "coral.json").write_text(json.dumps({"usable": True}))
            self.assertIsNone(d.coral_usable(tmp))
            (tmp / "model_edgetpu.tflite").unlink()
            self.assertIn("missing", d.coral_usable(tmp))

    def test_explicit_coral_fails_on_invoke(self):
        from unittest.mock import patch
        d = yolox()
        class Broken:
            names, where = ["item"], "edge tpu"
            def detect(self, image, floor):
                raise RuntimeError("fixture invoke failed")
        with patch.object(d, "coral_usable", return_value=None), \
             patch.object(d, "CoralModel", return_value=Broken()), \
             patch.object(d, "Model", side_effect=AssertionError("unexpected CPU fallback")):
            detector = d.Detector(".", 1, "coral", say=lambda msg: None)
            with self.assertRaisesRegex(RuntimeError, "fixture invoke failed"):
                detector.detect(None, .25)

    def test_ssd_backend_after_device_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = Path(folder)
            script = runtime / "detect.py"
            shutil.copyfile(ROOT / "tools/kilix-coral-detect", script)
            (runtime / "labels.txt").write_text("0 person\n")
            package = runtime / "pylib/tflite_runtime"
            package.mkdir(parents=True)
            (package / "__init__.py").touch()
            (package / "interpreter.py").write_text("""import numpy as np
def load_delegate(*args): return object()
class Interpreter:
    def __init__(self, model_path, **kwargs):
        self.cpu = model_path.endswith("cpu_model.tflite")
    def allocate_tensors(self): pass
    def get_input_details(self):
        return [{"index": 0, "shape": [1, 8, 8, 3]}]
    def get_output_details(self):
        return [{"index": i} for i in range(4)]
    def set_tensor(self,i,value): pass
    def invoke(self):
        if not self.cpu: raise RuntimeError("fixture invoke failed")
    def get_tensor(self,i): return np.zeros((1,1,4)) if i == 0 else np.zeros((1,)) if i == 3 else np.zeros((1,1))
""")
            for args, succeeds in (([], True), (["--backend", "coral"], False)):
                done = subprocess.run([sys.executable, script, "--geometry", "8x8", *args],
                                      input=bytes(8*8*4*2), capture_output=True,
                                      env=dict(os.environ, KILIX_CORAL="usb"))
                self.assertIn(b"fixture invoke failed", done.stderr)
                self.assertEqual(done.returncode == 0, succeeds)
                self.assertEqual(len(done.stdout), 960 if succeeds else 0)

    def test_falls_back_to_the_cpu_when_the_tpu_fails_mid_run(self):
        d = yolox()

        class Broken:
            where, names = "edge tpu", ["a"]

            def detect(self, bgr, floor):
                raise RuntimeError("usb unplugged")

        class Cpu:
            where, names = "cpu", ["a"]

            def __init__(self, directory, threads):
                pass

            def detect(self, bgr, floor):
                return [(0, 0.9, 1, 2, 3, 4)]

        said = []
        detector = d.Detector.__new__(d.Detector)
        detector.backend = "auto"
        detector.dir, detector.threads, detector.say, detector.model = "m", 1, said.append, Broken()
        original, d.Model = d.Model, Cpu
        try:
            self.assertEqual(detector.detect(None, 0.5), [(0, 0.9, 1, 2, 3, 4)])
            self.assertEqual(detector.model.where, "cpu")
        finally:
            d.Model = original
        self.assertIn("usb unplugged", said[0])


if __name__ == "__main__":
    unittest.main()

import io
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


    def test_dataset_transfer_source(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            models = root / "models/m001"
            models.mkdir(parents=True)
            datasets = root / "datasets"
            datasets.mkdir()
            (datasets / "d002").symlink_to(models, target_is_directory=True)
            job = training.Job(Mock(root=root), "job", "evaluate", root,
                               {"train_host": "example.invalid"}, model="m001")
            job.sync = Mock(side_effect=AssertionError("transfer attempted"))
            for unexpected in (str(root), "../models", "d002", "missing"):
                (models / "train.json").write_text(json.dumps({"dataset": unexpected}))
                with self.subTest(dataset=unexpected), self.assertRaises(training.Problem):
                    job.trainer()
                job.sync.assert_not_called()


    def test_frigate_recordings_check_certificates(self):
        # FFmpeg's HTTPS accepts any certificate unless asked to check.
        with patch.dict(os.environ, {"SSL_CERT_FILE": "/tmp/ca.pem"}):
            self.assertEqual(display.tls_input("https://frigate.example.invalid/a.mp4"),
                             ["-tls_verify", "1", "-ca_file", "/tmp/ca.pem"])
        with patch.dict(os.environ):
            os.environ.pop("SSL_CERT_FILE", None)
            self.assertEqual(display.tls_input("HTTPS://frigate.example.invalid/a.mp4"),
                             ["-tls_verify", "1"])
        self.assertEqual(display.tls_input("/tmp/clip.mp4"), [])
        self.assertEqual(display.tls_input("http://frigate.example.invalid/a.mp4"), [])

    def test_frigate_response_budget(self):
        class Oversized(io.BytesIO):
            def read(self, size=-1):
                if size <= 0 or size > 32 * 1024 * 1024 + 1:
                    raise AssertionError("unbounded response read")
                return b"x" * size

        for raw in (False, True):
            with self.subTest(raw=raw), patch.object(display.urllib.request, "urlopen",
                    side_effect=[Oversized(), io.BytesIO(b"{}")]):
                with self.assertRaisesRegex(ValueError, "too large"):
                    display.request("https://example.invalid", raw=raw)
                self.assertEqual(display.request("https://example.invalid", raw=raw),
                                 b"{}" if raw else {})


    def test_remote_directory_is_one_path(self):
        import shlex
        import subprocess
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            project = Mock(root=root)
            project.name = "inspection"
            model = root / "models/m001"
            model.mkdir(parents=True)
            (model / "train.json").write_text('{"dataset": "d001"}')
            (root / "datasets/d001").mkdir(parents=True)
            remote = root / "remote work's files"
            job = training.Job(project, "job", "evaluate", root,
                               {"train_host": "example.invalid", "remote_dir": str(remote),
                                "trainer": "trainer"}, model="m001")
            transfers = []
            real_run = subprocess.run
            def sync(argv):
                if argv[0] == "ssh":
                    done = real_run(["sh", "-c", argv[-1]], cwd=root, capture_output=True,
                                    text=True)
                    self.assertEqual(done.returncode, 0, "work directory lost quoting")
                    self.assertTrue((remote / "inspection/models").is_dir())
                    return done.stdout
                transfers.append(argv)
            job.sync = sync
            with patch.object(training.subprocess, "Popen", wraps=subprocess.Popen) as launch:
                original = launch._mock_wraps
                def route(argv, *args, **kwargs):
                    if argv[0] == "ssh":
                        return Mock(stdout=io.StringIO(""), wait=Mock(return_value=0))
                    return original(argv, *args, **kwargs)
                launch.side_effect = route
                job.trainer()
                invocation = next(c.args[0] for c in launch.call_args_list if c.args[0][0] == "ssh")
            base = remote / "inspection"
            self.assertEqual(shlex.split(invocation[-1]),
                             ["trainer", "evaluate", str(base / "models/m001"),
                              str(base / "datasets/d001")])
            for transfer in transfers:
                self.assertIn("--protect-args", transfer)
                self.assertTrue(any(arg.startswith("example.invalid:" + str(base) + "/")
                                    for arg in transfer))


    def test_interrupted_snapshot_leaves_no_manifest(self):
        import subprocess
        with tempfile.TemporaryDirectory() as folder:
            env = dict(os.environ, XDG_RUNTIME_DIR=folder)
            helper = '''import archive, secrets, sys
url = "rtsp://cam1:" + secrets.token_hex(8) + "@example.invalid/live"
args, manifest = archive.private_input(url)
print("ready", flush=True)
sys.stdin.readline()
if hasattr(manifest, "read"):
    with manifest:
        print(manifest.readline().strip())
else:
    with open(manifest) as file:
        print(file.readline().strip())
'''
            def start():
                return subprocess.Popen([sys.executable, "-c", helper],
                    cwd=Path(display.__file__).parent, env=env, text=True,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            with start() as stopped, start() as live:
                try:
                    for proc in (stopped, live):
                        self.assertEqual(proc.stdout.readline().strip(), "ready")
                    stopped.kill()
                    stopped.wait(timeout=3)
                    stdout, _ = live.communicate("\n", timeout=3)
                    self.assertEqual(stdout.strip(), "ffconcat version 1.0")
                    self.assertFalse(list(Path(folder).rglob("*.ffconcat")),
                                     "credential manifest survived the consumer")
                finally:
                    for proc in (stopped, live):
                        if proc.poll() is None:
                            proc.kill()


if __name__ == "__main__":
    unittest.main()

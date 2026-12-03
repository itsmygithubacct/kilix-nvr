"""Camera certificates are checked by kilix-rtsp, not by FFmpeg.

FFmpeg's RTSPS ignores tls_verify, so with it alone a server holding an
untrusted or wrong-host certificate receives the camera's requests and
credentials.  Through cameras.conf, every path that opens a camera - the
recorder's decode and archive processes, its sound listener, `check` and
the wall's snapshot - must refuse such a server before any byte reaches
it, say why, and still reach a trusted, pinned or explicitly unchecked
camera.
"""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

BINARY = Path(sys.argv.pop(1)).resolve()
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "display"))
from tls_camera import CA, FAKE_FFMPEG, TlsCamera, fingerprint  # noqa: E402
import archive  # noqa: E402

RELAYED = "file,rtsp,tcp,udp,rtp"
REFUSALS = (
    # served certificate, cameras.conf lines, reason
    ("self", (f"tls_ca = {CA}",), "certificate rejected"),
    ("wronghost", (f"tls_ca = {CA}",), "hostname mismatch"),
    ("good", (), "certificate rejected"),  # the test CA is in no system store
    ("self", (f"tls_pin = {fingerprint('good')}",), "does not match tls_pin"),
)


class CameraTls(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        config = self.root / "rtsp/config"
        config.mkdir(parents=True, mode=0o700)
        config.parent.chmod(0o700)
        self.sources = config / "cameras.conf"
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        self.fake = bin_dir / "ffmpeg"
        self.fake.write_text(FAKE_FFMPEG)
        self.fake.chmod(0o700)
        self.log = self.root / "ffmpeg-requests.log"
        self.env = {**os.environ, "KILIX_RTSP_HOME": str(config.parent),
                    "KILIX_NVR_HOME": str(self.root / "nvr"),
                    "KILIX_RTSP_FFMPEG": str(self.fake),
                    "PATH": f"{bin_dir}:{os.environ['PATH']}",
                    "TLS_FFMPEG_LOG": str(self.log)}

    def camera(self, stem):
        camera = TlsCamera(stem)
        self.addCleanup(camera.close)
        return camera

    def configure(self, url, *lines):
        self.sources.write_text('[camera "cam1"]\n' + f"main = {url}\n"
                                + "".join(line + "\n" for line in lines))
        self.sources.chmod(0o600)

    def requests(self):
        return self.log.read_text().splitlines() if self.log.exists() else []


class CheckTests(CameraTls):
    """`kilix-nvr check`: the recorder's source, configured from cameras.conf."""

    def check(self):
        result = subprocess.run([BINARY, "check", "cam1", "--seconds", "3"], env=self.env,
                                capture_output=True, text=True, timeout=30)
        self.assertNotIn("fixture-secret", result.stdout + result.stderr)
        return result

    def test_trusted_ca_reaches_the_camera_through_the_relay(self):
        camera = self.camera("good")
        for host in ("localhost", "127.0.0.1"):
            with self.subTest(host=host):
                self.configure(camera.url(host), f"tls_ca = {CA}")
                result = self.check()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("fresh video received", result.stdout)
        self.assertEqual(self.requests(), [f"decode RTSP/1.0 404 Not Found {RELAYED}"] * 2)
        self.assertTrue(camera.requests[0].startswith(
            "OPTIONS rtsp://cam1:fixture-secret@127.0.0.1:"), camera.requests)

    def test_refused_certificates_receive_nothing(self):
        for stem, lines, reason in REFUSALS:
            with self.subTest(stem=stem, reason=reason):
                camera = self.camera(stem)
                self.configure(camera.url(), *lines)
                result = self.check()
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"TLS to localhost:{camera.port} refused", result.stderr)
                self.assertIn(reason, result.stderr)
                self.assertIn("tls_pin", result.stderr)  # how to fix it
                self.assertNotIn("no fresh video", result.stderr)
                self.assertEqual(camera.application_bytes, 0)
                self.assertEqual(self.requests(), [])

    def test_pinned_self_signed_camera(self):
        camera = self.camera("self")
        self.configure(camera.url(), f"tls_pin = {fingerprint('self')}")
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(camera.requests), 1)

    def test_insecure_is_an_explicit_opt_out(self):
        camera = self.camera("self")
        self.configure(camera.url(), "tls = insecure")
        self.check()
        # FFmpeg is handed the rtsps:// URL itself, with TLS allowed.
        self.assertIn("decode input rtsps file,rtsp,rtsps,tcp,udp,rtp,tls,crypto",
                      self.requests())


class RecorderTests(CameraTls):
    """`kilix-nvr run`: decode, archive and sound listener."""

    def run_recorder(self):
        subprocess.run([BINARY, "add", "cam1"], env=self.env, check=True,
                       capture_output=True, timeout=20)
        subprocess.run([BINARY, "set", "cam1", "sound_events=on"], env=self.env,
                       check=True, capture_output=True, timeout=20)
        result = subprocess.run([BINARY, "run", "--no-publish", "--seconds", "4"],
                                env=self.env, capture_output=True, text=True, timeout=60)
        self.assertNotIn("fixture-secret", result.stdout + result.stderr)
        logs = "".join(path.read_text(errors="replace")
                       for path in (self.root / "nvr").rglob("*.log"))
        self.assertNotIn("fixture-secret", logs)
        return result, logs

    def test_trusted_camera_is_recorded_and_heard(self):
        camera = self.camera("good")
        # A distinct substream, so the archive is its own process: a camera
        # with one stream records through the decoder's verified connection.
        self.configure(camera.url(), f"sub = {camera.url()}-sub", f"tls_ca = {CA}")
        self.run_recorder()
        answered = {line.split()[0]: line.split()[-1] for line in self.requests()
                    if " 404 Not Found " in line}
        self.assertEqual(set(answered), {"decode", "record", "audio"}, self.requests())
        # kilix-rtsp's own processes may not open TLS at all; the sound
        # provider keeps its own whitelist but is handed the relay too.
        self.assertEqual(answered["decode"], RELAYED)
        self.assertEqual(answered["record"], RELAYED)
        self.assertEqual(len(camera.requests), 3)
        self.assertTrue(all(" rtsp://cam1:fixture-secret@127.0.0.1:" in line
                            for line in camera.requests), camera.requests)

    def test_untrusted_camera_is_refused_on_every_path(self):
        camera = self.camera("self")
        self.configure(camera.url(), f"tls_ca = {CA}")
        result, logs = self.run_recorder()
        self.assertEqual(camera.application_bytes, 0)
        self.assertEqual(self.requests(), [])
        refusal = f"TLS to localhost:{camera.port} refused: certificate rejected"
        self.assertIn(refusal, logs)                       # decode and archive
        self.assertIn("sound: " + refusal, result.stderr)  # the listener


class ArchiveTests(CameraTls):
    """The wall's snapshot, run by archive.py locally or on the recorder."""

    def setUp(self):
        super().setUp()
        saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
        os.environ.update(self.env)

    def snapshot(self):
        return archive.read_archive("snapshot", "cam1")

    def test_trusted_pinned_and_insecure(self):
        camera = self.camera("good")
        self.configure(camera.url(), f"tls_ca = {CA}")
        self.snapshot()
        self.assertEqual(self.requests(), [f"snapshot RTSP/1.0 404 Not Found {RELAYED}"])
        self.assertTrue(camera.requests[0].startswith(
            "OPTIONS rtsp://cam1:fixture-secret@127.0.0.1:"))

        pinned = self.camera("self")
        self.configure(pinned.url(), f"tls_pin = {fingerprint('self')}")
        self.snapshot()
        self.assertEqual(len(pinned.requests), 1)

        self.configure(pinned.url(), "tls = insecure")
        with self.assertRaises(subprocess.CalledProcessError):
            self.snapshot()
        self.assertEqual(self.requests()[-1],
                         "snapshot input rtsps file,rtsp,rtsps,tcp,udp,rtp,tls,crypto")

    def test_refused_certificates_receive_nothing(self):
        for stem, lines, reason in REFUSALS + (("wronghost", (f"tls_ca = {CA}",), "mismatch"),):
            with self.subTest(stem=stem, reason=reason):
                camera = self.camera(stem)
                host = "127.0.0.1" if reason == "mismatch" else "localhost"
                self.configure(camera.url(host), *lines)
                with self.assertRaises(archive.TlsRefused) as raised:
                    self.snapshot()
                self.assertIn(reason.lower(), str(raised.exception).lower())
                self.assertNotIn("fixture-secret", str(raised.exception))
                time.sleep(0.1)
                self.assertEqual(camera.application_bytes, 0)
                self.assertEqual(self.requests(), [])

    def test_helper_reports_the_reason(self):
        # How the wall runs it, here or on the recorder over ssh.
        camera = self.camera("self")
        self.configure(camera.url(), f"tls_ca = {CA}")
        script = (HERE.parent / "display/archive.py").read_bytes()
        result = subprocess.run(["python3", "-I", "-", "snapshot", "cam1"], input=script,
                                env=self.env, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr.decode().strip(),
                         f"kilix archive: TLS to localhost:{camera.port} refused: "
                         "certificate rejected: self-signed certificate")
        self.assertEqual(camera.application_bytes, 0)

    def test_malformed_settings_are_refused(self):
        for lines in (("tls = off",), ("tls = pin",), ("tls_pin = sha256:00",),
                      ("tls = insecure", f"tls_pin = {fingerprint('self')}"),
                      ("tls_ca = relative.pem",)):
            with self.subTest(lines=lines):
                self.configure("rtsps://cam1.example.invalid/1", *lines)
                with self.assertRaises(ValueError):
                    self.snapshot()

    @unittest.skipUnless(shutil.which("ffmpeg"), "requires FFmpeg")
    def test_real_ffmpeg(self):
        os.environ["PATH"] = self.env["PATH"].split(":", 1)[1]
        camera = self.camera("good")
        self.configure(camera.url(), f"tls_ca = {CA}")
        with self.assertRaises(subprocess.CalledProcessError):
            self.snapshot()  # the camera answers 404
        self.assertTrue(camera.requests)
        self.assertIn(" rtsp://", camera.requests[0])
        self.assertIn("127.0.0.1:", camera.requests[0])

        untrusted = self.camera("wronghost")
        self.configure(untrusted.url(), f"tls_ca = {CA}")
        with self.assertRaises(archive.TlsRefused):
            self.snapshot()
        self.assertEqual(untrusted.application_bytes, 0)


if __name__ == "__main__":
    unittest.main()

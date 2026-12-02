"""Camera URLs reach ffmpeg through a private manifest, never argv."""
import os
import secrets
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "display"))
runtime = tempfile.mkdtemp()
os.chmod(runtime, 0o700)
os.environ["XDG_RUNTIME_DIR"] = runtime
import archive  # noqa: E402

password = secrets.token_hex(8) + "@'"
args, manifest = archive.private_input(f"rtsp://cam1:{password}@example.invalid/ch1")
assert not any(password in arg or "example.invalid" in arg for arg in args)
body = manifest.read()
assert "%40%27@example.invalid/ch1'" in body
assert os.fstat(manifest.fileno()).st_mode & 0o777 == 0o600
assert os.fstat(manifest.fileno()).st_nlink == 0
manifest.close()
assert archive.private_input("rtsp://example.invalid/ch1")[1] is None
print("ok archive keeps camera passwords off argv")

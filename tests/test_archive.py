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
print("ok archive keeps camera passwords off argv")
# Query-only authentication and plain configured URLs use the same private handoff.
for source in ("rtsp://example.invalid/stream?token=fixture", "rtsp://example.invalid"):
    args, manifest = archive.private_input(source)
    assert manifest is not None
    assert all(source not in arg and "token=" not in arg for arg in args), args
    assert "file '" + source + "'" in manifest.read()
    manifest.close()
print("ok archive keeps configured stream URLs off argv")

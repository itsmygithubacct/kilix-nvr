"""Camera URLs reach ffmpeg through a private manifest, never argv."""
import os
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "display"))
runtime = tempfile.mkdtemp()
os.chmod(runtime, 0o700)
os.environ["XDG_RUNTIME_DIR"] = runtime
import archive  # noqa: E402

args, name = archive.private_input("rtsp://op:p@ss'w@203.0.113.9:554/ch1")
assert not any("p@ss" in a or "203.0.113.9" in a for a in args), args
body = Path(name).read_text()
assert "file 'rtsp://op:p%40ss%27w@203.0.113.9:554/ch1'" in body, body
assert os.stat(name).st_mode & 0o777 == 0o600
os.unlink(name)
assert archive.private_input("rtsp://203.0.113.9/ch1")[1] is None
print("ok archive keeps camera passwords off argv")

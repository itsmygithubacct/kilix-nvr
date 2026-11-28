"""Exercise installed-style management commands using isolated recorder state."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

binary = Path(sys.argv[1]).resolve()
with tempfile.TemporaryDirectory() as temp:
    root = Path(temp)
    env = dict(os.environ, KILIX_RTSP_HOME=str(root / "rtsp"), KILIX_NVR_HOME=str(root / "nvr"))

    def camera(*args, data="", ok=True):
        p = subprocess.run([binary, "camera", *args], input=data, text=True,
                           capture_output=True, env=env)
        assert (p.returncode == 0) == ok, (args, p.stderr)
        assert "sample-password" not in p.stdout + p.stderr
        return p.stdout

    camera("add", "front", "--stdin", data="rtsp://user:sample-password@example.invalid/main\n")
    camera("configure", "front", "record=clips", "motion=on", "retain_days=7")
    inventory = json.loads(camera("list", "--json"))
    assert inventory["front"]["policy"]["motion"] == "on"
    config = root / "rtsp/config/cameras.conf"
    assert config.stat().st_mode & 0o077 == 0
    previous = config.read_bytes()
    camera("streams", "front", "--stdin", data="invalid-sample-password", ok=False)
    camera("remove", "front", ok=False)
    assert config.read_bytes() == previous
    camera("add", "side", "--stdin", data="rtsp://example.invalid/video")
    with config.open("a") as f:
        f.write('\n[group "both"]\ncameras = front,side\n')
    camera("remove", "front", "--yes")
    assert "front" not in config.read_text()
    assert '[group "both"]' in config.read_text()
    assert list(json.loads(camera("list", "--json"))) == ["side"]

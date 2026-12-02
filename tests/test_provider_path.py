from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    (root / "bin/fixture-provider").mkdir(parents=True)
    (root / "tools").mkdir()
    tool = root / "tools/fixture-provider"
    tool.write_text("#!/bin/sh\nexit 0\n")
    tool.chmod(0o700)
    probe = root / "bin/probe"
    shutil.copy(sys.argv[1], probe)
    subprocess.run([probe], check=True)

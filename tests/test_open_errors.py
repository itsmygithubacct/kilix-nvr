import errno
import os
from pathlib import Path
import subprocess
import sys
import tempfile

for command, filename in (("list", "cameras.db"), ("events", "events.db")):
    for problem in (os.strerror(errno.EISDIR), "file is not a database"):
        with tempfile.TemporaryDirectory() as home:
            state = Path(home) / "state"
            state.mkdir()
            database = state / filename
            if problem == os.strerror(errno.EISDIR):
                database.mkdir()
            else:
                database.write_text("invalid database contents")
            result = subprocess.run([sys.argv[1], command], capture_output=True,
                                    text=True, env=dict(os.environ, KILIX_NVR_HOME=home))
            assert result.returncode and problem in result.stderr, result.stderr
            assert ("policy store" if command == "list" else "event store") in result.stderr

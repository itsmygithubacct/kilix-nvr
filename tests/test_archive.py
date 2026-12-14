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

# A busy camera cannot evict other detectors, other cameras, or reviewed work.
import sqlite3
from contextlib import closing

with closing(sqlite3.connect(":memory:")) as db:
    assert not archive.read_findings(db)
    db.execute("CREATE TABLE finding(camera,at,label,detector)")
    db.execute("INSERT INTO finding VALUES('a', 1, 'animal', 'rare')")
    db.executemany("INSERT INTO finding VALUES('a', ?, 'other', 'busy')",
                   [(i,) for i in range(2, 2005)])
    assert len(archive.read_findings(db)) == 2001
    assert archive.read_findings(db, "", "rare") == [["a", 1, "animal", "rare", 0, "", ""]]
    assert not archive.read_findings(db, "b", "rare")
    db.execute("DROP TABLE finding")
    db.execute("CREATE TABLE finding(id INTEGER PRIMARY KEY,camera,at,label,detector,mode,x,y,w,h)")
    db.execute("CREATE TABLE verdict(finding INTEGER PRIMARY KEY,verdict,label)")
    db.executemany("INSERT INTO finding VALUES(NULL,?,1,'item','busy',?,64,36,64,36)",
                   [('a','manual'), ('a','live'), ('b','live'), ('a','live')])
    db.execute("INSERT INTO verdict VALUES(2,'agree','')")
    db.executemany("INSERT INTO finding VALUES(NULL,'a',?,'other','busy','live',0,0,1,1)",
                   [(i,) for i in range(2, 2005)])
    rows = archive.read_findings(db)
    assert len(rows) == 2003 and [r[4] for r in rows[-3:]] == [3, 2, 1]
    assert rows[-2][5:] == ['agree', '', .1, .1, .1, .1]
    assert len(archive.read_findings(db, 'a', 'busy')) == 2006
    assert len(archive.read_findings(db, 'b', 'busy')) == 1
print("ok archive isolates camera and detector history")

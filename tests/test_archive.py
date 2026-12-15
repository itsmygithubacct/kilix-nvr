"""Camera URLs reach ffmpeg through a private manifest, never argv."""
import json
import os
import secrets
from pathlib import Path
import sys
import tempfile
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "display"))
runtime = tempfile.mkdtemp()
os.chmod(runtime, 0o700)
os.environ["XDG_RUNTIME_DIR"] = runtime
import archive  # noqa: E402
import web_archive  # noqa: E402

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

# A session can end before a minute, or a segment can run beyond one.
# The wall, frame picker and training samples must share its coverage.
with tempfile.TemporaryDirectory() as folder:
    archive.ROOT = Path(folder)
    camera = "camera"
    directory = archive.ROOT / "segments" / camera
    directory.mkdir(parents=True)
    paths = []
    for i, (start, stop) in enumerate(((100, 105), (120, 274))):
        session = f"20260101T010203Z-{i:08x}"
        path = directory / f"{session}-000000.mkv"
        # Ordinary recordings use the index without opening the media.
        path.write_bytes(b"indexed".ljust(16384, b"\0"))
        paths.append(str(path))
        (directory / f".{session}.kseg").write_text(
            f"kilix-segments 1 {session}\ndone 0 {start}000000000 {stop}000000000\n")
    assert archive.footage_at(camera, 104.5) == (paths[0], 4.5)
    assert archive.footage_at(camera, 105) == (None, 0.)
    assert archive.footage_at(camera, 265) == (paths[1], 145.)
    assert archive.footage_at(camera, 274) == (None, 0.)
    assert web_archive.recordings(camera, 105, 120) == []
    assert web_archive.recordings(camera, 265, 280) == [(120, 274, "segment", paths[1])]
    rows = archive.candidates(camera, "100,280,recording,100,10")
    assert [r["at"] for r in rows] == [100, *range(120, 274, 10)]
    assert all(r["path"] == paths[1] for r in rows[1:])

    # A real clip in the gap takes precedence over an expired segment.
    clip = archive.ROOT / "clip.mkv"
    clip.write_bytes(b"clip")
    (archive.ROOT / "state").mkdir()
    with closing(sqlite3.connect(archive.ROOT / "state/events.db")) as db, db:
        db.execute("CREATE TABLE event(id, camera, started, ended)")
        db.execute("CREATE TABLE media(event, path, kind)")
        db.execute("CREATE TABLE detection(event, at, label)")
        db.execute("INSERT INTO event VALUES(1, ?, 109, 114)", (camera,))
        db.execute("INSERT INTO media VALUES(1, ?, 'clip')", (str(clip),))
        db.execute("INSERT INTO detection VALUES(1, 111, 'animal')")
    assert archive.footage_at(camera, 111) == (str(clip), 2.)
    candidate, = archive.candidates(camera, "100,120,detection")
    assert candidate["path"] == str(clip) and candidate["offset"] == 2.
print("ok archive uses the indexed end for frames and training samples")

# An interrupted writer may have declared a picture stream but written
# only audio packets. The same name can later hold a completed recording.
with tempfile.TemporaryDirectory() as folder:
    archive.ROOT = Path(folder)
    directory = archive.ROOT / "segments" / "camera"
    directory.mkdir(parents=True)
    legacy = directory / "2000-01-01_01.02.03.mkv"
    legacy.write_bytes(b"incomplete")
    assert not archive.recordings("camera")
    legacy.unlink()
    session = "20260101T010203Z-00000002"
    path = directory / f"{session}-000000.mkv"
    # A restored or rapidly rewritten file can keep its timestamp.
    # The unfinished and complete dark frames also have the same length.
    def replace(data):
        path.write_bytes(data)
        os.utime(path, (100, 100))

    replace(b"unfinished")
    original = path.stat()
    initial = archive._media_version(path, original)
    (directory / f".{session}.kseg").write_text(
        f"kilix-segments 1 {session}\ndone 0 100000000000 100040000000\n")
    data = {"format": {"duration": "1.4"},
            "streams": [{"index": 0, "codec_type": "audio"},
                        {"index": 1, "codec_type": "video", "width": 64, "height": 48}],
            "packets": [{"stream_index": 0, "pts_time": "0", "duration_time": "1.4"}]}
    with patch.object(archive.subprocess, "check_output",
                      side_effect=lambda *a, **kw: json.dumps(data)) as probe:
        assert not archive.recordings("camera")
        assert not archive.recordings("camera")
        assert probe.call_count == 1
        data["packets"].append({"stream_index": 1, "pts_time": "0", "duration_time": "0.1"})
        # A decoder error with nothing but a blank replacement picture is
        # different from a real single frame in a damaged or dark recording.
        picture = Mock(returncode=0, stdout=b"\x80" * 9, stderr=b"decoder error")
        with patch.object(archive.subprocess, "run", return_value=picture):
            replace(b"damaged frame")
            assert not archive.recordings("camera")
            picture.stdout += b"\x70\x70\x70"
            replace(b"visible frame data")
            assert archive.footage_at("camera", 100.01) == (str(path), 100.01 - 100)
            assert archive.footage_at("camera", 100.05) == (None, 0.)
            picture.stdout, picture.stderr = b"\0" * 9, b""
            replace(b"dark frame")
            # Simulate a filesystem with no visible timestamp change.
            assert path.stat().st_size == original.st_size
            assert archive._media_version(path, original) != initial
            assert len(archive.recordings("camera")) == 1
            assert archive.footage_at("camera", 100) == (str(path), 0.)
            sample, = archive.candidates("camera", "100,101,recording")
            assert sample["at"] == 100 and sample["path"] == str(path)
            cut, = web_archive.cuts("camera", 100, 101)
            assert cut[:3] == (100, 100.04, path)
            assert probe.call_count == 4
            data["packets"].pop()
            replace(b"unfinished")
            assert not web_archive.recordings("camera", 100, 101)
            assert not archive.candidates("camera", "100,101,recording")

        # A restored larger file may keep the length and timestamp too.
        replace(bytes(16384))
        assert not archive.recordings("camera")
        other = directory / "replacement"
        other.write_bytes(b"x" * 16384)
        os.utime(other, (100, 100))
        other.replace(path)
        data["packets"] = [{"stream_index": 1}, {"stream_index": 1}]
        assert len(archive.recordings("camera")) == 1
print("ok archive checks short files for recorded pictures")

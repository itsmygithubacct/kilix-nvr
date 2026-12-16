"""Camera URLs reach ffmpeg through a private manifest, never argv."""
import json
import os
import secrets
import subprocess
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
    # An event may have begun well before the requested label or replay.
    # The continuous copy has already expired at the end of this event.
    with closing(sqlite3.connect(archive.ROOT / "state/events.db")) as db, db:
        db.execute("UPDATE event SET ended=5800 WHERE id=1")
        db.execute("INSERT INTO detection VALUES(1, 5600, 'animal')")
    assert archive.footage_at(camera, 5600) == (str(clip), 5491.)
    candidate, = archive.candidates(camera, "5590,5610,detection")
    assert candidate["path"] == str(clip) and candidate["offset"] == 5491.
    assert archive.footage_at(camera, 5900) == (None, 0.)
print("ok archive uses the indexed end for frames and training samples")

# A partial event has video for its first second and two seconds of
# pre-roll. Audio continued through the gap. Only the pictures count.
with tempfile.TemporaryDirectory() as folder:
    archive.ROOT = Path(folder)
    (archive.ROOT / "state").mkdir()
    source = archive.ROOT / "sample.mkv"
    partial = archive.ROOT / "sample.partial.mkv"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=s=64x48:r=10:d=3", "-f", "lavfi", "-i", "anullsrc=d=8",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "pcm_s16le",
                    source], check=True)
    packet = subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-read_intervals", "%+#1",
        "-show_data_hash", "sha256", "-show_entries", "packet=data_hash",
        "-of", "csv=p=0", source], text=True).strip()
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", source, "-c", "copy",
                    "-metadata", f"kilix_anchor=100.25|{packet}", partial], check=True)
    camera = "pausecam"
    with closing(sqlite3.connect(archive.ROOT / "state/events.db")) as db, db:
        db.execute("CREATE TABLE event(id, camera, started, ended)")
        db.execute("CREATE TABLE media(event, path, kind)")
        db.execute("CREATE TABLE detection(event, at, label)")
        db.execute("INSERT INTO event VALUES(1, ?, 102, 108)", (camera,))
        db.execute("INSERT INTO media VALUES(1, ?, 'partial')", (str(partial),))
        db.executemany("INSERT INTO detection VALUES(1, ?, ?)", [(102.5, "animal"), (104, "car")])
    with patch.object(archive, "cameras", return_value=[camera]):
        assert archive.read_archive("history", camera) == [
            [100.25, 103.25, "Partial clip", str(partial)]]
    assert web_archive.recordings(camera, 99, 101) == [
        (100.25, 103.25, "partial", str(partial))]
    assert web_archive.recordings(camera, 103.25, 108) == []
    assert archive.footage_at(camera, 102.5, exact=True) == (str(partial), 2.25)
    assert archive.footage_at(camera, 103.25) == (None, 0.)
    hit, = archive.candidates(camera, "99,108,detection")
    assert hit["path"] == str(partial) and hit["offset"] == 2.25
    assert web_archive.cuts(camera, 100.25, 101, "partial")[0][:2] == (100.25, 103.25)
    assert web_archive.cuts(camera, 102, 108)[0][:2] == (102, 103.25)
    try:
        web_archive.cuts(camera, 104, 108)
    except FileNotFoundError:
        pass
    else:
        raise AssertionError("Audio was offered as missing video")
    # A second part of one event keeps its own time and leaves a gap.
    later = archive.ROOT / "sample.2.partial.mkv"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", source, "-c", "copy",
                    "-metadata", f"kilix_anchor=105|{packet}", later], check=True)
    with closing(sqlite3.connect(archive.ROOT / "state/events.db")) as db, db:
        db.execute("INSERT INTO media VALUES(1, ?, 'partial')", (str(later),))
    assert web_archive.recordings(camera, 100, 108) == [
        (100.25, 103.25, "partial", str(partial)), (105, 108, "partial", str(later))]
    assert [cut[:2] for cut in web_archive.cuts(camera, 102, 107)] == [
        (102, 103.25), (105, 107)]
    assert archive.footage_at(camera, 104, exact=True) == (None, 0.)
    assert archive.footage_at(camera, 105.75, exact=True) == (str(later), .75)
    with closing(sqlite3.connect(archive.ROOT / "state/events.db")) as db, db:
        db.execute("DELETE FROM media WHERE path=?", (str(later),))
    # Older recorders could call this file complete. Respect its actual
    # video end even if the event index still covers the missing seconds.
    with closing(sqlite3.connect(archive.ROOT / "state/events.db")) as db, db:
        db.execute("UPDATE media SET kind='clip'")
    assert archive.footage_at(camera, 102.5, exact=True) == (str(partial), 2.25)
    assert archive.footage_at(camera, 104) == (None, 0.)
    assert web_archive.cuts(camera, 102, 108)[0][:2] == (102, 103.25)
    with closing(sqlite3.connect(archive.ROOT / "state/events.db")) as db, db:
        db.execute("UPDATE media SET kind='partial'")
    # Replacing a file invalidates the timing, even with a cached path.
    source.replace(partial)
    assert not web_archive.recordings(camera, 99, 108)
    assert archive.footage_at(camera, 102.5) == (None, 0.)
print("ok partial clips expose only their anchored video")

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

# A stalled session can stay open after its final video packet. Audio
# may continue past that packet too. Check the video track by UID even
# when audio comes first. Index rows for normal rotations stay cheap.
with tempfile.TemporaryDirectory() as folder:
    archive.ROOT = Path(folder)
    camera = "camera"
    directory = archive.ROOT / "segments" / camera
    directory.mkdir(parents=True)
    session = "20260410T123000Z-3a23be21"
    first, last = [directory / f"{session}-{n:06d}.mkv" for n in (0, 1)]
    index = directory / f".{session}.kseg"
    index.write_text(f"kilix-segments 1 {session}\n"
                     "done 0 40000000000 100000000000\n"
                     "done 1 100000000000 124000000000\n")
    first.write_bytes(b"indexed".ljust(16384, b"\0"))

    def make_tail(path, seconds):
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                        f"testsrc2=s=96x64:r=10:d={seconds}", "-f", "lavfi", "-i", "anullsrc=d=17",
                        "-map", "1:a", "-map", "0:v", "-c:v", "libx264", "-preset", "ultrafast",
                        "-c:a", "pcm_s16le", "-metadata", "title=DURATION 00:00:01.000000000",
                        path], check=True)

    make_tail(last, 13)
    assert last.stat().st_size > archive.SMALL_RECORDING_BYTES
    # History can span many closed sessions. No per-session subprocess.
    with patch.object(archive.subprocess, "Popen", side_effect=AssertionError):
        assert archive.footage_at(camera, 113, exact=True) == (None, 0.)
        assert archive.footage_at(camera, 112.9, exact=True)[0] == str(last)
        assert archive.recordings(camera) == [(40, 100, str(first)), (100, 113, str(last))]
        assert web_archive.recordings(camera, 114, 121) == []
        assert [row["at"] for row in archive.candidates(
            camera, "110,124,recording,50,1")] == [110, 111, 112]
    assert not any(cut[1] > 113 for cut in web_archive.cuts(camera, 110, 125))

    # A crash can leave a decodable file without its track duration.
    # Neither audio packets nor a bounded prefix determine its end.
    data = last.read_bytes()
    header = memoryview(data)[:32768]
    assert archive._track_end(header) == 13
    # A frame shorter than one clock tick can be rounded to zero.
    period = (100000000).to_bytes(4, "big")
    assert period in data[:32768]
    tiny_period = data[:32768].replace(period, (16666).to_bytes(4, "big"))
    assert archive._track_end(memoryview(tiny_period)) is None
    end_tag = data.index(b"00:00:13.")
    assert archive._track_end(header[:end_tag + 1]) is None
    for truncated in (b"", b"\x00", b"\x80\x00", b"\x80\x40",
                      b"\x18\x53\x80\x67\xff\x00"):
        assert archive._track_end(memoryview(truncated)) is None
    assert b"DURATION\x44\x87" in data
    last.write_bytes(data.replace(b"DURATION\x44\x87", b"NO_TIMES\x44\x87"))
    assert archive.recordings(camera)[-1][:2] == (100, 113)
    packets = [{"pts_time": "0", "duration_time": "0.04"}] * 8192
    with patch.object(archive.subprocess, "check_output",
                      return_value=json.dumps({"packets": packets}).encode()):
        assert archive._packet_span(last) == (None, False)
    with patch.object(archive.subprocess, "check_output",
                      side_effect=subprocess.TimeoutExpired("ffprobe", 10)):
        assert archive._packet_span(last) == (None, False)

    # A final file with only audio is not video. If a later numbered
    # file was pruned, its predecessor is still an ordinary rotation.
    silent = directory / "audio.mkv"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                    "anullsrc=d=2", "-c:a", "pcm_s16le", silent], check=True)
    silent.replace(last)
    assert archive.recordings(camera) == [(40, 100, str(first))]
    # A still-running session must not be treated as interrupted.
    with index.open("rb") as writer, patch.object(
            archive, "_last_video_end", side_effect=AssertionError):
        archive.fcntl.flock(writer, archive.fcntl.LOCK_EX)
        assert archive.recordings(camera)[-1][:2] == (100, 124)
    original = index.read_bytes()
    index.write_bytes(original + b"done 2 124000000000 141000000000\n")
    with patch.object(archive, "_last_video_end", side_effect=AssertionError):
        assert archive.recordings(camera)[-1][:2] == (100, 124)
    index.write_bytes(original)

    # A restored file can have a different end. The indexed end still
    # bounds it, and the raw inventory keeps the original timestamps.
    replacement = directory / "replacement.mkv"
    make_tail(replacement, 26)
    replacement.replace(last)
    assert archive.footage_at(camera, 123.9)[0] == str(last)
    assert archive.footage_at(camera, 124) == (None, 0.)
    assert archive.scan_segments(directory)[-1].end == 124
print("ok stop history and exact frame lookup at the last video of a stalled session")

# A power interruption can leave a session without a container duration
# and more pictures than the small-file probe can check. Keep the full
# measured span available to the web player as well as the history list.
with tempfile.TemporaryDirectory() as folder:
    archive.ROOT = Path(folder)
    directory = archive.ROOT / "segments" / "camera"
    directory.mkdir(parents=True)
    session = "20260410T124000Z-3a23be22"
    last = directory / f"{session}-000000.mkv"
    index = directory / f".{session}.kseg"
    index.write_text(f"kilix-segments 1 {session}\ndone 0 100000000000 148000000000\n")
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=s=96x64:r=10:d=35", "-c:v", "libx264", "-preset", "ultrafast",
                    "-live", "1", last], check=True)
    assert archive.recordings("camera") == [(100, 135, str(last))]
    assert web_archive.cuts("camera", 129, 139)[0][:2] == (129, 135)
    assert web_archive.cuts("camera", 100, 148, "segment")[0][:2] == (100, 135)
    output = web_archive.export("camera", 100, 148, archive.ROOT)
    frames = subprocess.check_output(["ffprobe", "-v", "error", "-count_frames", "-select_streams",
                                      "v:0", "-show_entries", "stream=nb_read_frames",
                                      "-of", "csv=p=0", output], text=True)
    assert int(frames) == 350
    # A complete sample can start before the reported audio clock.
    probe = {"format": {"start_time": "0.5"},
             "packets": [{"pts_time": "0", "duration_time": "0.1"},
                         {"pts_time": "35", "duration_time": "0.1"}]}
    with patch.object(archive.subprocess, "check_output",
                      return_value=json.dumps(probe).encode()):
        assert archive._packet_span(last) == (35.1, True)
    # A bounded prefix with no duration cannot be exported as the whole file.
    probe = {"format": {}, "streams": [{"codec_type": "video", "width": 96,
                                        "height": 64, "index": 0}],
             "packets": [{"stream_index": 0, "pts_time": "0"}] * 256}
    with patch.object(archive.subprocess, "check_output", side_effect=[
            json.dumps(probe).encode(), json.dumps({"packets": probe["packets"] * 32}).encode()]):
        assert archive._video_info(last, ("prefix",), True) is None
print("ok play and export an interrupted recording without a container duration")

# A burst after a stream stall can contain several different pictures
# within one nominal frame interval. Export their actual spacing.
with tempfile.TemporaryDirectory() as folder:
    archive.ROOT = Path(folder)
    directory = archive.ROOT / "segments" / "camera"
    directory.mkdir(parents=True)
    session = "20260410T125000Z-3a23be23"
    path = directory / f"{session}-000000.mkv"
    index = directory / f".{session}.kseg"
    index.write_text(f"kilix-segments 1 {session}\ndone 0 100000000000 102000000000\n")
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=s=96x64:r=10:d=2", "-f", "lavfi", "-i", "sine=d=2",
                    "-vf", "settb=1/1000,setpts='if(between(N,5,10),500+N-5,PTS)'",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "pcm_s16le",
                    "-fps_mode:v", "passthrough", "-enc_time_base:v", "1:1000", path],
                   check=True)

    def picture_times(movie):
        data = json.loads(subprocess.check_output([
            "ffprobe", "-v", "error", "-show_entries",
            "stream=index,codec_type:packet=stream_index,pts_time", "-of", "json", movie]))
        video, audio = data["streams"]
        assert video["codec_type"] == "video" and audio["codec_type"] == "audio"
        assert any(p["stream_index"] == audio["index"] for p in data["packets"])
        return sorted(float(p["pts_time"]) for p in data["packets"]
                      if p["stream_index"] == video["index"])

    expected = picture_times(path)
    assert len(expected) == 20 and expected[10] == 0.505
    exported = web_archive.export("camera", 100, 102, archive.ROOT)
    actual = picture_times(exported)
    assert len(actual) == len(expected), (len(actual), len(expected))
    # AAC priming can shift the whole video by one audio frame.
    assert abs(actual[0]) < 0.025
    assert all(abs(a - actual[0] - e) < 0.00002 for a, e in zip(actual, expected))
print("ok preserve recorded picture spacing through an export with audio")

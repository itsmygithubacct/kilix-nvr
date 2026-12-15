"""Exercise the recorder with synthetic frames and private state."""
from contextlib import closing, contextmanager
import os
from pathlib import Path
import shutil
import sqlite3
import time
import subprocess
import sys
import tempfile
import unittest

BINARY = Path(sys.argv.pop(1)).resolve()
# Waits are bounds on how long a condition may take, not durations: a
# slower build (make sanitize sets this) gets proportionally longer.
TIME_SCALE = float(os.environ.get("KILIX_TEST_TIME_SCALE") or 1)


@contextmanager
def database_connection(path):
    # sqlite3's context manager ends the transaction but leaves the file open.
    with closing(sqlite3.connect(path)) as db, db:
        yield db


class RecorderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.nvr = self.root / "nvr"
        config = self.root / "rtsp/config"
        config.mkdir(parents=True, mode=0o700)
        config.parent.chmod(0o700)
        self.sources = config / "cameras.conf"
        self.sources.write_text('[camera "cam1"]\nmain = rtsp://example.invalid/cam1\n')
        self.sources.chmod(0o600)
        self.ffmpeg = self.root / "ffmpeg"
        self.ffmpeg.write_text("""#!/usr/bin/env python3
import sys, time
if '-version' in sys.argv:
    print('libavformat 61.0.0')
    sys.exit()
if '-i' not in sys.argv:
    sys.exit()
if '-segment_time' in sys.argv:
    import os
    os.execlp('ffmpeg', 'ffmpeg', '-nostdin', '-loglevel', 'error', '-f', 'lavfi',
              '-i', 'color=s=32x32:r=5', '-t', '1', '-c:v', 'mpeg4', '-y', sys.argv[-1])
dark = bytes(640 * 360 * 4)
bright = bytearray(dark)
for y in range(90, 200):
    bright[(640*y+220)*4:(640*y+330)*4] = bytes([255])*(110*4)
for i in range(200):
    sys.stdout.buffer.write(bright if i % 16 >= 8 else dark)
    sys.stdout.buffer.flush()
    time.sleep(.03)
""")
        self.ffmpeg.chmod(0o700)
        self.env = {**os.environ, "KILIX_RTSP_HOME": str(config.parent),
                    "KILIX_NVR_HOME": str(self.nvr), "KILIX_RTSP_FFMPEG": str(self.ffmpeg)}
        self.command("add", "cam1")

    def command(self, *args):
        return subprocess.run([BINARY, *args], env=self.env, text=True,
                              capture_output=True, check=True, timeout=20)

    def record_until(self, condition):
        self.command("events")  # Create the schema before opening the polling connection.
        with database_connection(self.nvr / "state/events.db") as db, subprocess.Popen(
                [BINARY, "run", "--no-publish"], env=self.env,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as run:
            deadline = time.monotonic() + 20 * TIME_SCALE
            reached = False
            try:
                while run.poll() is None and time.monotonic() < deadline:
                    ready = condition(db) if callable(condition) else db.execute(condition).fetchone()[0]
                    if ready:
                        reached = True
                        break
                    time.sleep(.1)
            finally:
                run.terminate()
                try:
                    _, errors = run.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    run.kill()
                    run.communicate()
                    raise
            self.assertEqual(run.returncode, 0, errors)
            self.assertTrue(reached, f"Recorder did not satisfy {condition}\n{errors}")
            return errors

    def test_strict_decode_only_for_selected_camera(self):
        self.command("add", "cam2")
        with self.sources.open("a") as config:
            config.write('[camera "cam2"]\nmain = rtsp://example.invalid/cam2\n')
        for camera in ("cam1", "cam2"):
            self.command("set", camera, "record=stills", "detect=off")
        self.command("set", "cam1", "strict_decode=on")
        self.ffmpeg.write_text(self.ffmpeg.read_text().replace(
            "dark = bytes", """from pathlib import Path
args = sys.argv[:sys.argv.index('-i')]
camera = sys.argv[sys.argv.index('-i') + 1].rsplit('/', 1)[-1]
threads = args[args.index('-threads') + 1]
mode = args[args.index('-err_detect:v') + 1] if '-err_detect:v' in args else 'normal'
Path(__file__).with_name(camera).write_text(threads + ' ' + mode)
dark = bytes"""))
        self.command("run", "--no-publish", "--seconds", "2")
        self.assertEqual((self.root / "cam1").read_text(), "1 explode")
        self.assertEqual((self.root / "cam2").read_text(), "2 normal")

    def test_activity_reaches_reopened_readers(self):
        self.command("set", "cam1", "record=off", "detect=off")
        self.command("events")
        database = self.nvr / "state/events.db"
        with subprocess.Popen([BINARY, "run", "--no-publish"], env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as run:
            try:
                deadline = time.monotonic() + 10 * TIME_SCALE
                while run.poll() is None and time.monotonic() < deadline:
                    # Each view opens and closes its own connection. If
                    # the recorder dropped its locks, a reader can retire
                    # the WAL while the recorder is still writing to it.
                    with database_connection(database) as db:
                        seconds = db.execute("SELECT count(*) FROM pulse WHERE camera='cam1'").fetchone()[0]
                    if seconds >= 3:
                        break
                    time.sleep(.05)
                else:
                    self.fail("fresh connections stopped seeing new camera activity")
            finally:
                run.terminate()
                _, errors = run.communicate(timeout=10)
            self.assertEqual(run.returncode, 0, errors)

    def test_motion_on_another_camera_during_an_event_write(self):
        self.command("add", "cam2")
        with self.sources.open("a") as config:
            config.write('[camera "cam2"]\nmain = rtsp://example.invalid/cam2\n')
        self.command("set", "cam1", "record=off", "detect=off")
        self.command("set", "cam2", "record=stills", "detect=off")
        self.ffmpeg.write_text(self.ffmpeg.read_text().replace(
            "for i in range(200):", """from pathlib import Path
marker = Path(__file__).with_name('passing')
second = sys.argv[sys.argv.index('-i') + 1].endswith('/cam2')
for i in range(2000):
    if second:
        frame = dark
        if marker.exists():
            frame = bytearray(dark)
            for y in range(150, 214):
                start = (640*y + 40 + (i % 40)*10)*4
                frame[start:start+256] = bytes([240])*256
        sys.stdout.buffer.write(frame)
        sys.stdout.buffer.flush()
        time.sleep(.04)
        continue"""))
        marker = self.root / "passing"
        interval = []

        def delayed(db):
            if not interval:
                if not db.execute("SELECT EXISTS(SELECT 1 FROM event WHERE camera='cam1' "
                                  "AND motion_frames>5) AND count(DISTINCT camera)=2 "
                                  "FROM pulse").fetchone()[0]:
                    return False
                # The first camera is updating an open event. A brief
                # movement on the other camera ends before SQLite resumes.
                db.execute("BEGIN IMMEDIATE")
                try:
                    start = int(time.time())
                    time.sleep(.5)
                    marker.touch()
                    time.sleep(.8)
                    marker.unlink()
                    last_motion = int(time.time())
                    time.sleep(1.8)
                    interval.extend((start, last_motion, int(time.time())))
                finally:
                    db.rollback()
            return db.execute("SELECT count(*) FROM pulse WHERE at=?",
                              (interval[-1] - 1,)).fetchone()[0] == 2 and db.execute(
                "SELECT EXISTS(SELECT 1 FROM media JOIN event e ON media.event=e.id "
                "WHERE e.camera='cam2' AND kind='still')").fetchone()[0]

        errors = self.record_until(delayed)
        self.assertNotIn("using synchronous capture", errors)
        start, last_motion, end = interval
        with database_connection(self.nvr / "state/events.db") as db:
            for camera in ("cam1", "cam2"):
                times = db.execute("SELECT at FROM pulse WHERE camera=? AND at>=? AND at<? "
                                   "ORDER BY at", (camera, start, end))
                self.assertEqual([t for t, in times], list(range(start, end)))
            [(opened, path)] = db.execute(
                "SELECT started, path FROM media JOIN event e ON media.event=e.id "
                "WHERE e.camera='cam2' AND kind='still'")
            self.assertLessEqual(start, opened)
            self.assertLessEqual(opened, last_motion)
            self.assertIn(bytes([240]) * 64, Path(path).read_bytes())

    def test_stills_from_motion_without_inference(self):
        self.command("set", "cam1", "record=stills", "detect=off")
        self.command("run", "--no-publish", "--seconds", "2")
        with database_connection(self.nvr / "state/events.db") as db:
            self.assertGreater(db.execute("SELECT count(*) FROM event").fetchone()[0], 0)
            rows = db.execute("SELECT path FROM media WHERE kind='still'").fetchall()
        self.assertEqual(len(rows), 1)
        with open(rows[0][0], "rb") as image:
            self.assertEqual(image.readline(), b"P6\n")
            self.assertEqual(image.readline(), b"640 360\n")
            self.assertEqual(image.readline(), b"255\n")
            self.assertEqual(len(image.read()), 640 * 360 * 3)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg")
    def test_archive_recovers_while_decode_continues(self):
        self.command("events")  # Finish schema creation before polling the pulse table.
        destination = self.nvr / "segments"
        destination.touch()
        with subprocess.Popen([BINARY, "run", "--no-publish"], env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as run:
            try:
                db_path = self.nvr / "state/events.db"
                deadline = time.monotonic() + 12 * TIME_SCALE
                while time.monotonic() < deadline:
                    if db_path.exists():
                        with database_connection(db_path) as db:
                            if db.execute("SELECT count(*) FROM pulse").fetchone()[0]:
                                break
                    time.sleep(.1)
                else:
                    self.fail("decoder did not produce a pulse")
                destination.unlink()
                deadline = time.monotonic() + 5 * TIME_SCALE
                while time.monotonic() < deadline:
                    for path in destination.glob("cam1/*.mkv"):
                        if subprocess.run(["ffprobe", "-v", "quiet", str(path)]).returncode == 0:
                            return
                    time.sleep(.1)
                self.fail("archive did not recover")
            finally:
                run.terminate()
                run.communicate(timeout=5)

    @unittest.skipUnless(shutil.which("ffmpeg"), "requires FFmpeg")
    def test_skipped_camera_joins_after_source_appears(self):
        self.command("add", "cam2")
        with subprocess.Popen([BINARY, "run", "--no-publish"], env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as run:
            try:
                first = self.nvr / "segments/cam1"
                deadline = time.monotonic() + 8 * TIME_SCALE
                while not any(first.glob("*.mkv")) and time.monotonic() < deadline:
                    time.sleep(.1)
                self.assertTrue(any(first.glob("*.mkv")))
                with self.sources.open("a") as file:
                    file.write('[camera "cam2"]\nmain = rtsp://example.invalid/cam2\n')
                second = self.nvr / "segments/cam2"
                deadline = time.monotonic() + 6 * TIME_SCALE
                while not any(second.glob("*.mkv")) and time.monotonic() < deadline:
                    time.sleep(.1)
                self.assertTrue(any(second.glob("*.mkv")))
                with database_connection(self.nvr / "state/events.db") as db:
                    self.assertGreater(db.execute("SELECT count(*) FROM pulse WHERE camera='cam1'").fetchone()[0], 0)
            finally:
                run.terminate()
                run.communicate(timeout=5)

    def test_frozen_decoder_is_processed_and_published_once(self):
        self.command("set", "cam1", "record=off")
        script = self.ffmpeg.read_text().replace("range(200)", "range(1)")
        self.ffmpeg.write_text(script + "\ntime.sleep(10)\n")
        result = self.command("run", "--seconds", "2")
        self.assertIn(" published", result.stdout)
        self.assertIn("cam1: 1 frames, 0 with motion", result.stdout)

    def test_all_cuts_are_accounted_for_on_shutdown(self):
        self.command("set", "cam1", "record=clips")
        run = subprocess.run([BINARY.with_name("clip-queue-fixture"), "run",
                              "--no-publish", "--seconds", "67"], env=self.env,
                             text=True, capture_output=True, check=True, timeout=10)
        with database_connection(self.nvr / "state/events.db") as db:
            events = {row[0] for row in db.execute("SELECT id FROM event")}
            clipped = {row[0] for row in db.execute("SELECT event FROM media WHERE kind='clip'")}
        self.assertGreater(len(events), 8)
        self.assertTrue(clipped)
        for event in events - clipped:
            self.assertIn(f"clip for event {event} failed", run.stderr)

    def test_delayed_reply_keeps_the_event_that_offered_the_crop(self):
        self.command("set", "cam1", "detect=always", "record=stills")
        self.ffmpeg.write_text(self.ffmpeg.read_text().replace("range(200)", "range(500)")
                               .replace("i % 16 >= 8", "8 <= i < 12 or i >= 230"))
        provider = self.root / "model"
        script = Path(__file__).with_name("fake_detect.py").read_text()
        script = script.replace("        rows = [", """        import sqlite3, time
        from pathlib import Path
        from contextlib import closing
        with closing(sqlite3.connect(Path(os.environ['KILIX_NVR_HOME']) / 'state/events.db')) as db:
            while db.execute('SELECT count(*) FROM event').fetchone()[0] < 2:
                time.sleep(.05)
        rows = [""")
        provider.write_text(script)
        provider.chmod(0o700)
        self.env["KILIX_OBJECT_DETECTOR"] = str(provider)
        self.record_until("SELECT EXISTS(SELECT 1 FROM detection)")
        with database_connection(self.nvr / "state/events.db") as db:
            first, second = db.execute("SELECT id FROM event ORDER BY id LIMIT 2").fetchall()
            seen = db.execute("SELECT event FROM detection ORDER BY rowid LIMIT 1").fetchone()
            self.assertEqual(seen, first)
            self.assertIsNotNone(db.execute("SELECT path FROM snapshot WHERE event=?", first).fetchone())

    def test_competitor_cannot_close_the_owners_event_or_bypass_a_lock_error(self):
        import fcntl
        self.command("events")
        lock = self.nvr / "state/cam1.lock"
        with database_connection(self.nvr / "state/events.db") as db:
            db.execute("INSERT INTO event(camera,started) VALUES('cam1',1)")
            db.commit()
            with lock.open("w") as owner:
                fcntl.flock(owner, fcntl.LOCK_EX)
                with self.assertRaises(subprocess.CalledProcessError):
                    self.command("watch", "cam1", "--seconds", "1")
                self.assertEqual(db.execute("SELECT ended FROM event").fetchone()[0], 0)
            lock.unlink()
            lock.mkdir()
            with self.assertRaises(subprocess.CalledProcessError):
                self.command("watch", "cam1", "--seconds", "1")
            self.assertEqual(db.execute("SELECT ended FROM event").fetchone()[0], 0)

    def test_shared_detector_recovers_after_provider_exit(self):
        self.command("set", "cam1", "record=stills", "detect=always")
        model = self.root / "model"
        script = Path(__file__).with_name("fake_detect.py").read_text()
        script = script.replace("    geometry =", """    from pathlib import Path
    marker = Path(os.environ['KILIX_NVR_HOME']) / 'started'
    if not marker.exists():
        marker.touch()
        sys.stdin.buffer.read(320 * 320 * 4)
        return 1
    geometry =""", 1)
        model.write_text(script)
        model.chmod(0o700)
        self.env["KILIX_OBJECT_DETECTOR"] = str(model)
        errors = self.record_until("SELECT EXISTS(SELECT 1 FROM detection) "
                                   "AND (SELECT count(*) FROM pulse) > 1")
        self.assertIn("retrying detector", errors)

    def test_blocked_detector_input_does_not_stall_other_cameras(self):
        with self.sources.open("a") as file:
            file.write('[camera "cam2"]\nmain = rtsp://example.invalid/cam2\n')
        self.command("add", "cam2")
        self.command("set", "cam2", "record=off")
        self.command("set", "cam1", "record=off", "detect=always")
        model = self.root / "model"
        # Start measuring when the detector receives its first byte.
        # Never drain the crop, so its writer stays blocked throughout.
        self.ffmpeg.write_text(self.ffmpeg.read_text().replace("range(200)", "range(2000)"))
        model.write_text("""#!/usr/bin/env python3
import os, time
from pathlib import Path
if os.read(0, 1):
    (Path(os.environ["KILIX_NVR_HOME"]) / "blocked").touch()
    time.sleep(30 * float(os.environ.get("KILIX_TEST_TIME_SCALE") or 1))
""")
        model.chmod(0o700)
        self.env["KILIX_OBJECT_DETECTOR"] = str(model)
        blocked = self.nvr / "blocked"

        def other_camera_progress(db):
            if not blocked.exists():
                return False
            start = int(blocked.stat().st_mtime)
            samples = db.execute("SELECT at,has_regions FROM pulse "
                                 "WHERE camera='cam2' AND at>=? ORDER BY at", (start,)).fetchall()
            if len(samples) < 5:
                return False
            self.assertLessEqual(samples[0][0], start + 1)
            self.assertEqual(samples[-1][0] - samples[0][0], len(samples) - 1)
            self.assertTrue(any(moved for _, moved in samples[1:]))
            return True

        self.record_until(other_camera_progress)

    def test_event_write_failure_is_visible_and_recovers(self):
        self.command("events")
        self.command("set", "cam1", "record=off")
        with database_connection(self.nvr / "state/events.db") as db:
            db.execute("CREATE TRIGGER unavailable BEFORE INSERT ON event "
                       "BEGIN SELECT raise(ABORT,'fixture write failure'); END")
            with subprocess.Popen([BINARY, "run", "--no-publish", "--seconds", "4"],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                  env=self.env) as run:
                time.sleep(1.5)
                db.execute("DROP TRIGGER unavailable")
                _, errors = run.communicate(timeout=8)
            self.assertIn("fixture write failure", errors)
            self.assertIn("event storage recovered", errors)
            self.assertGreater(db.execute("SELECT count(*) FROM event").fetchone()[0], 0)

    def test_policy_edits_and_camera_removal_are_transactional(self):
        policy = self.nvr / "state/cameras.db"
        with database_connection(policy) as db:
            db.execute("BEGIN IMMEDIATE")
            writers = [subprocess.Popen([BINARY, "set", "cam1", setting], env=self.env,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                       for setting in ("record=off", "audio=on")]
            time.sleep(.2)
            db.commit()
            for writer in writers:
                writer.communicate(timeout=6)
            self.assertEqual([w.returncode for w in writers], [0, 0])
            self.assertEqual(db.execute("SELECT record,audio FROM camera").fetchone(), (0, 1))
            self.command("detector", "add", "cam1", "custom", "labels=person")
            db.execute("CREATE TRIGGER refuse BEFORE DELETE ON detector "
                       "BEGIN SELECT raise(ABORT,'fixture failure'); END")
            with self.assertRaises(subprocess.CalledProcessError):
                self.command("remove", "cam1")
            self.assertEqual(db.execute("SELECT count(*) FROM camera").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM detector").fetchone()[0], 1)
            db.execute("DROP TRIGGER refuse")
            self.command("remove", "cam1")
            self.command("add", "cam1")
            self.assertEqual(db.execute("SELECT count(*) FROM detector").fetchone()[0], 0)

    def test_zone_paint_uses_selected_map_and_bundled_editor(self):
        self.command("set", "cam1", "zones=selected.png")
        self.command("zone", "add", "cam1", "region", "polygon=0,0,1,0,1,1")
        binary = self.root / "bin/kilix-nvr"
        binary.parent.mkdir()
        shutil.copy2(BINARY, binary)
        editor = self.root / "libexec/kilix-nvr/kilix-mask"
        editor.parent.mkdir(parents=True)
        editor.write_text("""#!/usr/bin/env python3
import os, subprocess, sys
from pathlib import Path
assert Path(sys.argv[2]).read_bytes().startswith(b'P6')
assert Path(sys.argv[3]).name == 'selected.png'
subprocess.run([os.environ['TEST_NVR'], 'zone', 'polygon', 'cam1', 'region', '0,0,1,0,1,1,0,1'], check=True)
""")
        editor.chmod(0o700)
        env = {**self.env, "TEST_NVR": str(binary), "PATH": "/usr/bin:/bin"}
        result = subprocess.run([binary, "zone", "paint", "cam1"], env=env,
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.nvr / "zones/selected.png").is_file())
        self.assertFalse((self.nvr / "zones/cam1.png").exists())
        self.assertIn("14400", self.command("zones", "cam1").stdout)

    def test_named_camera_past_policy_page_can_record(self):
        with database_connection(self.nvr / "state/cameras.db") as db:
            db.executemany("INSERT INTO camera(name) VALUES(?)",
                           [(f"a{i:03d}",) for i in range(65)])
        self.command("set", "cam1", "record=off")
        self.assertIn("cam1 at", self.command("watch", "cam1", "--seconds", "1").stdout)
        with self.assertRaises(subprocess.CalledProcessError):
            self.command("run", "cam1", "unknown", "--seconds", "1", "--no-publish")

    def test_loiter_transition_is_recorded_once_per_stay(self):
        self.command("zone", "add", "cam1", "region", "loiter=1",
                     "polygon=0,0,1,0,1,1,0,1")
        self.command("set", "cam1", "detect=always", "record=off")
        self.env["KILIX_OBJECT_DETECTOR"] = str(Path(__file__).with_name("fake_detect.py").resolve())
        self.command("run", "--no-publish", "--seconds", "4")
        with database_connection(self.nvr / "state/events.db") as db:
            rows = db.execute("SELECT event,track,zone FROM detection WHERE label='loiter'").fetchall()
            self.assertTrue(rows)
            self.assertEqual(len(rows), len(set(rows)))
            self.assertTrue(all(event > 0 and track > 0 and zone == "region"
                                for event, track, zone in rows))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg")
    def test_play_selects_covering_segment_and_rejects_gaps(self):
        self.command("events")
        self.env["TZ"] = "UTC"
        base = 1704067200
        directory = self.nvr / "segments/cam1"
        directory.mkdir(parents=True)
        paths = []
        for i in range(2):
            path = directory / f"2024-01-01_00.0{i}.00.mkv"
            subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi",
                            "-i", "color=s=32x32:r=1", "-t", "60", "-c:v", "mpeg4",
                            str(path)], check=True)
            os.utime(path, (base + 60 * (i + 1),) * 2)
            paths.append(path)
        with database_connection(self.nvr / "state/events.db") as db:
            db.executemany("INSERT INTO event(camera,started) VALUES('cam1', ?)",
                           [(base + 45,), (base + 60,), (base + 180,)])
        self.assertEqual(self.command("play", "1").stdout.strip(), str(paths[0]))
        self.assertEqual(self.command("play", "2").stdout.strip(), str(paths[1]))
        with self.assertRaises(subprocess.CalledProcessError):
            self.command("play", "3")

    def test_explicit_event_lookup_outlives_the_listing_window(self):
        self.command("events")
        clip = self.nvr / "clips/cam1/fixture.mkv"
        clip.parent.mkdir(parents=True)
        clip.touch()
        with database_connection(self.nvr / "state/events.db") as db:
            db.executemany("INSERT INTO event(camera,started) VALUES('cam1',?)",
                           [(i,) for i in range(1, 71)])
            db.execute("INSERT INTO media(event,kind,path) VALUES(1,'clip',?)", (str(clip),))
        self.assertEqual(self.command("play", "1").stdout.strip(), str(clip))
        with self.assertRaises(subprocess.CalledProcessError) as failure:
            self.command("clip", "1")
        self.assertIn("clip for event 1 failed: no retained segment holds the event's start",
                      failure.exception.stderr)

    def test_attachment_and_numeric_arguments_are_not_truncated(self):
        camera = "a" * 63
        self.command("add", camera)
        for args in (("detector", "add", camera + "x", "model"),
                     ("detector", "add", "cam1", "x"*32),
                     ("watch", "cam1", "--seconds", "1junk"),
                     ("run", "cam1", "--seconds", "1junk"),
                     ("watch", "cam1", "--seconds", "9"*30),
                     ("run", "absent", "--seconds", "9"*30),
                     ("snapshot", "1junk"), ("snapshot", "0"),
                     ("snapshot", "9"*30)):
            with self.subTest(args=args):
                result = subprocess.run([BINARY, *args], env=self.env,
                                        capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 2, result.stderr)
        self.assertFalse((self.nvr / "state/events.db").exists())
        self.assertEqual(self.command("detector", "list", "--tsv").stdout, "")

    def use_synthetic_source(self, stream="main"):
        # The fixture supplies both video and sound. An RTSP source with
        # sound enabled would start a real relay and wait for its probes.
        source = self.root / "synthetic.mkv"
        source.touch()
        self.sources.write_text(f'[camera "cam1"]\n{stream} = {source}\n')

    def test_audio_peaks_and_separate_outages(self):
        self.use_synthetic_source()
        self.command("set", "cam1", "record=off", "sound_events=on")
        run = subprocess.run([BINARY.with_name("clip-queue-fixture"), "run",
                              "--no-publish", "--seconds", "19"], env=self.env,
                             text=True, capture_output=True, check=True, timeout=10)
        with database_connection(self.nvr / "state/events.db") as db:
            self.assertEqual(db.execute("SELECT at FROM pulse WHERE audio > 0.8").fetchall(),
                             [(1700000001,)])
        self.assertEqual(run.stderr.count("synthetic audio outage"), 2)

    def test_stream_errors_and_rejected_values_preserve_privacy(self):
        marker = "synthetic-private-value"
        for args in (("set", "cam1", "record=" + marker),
                     ("detector", "add", "cam1", "model", "mode=" + marker)):
            with self.assertRaises(subprocess.CalledProcessError) as failure:
                self.command(*args)
            self.assertNotIn(marker, failure.exception.stderr)
        for mode, data, expected in ((0o644, "", "chmod 600"),
                                     (0o600, "[invalid " + marker, "line 1"),
                                     (None, "", "No such file")):
            if mode is None:
                self.sources.unlink()
            else:
                self.sources.write_text(data)
                self.sources.chmod(mode)
            with self.assertRaises(subprocess.CalledProcessError) as failure:
                self.command("watch", "cam1", "--seconds", "1")
            self.assertIn(expected, failure.exception.stderr)
            self.assertNotIn(marker, failure.exception.stderr)

    def test_new_camera_defaults_match_both_onboarding_interfaces(self):
        native = self.command("add", "cam2")
        managed = subprocess.run([BINARY, "camera", "add", "cam3", "--stdin"],
                                 input="rtsp://example.invalid/cam3\n", env=self.env,
                                 capture_output=True, text=True, check=True)
        for text in (native.stdout, managed.stdout, self.command("--help").stdout,
                     self.command("camera", "--help").stdout,
                     (Path(__file__).resolve().parents[1] / "include/knvr_config.h").read_text()):
            text = " ".join(text.split())
            self.assertIn("continuous", text.lower())
            self.assertIn("motion", text.lower())
            self.assertIn("14 days", text.lower())
        with database_connection(self.nvr / "state/cameras.db") as db:
            rows = db.execute("SELECT record,motion,retain_days FROM camera "
                              "WHERE name IN ('cam2','cam3')").fetchall()
            self.assertEqual(rows, [(3, 1, 14)] * 2)

    def test_final_detection_policy_can_submit_a_crop(self):
        for args in (("motion=off","detect=always"), ("objects=,,,",),
                     ("objects=person,,car",), ("objects=person,",)):
            with self.assertRaises(subprocess.CalledProcessError):
                self.command("set", "cam1", *args)
        self.command("set", "cam1", "motion=off", "detect=off")
        self.command("set", "cam1", "detect=always", "motion=on", "objects=", "record=off")
        self.env["KILIX_OBJECT_DETECTOR"] = str(Path(__file__).with_name("fake_detect.py").resolve())
        result = self.command("run", "--no-publish", "--seconds", "2")
        self.assertRegex(result.stdout, r"detector: [1-9][0-9]* crops")

    def test_signals_cover_writer_initialization_and_cleanup(self):
        self.command("set", "cam1", "record=off")
        for phase in ("init", "teardown"):
            run = subprocess.run([BINARY.with_name("clip-queue-fixture"), "run",
                                  "--no-publish", "--seconds", "10"],
                                 env={**self.env, "FIXTURE_SIGNAL_PHASE": phase},
                                 capture_output=True, timeout=10)
            self.assertEqual(run.returncode, 0, run.stderr)
            if phase == "init":
                self.assertIn(b"signal during init", run.stderr)
            self.assertIn(b"writers reaped", run.stderr)
            import fcntl
            with (self.nvr / "state/cam1.lock").open() as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with database_connection(self.nvr / "state/events.db") as db:
                self.assertEqual(db.execute("SELECT count(*) FROM event WHERE ended=0").fetchone()[0], 0)

    def test_restart_recovers_queued_and_open_clips_once(self):
        self.command("set", "cam1", "record=clips")
        args = [BINARY.with_name("clip-queue-fixture"), "run", "--no-publish", "--seconds", "12"]
        self.command("events")
        with database_connection(self.nvr / "state/events.db") as db, subprocess.Popen(
                args, env={**self.env, "FIXTURE_POWER_CUT": "1"}, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE) as crashed:
            deadline = time.monotonic() + 10 * TIME_SCALE
            try:
                while crashed.poll() is None and time.monotonic() < deadline:
                    last = db.execute("SELECT max(at) FROM pulse WHERE camera='cam1'").fetchone()[0]
                    if last == 1700000008:
                        break
                    time.sleep(.01)
                else:
                    self.fail("last completed second did not reach disk")
                _, errors = crashed.communicate(input=b"x", timeout=10)
                self.assertEqual(crashed.returncode, 72, errors)
            finally:
                if crashed.poll() is None:
                    crashed.kill()
                    crashed.communicate()
            self.assertEqual(db.execute("SELECT started,ended FROM event ORDER BY id").fetchall(),
                             [(1700000000, 1700000005), (1700000007, 0)])
        for count in (2, 0):
            run = subprocess.run(args, env={**self.env, "FIXTURE_RECOVERY": "1",
                                            "FIXTURE_STALLED_VIDEO": "1"},
                                 text=True, capture_output=True, check=True, timeout=10)
            with database_connection(self.nvr / "state/events.db") as db:
                self.assertEqual(db.execute("SELECT ended FROM event ORDER BY id").fetchall(),
                                 [(1700000005,), (last + 1,)])
                self.assertEqual(db.execute("SELECT event,kind FROM media ORDER BY event").fetchall(),
                                 [(1, "clip"), (2, "clip")])
            self.assertEqual(run.stderr.count("recovered cut"), count)

    def test_restart_before_first_activity_sample_excludes_downtime(self):
        self.command("set", "cam1", "record=clips")
        args = [BINARY.with_name("clip-queue-fixture"), "run", "--no-publish", "--seconds", "12"]
        crashed = subprocess.run(args, env={**self.env, "FIXTURE_EARLY_CUT": "1"},
                                 capture_output=True, timeout=10)
        self.assertEqual(crashed.returncode, 72, crashed.stderr)
        with database_connection(self.nvr / "state/events.db") as db:
            self.assertEqual(db.execute("SELECT count(*) FROM pulse").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT started,ended FROM event").fetchall(),
                             [(1700000000, 0)])
        for count in (1, 0):
            run = subprocess.run(args, env={**self.env, "FIXTURE_RECOVERY": "1",
                                            "FIXTURE_STALLED_VIDEO": "1"},
                                 text=True, capture_output=True, check=True, timeout=10)
            with database_connection(self.nvr / "state/events.db") as db:
                self.assertEqual(db.execute("SELECT ended FROM event").fetchall(), [(1700000001,)])
                self.assertEqual(db.execute("SELECT event,kind FROM media").fetchall(), [(1, "clip")])
            self.assertEqual(run.stderr.count("recovered cut"), count)

    def test_pending_clip_scans_are_independent_of_frame_rate(self):
        self.command("set", "cam1", "record=clips")
        segments = self.nvr / "segments/cam1"
        segments.mkdir(parents=True)
        for index in range(2000):
            name = time.strftime("%Y-%m-%d_%H.%M.%S.mkv", time.gmtime(1600000000 + 60*index))
            (segments / name).touch()
        for rate in (10, 50):
            run = subprocess.run([BINARY.with_name("clip-queue-fixture"), "run",
                                  "--no-publish", "--seconds", "10"],
                                 env={**self.env, "FIXTURE_POLL_RATE": str(rate)},
                                 text=True, capture_output=True, check=True, timeout=15)
            scans = run.stderr.count("clip readiness scan")
            self.assertGreater(scans, 0)
            self.assertLessEqual(scans, 5)

    def test_substream_audio_event_expires_while_video_is_stalled(self):
        self.use_synthetic_source("sub")
        self.command("set", "cam1", "record=off", "sound_events=on")
        subprocess.run([BINARY.with_name("clip-queue-fixture"), "run", "--no-publish",
                        "--seconds", "12"], env={**self.env, "FIXTURE_STALLED_VIDEO": "1"},
                       capture_output=True, check=True, timeout=10)
        with database_connection(self.nvr / "state/events.db") as db:
            self.assertEqual(db.execute("SELECT started, ended FROM event").fetchall(),
                             [(1700000001, 1700000006)])
            self.assertEqual(db.execute("SELECT count(*) FROM detection").fetchone()[0], 1)

    def test_sound_labels_and_thresholds_per_camera(self):
        self.use_synthetic_source()
        self.command("set", "cam1", "record=off", "sound_events=on", "sound_labels=dog",
                     "sound_thresholds=dog:0.65,glass:0.2")
        run = subprocess.run([BINARY.with_name("clip-queue-fixture"), "run", "--no-publish",
                              "--seconds", "8"], env={**self.env, "FIXTURE_SOUNDS": "1"},
                             text=True, capture_output=True, check=True, timeout=10)
        self.assertIn("threshold dog 0.65", run.stderr)
        self.assertIn("threshold glass 0.20", run.stderr)
        self.assertIn("threshold speech 0.50", run.stderr)
        with database_connection(self.nvr / "state/events.db") as db:
            self.assertEqual(db.execute("SELECT label FROM detection").fetchall(), [("dog",)])
        # Unrestricted, both are heard and the defaults are left alone.
        self.command("set", "cam1", "sound_labels=", "sound_thresholds=")
        (self.nvr / "state/events.db").unlink()
        run = subprocess.run([BINARY.with_name("clip-queue-fixture"), "run", "--no-publish",
                              "--seconds", "8"], env={**self.env, "FIXTURE_SOUNDS": "1"},
                             text=True, capture_output=True, check=True, timeout=10)
        self.assertNotIn("threshold", run.stderr)
        with database_connection(self.nvr / "state/events.db") as db:
            self.assertEqual(sorted(db.execute("SELECT label FROM detection").fetchall()),
                             [("dog",), ("speech",)])

    def test_object_masks_are_per_class_and_apart_from_motion(self):
        self.command("set", "cam1", "detect=always", "motion=on", "objects=", "record=off")
        self.env["KILIX_OBJECT_DETECTOR"] = str(Path(__file__).with_name("fake_detect.py").resolve())
        whole = "0,0,1,0,1,1,0,1"
        def run():
            database = self.nvr / "state/events.db"
            database.unlink(missing_ok=True)
            result = self.command("run", "--no-publish", "--seconds", "3")
            with database_connection(database) as db:
                labels = [r[0] for r in db.execute("SELECT label FROM detection")]
                events = db.execute("SELECT count(*) FROM event").fetchone()[0]
            return result.stdout, labels, events
        _, labels, _ = run()
        self.assertIn("person", labels)
        self.assertIn("no object masks", self.command("object-masks", "cam1").stdout)
        # A person mask over everything: no person counts, motion still does.
        self.assertIn("person ignored", self.command("object-mask", "cam1", "person", whole).stdout)
        self.assertEqual(self.command("object-masks", "cam1").stdout.split(), ["person"])
        out, labels, events = run()
        self.assertIn("object-masked", out)
        self.assertNotIn("person", labels)
        self.assertGreater(events, 0)
        self.assertFalse((self.nvr / "masks").exists() and any((self.nvr / "masks").iterdir()))
        # Another class's mask leaves people alone.
        self.command("object-mask", "cam1", "person", "--clear")
        self.command("object-mask", "cam1", "car", whole)
        _, labels, _ = run()
        self.assertIn("person", labels)
        # "all" covers every class, but only where it is painted.
        self.command("object-mask", "cam1", "all", "0,0,0.05,0,0.05,0.05")
        _, labels, _ = run()
        self.assertIn("person", labels)
        self.command("object-mask", "cam1", "all", whole)
        _, labels, _ = run()
        self.assertNotIn("person", labels)
        for args in (("cam1", "toaster", whole), ("cam1", "person", "0,0,1"),
                     ("absent", "person", whole), ("cam1", "person")):
            with self.assertRaises(subprocess.CalledProcessError):
                self.command("object-mask", *args)

    def test_shared_detector_visits_each_of_three_cameras_once_per_pass(self):
        for name in ("cam2", "cam3"):
            with self.sources.open("a") as stream:
                stream.write(f'[camera "{name}"]\nmain = rtsp://example.invalid/{name}\n')
            self.command("add", name)
        for name in ("cam1", "cam2", "cam3"):
            self.command("set", name, "record=off", "detect=always")
        self.env["KILIX_OBJECT_DETECTOR"] = str(Path(__file__).with_name("fake_detect.py").resolve())
        run = subprocess.run([BINARY.with_name("clip-queue-fixture"), "run", "--no-publish",
                              "--seconds", "15"], env={**self.env, "FIXTURE_FAIRNESS": "1"},
                             text=True, capture_output=True, check=True, timeout=10)
        self.assertNotIn("duplicate camera visit", run.stderr)
        offers = [line for line in run.stderr.splitlines() if line.startswith("offered ")]
        self.assertGreaterEqual(len(offers), 6)
        for i in range(0, 6, 3):
            self.assertEqual(len(set(offers[i:i+3])), 3)

    def test_manual_label_requires_a_complete_matching_image_and_index(self):
        import io
        from PIL import Image
        stream = io.BytesIO()
        Image.new("RGB", (32, 32)).save(stream, format="PNG")
        image = stream.getvalue()
        def label(data, frame="32x32"):
            return subprocess.run([BINARY, "label", "cam1", "model", "person", "1,1,8,8",
                                   "--frame", frame, "--at", "1700000000"], env=self.env,
                                  input=data, capture_output=True, timeout=5)
        self.command("events")
        labels = self.nvr / "labels"
        for data, frame in ((image[:8], "32x32"), (image[:-12], "32x32"), (image, "64x64")):
            self.assertNotEqual(label(data, frame).returncode, 0)
        with database_connection(self.nvr / "state/events.db") as db:
            for table in ("finding", "verdict"):
                db.execute(f"CREATE TRIGGER refuse BEFORE INSERT ON {table} "
                           "BEGIN SELECT raise(ABORT,'index unavailable'); END")
                db.commit()
                self.assertNotEqual(label(image).returncode, 0)
                self.assertFalse(list(labels.glob("*")))
                self.assertEqual(db.execute("SELECT count(*) FROM finding").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM verdict").fetchone()[0], 0)
                db.execute("DROP TRIGGER refuse")
                db.commit()
        self.assertEqual(label(image).returncode, 0)
        self.assertEqual((labels / "cam1-1700000000.png").read_bytes(), image)


if __name__ == "__main__":
    unittest.main()

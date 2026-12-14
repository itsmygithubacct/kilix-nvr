"""Recorder storage integration tests using an isolated archive."""
import datetime as dt
import fcntl
import os
import shutil
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "display"))
import timelapse

# The recorder under test: the one the test recipe built, or the default.
COMMAND = Path(sys.argv.pop(1)).resolve() if len(sys.argv) > 1 else ROOT / "build/kilix-nvr"
DAY = 86400


class Retention(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name)
        self.env = {**os.environ, "KILIX_NVR_HOME": str(self.home), "TZ": "UTC"}
        self.run_cli("add", "cam1")
        self.run_cli("events")
        self.db = sqlite3.connect(self.home / "state/events.db")
        self.addCleanup(self.db.close)
        self.now = int(time.time())

    def run_cli(self, *args, check=True):
        return subprocess.run([COMMAND, *map(str, args)], env=self.env, check=check,
                              capture_output=True, text=True)

    def event(self, start, end, camera="cam1"):
        with self.db:
            return self.db.execute("INSERT INTO event(camera,started,ended) VALUES(?,?,?)",
                                   (camera, start, end)).lastrowid

    def media(self, event, size):
        path = self.home / f"{event}.mkv"
        path.write_bytes(b"x" * size)
        with self.db:
            self.db.execute("INSERT INTO media(event,kind,path,bytes) VALUES(?,?,?,?)",
                            (event, "clip", str(path), size))
        return path

    def test_training_labels_survive_age_prune(self):
        old = self.now - 20 * DAY
        with self.db:
            self.db.executemany("""INSERT INTO finding(id,camera,at,label,detector,mode)
                VALUES(?, 'cam1', ?, 'item', 'sample', ?)""",
                [(1,old,'manual'), (2,old,'live'), (3,old,'motion'), (4,old,'live')])
            self.db.execute("INSERT INTO verdict VALUES(2,'agree','',?)", (old,))
            self.db.execute("INSERT INTO verdict VALUES(3,'disagree','',?)", (old,))
        self.run_cli("prune")
        self.assertEqual(list(self.db.execute("SELECT id FROM finding ORDER BY id")), [(1,), (2,), (3,)])
        self.assertEqual(self.db.execute("SELECT count(*) FROM verdict").fetchone()[0], 2)

    def test_event_end(self):
        old = self.now - 20 * DAY
        expired = self.media(self.event(old, old + 5), 10)
        recent = self.media(self.event(old, self.now - 5), 10)
        active = self.media(self.event(old, 0), 10)
        self.run_cli("prune")
        self.assertEqual([p.exists() for p in (expired, recent, active)], [False, True, True])
        self.assertEqual(self.db.execute("SELECT count(*) FROM event").fetchone(), (2,))


    def segment(self, start, color="red", seconds=20):
        directory = self.home / "segments/cam1"
        directory.mkdir(parents=True, exist_ok=True)
        name = dt.datetime.fromtimestamp(start, dt.timezone.utc).strftime("%Y-%m-%d_%H.%M.%S.mkv")
        path = directory / name
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        f"color={color}:size=32x32:rate=1", "-t", str(seconds),
                        "-threads", "1", "-c:v", "ffv1", "-g", "1", str(path)], check=True)
        return path

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
    def test_failed_recut(self):
        source = self.segment(self.now)
        event = self.event(self.now + 4, self.now + 8)
        path = Path(self.run_cli("clip", event).stdout.strip())
        before = path.read_bytes()
        rows = self.db.execute("SELECT * FROM media").fetchall()
        source.write_bytes(b"")
        self.assertNotEqual(self.run_cli("clip", event, check=False).returncode, 0)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.db.execute("SELECT * FROM media").fetchall(), rows)


    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
    def test_rotation(self):
        self.segment(self.now, "red")
        self.segment(self.now + 20, "blue")
        event = self.event(self.now + 15, self.now + 28)
        clip = self.run_cli("clip", event).stdout.strip()
        frames = subprocess.check_output(["ffmpeg", "-v", "error", "-i", clip,
                                          "-vf", "scale=1:1", "-pix_fmt", "rgb24",
                                          "-f", "rawvideo", "-threads", "1", "-"])
        self.assertEqual(len(frames), 23 * 3)
        self.assertGreater(frames[0], frames[2])
        self.assertGreater(frames[-1], frames[-3])


    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
    def test_recut_accounting(self):
        self.segment(self.now)
        event = self.event(self.now + 2, self.now + 8)
        path = Path(self.run_cli("clip", event).stdout.strip())
        self.run_cli("clip", event)
        def accounting():
            return self.db.execute("SELECT count(*), sum(bytes) FROM media").fetchone()
        self.assertEqual(accounting(), (1, path.stat().st_size))
        with self.db:
            self.db.execute("DROP INDEX IF EXISTS media_identity")
            self.db.execute("INSERT INTO media SELECT * FROM media")
        old = self.media(self.event(self.now - 2, self.now), 1024**2 - path.stat().st_size)
        self.run_cli("prune", "--cap-mb", 1)
        self.assertTrue(old.exists())
        self.assertEqual(accounting(), (2, 1024**2))


    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
    def test_registration(self):
        self.segment(self.now)
        event = self.event(self.now + 2, self.now + 8)
        with self.db:
            self.db.execute("CREATE TRIGGER reject_media BEFORE INSERT ON media BEGIN "
                            "SELECT RAISE(ABORT,'registration refused'); END")
        result = self.run_cli("clip", event, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("registration refused", result.stderr)
        self.assertTrue((self.home / "clips" / f"cam1-{event}.mkv").stat().st_size)
        with self.db:
            self.db.execute("DROP TRIGGER reject_media")
        self.run_cli("clip", event)
        self.assertEqual(self.db.execute("SELECT count(*) FROM media").fetchone(), (1,))


    def test_private(self):
        root = self.home / "new"
        env = {**self.env, "KILIX_NVR_HOME": str(root)}
        for command in (["timelapse", "capture"], ["timelapse", "set", "default", "--at", "15:00"],
                        ["events"]):
            subprocess.run([COMMAND, *command], env=env, umask=0, check=True,
                           capture_output=True)
        for path in (root, root / "state", root / "state/timelapse.json",
                     root / "state/events.db", root / "state/cameras.db"):
            self.assertEqual(path.stat().st_mode & 0o077, 0, path)


    def test_camera_retention(self):
        for n in range(2, 66):
            self.run_cli("add", f"cam{n:02d}")
        self.run_cli("set", "cam65", "snapshot_days=0")
        old = self.now - 45 * DAY
        last = self.event(old, old + 10, "cam65")
        last_file = self.media(last, 10)
        removed = self.media(self.event(old, old + 10), 10)
        picture = self.home / "retained.png"
        picture.write_bytes(b"picture")
        with self.db:
            self.db.execute("INSERT INTO snapshot(event,camera,at,path) VALUES(?,?,?,?)",
                            (last, "cam65", old, str(picture)))
        self.run_cli("remove", "cam1")
        self.run_cli("add", "cam00")
        self.run_cli("prune")
        self.assertFalse(last_file.exists())
        self.assertFalse(removed.exists())
        self.assertTrue(picture.exists())


    def test_history(self):
        self.run_cli("set", "cam1", "record=clips", "retain_days=0")
        def name(at):
            return dt.datetime.fromtimestamp(at, dt.timezone.utc).strftime("%Y-%m-%d_%H.%M.%S.mkv")
        old, fresh = self.now - 30 * DAY, self.now - 60
        with self.db:
            for at in (old, fresh):
                self.db.execute("INSERT INTO pulse(camera,at) VALUES('cam1',?)", (at,))
            for at in (self.now - 3 * 3600, fresh):
                self.db.execute("INSERT INTO swept(camera,detector,segment) VALUES('cam1','test',?)", (name(at),))
        self.run_cli("prune")
        self.assertEqual(self.db.execute("SELECT at FROM pulse").fetchall(), [(fresh,)])
        self.assertEqual(self.db.execute("SELECT segment FROM swept").fetchall(), [(name(fresh),)])

    def test_session_segment_markers(self):
        """Markers for session-numbered segments go with their files."""
        self.run_cli("set", "cam1", "record=clips", "retain_days=0")
        session = dt.datetime.fromtimestamp(self.now - 60, dt.timezone.utc).strftime(
            "%Y%m%dT%H%M%SZ") + "-0a0b0c0d"
        kept, gone = f"{session}-000001.mkv", f"{session}-000000.mkv"
        directory = self.home / "segments/cam1"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / kept).write_bytes(b"x" * 64)
        with self.db:
            for segment in (kept, gone):
                self.db.execute("INSERT INTO swept(camera,detector,segment) "
                                "VALUES('cam1','test',?)", (segment,))
            # Another camera's marker is not this camera's to clear.
            self.db.execute("INSERT INTO swept(camera,detector,segment) "
                            "VALUES('cam2','test',?)", (gone,))
        self.run_cli("prune")
        self.assertTrue((directory / kept).exists())
        self.assertEqual(sorted(self.db.execute("SELECT camera, segment FROM swept")),
                         [("cam1", kept), ("cam2", gone)])


    def test_delete_failure(self):
        at = self.now - 30 * DAY
        event = self.event(at, at + 5)
        path = self.media(event, 1024**2)
        with self.db:
            self.db.execute("CREATE TRIGGER refuse_delete BEFORE DELETE ON event BEGIN "
                            "SELECT RAISE(ABORT,'deletion refused'); END")
        result = self.run_cli("prune", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(path.exists())
        with self.db:
            self.db.execute("DROP TRIGGER refuse_delete")
        # A directory is never a removable media file, even as root.
        held = path.with_suffix(".saved")
        path.rename(held)
        path.mkdir()
        result = self.run_cli("prune", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("0.0 MB", result.stdout)
        self.assertEqual(self.db.execute("SELECT count(*) FROM media").fetchone(), (1,))
        path.rmdir()
        held.rename(path)
        self.assertIn("1.0 MB", self.run_cli("prune").stdout)
        self.assertFalse(path.exists())


    def test_identity(self):
        old = self.now - 20 * DAY
        first = self.event(old, old + 5)
        with self.db:
            self.db.execute("INSERT INTO snapshot(event,camera,at,path) VALUES(?,?,?,?)",
                            (first, "cam1", old, "original.png"))
        self.run_cli("prune")
        second = self.event(self.now, self.now + 5, "cam2")
        self.assertGreater(second, first)
        self.assertNotEqual(self.run_cli("snapshot", second, check=False).returncode, 0)
        self.assertEqual(self.run_cli("snapshot", first).stdout.strip(), "original.png")


    def test_migration(self):
        with self.db:
            self.db.execute("ALTER TABLE finding DROP COLUMN frame_h")
        self.db.execute("BEGIN IMMEDIATE")
        workers = [subprocess.Popen([COMMAND, "events"], env=self.env,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                   for _ in range(2)]
        try:
            time.sleep(0.3)
        finally:
            self.db.commit()
        for child in workers:
            _, diagnostic = child.communicate(timeout=10)
            self.assertEqual(child.returncode, 0, diagnostic)
        self.assertEqual(self.db.execute("SELECT count(*) FROM pragma_table_info('finding') "
                                         "WHERE name='frame_h'").fetchone(), (1,))


    def test_zone(self):
        ids = []
        for i, zone in enumerate(("front_gate", "frontXgate")):
            event = self.event(self.now + i, self.now + i + 1)
            ids.append(event)
            with self.db:
                self.db.execute("INSERT INTO object(event,track,camera,label,first_seen,last_seen,zone)"
                                " VALUES(?,1,'cam1','dog',1,2,?)", (event, zone))
        for zone, expected in zip(("front_gate", "frontXgate"), ids):
            rows = self.run_cli("events", "--zone", zone).stdout.splitlines()[1:]
            self.assertEqual([int(row.split()[0]) for row in rows], [expected])


    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
    def test_camera_paths(self):
        tl = timelapse.Timelapse(self.home / "owner's archive")
        for camera in (str(self.home), "../outside", "cam1/sub"):
            with self.assertRaises(timelapse.Problem):
                tl.set(camera, times=["15:00"])
            with self.assertRaises(timelapse.Problem):
                tl.list(camera)
        frame = tl.picture("cam1", dt.datetime(2020, 1, 1))
        frame.parent.mkdir(parents=True)
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=size=32x32",
                        "-frames:v", "1", "-threads", "1", str(frame)], check=True)
        output, count = tl.render("cam1", self.home / "out.mp4", width=32)
        self.assertTrue(output.stat().st_size)
        self.assertEqual(count, 1)


    @unittest.skipUnless(shutil.which("ffprobe"), "needs ffprobe")
    def test_gap(self):
        self.segment(self.now, seconds=5)
        self.segment(self.now + 20, seconds=5)
        for start, end in ((10, 15), (3, 22), (60, 65)):
            with self.subTest(start=start):
                event = self.event(self.now + start, self.now + end)
                self.assertNotEqual(self.run_cli("clip", event, check=False).returncode, 0)
                self.assertEqual(self.db.execute("SELECT count(*) FROM media WHERE event=?",
                                                 (event,)).fetchone(), (0,))


    @unittest.skipUnless(shutil.which("ffprobe"), "needs ffprobe")
    def test_final_segment(self):
        instant = (self.now // 60 - 2) * 60
        source = self.segment(instant - 5)
        when = dt.datetime.fromtimestamp(instant, dt.timezone.utc).replace(tzinfo=None)
        tl = timelapse.Timelapse(self.home)
        tl.set("cam1", times=[when.strftime("%H:%M")])
        taken = tl.capture(now=when + dt.timedelta(minutes=3))
        self.assertEqual([slot for _, slot, _ in taken], [when])
        self.assertTrue(tl.picture("cam1", when).stat().st_size)
        self.assertIsNone(tl.covering(tl.segments("cam1"), when + dt.timedelta(minutes=1)))


    def test_preview(self):
        old = self.now - 30 * DAY
        with self.db:
            self.db.executemany("INSERT INTO event(camera,started,ended) VALUES('cam1',?,?)",
                                ((old+i, old+i+1) for i in range(513)))
        self.media(1, 8 * 1024**2)
        recent = []
        for i, size in enumerate((1, 2, 4)):
            event = self.event(self.now+i, self.now+i+1)
            self.media(event, size * 1024**2)
            recent.append(event)
        # Binary weights uniquely identify the media selected for eviction.
        expected = "515 events, 0 snapshots and 0 segments, 11.0 MB"
        self.assertIn(expected, self.run_cli("prune", "--dry-run", "--cap-mb", 4).stdout)
        self.assertEqual(self.db.execute("SELECT count(*) FROM event").fetchone(), (516,))
        self.assertIn(expected, self.run_cli("prune", "--cap-mb", 4).stdout)
        self.assertEqual(self.db.execute("SELECT id FROM event").fetchall(), [(recent[-1],)])


    def test_age_prune_with_concurrent_recorder(self):
        old = self.now - 30 * DAY
        with self.db:
            self.db.executemany("INSERT INTO event(camera,started,ended) VALUES('cam1',?,?)",
                                [(old+i, old+i+1) for i in range(1500)])
            self.db.execute("CREATE TABLE heartbeat(n INTEGER)")
            self.db.execute("INSERT INTO heartbeat VALUES(0)")
        with subprocess.Popen([COMMAND, "prune"], env=self.env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as prune:
            while prune.poll() is None:
                with self.db:
                    self.db.execute("UPDATE heartbeat SET n=n+1")
                time.sleep(.001)
            _, error = prune.communicate()
            self.assertEqual(prune.returncode, 0, error)
        self.assertEqual(self.db.execute("SELECT count(*) FROM event").fetchone()[0], 0)

    def test_reader(self):
        old = self.now - 30 * DAY
        event = self.event(old, old + 1)
        path = self.media(event, 64)
        self.db.execute("BEGIN")
        name, = self.db.execute("SELECT path FROM media WHERE event=?", (event,)).fetchone()
        with open(name, "rb") as held:
            self.run_cli("prune")
            self.assertEqual(held.read(), b"x"*64)
            self.assertEqual(self.db.execute("SELECT path FROM media").fetchone(), (name,))
            self.assertFalse(path.exists())
        self.db.rollback()
        # Reproduce the catalog state visible to the reader at its later open.
        event = self.event(self.now, self.now + 1)
        with self.db:
            self.db.execute("INSERT INTO media VALUES(?,?,?,?)", (event, "clip", name, 64))
        result = self.run_cli("play", event, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("expired", result.stderr)


    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
    def test_extraction(self):
        instant = (self.now // 60 - 1) * 60
        source = self.segment(instant - 5)
        later = self.segment(instant + 15)
        source.write_bytes(b"invalid media")
        tl = timelapse.Timelapse(self.home)
        when = dt.datetime.fromtimestamp(instant, dt.timezone.utc).replace(tzinfo=None)
        tl.set("cam1", times=[when.strftime("%H:%M")])
        partial = tl.picture("cam1", when).with_suffix(".part.jpg")
        partial.parent.mkdir(parents=True)
        partial.touch()
        result = subprocess.run([sys.executable, str(ROOT / "display/timelapse.py"), "capture"],
                                env=self.env, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cam1", result.stderr)
        self.assertEqual(tl.list("cam1"), [])
        with self.assertRaises(timelapse.Problem):
            tl.render("cam1", self.home / "empty.mp4")
        from unittest.mock import patch
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("ffmpeg", 120)):
            with self.assertRaises(timelapse.Problem):
                tl.capture(now=when)
        self.assertEqual(set(partial.parent.iterdir()), {partial})


    def test_schedules(self):
        from unittest.mock import patch
        tl = timelapse.Timelapse(self.home)
        tl.set("default", off=True)
        tl.set("cam1", off=False)
        self.assertEqual(tl.times("cam1"), ["15:00"])
        config = self.home / "xdg"
        with patch.dict(os.environ, {**self.env, "XDG_CONFIG_HOME": str(config)}), \
                patch.object(subprocess, "run"):
            timelapse.install_timer(str(COMMAND))
        unit = (config / "systemd/user/kilix-nvr-timelapse.service").read_text()
        self.assertIn(f"KILIX_NVR_HOME={self.home}", unit)
        processes = [subprocess.Popen([sys.executable, str(ROOT / "display/timelapse.py"),
                                       "set", f"cam{i}", "--on"], env=self.env,
                                      stdout=subprocess.DEVNULL) for i in range(2, 12)]
        self.assertEqual([p.wait(timeout=15) for p in processes], [0]*10)
        self.assertEqual(set(tl.config()["cameras"]), {f"cam{i}" for i in range(1, 12)})


    def test_lookup_cost(self):
        class Segments(list):
            visits = 0

            def __getitem__(self, key):
                self.visits += len(self) if isinstance(key, slice) else 1
                return super().__getitem__(key)

        start = dt.datetime(2020, 1, 1)
        segments = Segments(timelapse.Span(start + dt.timedelta(minutes=i), None, Path(f"{i}.mkv"))
                            for i in range(8192))
        tl = timelapse.Timelapse(self.home)
        for i in range(8000, 8100):
            when = start + dt.timedelta(minutes=i, seconds=12)
            self.assertEqual(tl.covering(segments, when), (Path(f"{i}.mkv"), 12))
        self.assertLess(segments.visits, 2000)
        from unittest.mock import patch
        slots = [start + dt.timedelta(minutes=i, seconds=12) for i in range(8000, 8100)]
        segments.visits = 0
        with patch.object(tl, "cameras", return_value=["cam1"]), \
                patch.object(tl, "segments", return_value=segments) as inventory, \
                patch.object(tl, "due", return_value=slots):
            taken = tl.capture(now=slots[-1], extract=lambda *args: True)
        inventory.assert_called_once_with("cam1")
        self.assertEqual(len(taken), len(slots))
        self.assertLess(segments.visits, 2000)
    def session(self, session, starts, live=False, size=1024**2):
        """Numbered segments of one recorder run, each `size` bytes."""
        directory = self.home / "segments/cam1"
        directory.mkdir(parents=True, exist_ok=True)
        lines = [f"kilix-segments 1 {session}"]
        paths = []
        for n, start in enumerate(starts):
            path = directory / f"{session}-{n:06d}.mkv"
            path.write_bytes(b"x" * size)
            ns = int(start * 1e9)
            if live and n == len(starts) - 1:
                lines.append(f"open {n} {ns}")
            else:
                lines.append(f"done {n} {ns} {ns + 60 * 10**9}")
            paths.append(path)
        index = directory / f".{session}.kseg"
        index.write_text("\n".join(lines) + "\n")
        if live:
            lease = open(index, "rb")
            self.addCleanup(lease.close)
            fcntl.flock(lease, fcntl.LOCK_EX)
            return paths, lease
        return paths, None

    def test_saved_cap_covers_continuous_segments(self):
        """The cap an operator saves is what the hourly job enforces,
        over the continuous archive as well as events, oldest first, and
        never on the segment a recorder is writing."""
        start = self.now - 3600
        done, _ = self.session("20260101T000000Z-000000a1", [start + 60 * i for i in range(4)])
        # A second recorder, its clock set back an hour: the oldest by time.
        live, lease = self.session("20260101T000000Z-000000a2", [start - 3600], live=True)
        clip = self.media(self.event(start + 30, start + 40), 1024**2)
        self.assertIn("size cap 2 MB (saved)",
                      self.run_cli("prune", "--set-cap-mb", 2).stdout)
        # What the timer runs: no arguments.
        out = self.run_cli("prune").stdout
        self.assertIn("size cap 2 MB (saved)", out)
        self.assertTrue(live[0].exists())
        # Oldest first across both kinds until 2 MB is left: two segments
        # and the event between them go; the newer two and the live one,
        # though the oldest by its clock, stay.
        self.assertEqual([p.exists() for p in done], [False, False, True, True])
        self.assertFalse(clip.exists())
        # A restart, more footage, and the next scheduled run.
        lease.close()
        later, _ = self.session("20260101T010000Z-000000a3", [start + 600, start + 660])
        self.run_cli("prune")
        # Now finished, the set-back session is the oldest and goes first.
        self.assertEqual([p.exists() for p in later + done[2:] + live],
                         [True, True, False, False, False])
        self.assertEqual(self.run_cli("prune", "--set-cap-mb", "off").stdout.splitlines()[-1],
                         "no size cap")
        self.assertIn("no size cap", self.run_cli("prune").stdout)


if __name__ == "__main__":
    unittest.main()

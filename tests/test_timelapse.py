"""Timelapse schedule, catch-up capture and playback rendering."""

import datetime as dt
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "display"))
import timelapse  # noqa: E402

COMMAND = sys.argv.pop(1) if len(sys.argv) > 1 else None


def segment(root, camera, start):
    folder = root / "segments" / camera
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{start:%Y-%m-%d_%H.%M.%S}.mkv"
    path.write_bytes(b"")
    return path


def session(root, camera, name, spans):
    """Numbered segments of one recorder run, timed by its index the way
    the recorder writes it: (wall-clock start, wall-clock seconds) each."""
    folder = root / "segments" / camera
    folder.mkdir(parents=True, exist_ok=True)
    ns = lambda when: round(when.timestamp() * 10**9)
    lines = [f"kilix-segments 1 {name}"]
    paths = []
    for n, (start, seconds) in enumerate(spans):
        path = folder / f"{name}-{n:06d}.mkv"
        path.write_bytes(b"x")
        lines.append(f"done {n} {ns(start)} {ns(start + dt.timedelta(seconds=seconds))}")
        paths.append(path)
    (folder / f".{name}.kseg").write_text("\n".join(lines) + "\n")
    return paths


def uneven(end, count=32):
    """`count` back-to-back segments of uneven length ending at `end`, as a
    camera's clock gives them: never exactly the nominal 60 s."""
    lengths = [(61.0, 60.5, 58.6, 59.9)[(count - 1 - n) % 4] for n in range(count)]
    start = end - dt.timedelta(seconds=sum(lengths))
    spans = []
    for seconds in lengths:
        spans.append((start, seconds))
        start += dt.timedelta(seconds=seconds)
    return spans


class Schedule(unittest.TestCase):
    def test_export_invalid_options(self):
        pictures = self.root / "timelapse/cam1"
        pictures.mkdir(parents=True)
        (pictures / "2026-01-01_15.00.jpg").touch()
        for args in (["--fps","0"],["--since","yesterday"],["--until","2026-02-30"],
                     ["--since","2026-02-01","--until","2026-01-01"]):
            p = subprocess.run([COMMAND,"timelapse","export","cam1","out.mp4",*args],
                               env=dict(os.environ,KILIX_NVR_HOME=str(self.root)),capture_output=True,text=True)
            self.assertEqual(p.returncode,2)
            self.assertIn("usage:",p.stderr)
            self.assertNotIn("Traceback",p.stderr)


    def test_timer_status_and_relative_root(self):
        timer = self.root / "systemctl"
        timer.write_text('#!/bin/sh\ntest -f "$HOME/active"\n')
        timer.chmod(0o700)
        binary = str(Path(COMMAND).resolve())
        env = dict(os.environ, PATH=str(self.root)+":"+os.environ["PATH"], HOME=str(self.root),
                   KILIX_NVR_HOME=str(self.root))
        for active in (False, True):
            if active:
                (self.root / "active").touch()
            text = subprocess.check_output([binary,"timelapse","status"], env=env, text=True)
            self.assertIn("timer active" if active else "install-timer", text)
        env["KILIX_NVR_HOME"] = "relative"
        for cwd in (self.root, self.root.parent):
            p = subprocess.run([binary,"timelapse","set","default","--at","10:00"],env=env,
                               cwd=cwd,capture_output=True,text=True)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("absolute",p.stderr)


    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.tl = timelapse.Timelapse(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_every_camera_takes_one_picture_at_three_pm_by_default(self):
        segment(self.root, "driveway", dt.datetime(2026, 12, 1, 14, 59, 30))
        self.assertEqual(self.tl.cameras(), ["driveway"])
        self.assertEqual(self.tl.times("driveway"), ["15:00"])

    def test_pictures_per_day_spread_evenly(self):
        self.assertEqual(timelapse.spaced(4), ["00:00", "06:00", "12:00", "18:00"])
        self.assertEqual(timelapse.spaced(2, "07:30"), ["07:30", "19:30"])
        with self.assertRaises(timelapse.Problem):
            timelapse.spaced(0)

    def test_a_camera_can_have_its_own_times_or_be_off(self):
        self.tl.set("sideyard", times=["9:05", "17:00"])
        self.tl.set("cam-b", off=True)
        self.assertEqual(self.tl.times("sideyard"), ["09:05", "17:00"])
        self.assertEqual(self.tl.times("cam-b"), [])
        self.assertEqual(self.tl.times("other"), ["15:00"])
        with self.assertRaises(timelapse.Problem):
            self.tl.set("sideyard", times=["25:00"])

    def test_capture_catches_up_from_finished_segments_only(self):
        calls = []

        def extract(seg, offset, out):
            calls.append((seg.name, round(offset)))
            out.write_bytes(b"jpg")
            return True

        day = dt.datetime(2026, 12, 1)
        for d in (day - dt.timedelta(days=1), day):
            segment(self.root, "cam", d.replace(hour=14, minute=59, second=30))
            segment(self.root, "cam", d.replace(hour=15, minute=0, second=30))
        # A later segment exists, so the 14:59:30 one is finished...
        segment(self.root, "cam", day.replace(hour=15, minute=1, second=30))
        taken = self.tl.capture(now=day.replace(hour=15, minute=5), extract=extract)
        self.assertEqual([w for _, w, _ in taken],
                         [day.replace(hour=15) - dt.timedelta(days=1), day.replace(hour=15)])
        self.assertEqual(calls[0], ("2026-11-30_14.59.30.mkv", 30))
        # ...and a second run takes nothing already taken.
        self.assertEqual(self.tl.capture(now=day.replace(hour=15, minute=15), extract=extract), [])
        self.assertEqual(len(self.tl.list("cam")), 2)

    def test_numbered_segments_take_their_time_from_the_index(self):
        """The session name says when the recorder started, not when a
        segment began; the index says that. Old names are still read."""
        calls = []

        def extract(seg, offset, out):
            calls.append((seg.name, round(offset)))
            out.write_bytes(b"jpg")
            return True

        folder = self.root / "segments" / "cam"
        segment(self.root, "cam", dt.datetime(2026, 12, 1, 14, 59, 30))
        session = "20261201T000000Z-0000000c"
        ns = lambda when: int(when.timestamp()) * 10**9
        starts = [dt.datetime(2026, 12, 2, 14, 59), dt.datetime(2026, 12, 2, 15, 1),
                  dt.datetime(2026, 12, 2, 15, 1, 0, 400000)]
        lines = [f"kilix-segments 1 {session}"]
        for n, start in enumerate(starts):
            (folder / f"{session}-{n:06d}.mkv").write_bytes(b"x")
            end = starts[n + 1] if n + 1 < len(starts) else start + dt.timedelta(seconds=30)
            lines.append(f"done {n} {ns(start) + start.microsecond * 1000} "
                         f"{ns(end) + end.microsecond * 1000}")
        (folder / f".{session}.kseg").write_text("\n".join(lines) + "\n")
        taken = self.tl.capture(now=dt.datetime(2026, 12, 2, 15, 5), extract=extract)
        self.assertEqual([w for _, w, _ in taken],
                         [dt.datetime(2026, 12, 1, 15), dt.datetime(2026, 12, 2, 15)])
        self.assertEqual(calls, [("2026-12-01_14.59.30.mkv", 30),
                                 (f"{session}-000000.mkv", 60)])

    def test_one_failing_camera_does_not_stop_the_others(self):
        for camera in ("a", "b", "c"):
            segment(self.root, camera, dt.datetime(2026, 12, 1, 14, 59, 30))
            segment(self.root, camera, dt.datetime(2026, 12, 1, 15, 0, 30))
        (self.root / "timelapse").mkdir()
        (self.root / "timelapse" / "c").symlink_to(self.root)

        def extract(seg, offset, out):
            if out.parent.name == "a":
                raise timelapse.Problem("Non full-range YUV is non-standard")
            out.write_bytes(b"jpg")
            return True

        now = dt.datetime(2026, 12, 1, 15, 5)
        errors = []
        taken = self.tl.capture(now=now, extract=extract, errors=errors)
        self.assertEqual([c for c, _, _ in taken], ["b"])
        self.assertEqual(len(errors), 2)
        self.assertIn("a 2026-12-01 15:00: Non full-range", errors[0])
        self.assertIn("c: camera directory is a symbolic link", errors[1])
        # Without a list every camera is still tried before raising.
        (self.root / "timelapse" / "b" / "2026-12-01_15.00.jpg").unlink()
        with self.assertRaises(timelapse.Problem) as raised:
            self.tl.capture(now=now, extract=extract)
        self.assertEqual(str(raised.exception).count("\n"), 1)
        self.assertTrue((self.root / "timelapse" / "b" / "2026-12-01_15.00.jpg").exists())

    def test_a_slot_between_sessions_takes_the_footage_nearest_it(self):
        """Seen live: a session's segment 31 ran 14:58:57-14:59:58, the
        recorder restarted later, and the 15:00 picture was sought 63 s
        into that 61 s segment, failing every run. The picture must come
        from footage that contains the instant, else the nearest frame a
        few seconds away, else be skipped as no footage, not failed."""
        slot = dt.datetime(2026, 12, 1, 15, 0)
        old, new = "20261201T222757Z-0000000a", "20261201T230000Z-0000000b"
        cases = (
            # old session's end, new session's start -> (segment, offset)
            ((14, 59, 58), (15, 0, 40), (f"{old}-000031.mkv", 61.0)),   # the live case
            ((14, 59, 50), (15, 0, 2), (f"{new}-000000.mkv", 0.0)),
            ((14, 59, 59.5), (15, 0, 1), (f"{old}-000031.mkv", 61.0)),  # the nearer one
            ((15, 0, 30), (15, 1, 0), (f"{old}-000031.mkv", 31.0)),     # inside one
            ((14, 59, 0), (15, 0, 0), (f"{new}-000000.mkv", 0.0)),       # [start, end)
            ((14, 59, 50), (15, 0, 40), None),
        )
        for ended, began, expected in cases:
            with self.subTest(ended=ended, began=began):
                shutil.rmtree(self.root / "segments", ignore_errors=True)
                shutil.rmtree(self.root / "timelapse", ignore_errors=True)
                at = lambda h, m, s: slot.replace(hour=h, minute=m) + dt.timedelta(seconds=s)
                spans = uneven(at(*ended))
                session(self.root, "cam1", old, spans)
                if ended == (14, 59, 58):
                    self.assertEqual(spans[31][0], dt.datetime(2026, 12, 1, 14, 58, 57))
                session(self.root, "cam1", new, [(at(*began), 60.5), (at(*began) + dt.timedelta(seconds=60.5), 58.6)])
                calls = []

                def extract(seg, offset, out):
                    calls.append((seg.name, round(offset, 1)))
                    out.write_bytes(b"jpg")
                    return True

                errors, skipped = [], []
                taken = self.tl.capture(now=slot + dt.timedelta(minutes=5), extract=extract,
                                        errors=errors, skipped=skipped)
                self.assertEqual(errors, [])
                if expected:
                    self.assertEqual(calls, [expected])
                    self.assertEqual([w for _, w, _ in taken], [slot])
                    self.assertEqual(skipped, [])
                else:
                    self.assertEqual(calls, [])
                    self.assertEqual(taken, [])
                    self.assertEqual(skipped, [("cam1", slot, "no footage")])

    def test_no_footage_is_not_a_failure_however_often_it_runs(self):
        session(self.root, "cam1", "20261201T222757Z-0000000a",
                uneven(dt.datetime(2026, 12, 1, 14, 59, 30), 3))
        session(self.root, "cam1", "20261201T231000Z-0000000b",
                uneven(dt.datetime(2026, 12, 1, 15, 12), 2))
        for minutes in (15, 25, 35):
            skipped = []
            self.assertEqual(self.tl.capture(now=dt.datetime(2026, 12, 1, 15, minutes),
                                             extract=lambda *a: self.fail("no footage at 15:00"),
                                             skipped=skipped), [])
            self.assertEqual(skipped, [("cam1", dt.datetime(2026, 12, 1, 15), "no footage")])


    def test_no_picture_without_video_for_the_slot(self):
        segment(self.root, "cam", dt.datetime(2026, 12, 1, 10, 0, 0))
        segment(self.root, "cam", dt.datetime(2026, 12, 1, 10, 1, 0))
        taken = self.tl.capture(now=dt.datetime(2026, 12, 1, 16, 0),
                                extract=lambda *a: self.fail("nothing covers 15:00"))
        self.assertEqual(taken, [])


@unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
class RealVideo(unittest.TestCase):
    def test_extract_and_render_with_ffmpeg(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tl = timelapse.Timelapse(root)
            for day in (1, 2, 3):
                for start in ((14, 59, 30), (15, 0, 30)):
                    out = segment(root, "cam", dt.datetime(2026, 11, day, *start))
                    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi",
                                    "-i", "testsrc=size=320x240:rate=5", "-t", "60",
                                    "-c:v", "libx264", "-preset", "ultrafast", str(out)], check=True)
            timelapse.CATCH_UP_DAYS = 3
            taken = tl.capture(now=dt.datetime(2026, 11, 3, 16, 0))
            self.assertEqual(len(taken), 3)
            video, n = tl.render("cam", root / "out.mp4", fps=4, width=320)
            self.assertEqual(n, 3)
            self.assertGreater(Path(video).stat().st_size, 0)

    def test_footage_shorter_than_its_index_gives_its_last_frame_or_none(self):
        """The index's times are wall-clock; the media inside runs on the
        camera's clock and can end before the index says (a 60.5 s
        segment holding 58.6 s of video). A slot past the video's end by
        a few seconds takes the last frame; further, there is no footage."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tl = timelapse.Timelapse(root)
            slot = dt.datetime(2026, 12, 1, 15, 0)
            for name, media, expected in (("20261201T225900Z-0000000a", 58.6, "taken"),
                                          ("20261201T225900Z-0000000b", 20, "no footage")):
                for folder in ("segments", "timelapse"):
                    shutil.rmtree(root / folder, ignore_errors=True)
                first, _ = session(root, "cam1", name, [(slot - dt.timedelta(seconds=60), 61.0),
                                                        (slot + dt.timedelta(seconds=1), 60.5)])
                subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi",
                                "-i", "testsrc=size=160x120:rate=15", "-t", str(media),
                                "-c:v", "libx264", "-preset", "ultrafast", "-g", "40",
                                str(first)], check=True)
                errors, skipped = [], []
                taken = tl.capture(now=slot + dt.timedelta(minutes=5), errors=errors,
                                   skipped=skipped)
                self.assertEqual(errors, [], name)
                if expected == "taken":
                    self.assertEqual([w for _, w, _ in taken], [slot])
                    self.assertGreater(tl.picture("cam1", slot).stat().st_size, 0)
                else:
                    self.assertEqual(taken, [])
                    self.assertEqual(skipped, [("cam1", slot, "no footage")])

    def test_limited_range_camera_gives_a_full_range_jpeg(self):
        """Most cameras send limited-range (tv) H.264. FFmpeg builds that
        hand the mjpeg encoder the source's range refuse it ("Non
        full-range YUV is non-standard"); the shim reproduces that by
        pinning the encoder's range to tv, as such a build does."""
        with limited_range() as (source, root):
            out = root / "still.jpg"
            self.assertTrue(timelapse.extract_frame(source, 1.0, out))
            self.assertLess(max(luma(out.read_bytes())), 4)

    def test_every_jpeg_picture_is_full_range(self):
        """Thumbnails and browser pictures use the same encoder and the same
        filter, so a limited-range camera does not break them either."""
        import web_archive
        with limited_range() as (source, root):
            for width in (320, None):
                data = web_archive.picture(str(source), 1.0, width)
                self.assertLess(max(luma(data)), 4, width)
        display = Path(__file__).resolve().parent.parent / "display"
        for module in display.glob("*.py"):
            text = module.read_text()
            self.assertLessEqual(text.count('"mjpeg"'), text.count("jpeg_filter("), module.name)


REAL_FFMPEG = shutil.which("ffmpeg")


def luma(jpeg):
    """Limited-range black (Y=16) must come out as JPEG black (Y=0)."""
    return subprocess.run([REAL_FFMPEG, "-nostdin", "-loglevel", "error", "-i", "pipe:0",
                           "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                          input=jpeg, capture_output=True, check=True).stdout


class limited_range:
    """A tv-range black H.264 file, and an ffmpeg on PATH that pins the
    output's range to tv the way the failing builds do."""

    def __enter__(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        source = root / "tv.mkv"
        subprocess.run([REAL_FFMPEG, "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi",
                        "-i", "color=black:size=320x240:rate=15", "-t", "2",
                        "-pix_fmt", "yuv420p", "-color_range", "tv",
                        "-c:v", "libx264", "-preset", "ultrafast", str(source)], check=True)
        probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=color_range",
                                "-of", "csv=p=0", str(source)],
                               capture_output=True, text=True, check=True).stdout.strip()
        assert probe == "tv", probe
        shim = root / "bin" / "ffmpeg"
        shim.parent.mkdir()
        shim.write_text("#!/bin/sh\n# insert -color_range tv before the output file\n"
                        "n=$#; i=0\nfor a; do i=$((i+1)); "
                        "if [ $i -eq $n ]; then set -- \"$@\" -color_range tv; fi; "
                        "set -- \"$@\" \"$a\"; done\nshift $n\n"
                        f"exec {REAL_FFMPEG} \"$@\"\n")
        shim.chmod(0o755)
        self.path = os.environ["PATH"]
        os.environ["PATH"] = f"{shim.parent}{os.pathsep}{self.path}"
        return source, root

    def __exit__(self, *exc):
        os.environ["PATH"] = self.path
        self.tmp.cleanup()


@unittest.skipUnless(COMMAND, "needs the built command")
class Command(unittest.TestCase):
    def test_empty_home_matches_recorder_and_archive(self):
        from unittest.mock import patch
        import importlib

        binary = Path(COMMAND).resolve()
        with tempfile.TemporaryDirectory() as root:
            env = dict(os.environ, HOME=root, KILIX_NVR_HOME="")
            expected = Path(root) / ".local/gpu_terminal/kilix-nvr"
            subprocess.run([binary, "events"], env=env, cwd=root, check=True)
            self.assertTrue((expected / "state/cameras.db").is_file())
            with patch.dict(os.environ, env):
                import archive
                self.assertEqual(importlib.reload(archive).ROOT, expected)
                self.assertEqual(timelapse.home(), expected)
            importlib.reload(archive)

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
    def test_capture_reports_a_failing_camera_and_exits_nonzero_at_the_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            start = dt.datetime.now().replace(second=0, microsecond=0) - dt.timedelta(minutes=1)
            when = start.strftime("%H:%M")
            for camera in ("cam1", "cam2", "cam3"):
                first = segment(root, camera, start - dt.timedelta(seconds=30))
                segment(root, camera, start + dt.timedelta(seconds=30))
                if camera == "cam1":
                    first.write_bytes(b"not a video")
                else:
                    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi",
                                    "-i", "testsrc=size=160x120:rate=5", "-t", "40",
                                    "-c:v", "libx264", "-preset", "ultrafast", str(first)], check=True)
            env = {**os.environ, "KILIX_NVR_HOME": tmp}
            subprocess.run([COMMAND, "timelapse", "set", "default", "--at", when],
                           env=env, capture_output=True, check=True)
            run = subprocess.run([COMMAND, "timelapse", "capture"], env=env,
                                 capture_output=True, text=True)
            self.assertEqual(run.returncode, 1, run.stderr)
            self.assertEqual([line.split()[0] for line in run.stdout.splitlines()], ["cam2", "cam3"])
            reports = [line for line in run.stderr.splitlines() if not line.startswith(" ")]
            self.assertEqual(len(reports), 1, run.stderr)
            self.assertIn("kilix-nvr timelapse: cam1 ", run.stderr)
            self.assertTrue((root / "timelapse" / "cam3" / f"{start:%Y-%m-%d_%H.%M}.jpg").is_file())

    def test_capture_skips_an_instant_without_footage_and_succeeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            slot = dt.datetime.now().replace(second=0, microsecond=0) - dt.timedelta(minutes=2)
            session(root, "cam1", "20261201T000000Z-0000000a",
                    [(slot - dt.timedelta(seconds=70), 60.5)])
            session(root, "cam1", "20261201T000000Z-0000000b",
                    [(slot + dt.timedelta(seconds=40), 30)])
            env = {**os.environ, "KILIX_NVR_HOME": tmp}
            subprocess.run([COMMAND, "timelapse", "set", "default", "--at", f"{slot:%H:%M}"],
                           env=env, capture_output=True, check=True)
            for _ in range(2):
                run = subprocess.run([COMMAND, "timelapse", "capture"], env=env,
                                     capture_output=True, text=True)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stderr, "")
                self.assertEqual(run.stdout, f"cam1 {slot:%Y-%m-%d %H:%M} skipped: no footage\n")

    def test_the_command_reaches_the_timelapse_module(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "KILIX_NVR_HOME": tmp}
            out = subprocess.run([COMMAND, "timelapse", "set", "default", "--per-day", "2"],
                                 env=env, capture_output=True, text=True, check=True).stdout
            self.assertIn("00:00,12:00", out)


if __name__ == "__main__":
    unittest.main(verbosity=1)

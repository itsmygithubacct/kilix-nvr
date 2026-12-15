"""Camera wall coverage without a network, camera or desktop session."""

import fcntl
from contextlib import closing
import json
import os
import pty
import select
import sqlite3
import struct
import termios
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

BINARY = Path(sys.argv.pop(1)).resolve()
sys.path.insert(0, str(BINARY.parent / "display"))
import display
from PIL import Image, ImageFont


class DisplayTests(unittest.TestCase):
    def test_snapshot_received_before_wall_poll(self):
        import io
        from concurrent.futures import Future
        encoded = io.BytesIO()
        Image.new("RGB", (20,10)).save(encoded, format="JPEG")
        sources = display.Sources({})
        with patch.object(sources, "archive", return_value=encoded.getvalue()), patch.object(display.time, "time", return_value=100):
            image = sources.snapshot("cam1", False)
        wall = display.Wall(sources)
        self.addCleanup(wall.pool.shutdown)
        result = Future()
        result.set_result(image)
        key = ("frame","cam1")
        wall.jobs[key] = result
        with patch.object(display.time, "time", return_value=160):
            frame = wall.update(key, 30, lambda: None)
            self.assertEqual(wall.picture_of("cam1", ("snapshot",frame))[1], 100)

    def test_local_tiles_read_the_recorder_ring(self):
        """Kilix tiles on the recorder's machine read its published frames
        through one attachment instead of starting a decoder per picture,
        fall back to the camera when the feed stops, and recover."""
        import io
        producer_binary = BINARY.parent / "ring-producer"
        encoded = io.BytesIO()
        Image.new("RGB", (32, 18), (1, 2, 3)).save(encoded, format="JPEG")
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        launch = subprocess.Popen  # the wall's own launches are patched below

        def producer(fill):
            proc = launch([str(producer_binary), "cam1", str(fill)],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            self.addCleanup(proc.stdout.close)
            self.addCleanup(proc.stdin.close)
            self.addCleanup(proc.wait, timeout=5)
            self.addCleanup(proc.kill)
            self.assertEqual(proc.stdout.readline().strip(), b"ready")
            return proc

        with patch.dict(os.environ, {"KILIX_NVR_HOME": home.name}), \
             patch.object(display.LocalFrames, "FRESH_MS", 400), \
             patch.object(display.LocalFrames, "WAIT", 0.6):
            sources = display.Sources({})
            first = producer(0x40)
            with patch.object(sources, "archive", return_value=encoded.getvalue()) as archive, \
                 patch.object(display.subprocess, "run") as run, \
                 patch.object(display.subprocess, "Popen") as popen:
                for _ in range(5):
                    image = sources.snapshot("cam1", False)
                    self.assertEqual(image.size, (480, 270))
                    self.assertEqual(image.getpixel((240, 135)), (0x40, 0x40, 0x40))
                    self.assertIn("received_at", image.info)
                archive.assert_not_called()
                run.assert_not_called()
                popen.assert_not_called()

                # A live publisher can stop delivering frames while its camera
                # reconnects. A competing session can prolong the outage.
                # Expire even the newest frame with the producer still
                # holding its ring, then allow fresh frames again.
                with patch.object(display.LocalFrames, "FRESH_MS", 0):
                    with self.assertRaises(TimeoutError):
                        sources.snapshot("cam1", False)
                    archive.assert_not_called()
                image = sources.snapshot("cam1", False)
                self.assertEqual(image.getpixel((0, 0)), (0x40, 0x40, 0x40))
                archive.assert_not_called()

                # The recorder stops: the camera's own snapshot again.
                first.stdin.close()
                first.wait(timeout=5)
                time.sleep(0.5)  # past FRESH_MS: its last frame is stale
                image = sources.snapshot("cam1", False)
                archive.assert_called_once_with("snapshot", "cam1")
                self.assertEqual(image.size, (32, 18))

                # It comes back under the same name: its frames again.
                archive.reset_mock()
                second = producer(0x80)
                image = sources.snapshot("cam1", False)
                archive.assert_not_called()
                self.assertEqual(image.getpixel((0, 0)), (0x80, 0x80, 0x80))
                second.stdin.close()
                second.wait(timeout=5)

            # A remote recorder's rings are not this machine's.
            remote = display.Sources({"recorder_ssh": "nvr.example.invalid"})
            with patch.object(remote, "archive", return_value=encoded.getvalue()) as archive:
                remote.snapshot("cam1", False)
                archive.assert_called_once_with("snapshot", "cam1")

    def test_keyboard_activates_motion_card(self):
        src = Mock(api="",host=None,screensaver={})
        wall = display.Wall(src)
        self.addCleanup(wall.pool.shutdown)
        wall.open_clip = Mock()
        events = [("cam1",100,"motion"),("cam1",101,"person")]
        wall.targets = [((200,10+i*30,300,40+i*30),wall.open_clip,(event,i))
                        for i,event in enumerate(events)]
        wall.clips = events
        wall.clip_page = 2
        wall.grip_radius = 4
        wall.split,wall.panel_boundary = 150,150
        wall.custom_boundary,wall.record_boundary = 170,190
        wall.input(3,0,0,ord("j"))
        wall.input(3,0,0,13)
        wall.open_clip.assert_called_once_with(events[1],1)
        wall.open_clip.reset_mock()
        wall.input(1,230,45,0)
        wall.open_clip.assert_called_once_with(events[1],1)


    def test_stale_snapshot_time(self):
        wall = display.Wall(Mock())
        self.addCleanup(wall.pool.shutdown)
        from concurrent.futures import Future
        key = ("frame","cam1")
        image = Image.new("RGB",(20,10))
        for error in (False,True):
            done = Future()
            if error:
                done.set_exception(OSError("offline"))
            else:
                done.set_result(image)
            wall.jobs[key] = done
            with patch.object(display.time, "time", return_value=200 if error else 100):
                frame = wall.update(key,30,lambda: None)
        with patch.object(display.time, "time", return_value=200):
            self.assertIn("100s",wall.frame_age(frame))
            self.assertEqual(wall.picture_of("cam1",("snapshot",frame))[1],100)
            wall.local_events = set()
            with patch.object(display,"suggested_name",return_value="cam1.jpg") as name, patch.object(display.subprocess,"run"):
                wall.save_as("cam1",("snapshot",frame))
            name.assert_called_once_with("cam1",100,".jpg")


    def test_remote_manager_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            bindir = Path(tmp) / ".local/bin"
            bindir.mkdir(parents=True)
            (bindir / "kilix-nvr").symlink_to(BINARY)
            args = display.manager_command("example.invalid", str(BINARY), ["camera", "tui", "--help"])
            self.assertEqual(args[:5], ["ssh", "-t", "-oBatchMode=yes", "--", "example.invalid"])
            result = subprocess.run(["sh", "-c", args[-1]], env={"HOME": tmp, "PATH": "/usr/bin:/bin"},
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)


    def test_missing_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = subprocess.run([BINARY, "display", "--inside", "--config", Path(tmp)/"absent.json"],
                               capture_output=True, text=True)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("absent.json", p.stderr)


    def test_command_opens_new_tab_and_keeps_config_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            tool = Path(tmp) / "kilix"
            tool.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
            tool.chmod(0o700)
            config = Path(tmp) / "camera wall.json"
            config.write_text("{}")
            args = subprocess.check_output(
                [BINARY, "display", "--config", config],
                env={**os.environ, "PATH": tmp + os.pathsep + os.environ["PATH"]},
                text=True,
            ).splitlines()
            self.assertEqual(args[:4], ["new-tab", "--title", "Camera wall", "--"])
            self.assertEqual(args[-3:], ["--inside", "--config", str(config)])

    def test_terminal_frame_and_keyboard_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            master, slave = pty.openpty()
            env = {
                **os.environ,
                "KILIX_NVR_HOME": tmp,
                "KILIX_RTSP_HOME": tmp,
                "KITTYFB_SKIP_PROBE": "1",
                "KITTYFB_TRANSPORT": "inline",
            }
            # The PTY is the terminal: an enclosing tmux would wrap frames.
            env.pop("TMUX", None)
            fcntl.ioctl(
                slave, termios.TIOCSWINSZ, struct.pack("HHHH", 120, 384, 3840, 2160)
            )
            (Path(tmp) / "empty.json").write_text("{}")
            proc = subprocess.Popen(
                [
                    BINARY,
                    "display",
                    "--inside",
                    "--config",
                    str(Path(tmp) / "empty.json"),
                ],
                env=env,
                stdin=slave,
                stdout=slave,
                stderr=slave,
            )
            try:
                out = bytearray()
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    if select.select([master], [], [], 0.1)[0]:
                        out.extend(os.read(master, 65536))
                        if b"s=3840,v=2142" in out:
                            break
                    if proc.poll() is not None:
                        break
                self.assertIn(b"s=3840,v=2142", out[:100000])
                os.write(master, b"q")
                while proc.poll() is None and time.monotonic() < deadline:
                    if select.select([master], [], [], 0.1)[0]:
                        os.read(master, 65536)
                self.assertEqual(proc.poll(), 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
                os.close(master)
                os.close(slave)

    def test_live_boxes_preserve_empty_camera(self):
        import sqlite3
        import archive
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "state").mkdir()
            db = sqlite3.connect(root / "state/events.db")
            db.executescript("""CREATE TABLE finding(camera, at, detector, label, score,
                x, y, w, h, frame_w, frame_h);
                INSERT INTO finding VALUES('cam1',105,'pets','cat',1,1,1,2,2,10,10);""")
            db.close()
            for remote in (False, True):
                source = display.Sources({"recorder_ssh": "example.invalid"} if remote else {})
                if remote:
                    source.ssh = ["sh", "-c"]
                wall = display.Wall(source)
                with patch.object(archive, "ROOT", root), patch.dict(os.environ, {
                        "KILIX_NVR_HOME": tmp, "KILIX_RTSP_HOME": tmp}):
                    wall.results["Kilix boxes"] = source.archive("boxes", "", "100|110")
                with patch.object(time, "time", return_value=106):
                    self.assertEqual(wall.boxes_at("cam1")[0][0], "pets: cat")

    def test_maximize_during_playback(self):
        wall = display.Wall(Mock())
        wall.names = ["cam1"]
        wall.events = []
        wall.local_events = set()
        row = (100, 110, "Recording", "sample.mkv", "Kilix")
        wall.player.play = Mock()
        wall.open_recording("cam1", row)
        font = ImageFont.truetype("DejaVuSans.ttf", 16)
        for _ in range(2):
            wall.toggle_maximized("recordings")
            wall.draw(1000, 800, font)
            self.assertEqual(wall.selected, row)

    def test_bound_recording_box_queries(self):
        wall = display.Wall(Mock())
        try:
            for i in [*range(50), 0]:
                key = ("row boxes", "cam1", i)
                wall.update(key, 60, lambda: [i])
                wall.jobs[key].result()
                self.assertEqual(wall.update(key, 60, lambda: []), [i])
            for cache in (wall.jobs, wall.next, wall.results, wall.errors):
                self.assertLessEqual(len(cache), 1)
        finally:
            wall.pool.shutdown()

    def test_distinct_finding_ids_and_acknowledgment(self):
        wall = display.Wall(Mock(api=""))
        key = ("cam1", 100, "cat", "pets")
        rows = [[*key, i, "", ""] for i in (1, 2)]
        data = {"Kilix cameras": ["cam1"], "Kilix findings": rows}
        wall.update = lambda k, *a: data.get(k)
        wall.tick()
        self.assertEqual(len(wall.findings), 2)
        first = next(k for k in wall.findings if wall.finding_info[k][0] == 1)
        wall.give_verdict("✓ Right: cat", first)
        wall.pool.shutdown()
        data["Kilix findings"] = list(rows)
        rows[0][5] = "agree"
        wall.tick()
        data["Kilix findings"] = list(rows)
        rows[0][5] = "disagree"
        wall.tick()
        self.assertEqual(wall.finding_info[first][1], "disagree")

    def test_queue_playback_save_dialog(self):
        wall = display.Wall(Mock())
        wall.names = ["cam1"]
        wall.events = []
        wall.local_events = set()
        row = (100, 110, "Recording", "sample.mkv", "Kilix")
        wall.player.play = Mock()
        wall.open_recording("cam1", row)
        wall.draw(1600, 900, ImageFont.truetype("DejaVuSans.ttf", 16))
        box, action, args = next(t for t in wall.targets if t[2] == ("cam1", ("row", row)))
        with patch.object(subprocess, "run", side_effect=OSError("chooser unavailable")):
            action(*args)
        self.assertEqual(wall.command, ("Save as…", "cam1", ("row", row)))
        self.assertEqual(wall.selected, row)

    def test_reap_manager_during_wall_loop(self):
        sources = Mock(host=None)
        manager = Mock()
        manager.poll.return_value = 0
        wall = Mock(manager_requested=True, command=None, saver_on=False, drag_divider=None)
        wall.camera = None
        wall.draw.return_value = wall.canvas_image
        wall.pixels = b"rgba"
        wall.input.return_value = False
        term = Mock()
        term.display_start.return_value = 0
        term.display_frame.return_value = 1
        with patch.object(display.C, "CDLL", return_value=term), patch.object(
                display, "Wall", return_value=wall), patch.dict(os.environ, {"DISPLAY": ":0"}), patch.object(
                subprocess, "Popen", return_value=manager):
            term.display_input.side_effect = [0, 3]
            term.display_frame.side_effect = [1, 0]
            wall.input.return_value = True
            display.run(sources)
        manager.poll.assert_called()

    def test_private_preview_in_spaced_directory(self):
        import gc
        import warnings
        source = display.Sources({})
        with tempfile.TemporaryDirectory(prefix="runtime space ") as tmp:
            def render(args, **kwargs):
                if "export" in args:
                    Path(args[4]).write_bytes(b"movie")
                return subprocess.CompletedProcess(args, 0, "one\n" if kwargs.get("text") else b"one\n", "")
            with patch.dict(os.environ, {"XDG_RUNTIME_DIR": tmp}), patch.object(subprocess, "run", render):
                preview, count = source.timelapse("cam1")
                path = Path(preview)
                self.assertEqual(path.read_bytes(), b"movie")
                self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
                self.assertNotEqual(path.parent, Path(tmp))
                self.assertEqual(count, 1)
                with warnings.catch_warnings(record=True) as emitted:
                    warnings.simplefilter("always", ResourceWarning)
                    del preview
                    gc.collect()
                self.assertFalse(path.exists())
                self.assertFalse([w for w in emitted if "kilix-preview-" in str(w.message)])

    def test_discard_obsolete_timelapse(self):
        from concurrent.futures import Future
        wall = display.Wall(Mock())
        job = Future()
        job.set_running_or_notify_cancel()
        wall.pool.submit = Mock(return_value=job)
        wall.open_timelapse("cam1")
        wall.open_clip(("cam1", 101, "motion"), 0)
        job.set_result(("movie.mp4", 80))
        wall.finish_timelapse()
        self.assertIsNone(wall.selected)
        wall.player.play = Mock()
        wall.saver_on = True
        wall.select((100, 110, "Recording", "sample.mkv", "Kilix"))
        self.assertFalse(wall.saver_on)
        wall.go_live()
        self.assertIsNone(wall.player.row)

    def test_go_live_during_loop_restart(self):
        """R5-10: a worker deciding to loop must not restart after Go Live."""
        import threading
        checking, proceed = threading.Event(), threading.Event()

        class Row(tuple):
            # The worker compares its row with the player's just before it
            # restarts: hold it there while Go Live runs.
            def __eq__(self, other):
                if not checking.is_set():
                    checking.set()
                    proceed.wait(2)
                return tuple.__eq__(self, other)
            __hash__ = tuple.__hash__

        frame = bytes(640 * 360 * 3)
        def launch(*a, **kw):
            proc = Mock()
            reads = [frame, b""] if not checking.is_set() else [b""]
            proc.stdout.read.side_effect = lambda n: reads.pop(0) if reads else b""
            proc.poll.return_value = 0
            proc.wait.return_value = 0
            return proc
        player = display.Player(Mock(host=None))
        player.loop = True
        row = Row((0, 10, "Recording", "clip.mkv", "Frigate"))
        with patch.object(subprocess, "Popen", side_effect=launch):
            player.play(row)
            self.assertTrue(checking.wait(2))
            go_live = threading.Thread(target=player.stop)
            go_live.start()
            time.sleep(0.2)
            proceed.set()
            go_live.join(2)
            time.sleep(0.3)
            self.assertIsNone(player.row)
            self.assertIsNone(player.frame)
            player.stop()

    def test_event_clip_and_selected_label_frame(self):
        src = display.Sources({})
        wall = display.Wall(src)
        item = ("cam1", 5, "cat")
        clip = (5, 10, "Motion clip", "clip.mp4", "Frigate")
        src.object_clips[False][item] = clip
        wall.local_events = set()
        wall.player.play = Mock()
        wall.open_clip(item, 0)
        self.assertEqual(wall.selected, clip)
        wall.player.frame = Image.new("RGB", (20, 20))
        other = (100, 105, "Recording", "sample.mkv", "Kilix")
        self.assertEqual(wall.picture_of("cam1", ("row", other)), (None, None))
        data = {"Kilix cameras": ["cam1"], ("history", "cam1", "Kilix"): [other]}
        wall.update = lambda key, *args: data.get(key)
        wall.open_clip(("cam1", 12, "motion"), 0)
        wall.tick()
        self.assertIsNone(wall.selected)
        self.assertEqual(wall.player.status, "Footage unavailable")

    def test_partial_recording_is_listed_and_plays_only_within_its_span(self):
        wall = display.Wall(display.Sources({}))
        self.addCleanup(wall.pool.shutdown)
        partial = (100.25, 103.25, "Partial clip", "part.mkv", "Kilix")
        original = (99, 110, "Recording", "full.mkv", "Kilix")
        data = {"Kilix cameras": ["cam1"], ("history", "cam1", "Kilix"): [partial]}
        wall.update = lambda key, *args: data.get(key)
        wall.player.play = Mock()
        wall.toggle_recordings("cam1")
        wall.open_clip(("cam1", 102, "motion"), 0)
        wall.tick()
        self.assertIn(("cam1", partial), wall.record_rows)
        wall.player.play.assert_called_once_with(partial, 1.75)
        wall.open_clip(("cam1", 104, "motion"), 0)
        wall.tick()
        self.assertIsNone(wall.selected)
        self.assertEqual(wall.player.status, "Footage unavailable")
        data["history", "cam1", "Kilix"] = [partial, original]
        wall.open_clip(("cam1", 102, "motion"), 0)
        wall.tick()
        wall.player.play.assert_called_with(original, 3)

    def test_remote_transfer_releases_files_on_stop_and_failure(self):
        source = Mock(ssh=["sh", "-c"])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "sample clip.mkv"
            path.write_bytes(b"movie")
            transfer = display.RemoteClip(source, str(path))
            self.assertEqual(Path(transfer.ready()).read_bytes(), b"movie")
            transfer.cancel()
            self.assertFalse(transfer.local.parent.exists())
            path.unlink()
            failed = display.RemoteClip(source, str(path))
            with self.assertRaises(OSError):
                failed.ready()
            self.assertFalse(failed.local.parent.exists())
            failed.cancel()

    def test_reuse_remote_transfer_on_seek(self):
        import threading
        source = display.Sources({"recorder_ssh":"example.invalid"})
        row = (0, 60, "Recording", "sample.mkv", "Kilix")
        player = display.Player(source)
        started = threading.Event()
        stopped = threading.Event()
        proc = Mock()
        proc.poll.return_value = None
        proc.kill.side_effect = stopped.set
        def wait(timeout=None):
            stopped.wait(2)
            return 1
        proc.wait.side_effect = wait
        def launch(*a, **kw):
            started.set()
            return proc
        with patch.object(subprocess, "Popen", side_effect=launch) as spawn:
            player.play(row)
            try:
                self.assertTrue(started.wait(2))
                for at in range(1, 5):
                    player.seek(at)
                player.stop()
                self.assertEqual(spawn.call_count, 1)
                self.assertTrue(stopped.is_set())
            finally:
                stopped.set()
                player.stop()

    def test_poll_only_visible_camera_tiles(self):
        wall = display.Wall(Mock(api=""))
        wall.camera_tiles = [((0, 0, 20, 20), "cam1")]
        keys = []
        def fetch(key, *args):
            keys.append(key)
            if key == "Kilix cameras":
                return ["cam1", "cam2"]
        wall.update = fetch
        wall.tick()
        self.assertIn(("frame", "cam1"), keys)
        self.assertNotIn(("frame", "cam2"), keys)
        keys.clear()
        wall.maximized = "recordings"
        wall.tick()
        self.assertFalse(any(isinstance(k, tuple) and k[0] == "frame" for k in keys))

    def test_wake_only_for_additions_after_failed_playback(self):
        wall = display.Wall(Mock())
        wall.camera = "cam1"
        wall.player.row = (0, 10, "Recording", "missing", "Kilix")
        wall.player.status = "Footage unavailable"
        wall.subjects = [("cam1", 10, "cat"), ("cam1", 9, "dog")]
        wall.last_activity -= 600
        wall.check_saver()
        self.assertTrue(wall.saver_on)
        wall.subjects.pop(0)
        wall.check_saver()
        self.assertTrue(wall.saver_on)
        wall.subjects.append(("cam1", 8, "person"))
        wall.check_saver()
        self.assertFalse(wall.saver_on)

    def test_interrupted_source_and_discovery_feedback(self):
        import http.client
        from PIL import ImageDraw
        reply = Mock()
        reply.read.side_effect = http.client.IncompleteRead(b"")
        with patch.object(display.urllib.request, "urlopen") as opener:
            opener.return_value.__enter__.return_value = reply
            with self.assertRaises(OSError):
                display.request("https://example.invalid", raw=True)
        wall = display.Wall(Mock())
        wall.names = wall.events = []
        wall.errors["Kilix cameras"] = "PermissionError"
        with patch.object(ImageDraw.ImageDraw, "text") as draw:
            wall.draw(1000, 800, ImageFont.truetype("DejaVuSans.ttf", 16))
        self.assertTrue(any("Kilix cameras unavailable" in str(c) for c in draw.call_args_list))

    def test_detector_label_query_does_not_block_input(self):
        import threading
        release = threading.Event()
        src = Mock()
        src.detector_labels.side_effect = lambda name: release.wait(1) and ["cat"]
        wall = display.Wall(src)
        try:
            wall.labels_of("pets")
            self.assertIn(("detector labels", "pets"), wall.jobs)
            wall.context = (0, 0, "cam1", ("add", None))
            wall.input(3, 0, 0, 27)
            self.assertIsNone(wall.context)
            release.set()
            wall.jobs[("detector labels", "pets")].result(timeout=2)
            self.assertEqual(wall.labels_of("pets"), ["cat"])
        finally:
            release.set()
            wall.pool.shutdown()

    def test_reuse_unchanged_finding_indexes(self):
        wall = display.Wall(Mock(api=""))
        data = {"Kilix cameras":["cam1"], "Kilix findings":[["cam1", 10, "cat", "pets"]]}
        wall.update = lambda key, *args: data.get(key)
        wall.tick()
        index = wall.finding_info
        wall.tick()
        self.assertIs(wall.finding_info, index)
        data["Kilix findings"] = [["cam1", 20, "cat", "pets"]]
        wall.tick()
        self.assertEqual(wall.findings[0][1], 20)

    def test_reuse_saver_pixels_and_filter_rejections(self):
        wall = display.Wall(Mock())
        key = ("cam1", 10, "cat", "pets")
        wall.findings = [key]
        wall.finding_info[key] = (1, "disagree", "")
        wall.cached_thumbnail = Mock(return_value=None)
        wall.saver_on = True
        font = ImageFont.truetype("DejaVuSans.ttf", 16)
        first = wall.draw(3840, 2160, font)
        second = wall.draw(3840, 2160, font)
        self.assertIs(first, second)
        self.assertIs(first, wall.canvas_image)
        self.assertNotIn(key, wall.saver.cards)

    def test_recording_endpoint_uses_matching_float_converters(self):
        source = display.Sources({"frigate_url": "http://example.invalid"})
        with patch.object(
            source,
            "recordings",
            return_value=[{"start_time": 100, "end_time": 109.125}],
        ):
            (row,) = source.history("front", "Frigate")
        self.assertTrue(row[3].endswith("/start/100.0/end/109.125/clip.mp4"))

    def test_anchored_picture_time_and_detection_seek(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "colors.mkv"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=red:s=64x48:r=8:d=2", "-f", "lavfi", "-i",
                            "color=blue:s=64x48:r=8:d=2", "-filter_complex", "concat=n=2:v=1:a=0",
                            "-c:v", "libx264", path], check=True)
            row = (102, 105, "Motion clip", str(path), "Kilix")
            player = display.Player(display.Sources({}))
            with patch.object(display, "clip_times", return_value=(100.25, 104.25)):
                try:
                    player.play(row, .25)
                    for expected, channel in [(2, 2), (.5, 0)]:
                        if channel == 0:
                            player.seek(.5)
                        deadline = time.monotonic() + 5
                        while player.frame is None and time.monotonic() < deadline:
                            time.sleep(.01)
                        with player.lock:
                            self.assertIsNotNone(player.frame, player.status)
                            self.assertGreater(player.frame.getpixel((320, 180))[channel], 200)
                            self.assertAlmostEqual(player.position, expected, delta=.5)
                            self.assertEqual(player.wall_time(row), 100.25 + player.position)
                            self.assertEqual(player.duration, 4)
                            self.assertEqual(player.loop_from, 2)
                finally:
                    player.stop()

    def test_transport_for_clips_and_recordings(self):
        def wait_until(predicate):
            deadline = time.monotonic() + 6
            while not predicate():
                if time.monotonic() > deadline:
                    self.fail("Timed out waiting for playback")
                time.sleep(0.01)

        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "video.mkv")
            subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=64x48:rate=8", "-t", "14", "-c:v", "mpeg4",
                            path], check=True)
            player = display.Player(Mock(host=None))
            try:
                for kind, origin in (("Motion clip", "Kilix"), ("Recording", "Frigate")):
                    player.play((0, 14, kind, path, origin), 12)
                    wait_until(lambda: player.frame is not None)
                    player.toggle_pause()
                    position = player.position
                    time.sleep(0.2)
                    self.assertEqual(player.position, position)
                    player.rewind()
                    wait_until(lambda: player.frame is not None)
                    self.assertAlmostEqual(player.position, position - 10)
                    player.set_speed(0.25)
                    player.toggle_pause()
                    wait_until(lambda: player.position > position - 10)
                    slow_position = player.position
                    time.sleep(0.2)
                    self.assertEqual(player.position, slow_position)
                    player.set_speed(4)
                    wait_until(lambda: player.position >= slow_position + 0.5)
                    player.seek(13.5)
                    wait_until(lambda: player.ended)
                    player.toggle_pause()
                    wait_until(lambda: player.frame is not None)
                    self.assertLess(player.position, 1)
            finally:
                player.stop()

    def test_playback_plays_the_recordings_sound(self):
        def wait_until(predicate):
            deadline = time.monotonic() + 6
            while not predicate():
                if time.monotonic() > deadline:
                    self.fail("Timed out waiting for playback")
                time.sleep(0.01)

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            log = tmp / "ffplay.log"
            fake = tmp / "ffplay"
            fake.write_text("#!/bin/sh\necho \"$*\" >> \"$FFPLAY_LOG\"\nexec sleep 30\n")
            fake.chmod(0o700)
            sound, silent = tmp / "sound.mkv", tmp / "silent.mkv"
            subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=64x48:rate=8", "-f", "lavfi", "-i", "sine=r=8000",
                            "-t", "14", "-c:v", "mpeg4", "-c:a", "pcm_s16le", sound], check=True)
            subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=64x48:rate=8", "-t", "14", "-c:v", "mpeg4", silent],
                           check=True)
            calls = lambda: log.read_text().splitlines() if log.exists() else []
            playing = lambda: player.audio is not None and player.audio.poll() is None

            def launched(count):
                """The count'th ffplay's arguments, once it has written them."""
                # A child can write the log before Popen returns to the
                # decoder and the player records its process handle.
                wait_until(lambda: len(calls()) >= count and playing())
                self.assertEqual(len(calls()), count)
                return calls()[-1]

            with patch.dict(os.environ, PATH=f"{tmp}:{os.environ['PATH']}", FFPLAY_LOG=str(log)):
                player = display.Player(Mock(host=None))
                try:
                    player.play((0, 14, "Motion clip", str(sound), "Kilix"), 3)
                    wait_until(lambda: player.frame is not None and playing())
                    self.assertTrue(player.has_audio)
                    first = launched(1)
                    self.assertIn("-nodisp", first)
                    self.assertIn("-ss 3.000", first)
                    self.assertTrue(first.endswith(str(sound)))
                    self.assertNotIn("atempo", first)
                    # Paused is silent; resuming starts where the picture is.
                    player.toggle_pause()
                    self.assertFalse(playing())
                    position = player.position
                    player.toggle_pause()
                    self.assertTrue(playing())
                    self.assertIn(f"-ss {position:.3f}", launched(2))
                    # Speed changes the tempo, in factors ffmpeg accepts.
                    player.set_speed(2)
                    self.assertIn("-af atempo=2 ", launched(3))
                    player.set_speed(0.25)
                    self.assertIn("-af atempo=0.5,atempo=0.5 ", launched(4))
                    player.set_speed(1)
                    launched(5)
                    # Muted until unmuted; a seek brings the sound back with
                    # the first new picture.
                    player.toggle_mute()
                    self.assertFalse(playing())
                    player.seek(8)
                    wait_until(lambda: player.frame is not None and player.position >= 8)
                    time.sleep(0.2)
                    self.assertEqual(len(calls()), 5)
                    player.toggle_mute()
                    self.assertTrue(playing())
                    launched(6)
                    player.seek(5)
                    self.assertIn("-ss 5.000", launched(7))
                    audio = player.audio
                    player.stop()
                    self.assertIsNotNone(audio.poll())
                    # A recording without sound starts no player.
                    player.play((0, 14, "Motion clip", str(silent), "Kilix"))
                    wait_until(lambda: player.frame is not None)
                    time.sleep(0.2)
                    self.assertFalse(player.has_audio)
                    self.assertEqual(len(calls()), 7)
                finally:
                    player.stop()

    def test_export_preserves_original_and_destination_on_failure(self):
        from export_media import copy_media
        with tempfile.TemporaryDirectory() as tmp:
            original = Path(tmp) / "original.mkv"
            chosen = Path(tmp) / "chosen copy.mkv"
            original.write_bytes(b"fixture video")
            source = Mock(host=None)
            copy_media(("Kilix", original, ".mkv"), chosen, source)
            self.assertEqual(original.read_bytes(), chosen.read_bytes())
            with self.assertRaises(FileNotFoundError):
                copy_media(("Kilix", Path(tmp) / "expired", ".mkv"), chosen, source)
            self.assertEqual(chosen.read_bytes(), b"fixture video")
            with self.assertRaises(ValueError):
                copy_media(("Kilix", original, ".mkv"), original, source)

    def test_global_subject_feed(self):
        now = time.time()
        src = Mock(api="")
        values = {"cameras": ["front", "side"],
                  "events": [("front", now, "motion"), ("side", now-2, "person"),
                             ("front", now-3, "car")],
                  "subjects": [("front", now-1, "dog"), ("side", now-2, "person"),
                               ("unused", now, "cat")]}
        src.archive.side_effect = values.__getitem__
        wall = display.Wall(src)
        try:
            for key, value in (("Kilix cameras", "cameras"), ("Kilix events", "events"),
                               ("Kilix object labels", "subjects")):
                wall.results[key] = values[value]
            wall.tick()
            self.assertEqual(wall.subjects, [("front", now-1, "dog"), ("side", now-2, "person")])
            wall.cached_thumbnail = lambda event: None
            wall.draw(2400, 1400, ImageFont.truetype("DejaVuSans.ttf", 28))
            cards = [box for box, action, _ in wall.targets if action == wall.open_clip]
            self.assertEqual(cards[0][1], cards[1][1])
            self.assertEqual(cards[0][2], cards[1][0])
            first, second = (box for box, _ in wall.camera_tiles)
            self.assertLess(second[0] - first[2], 10)
            wall.open_subject(wall.subjects[1])
            self.assertEqual(wall.camera, "side")
            self.assertEqual(wall.playing_event, wall.subjects[1])
        finally:
            wall.pool.shutdown()

    def test_card_captions_stack_time_type_camera(self):
        """Addendum 3: a card's time, type and (custom detections) camera
        are separate lines, one under another, not one long line."""
        from PIL import ImageDraw
        stamp = time.mktime((2026, 11, 30, 21, 5, 7, 0, 0, -1))
        src = Mock(api="")
        wall = display.Wall(src)
        wall.results.update({"Kilix cameras": ["front"],
                             "Kilix events": [["front", stamp, "person", "alert"]],
                             "Kilix object labels": [],
                             "Kilix findings": [["front", stamp, "rat", "pestbook"]]})
        src.archive.side_effect = lambda *a, **k: []
        wall.tick()
        wall.cached_thumbnail = lambda *a, **k: None
        wall.show_recents = False
        drawn = []
        original = ImageDraw.ImageDraw.text

        def record(self, xy, text, *args, **kwargs):
            drawn.append((xy, text))
            return original(self, xy, text, *args, **kwargs)

        with patch.object(ImageDraw.ImageDraw, "text", record):
            wall.draw(1000, 800, ImageFont.truetype("DejaVuSans.ttf", 16))
        when = "11/30 21:05:07"
        panes = [(xy, t) for xy, t in drawn if xy[1] < wall.custom_boundary]  # not Detections
        self.assertFalse([t for _, t in panes if when in t and t != when])   # nothing beside the time

        def under(first, then, pane_texts):
            a = next(xy for xy, t in pane_texts if t == first)
            b = next(xy for xy, t in pane_texts if t == then and xy[1] > a[1])
            self.assertEqual(a[0], b[0])
            return b

        times = [xy for xy, t in panes if t == when]
        self.assertEqual(len(times), 2)                                     # one card in each pane
        custom = [(xy, t) for xy, t in panes if xy[1] >= wall.panel_boundary]
        clips = [(xy, t) for xy, t in panes if xy[1] < wall.panel_boundary]
        under(when, "Alert · person", clips)
        rat = under(when, "rat", custom)
        camera = next(xy for xy, t in custom if t == "front" and xy[1] > rat[1])
        self.assertEqual(camera[0], rat[0])

    def test_sound_button_only_for_recordings_with_sound(self):
        src = Mock(api="")
        wall = display.Wall(src)
        try:
            wall.results.update({"Kilix cameras": ["front"], "Kilix events": [],
                                 "Kilix object labels": [], "Kilix findings": []})
            src.archive.side_effect = lambda *a, **k: []
            src.snapshot.side_effect = OSError("offline")
            wall.tick()
            row = (100, 160, "Recording", "sample.mkv", "Kilix")
            wall.camera, wall.selected, wall.live = "front", row, False
            wall.player.row, wall.player.frame = row, Image.new("RGB", (20, 20))
            font = ImageFont.truetype("DejaVuSans.ttf", 16)
            for has_audio, muted, offered in ((False, False, 0), (True, False, 1), (True, True, 1)):
                wall.player.has_audio, wall.player.muted = has_audio, muted
                wall.draw(1200, 800, font)
                self.assertEqual(len([t for t in wall.targets
                                      if t[1] == wall.player.toggle_mute]), offered)
        finally:
            wall.player.row = wall.player.frame = None
            wall.pool.shutdown()

    def test_review_marks_on_cards(self):
        """New recorder events carry a dot; the card menu marks them
        reviewed (or new again) where the recorder keeps them."""
        from PIL import ImageDraw
        stamp = time.mktime((2026, 11, 30, 21, 5, 7, 0, 0, -1))
        src = Mock(api="")
        wall = display.Wall(src)
        try:
            events = [["front", stamp, "person", "alert", 0, 17],
                      ["front", stamp - 60, "dog", "detection", 1, 16]]
            wall.results.update({"Kilix cameras": ["front"], "Kilix events": events,
                                 "Kilix object labels": [], "Kilix findings": []})
            src.archive.side_effect = lambda action, *a, **k: (
                events if action == "events" else ["front"] if action == "cameras" else [])
            src.snapshot.side_effect = OSError("offline")
            src.nvr = Mock(return_value="marked 1 reviewed")
            wall.tick()
            wall.cached_thumbnail = lambda *a, **k: None
            self.assertIs(wall.reviewed("front", stamp), False)
            self.assertIs(wall.reviewed("front", stamp - 60), True)
            self.assertIsNone(wall.reviewed("front", stamp - 120))
            drawn = []
            original = ImageDraw.ImageDraw.text

            def record(self, xy, text, *args, **kwargs):
                drawn.append(text)
                return original(self, xy, text, *args, **kwargs)

            font = ImageFont.truetype("DejaVuSans.ttf", 16)
            wall.expanded_cameras.add("front")
            with patch.object(ImageDraw.ImageDraw, "text", record):
                wall.draw(1000, 800, font)
            self.assertIn("● 11/30 21:05:07", drawn)
            self.assertIn(time.strftime("%m/%d %H:%M:%S", time.localtime(stamp - 60)), drawn)
            event = ("front", stamp, "person")
            wall.context = (10, 10, "front", ("event", event))
            wall.draw(1000, 800, font)
            menu = [action for _, action in wall.context_targets]
            self.assertIn("Mark reviewed", menu)
            box = [b for b, a in wall.context_targets if a == "Mark reviewed"][0]
            wall.input(1, box[0] + 1, box[1] + 1, 0)
            self.assertIsNone(wall.command)
            wall.pool.shutdown(wait=True)
            wall.pool = display.concurrent.futures.ThreadPoolExecutor(4)
            src.nvr.assert_called_once_with(["reviewed", "17"])
            self.assertIs(wall.reviewed("front", stamp), True)
            # The mark holds while the recorder still reports the old state.
            wall.tick()
            wall.pool.shutdown(wait=True)
            wall.pool = display.concurrent.futures.ThreadPoolExecutor(4)
            wall.tick()
            self.assertIs(wall.reviewed("front", stamp), True)
            self.assertIn(("front", stamp), wall.pending_reviews)
            # ...and is let go once the recorder agrees.
            events[0] = ["front", stamp, "person", "alert", 1, 17]
            wall.results["Kilix events"] = [list(row) for row in events]
            wall.tick()
            self.assertNotIn(("front", stamp), wall.pending_reviews)
            self.assertIs(wall.reviewed("front", stamp), True)
            wall.context = (10, 10, "front", ("event", event))
            wall.draw(1000, 800, font)
            self.assertIn("Mark new", [action for _, action in wall.context_targets])
            # A failed mark reverts and says why.
            src.nvr = Mock(side_effect=OSError("no such command"))
            wall.mark_reviewed(event, False)
            wall.pool.shutdown(wait=True)
            wall.pool = display.concurrent.futures.ThreadPoolExecutor(4)
            self.assertIs(wall.reviewed("front", stamp), True)
            self.assertIn("review mark", wall.feedback)
        finally:
            wall.pool.shutdown()

    def test_archive_polls_release_the_database(self):
        import archive
        with tempfile.TemporaryDirectory() as tmp, patch.object(archive, "ROOT", Path(tmp)):
            path = Path(tmp) / "state/cameras.db"
            path.parent.mkdir()
            with closing(sqlite3.connect(path)) as db:
                db.executescript("CREATE TABLE camera(name, motion); INSERT INTO camera VALUES('cam1',1);")
            connection = sqlite3.connect(path)
            self.addCleanup(connection.close)
            with patch.object(archive.sqlite3, "connect", return_value=connection):
                self.assertEqual(archive.read_archive("policies"), {"cam1": {"motion": True}})
            with self.assertRaises(sqlite3.ProgrammingError):
                connection.execute("SELECT 1")

    def test_archive_reports_review_state(self):
        import archive
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, KILIX_NVR_HOME=tmp)
            subprocess.run([BINARY, "events"], env=env, check=True, capture_output=True)
            with closing(sqlite3.connect(Path(tmp) / "state/events.db")) as db, db:
                db.execute("INSERT INTO event(id,camera,started,severity) VALUES(5,'front',100,'alert')")
                db.execute("INSERT INTO media(event,kind,path) VALUES(5,'clip','/tmp/clip.mkv')")
                db.execute("INSERT INTO detection(event,at,label,score,x,y,w,h) "
                           "VALUES(5,100,'person',0.9,1,1,4,4)")
            subprocess.run([BINARY, "reviewed", "5"], env=env, check=True, capture_output=True)
            with patch.object(archive, "ROOT", Path(tmp)):
                event, = archive.read_archive("events")
                subject, = archive.read_archive("subjects")
            self.assertEqual(list(event), ["front", 100, "person", "alert", 1, 5])
            self.assertEqual(list(subject), ["front", 100, "person", "alert", 1, 5])

    def test_custom_detector_groups(self):
        now = time.time()
        src = Mock(api="")
        values = {"cameras": ["front", "side"], "events": [],
                  "subjects": [("front", now-1, "dog")],
                  "findings": [["side", now-5, "plate", "plates"],
                               ["front", now-9, "plate", "plates"],
                               ["front", now-2, "package", "parcels"],
                               ["gone", now, "plate", "plates"]]}
        src.archive.side_effect = values.__getitem__
        wall = display.Wall(src)
        try:
            for key, value in (("Kilix cameras", "cameras"), ("Kilix events", "events"),
                               ("Kilix object labels", "subjects"),
                               ("Kilix findings", "findings")):
                wall.results[key] = values[value]
            wall.tick()
            # Detections is humans and animals only; findings have their own panel.
            self.assertEqual([kind for kind, _ in wall.detection_rows], ["subject"])
            thumbs = []
            wall.cached_thumbnail = lambda event, finding=False: thumbs.append((event, finding))
            font = ImageFont.truetype("DejaVuSans.ttf", 28)
            wall.show_recents = False      # all of these are recent; see test_camera_groups
            frame = wall.draw(2400, 1400, font)
            # One card per detector, newest detector first, each with a thumbnail.
            self.assertEqual([f[3] for f in wall.custom_rows], ["parcels", "plates"])
            self.assertEqual(wall.custom_groups, {wall.custom_rows[0]: 1, wall.custom_rows[1]: 2})
            found = [e for e, finding in thumbs if finding]
            self.assertEqual({e[3] for e in found}, {"parcels", "plates"})
            # Detections are thumbnail cards as well.
            self.assertIn((("front", now - 1, "dog"), False), thumbs)
            toggles = [args for _, action, args in wall.targets
                       if action == wall.toggle_detector]
            self.assertEqual(toggles, [("parcels",), ("plates",)])
            # The panel sits between Motion clips and Detections.
            heads = [box for box, action, _ in wall.targets if action == wall.open_finding]
            self.assertTrue(all(wall.panel_boundary <= b[1] < wall.custom_boundary for b in heads))
            self.assertLess(wall.custom_boundary, wall.record_boundary)
            subject_rows = [box for box, action, _ in wall.targets if action == wall.open_subject]
            self.assertTrue(all(b[1] > wall.custom_boundary for b in subject_rows))
            wall.show_recents = False
            wall.toggle_detector("plates")
            wall.draw(2400, 1400, font)
            self.assertEqual([(f[0], f[3]) for f in wall.custom_rows],
                             [("front", "parcels"), ("side", "plates"), ("front", "plates")])
            opened = [args[0] for _, action, args in wall.targets
                      if action == wall.open_finding]
            self.assertEqual(opened[1][:2], ("side", now-5))
            wall.open_finding(opened[1])
            self.assertEqual((wall.camera, wall.anchor), ("side", now-5))
            wall.toggle_detector("plates")
            wall.draw(2400, 1400, font)
            self.assertEqual(len(wall.custom_rows), 2)
            # Right-click a card: right, wrong, or another of its classes.
            finding = ("side", now-5, "plate", "plates")
            wall.finding_info[finding] = (41, "", "")
            wall.findings.append(("front", now-50, "sign", "plates"))
            wall.context = (10, 10, "side", ("finding", finding))
            wall.draw(2400, 1400, font)
            menu = [action for _, action in wall.context_targets]
            self.assertEqual(menu[:3], ["✓ Right: plate", "✗ Wrong: not plate", "✗ It is sign"])
            self.assertIn("↻ Retrain plates now", menu)
            self.assertNotIn("Save as…", menu)
            self.assertNotIn("Clear verdict", menu)
            src.verdict = Mock(return_value="finding 41: disagree")
            box = [b for b, a in wall.context_targets if a == "✗ Wrong: not plate"][0]
            wall.input(1, box[0] + 1, box[1] + 1, 0)
            self.assertIsNone(wall.command)          # handled here, not by the manager
            wall.pool.shutdown(wait=True)
            wall.pool = display.concurrent.futures.ThreadPoolExecutor(4)
            src.verdict.assert_called_once_with(41, "disagree", "")
            self.assertEqual(wall.finding_info[finding], (41, "disagree", ""))
            self.assertEqual(display.verdict_text(wall.finding_info[finding], "plate"), "✗ not plate")
            self.assertEqual(display.verdict_text((41, "disagree", "sign"), "plate"), "✗ sign, not plate")
            self.assertEqual(display.verdict_text((41, "agree", ""), "plate"), "✓ confirmed")
            self.assertIn("Clear verdict", display.verdict_options(finding, wall.finding_info[finding],
                                                                   wall.findings))
            # A card marked wrong leaves the panel straight away.
            wall.draw(2400, 1400, font)
            self.assertNotIn(finding, wall.custom_rows)
            self.assertNotIn(finding, [a[0] for _, act, a in wall.targets if act == wall.open_finding])
            self.assertEqual(sum(wall.custom_groups.values()), len(wall.findings) - 1)
            # Until the recorder reports it, the wall keeps showing the verdict.
            wall.jobs.pop("Kilix findings", None)
            wall.results["Kilix findings"] = [list(row) + ([41, "", ""] if tuple(row) == finding else [])
                                              for row in values["findings"]]
            finding = (*finding, 41)
            wall.tick()
            self.assertEqual(wall.finding_info[finding][1], "disagree")
            # An old recorder gives no ids: say so rather than fail.
            wall.finding_info[finding] = (0, "", "")
            wall.give_verdict("✓ Right: plate", finding)
            self.assertIn("too old", wall.feedback)
            # Right, or cleared, it stays.
            wall.finding_info[finding] = (41, "agree", "")
            wall.draw(2400, 1400, font)
            self.assertIn(finding, wall.custom_rows)
            # Scrolling over the panel scrolls it.
            wall.focus_panel = "custom"
            wall.custom_page = 1
            wall.scroll(1)
            self.assertEqual(wall.custom_offset, 1)
            del frame
            # The camera menu offers the motion toggle that applies.
            wall.local = ["front", "side"]
            wall.policies = {"front": {"motion": True}, "side": {"motion": False}}
            for camera, offered in (("front", "Disable motion"), ("side", "Enable motion")):
                wall.context = (10, 10, camera, ("live", None))
                wall.draw(2400, 1400, font)
                actions = [action for _, action in wall.context_targets]
                self.assertIn(offered, actions)
                self.assertIn("Detectors", actions)
            # Installed detectors are offered per camera: use or stop.
            wall.custom = {"available": ["dogs", "plates"], "attached": {"front": ["dogs"]}}
            wall.context = (10, 10, "front", ("live", None))
            wall.draw(2400, 1400, font)
            actions = [action for _, action in wall.context_targets]
            self.assertIn("Stop detector dogs", actions)
            self.assertIn("Use detector plates", actions)
            self.assertEqual(display.detector_options(wall.custom, "side"),
                             ["Use detector dogs", "Use detector plates"])
            self.assertEqual(display.detector_options(None, "side"), [])
        finally:
            wall.pool.shutdown()

    def test_panel_resize_and_restore(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "layout.json"
            wall = display.Wall(Mock(), path)
            wall.names = wall.events = []
            wall.draw(1000, 800, ImageFont.truetype("DejaVuSans.ttf", 16))
            self.assertEqual((wall.panel_boundary, wall.custom_boundary, wall.record_boundary),
                             (288, 448, 608))
            for x, y, new_x, new_y in ((600, 240, 550, 240), (850, 288, 850, 260),
                                       (850, 448, 850, 420), (850, 608, 850, 640)):
                wall.input(1, x, y, 0)
                wall.input(5, new_x, new_y, 0)
                wall.input(6, new_x, new_y, 0)
                wall.draw(1000, 800, ImageFont.truetype("DejaVuSans.ttf", 16))
            self.assertEqual((wall.split, wall.panel_boundary, wall.custom_boundary,
                              wall.record_boundary), (550, 260, 420, 640))
            # A divider cannot cross its neighbour.
            wall.input(1, 850, 420, 0)
            wall.input(5, 850, 100, 0)
            wall.input(6, 850, 100, 0)
            wall.draw(1000, 800, ImageFont.truetype("DejaVuSans.ttf", 16))
            self.assertGreater(wall.custom_boundary, wall.panel_boundary)
            restored = display.Wall(Mock(), path)
            self.assertEqual(restored.layout, wall.layout)
            restored.pool.shutdown()
            wall.pool.shutdown()
            # A three-panel layout saved before Custom detections still loads.
            path.write_text("[0.5, 0.5, 0.8]")
            old = display.Wall(Mock(), path)
            self.assertEqual(old.layout, [0.5, 0.32, 0.5, 0.8])
            old.pool.shutdown()

    def test_detection_boxes_toggle_and_persist(self):
        now = time.time()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "layout.json"
            src = Mock(api="")
            src.archive.side_effect = lambda action, *args: []
            src.snapshot.return_value = Image.new("RGB", (640, 360), "black")
            wall = display.Wall(src, path)
            try:
                wall.local, wall.frigate, wall.names, wall.events = ["yard"], {}, ["yard"], []
                wall.results[("frame", "yard")] = Image.new("RGB", (640, 360), "black")
                # A dog seen this second, in the recorder's 640x360 frame.
                wall.results["Kilix boxes"] = [["yard", int(now), "dog", 0.9, 0.25, 0.25, 0.5, 0.5],
                                               ["yard", int(now) - 30, "cat", 0.8, 0, 0, 0.1, 0.1]]
                self.assertEqual(wall.boxes_at("yard"), [["dog", 0.9, 0.25, 0.25, 0.5, 0.5]])
                font = ImageFont.truetype("DejaVuSans.ttf", 16)
                boxed = wall.draw(1000, 800, font)
                yellow = (255, 209, 102, 255)
                self.assertIn(yellow, set(boxed.getdata()))
                # Right-click the picture: hide boxes.
                (tile, _) = wall.camera_tiles[0]
                wall.input(4, tile[0] + 5, tile[1] + 40, 0)
                wall.draw(1000, 800, font)
                menu = [a for _, a in wall.context_targets]
                self.assertIn("Hide detection boxes", menu)
                box = [b for b, a in wall.context_targets if a == "Hide detection boxes"][0]
                wall.input(1, box[0] + 1, box[1] + 1, 0)
                self.assertFalse(wall.show_boxes)
                self.assertEqual(wall.boxes_at("yard"), [])
                self.assertNotIn(yellow, set(wall.draw(1000, 800, font).getdata()))
                self.assertEqual(json.loads(path.read_text())["show_boxes"], False)
                # Plain thumbnails come from the clip, not the boxed snapshot.
                src.thumbnail.return_value = Image.new("RGB", (16, 9))
                wall.local_events = {("yard", now, "motion")}
                wall.cached_thumbnail(("yard", now, "motion"))
                wall.pool.shutdown(wait=True)
                src.thumbnail.assert_called_with(("yard", now, "motion"), True, False)
            finally:
                wall.pool.shutdown()
            restored = display.Wall(Mock(), path)
            self.assertFalse(restored.show_boxes)
            self.assertEqual(restored.layout, wall.layout)
            restored.pool.shutdown()
        # Playback: the boxes of the second being shown.
        wall = display.Wall(Mock())
        wall.selected = (now - 60, now - 50, "Motion clip", "p", "Kilix")
        wall.results[("row boxes", "yard", now - 60)] = [
            ["yard", int(now - 55), "person", 0.7, 0.1, 0.1, 0.2, 0.2]]
        self.assertEqual(len(wall.boxes_at("yard", now - 55 + 0.4)), 1)
        self.assertEqual(wall.boxes_at("yard", now - 52), [])
        wall.pool.shutdown()

    def test_draw_a_detection_by_hand(self):
        src = Mock(api="")
        src.archive.side_effect = lambda action, *args: []
        src.detector_labels.return_value = ["Bella", "Rover"]
        src.add_label.return_value = "finding 9: Bella, drawn by hand"
        wall = display.Wall(src)
        try:
            wall.local, wall.frigate, wall.names, wall.events = ["yard", "gate"], {}, ["yard", "gate"], []
            wall.custom = {"available": ["pets"], "attached": {"yard": ["pets"]}}
            frame = Image.new("RGB", (640, 360), "green")
            wall.results[("frame", "yard")] = frame
            wall.results[("frame", "gate")] = frame
            font = ImageFont.truetype("DejaVuSans.ttf", 16)
            wall.draw(1000, 800, font)
            tiles = dict((name, box) for box, name in wall.camera_tiles)
            # Only a camera with a detector attached offers it.
            gate = tiles["gate"]
            wall.input(4, gate[0] + 5, gate[1] + 40, 0)
            wall.draw(1000, 800, font)
            self.assertNotIn("Add detection ›", [a for _, a in wall.context_targets])
            wall.context = None
            yard = tiles["yard"]
            wall.input(4, yard[0] + 5, yard[1] + 40, 0)
            wall.draw(1000, 800, font)
            add = [b for b, a in wall.context_targets if a == "Add detection ›"][0]
            wall.input(1, add[0] + 1, add[1] + 1, 0)
            wall.draw(1000, 800, font)
            wall.jobs[("detector labels", "pets")].result(timeout=2)
            wall.draw(1000, 800, font)
            # Which detector, and which of its classes.
            self.assertEqual([a for _, a in wall.context_targets], ["pets › Bella", "pets › Rover"])
            first = wall.context_targets[0][0]
            wall.input(1, first[0] + 1, first[1] + 1, 0)
            self.assertEqual((wall.drawing["detector"], wall.drawing["label"]), ("pets", "Bella"))
            wall.results[("frame", "yard")] = Image.new("RGB", (640, 360), "red")   # live moves on
            wall.draw(1000, 800, font)
            left, top, right, bottom = wall.drawing["placed"]
            # Drag a box over the middle quarter of the frozen picture.
            cx = lambda f: left + f * (right - left)
            cy = lambda f: top + f * (bottom - top)
            wall.input(1, cx(0.25), cy(0.25), 0)
            wall.input(5, cx(0.5), cy(0.5), 0)
            wall.input(6, cx(0.75), cy(0.75), 0)
            self.assertIsNone(wall.drawing)
            wall.pool.shutdown(wait=True)
            camera, detector, label, image, box, at = src.add_label.call_args.args
            self.assertEqual((camera, detector, label), ("yard", "pets", "Bella"))
            self.assertEqual(image.getpixel((0, 0)), (0, 128, 0))      # the frozen frame
            for got, want in zip(box, (160, 90, 320, 180)):
                self.assertLessEqual(abs(got - want), 3)
            self.assertIn("Added Bella", wall.feedback)
        finally:
            wall.pool.shutdown()
        # Esc, or a click without a drag, adds nothing.
        wall = display.Wall(src)
        wall.drawing = {"camera": "yard", "detector": "pets", "label": "Bella", "at": 1,
                        "image": frame, "placed": (0, 0, 100, 100), "start": None, "end": None}
        wall.input(1, 10, 10, 0)
        wall.input(6, 11, 11, 0)
        self.assertIsNotNone(wall.drawing)
        wall.input(3, 0, 0, 27)
        self.assertIsNone(wall.drawing)
        wall.pool.shutdown()

    def test_archive_drawn_frames_and_detector_classes(self):
        import archive
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "labels").mkdir()
            (root / "labels" / "yard-100.png").write_bytes(b"png")
            (root / "state").mkdir()
            script = root / "detect"
            script.write_text("#!/bin/sh\n[ \"$1\" = --labels ] && printf 'Bella\\nRover\\n'\n")
            script.chmod(0o700)
            (root / "state/service.env").write_text(f"KILIX_DETECTOR_PETS={script}\n")
            with patch.object(archive, "ROOT", root), patch.dict(os.environ, {}, clear=False):
                os.environ.pop("KILIX_DETECTOR_PETS", None)
                os.environ["KILIX_NVR_EXECUTABLE"] = str(BINARY)
                self.assertEqual(archive.drawn_frame("yard", "100.0"), root / "labels/yard-100.png")
                self.assertIsNone(archive.drawn_frame("yard", 101))
                self.assertEqual(archive.detector_labels("pets"), ["Bella", "Rover"])
                with self.assertRaises(ValueError):
                    archive.detector_labels("../x")

    def test_archive_boxes_are_fractions_of_the_frame(self):
        import sqlite3
        con = sqlite3.connect(":memory:")
        self.addCleanup(con.close)
        con.executescript("""
            CREATE TABLE event (id INTEGER PRIMARY KEY, camera TEXT);
            CREATE TABLE detection (event INTEGER, at INTEGER, label TEXT, score REAL,
                                    x INTEGER, y INTEGER, w INTEGER, h INTEGER);
            CREATE TABLE finding (camera TEXT, at INTEGER, detector TEXT, label TEXT, score REAL,
                                  x INTEGER, y INTEGER, w INTEGER, h INTEGER,
                                  frame_w INTEGER, frame_h INTEGER);
            INSERT INTO event VALUES (1, 'yard'), (2, 'gate');
            INSERT INTO detection VALUES (1, 100, 'dog', 0.9, 320, 180, 64, 36);
            INSERT INTO detection VALUES (2, 100, 'cat', 0.9, 0, 0, 64, 36);
            INSERT INTO detection VALUES (1, 500, 'dog', 0.9, 0, 0, 64, 36);
            INSERT INTO finding VALUES ('yard', 101, 'pets', 'Rex', 0.6, 100, 50, 200, 100, 1000, 500);""")
        import archive        # beside display.py, already on the path
        rows = archive.boxes(con, "yard", "90|110")
        self.assertEqual(rows, [["yard", 100, "dog", 0.9, 0.5, 0.5, 0.1, 0.1],
                                ["yard", 101, "pets: Rex", 0.6, 0.1, 0.1, 0.2, 0.2]])
        self.assertEqual(len(archive.boxes(con, "", "90|110")), 3)

    def test_loop_replays_from_where_playback_began(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "video.mkv")
            subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=64x48:rate=8", "-t", "3", "-c:v", "mpeg4",
                            path], check=True)
            player = display.Player(Mock(host=None))
            try:
                player.loop = True
                player.play((0, 3, "Recording", path, "Frigate"), 2)
                player.set_speed(4)
                deadline = time.monotonic() + 8
                seen_end = False
                while time.monotonic() < deadline:
                    if player.position >= 2.75:
                        seen_end = True
                    if seen_end and player.frame is not None and player.position < 2.5:
                        break
                    time.sleep(0.01)
                else:
                    self.fail("Playback did not loop")
                self.assertFalse(player.ended)
                self.assertGreaterEqual(player.position, 2)
                # Turning it off lets playback end.
                player.toggle_loop()
                deadline = time.monotonic() + 8
                while not player.ended:
                    if time.monotonic() > deadline:
                        self.fail("Playback did not end")
                    time.sleep(0.01)
            finally:
                player.stop()

    def test_detections_loop_by_default_and_loop_is_a_control(self):
        wall = display.Wall(Mock())
        try:
            wall.names = wall.events = []
            wall.open_finding(("porch", 1000.0, "rat", "pestbook"))
            self.assertTrue(wall.player.loop)
            wall.open("porch", 1000.0)
            self.assertFalse(wall.player.loop)
            subject = ("porch", 1000.0, 1010.0, "person")
            wall.local_events = {subject}  # no clip lookup in this test
            wall.open_subject(subject)
            self.assertTrue(wall.player.loop)
            wall.player.row = None
            wall.selected = (1000.0, 1010.0, "Recording", "/nonexistent", "Frigate")
            font = ImageFont.truetype("DejaVuSans.ttf", 16)
            wall.draw(1000, 800, font)
            loops = [box for box, action, _ in wall.targets if action == wall.player.toggle_loop]
            self.assertEqual(len(loops), 1)
            # Notifications sit under the camera name, above the picture,
            # clear of the controls and progress bar at the bottom.
            wall.message("Saved")
            wall.draw(1000, 800, font)
            line = wall.camera_tiles[0][0][1] // 3
            self.assertEqual(wall.camera_tiles[0][0][1], line * 3)
            self.assertLess(line * 3, loops[0][1])
            self.assertLess(line * 3, wall.scrubber[1])
        finally:
            wall.player.stop()
            wall.pool.shutdown()

    def test_looping_detection_plays_its_whole_clip_with_seek_controls(self):
        wall = display.Wall(Mock())
        played = []
        wall.player.play = lambda row, seek=0: played.append(seek)
        try:
            wall.names = wall.events = []
            wall.local_events = set()
            wall.open_finding(("porch", 1050.0, "rat", "pestbook"))
            wall.select((1000.0, 1060.0, "Recording", "/x", "Frigate"))
            wall.select((0.0, 3600.0, "Recording", "/x", "Frigate"))
            self.assertEqual(played, [0, 1040.0])
            wall.open("porch", 1050.0)
            wall.select((1000.0, 1060.0, "Recording", "/x", "Frigate"))
            self.assertEqual(played[-1], 50.0)
            font = ImageFont.truetype("DejaVuSans.ttf", 16)
            wall.draw(1000, 800, font)
            seeks = [(box, args) for box, action, args in wall.targets if action == wall.player.skip]
            self.assertEqual([a[0] for _, a in seeks], [-3, -2, -1, 1, 2, 3])
            loop = next(box for box, action, _ in wall.targets if action == wall.player.toggle_loop)
            self.assertLess(seeks[0][0][1], loop[1])  # the seek row sits above
            self.assertTrue(any(action == wall.request_save_as for _, action, _ in wall.targets))
            wall.player.skip = Mock()
            wall.input(3, 0, 0, 0xE006)
            wall.input(3, 0, 0, 0xE007)
            self.assertEqual([c.args for c in wall.player.skip.call_args_list], [(-5,), (5,)])
        finally:
            wall.pool.shutdown()

    def test_rotation_from_the_menu_and_the_file(self):
        self.assertEqual(display.rotate_box(90, 0.1, 0.2, 0.3, 0.4), (0.4, 0.1, 0.4, 0.3))
        self.assertEqual(display.rotate_box(180, 0.1, 0.2, 0.3, 0.4)[2:], (0.3, 0.4))
        self.assertEqual(display.rotate_box(270, 0.25, 0.5, 0.25, 0.25), (0.5, 0.5, 0.25, 0.25))
        with tempfile.TemporaryDirectory() as tmp, \
                patch.dict(os.environ, {"KILIX_NVR_HOME": tmp}):
            path = Path(tmp) / "rotation.json"
            path.write_text('{"porch": 450, "bad": 45, "yard": true, "gate": 0}')
            self.assertEqual(display.load_rotations(path), {"porch": 90})
            src = Mock(api="")
            src.archive.side_effect = {"cameras": ["gate"], "events": [], "subjects": [],
                                       "findings": []}.__getitem__
            wall = display.Wall(src, layout_path=Path(tmp) / "layout.json")
            try:
                self.assertEqual(wall.rotation_file, path)
                self.assertEqual(wall.rotations, {"porch": 90})
                wall.rotate("porch", 270)
                wall.rotate("gate", 90)
                self.assertEqual(json.loads(path.read_text()), {"gate": 90})
                # Offered when right-clicking the live picture.
                wall.results["Kilix cameras"] = ["gate"]
                wall.tick()
                wall.context = (10, 10, "gate", ("snapshot", None))
                wall.draw(1000, 800, ImageFont.truetype("DejaVuSans.ttf", 16))
                offered = [action for _, action in wall.context_targets]
                self.assertIn("↻ Rotate clockwise", offered)
                self.assertIn("↺ Rotate counter-clockwise", offered)
            finally:
                wall.pool.shutdown()

    def test_frame_reuses_its_canvas_and_rendered_text(self):
        src = Mock(api="")
        src.archive.side_effect = {"cameras": ["gate"], "events": [], "subjects": [],
                                   "findings": []}.__getitem__
        wall = display.Wall(src)
        try:
            wall.results["Kilix cameras"] = ["gate"]
            wall.tick()
            font = ImageFont.truetype("DejaVuSans.ttf", 16)
            first = wall.draw(640, 480, font)
            self.assertIsNotNone(wall.pixels)  # the terminal reads the canvas itself
            self.assertEqual(bytes(wall.pixels), first.tobytes())
            drawn = first.tobytes()
            again = wall.draw(640, 480, font)
            self.assertIs(again, first)
            self.assertEqual(again.tobytes(), drawn)  # cleared, then the same frame
            self.assertTrue(font.rendered)  # labels rendered once, then reused
            self.assertEqual(wall.draw(320, 240, font).size, (320, 240))
            self.assertEqual(len(wall.pixels), 320 * 240 * 4)
        finally:
            wall.pool.shutdown()

    def test_screensaver_choice_and_settings(self):
        import screensaver
        findings = [("a", 9, "rat", "pestbook"), ("b", 8, "rat", "pestbook"),
                    ("c", 7, "Bella", "petbook")]
        detections = [("a", 6, "person"), ("b", 5, "dog"), ("c", 4, "cat"), ("d", 3, "bird")]
        chosen = screensaver.choose(findings, detections, 5)
        self.assertEqual(chosen, [("finding", findings[0]), ("finding", findings[2]),
                                  ("detection", detections[0]), ("detection", detections[1]),
                                  ("detection", detections[2])])
        self.assertEqual(len(screensaver.choose(findings, detections, 1)), 1)
        self.assertEqual(screensaver.settings(None),
                         {"enabled": True, "idle_minutes": 5, "thumbnails": 5,
                          "wake_on_motion": False})
        self.assertEqual(screensaver.settings({"thumbnails": "many", "idle_minutes": 0,
                                               "wake_on_motion": 1})["thumbnails"], 5)
        font = ImageFont.truetype("DejaVuSans.ttf", 14)
        saver = screensaver.FloatingPictures((400, 300), font)
        picture = Image.new("RGB", (64, 36), "red")
        saver.set_pictures([("k", picture, "rat · porch")])
        first = dict(saver.cards["k"])
        frame = saver.step(0.5)
        self.assertEqual(frame.size, (400, 300))
        self.assertNotEqual((first["x"], first["y"]),
                            (saver.cards["k"]["x"], saver.cards["k"]["y"]))
        saver.set_pictures([])
        self.assertEqual(saver.cards, {})

    def test_screensaver_after_idle_wakes_and_never_over_video(self):
        sources = Mock()
        sources.screensaver = {"idle_minutes": 1}
        wall = display.Wall(sources)
        font = ImageFont.truetype("DejaVuSans.ttf", 16)
        try:
            wall.names = wall.events = []
            wall.subjects = [("porch", 100.0, "person")]
            wall.findings = [("porch", 90.0, "rat", "pestbook")]
            wall.local_events = set()
            wall.thumbnails[wall.subjects[0]] = (Image.new("RGB", (64, 36)), time.monotonic())
            wall.thumbnails[wall.findings[0]] = (Image.new("RGB", (64, 36)), time.monotonic())
            wall.check_saver()
            self.assertFalse(wall.saver_on)
            wall.last_activity -= 61
            wall.check_saver()
            self.assertTrue(wall.saver_on)
            frame = wall.draw(800, 600, font)
            self.assertEqual(frame.size, (800, 600))
            self.assertEqual(len(wall.saver.cards), 2)
            self.assertEqual(wall.targets, [])
            # Any input wakes it and does nothing else.
            self.assertTrue(wall.input(3, 0, 0, ord(" ")))
            self.assertFalse(wall.saver_on)
            # A new detection wakes it; so does a new custom detection.
            for attribute, item in (("subjects", ("porch", 200.0, "dog")),
                                    ("findings", ("porch", 210.0, "rat", "pestbook"))):
                wall.last_activity -= 61
                wall.check_saver()
                self.assertTrue(wall.saver_on)
                setattr(wall, attribute, [item] + getattr(wall, attribute))
                wall.check_saver()
                self.assertFalse(wall.saver_on)
            # Motion wakes it only when asked.
            wall.last_activity -= 61
            wall.check_saver()
            wall.events = [("porch", 300.0, "motion")]
            wall.check_saver()
            self.assertTrue(wall.saver_on)
            wall.wake()
            wall.saver_settings["wake_on_motion"] = True
            wall.last_activity -= 61
            wall.check_saver()
            wall.events = [("porch", 400.0, "motion")] + wall.events
            wall.check_saver()
            self.assertFalse(wall.saver_on)
            # Never while a video plays; a paused one may give way.
            wall.camera = "porch"
            wall.player.row = (0, 10, "Recording", "/x", "Frigate")
            wall.player.paused = False
            wall.last_activity -= 61
            wall.check_saver()
            self.assertFalse(wall.saver_on)
            wall.player.paused = True
            wall.last_activity -= 61
            wall.check_saver()
            self.assertTrue(wall.saver_on)
            wall.wake()
            wall.live = True
            wall.last_activity -= 61
            wall.check_saver()
            self.assertFalse(wall.saver_on)
            # Off when disabled.
            wall.camera, wall.live = None, False
            wall.saver_settings["enabled"] = False
            wall.last_activity -= 61
            wall.check_saver()
            self.assertFalse(wall.saver_on)
        finally:
            wall.player.row = None
            wall.player.stop()
            wall.pool.shutdown()

    def test_timelapse_plays_in_the_camera_pane(self):
        import concurrent.futures
        sources = Mock()
        wall = display.Wall(sources)
        try:
            wall.names = wall.events = []
            wall.local = {"porch": {}}
            wall.policies = {}
            wall.custom = {}
            wall.findings = []
            font = ImageFont.truetype("DejaVuSans.ttf", 16)
            wall.draw(1000, 800, font)
            wall.context = (10, 10, "porch", ("snapshot", None))
            wall.draw(1000, 800, font)
            entry = [box for box, action in wall.context_targets if action == "Timelapse"]
            self.assertEqual(len(entry), 1)
            done = concurrent.futures.Future()
            done.set_result(("/run/user/1/kilix-nvr-timelapse-porch.mp4", 16))
            wall.pool.submit = Mock(return_value=done)
            with patch.object(wall.player, "play") as play:
                box = entry[0]
                wall.input(1, box[0] + 2, box[1] + 2, 0)
                self.assertEqual(wall.camera, "porch")
                self.assertTrue(wall.player.loop)
                wall.finish_timelapse()
                row = play.call_args[0][0]
                self.assertEqual(row, (0.0, 2.0, "Timelapse · 16 pictures",
                                       "/run/user/1/kilix-nvr-timelapse-porch.mp4", "Timelapse"))
                self.assertTrue(wall.player.loop)
            # A camera without pictures says so.
            failed = concurrent.futures.Future()
            failed.set_exception(ValueError("porch has no timelapse pictures yet"))
            wall.pool.submit = Mock(return_value=failed)
            wall.open_timelapse("porch")
            wall.finish_timelapse()
            self.assertIn("no timelapse pictures", wall.feedback)
        finally:
            wall.player.stop()
            wall.pool.shutdown()

    def test_maximize_pane_and_escape(self):
        wall = display.Wall(Mock())
        try:
            wall.names = wall.events = []
            font = ImageFont.truetype("DejaVuSans.ttf", 16)
            wall.draw(1000, 800, font)
            buttons = {args[0]: box for box, action, args in wall.targets
                       if action == wall.toggle_maximized}
            self.assertEqual(set(buttons), {"camera", "clips", "custom", "detections", "recordings"})
            # Each button sits in its pane's top-right corner.
            self.assertEqual(buttons["clips"][2], 1000)
            self.assertEqual(buttons["camera"][2], wall.split)
            self.assertEqual(buttons["detections"][1], wall.custom_boundary)
            box = buttons["detections"]
            wall.input(1, box[0] + 2, box[1] + 2, 0)
            self.assertEqual(wall.maximized, "detections")
            wall.draw(1000, 800, font)
            self.assertEqual((wall.split, wall.custom_boundary, wall.record_boundary), (0, 0, 800))
            shown = {args[0] for _, action, args in wall.targets if action == wall.toggle_maximized}
            self.assertEqual(shown, {"detections"})
            # Other panes draw nothing clickable; dividers cannot be dragged.
            self.assertFalse([t for t in wall.targets if t[1] == wall.toggle_recents])
            wall.input(1, 500, 0, 0)
            self.assertIsNone(wall.drag_divider)
            # Esc restores the saved layout; the layout itself never changed.
            self.assertTrue(wall.input(3, 0, 0, 27))
            self.assertIsNone(wall.maximized)
            wall.draw(1000, 800, font)
            self.assertEqual((wall.panel_boundary, wall.custom_boundary, wall.record_boundary),
                             (288, 448, 608))
            # The camera pane fills the window, and its button restores it.
            wall.toggle_maximized("camera")
            wall.draw(1000, 800, font)
            self.assertEqual(wall.split, 1000)
            box = [b for b, a, args in wall.targets if a == wall.toggle_maximized][0]
            self.assertEqual(box[2], 1000)
            wall.input(1, box[0] + 2, box[1] + 2, 0)
            self.assertIsNone(wall.maximized)
        finally:
            wall.pool.shutdown()

    def test_live_grid_fills_width_scrolls_and_reorders_by_dragging(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "layout.json"
            wall = display.Wall(Mock(), path)
            try:
                wall.names = [f"cam{i}" for i in range(7)]
                wall.events, wall.local, wall.frigate = [], {}, {}
                font = ImageFont.truetype("DejaVuSans.ttf", 16)
                wall.draw(1000, 500, font)
                tiles = dict((name, box) for box, name in wall.camera_tiles)
                # Two tiles to a row across the panel's whole width.
                pad = (tiles["cam0"][0])
                self.assertEqual(tiles["cam0"][0], pad)
                self.assertGreaterEqual(tiles["cam1"][2], wall.split - pad - 3)
                # Seven don't fit 500 high: the wheel brings the last row in.
                self.assertNotIn("cam6", tiles)
                for _ in range(10):
                    wall.input(2, 10, 300, 1)
                wall.draw(1000, 500, font)
                self.assertIn("cam6", [name for _, name in wall.camera_tiles])
                self.assertEqual(wall.live_scroll, wall.live_rows)
                wall.input(2, 10, 300, -20)
                for _ in range(10):
                    wall.input(2, 10, 300, -1)
                wall.draw(1000, 500, font)
                # Drag cam0 by its name onto cam3's right half: after cam3.
                label = next(b for b, n in wall.camera_labels if n == "cam0")
                target = next(b for b, n in wall.camera_tiles if n == "cam3")
                wall.input(1, label[0] + 2, label[1] + 2, 0)
                wall.input(5, 300, 200, 0)
                wall.draw(1000, 500, font)                 # draws the drop marker
                wall.input(6, target[2] - 3, (target[1] + target[3]) // 2, 0)
                self.assertEqual(wall.names[:5], ["cam1", "cam2", "cam3", "cam0", "cam4"])
                # Onto cam1's top half: before it.
                wall.draw(1000, 500, font)
                label = next(b for b, n in wall.camera_labels if n == "cam4")
                target = next(b for b, n in wall.camera_tiles if n == "cam1")
                wall.input(1, label[0] + 2, label[1] + 2, 0)
                wall.input(6, (target[0] + target[2]) // 2, target[1] + 2, 0)
                self.assertEqual(wall.names[:3], ["cam4", "cam1", "cam2"])
                saved = json.loads(path.read_text())["camera_order"]
                self.assertEqual(saved[:3], ["cam4", "cam1", "cam2"])
            finally:
                wall.pool.shutdown()
            self.assertEqual(display.ordered_cameras({"b", "a", "new", "c"}, ["c", "a", "gone"]),
                             ["c", "a", "b", "new"])
            restored = display.Wall(Mock(), path)
            try:
                self.assertEqual(restored.camera_order[:3], ["cam4", "cam1", "cam2"])
            finally:
                restored.pool.shutdown()

    def test_collapse_all_recordings_beside_maximize(self):
        wall = display.Wall(Mock())
        try:
            wall.names, wall.events = ["front", "side"], []
            wall.local, wall.frigate = {}, {}
            font = ImageFont.truetype("DejaVuSans.ttf", 16)
            wall.draw(1000, 800, font)
            # Nothing expanded: no collapse button.
            self.assertFalse([t for t in wall.targets if t[1] == wall.collapse_recordings])
            wall.toggle_recordings("front")
            wall.toggle_recordings("side")
            wall.record_scroll = 3
            wall.draw(1000, 800, font)
            fold = next(b for b, a, _ in wall.targets if a == wall.collapse_recordings)
            maximize = next(b for b, a, args in wall.targets
                            if a == wall.toggle_maximized and args == ("recordings",))
            self.assertEqual((fold[2], fold[1]), (maximize[0], maximize[1]))  # just left of it
            wall.input(1, fold[0] + 2, fold[1] + 2, 0)
            self.assertEqual(wall.expanded_recordings, set())
            self.assertEqual(wall.record_scroll, 0)
        finally:
            wall.pool.shutdown()

    def test_pane_buttons_are_centred_without_a_background(self):
        wall = display.Wall(Mock())
        try:
            wall.names = wall.events = []
            font = ImageFont.truetype("DejaVuSans.ttf", 16)
            frame = wall.draw(1000, 800, font).convert("RGB")
            box = next(b for b, a, args in wall.targets
                       if a == wall.toggle_maximized and args == ("clips",))
            background = frame.getpixel((box[0] + 1, box[1] + 1))
            inked = [(x, y) for x in range(box[0], box[2]) for y in range(box[1], box[3])
                     if frame.getpixel((x, y)) != background]
            self.assertTrue(inked)
            # No filled panel behind the glyph: the corners are the pane's own colour.
            self.assertEqual(frame.getpixel((box[2] - 2, box[3] - 2)), background)
            xs, ys = [x for x, _ in inked], [y for _, y in inked]
            middle_x, middle_y = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
            self.assertLessEqual(abs((min(xs) + max(xs)) / 2 - middle_x), 1.5)
            self.assertLessEqual(abs((min(ys) + max(ys)) / 2 - middle_y), 1.5)
        finally:
            wall.pool.shutdown()

    def test_drag_guide_coalesces_moves_and_commits_release(self):
        wall = display.Wall(Mock())
        wall.names = wall.events = []
        frame = wall.draw(800, 460, ImageFont.truetype("DejaVuSans.ttf", 16))
        wall.input(1, wall.split, 90, 0)
        terminal = Mock()
        reports = iter([(5, 410), (5, 420), (5, 430), (0, 0), (6, 440)])
        def read(x, y, value):
            kind, pos = next(reports)
            x._obj.value, y._obj.value = pos, 90
            return kind
        def size(w, h):
            w._obj.value, h._obj.value = frame.size
        terminal.display_input.side_effect = read
        terminal.display_size.side_effect = size
        try:
            self.assertTrue(display.drag_guide(terminal, wall, frame.tobytes()))
            terminal.display_guide.assert_called_once()
            self.assertEqual(terminal.display_guide.call_args.args[-2], 430)
            self.assertIsNone(wall.drag_divider)
            self.assertEqual(wall.layout[0], 440 / 800)
        finally:
            wall.pool.shutdown()

    def test_box_guide_draws_edges_only_and_adds_on_release(self):
        src = Mock(api="")
        wall = display.Wall(src)
        wall.names = wall.events = []
        wall.drawing = {"camera": "yard", "detector": "pets", "label": "Bella", "at": 1,
                        "image": Image.new("RGB", (64, 36)), "placed": None,
                        "start": None, "end": None}
        frame = wall.draw(800, 460, ImageFont.truetype("DejaVuSans.ttf", 16))
        left, top, right, bottom = wall.drawing["placed"]
        wall.input(1, left + 10, top + 10, 0)
        terminal = Mock()
        reports = iter([(5, (left + 50, top + 40)), (5, (left + 60, top + 50)), (0, None),
                        (5, (left + 80, top + 60)), (5, (right + 500, bottom + 500)), (0, None),
                        (6, (left + 90, top + 70))])
        def read(x, y, value):
            kind, at = next(reports)
            if at:
                x._obj.value, y._obj.value = at
            return kind
        def size(w, h):
            w._obj.value, h._obj.value = frame.size
        terminal.display_input.side_effect = read
        terminal.display_size.side_effect = size
        terminal.display_box.return_value = 1
        wall.finish_drawing = Mock()
        try:
            self.assertTrue(display.box_guide(terminal, wall, frame.tobytes()))
            # One edge repaint per batch of moves, never a full wall redraw;
            # the pointer is held inside the picture.
            self.assertEqual(terminal.display_box.call_count, 2)
            first, second = terminal.display_box.call_args_list
            self.assertIsNone(first.args[4])
            self.assertEqual(list(second.args[5]), [left + 10, top + 10, right - 1, bottom - 1])
            self.assertEqual(list(second.args[4]), [left + 10, top + 10, left + 60, top + 50])
            terminal.display_frame.assert_not_called()
            self.assertEqual(wall.drawing["end"], (left + 90, top + 70))
            wall.finish_drawing.assert_called_once()
        finally:
            wall.pool.shutdown()

    def test_native_box_repaints_only_its_edges(self):
        import ctypes as C
        native = C.CDLL(str(BINARY.parent / "display" / "terminal.so"))
        w, h = 40, 30
        base = bytes(range(256)) * (w * h * 4 // 256) + bytes(w * h * 4 % 256)
        work = (C.c_ubyte * len(base)).from_buffer_copy(base)
        pixel = lambda x, y: tuple(work[(y * w + x) * 4:(y * w + x) * 4 + 4])
        original = lambda x, y: tuple(base[(y * w + x) * 4:(y * w + x) * 4 + 4])
        yellow = (255, 209, 102, 255)
        # No terminal session in a test, so presenting reports failure, but
        # the frame is painted first.
        native.display_box(base, work, w, h, None, (C.c_int * 4)(20, 15, 5, 5), 2)
        self.assertEqual([pixel(5, 5), pixel(20, 15), pixel(6, 10)], [yellow] * 3)
        self.assertEqual(pixel(10, 10), original(10, 10))       # inside untouched
        native.display_box(base, work, w, h, (C.c_int * 4)(5, 5, 20, 15),
                           (C.c_int * 4)(8, 8, 12, 12), 2)
        self.assertEqual(pixel(5, 5), original(5, 5))           # old edge restored
        self.assertEqual(pixel(20, 15), original(20, 15))
        self.assertEqual(pixel(12, 12), yellow)
        # Off-frame boxes are clipped, not written past the buffer.
        native.display_box(base, work, w, h, None, (C.c_int * 4)(-50, -50, 500, 500), 3)
        self.assertEqual(pixel(10, 10), original(10, 10))

    def test_recordings_use_two_columns_when_long_and_wide(self):
        wall = display.Wall(Mock())
        try:
            wall.names = ["front"]
            wall.events = []
            wall.local, wall.frigate = ["front"], {}
            rows = [(i * 60.0, i * 60.0 + 60, "Recording", f"p{i}", "Kilix") for i in range(60)]
            font = ImageFont.truetype("DejaVuSans.ttf", 16)
            # A narrow pane (1000 wide here) gets two columns in the smaller font.
            for count, width, expected in ((3, 2400, 1), (60, 2400, 2), (60, 1000, 2), (60, 700, 1)):
                wall.record_rows = [("front", None)] + [("front", r) for r in rows[:count]]
                wall.record_scroll = 0
                wall.draw(width, 900, font)
                self.assertEqual(wall.record_cols, expected, (count, width))
                self.assertEqual(wall.record_font.size < font.size, width == 1000)
                opened = [box for box, action, _ in wall.targets if action == wall.open_recording]
                lefts = sorted({box[0] for box in opened})
                self.assertEqual(len(lefts), expected)
                if expected == 2:
                    # Down the first column, then the second; twice a column per page.
                    self.assertEqual(len(opened) + 1, 2 * wall.record_rows_per_col)
                    first = [b for b in opened if b[0] == lefts[0]]
                    self.assertEqual(len(first) + 1, wall.record_rows_per_col)
        finally:
            wall.pool.shutdown()

    def test_recording_neighbors_stay_in_sequence(self):
        wall = display.Wall(Mock())
        try:
            newest = (20, 30, "Recording", "new", "Kilix")
            oldest = (0, 10, "Recording", "old", "Kilix")
            wall.history = [newest, (12, 16, "Motion clip", "clip", "Kilix"), oldest]
            wall.selected = oldest
            self.assertEqual(wall.playback_neighbors(), (None, newest))
            wall.selected = newest
            self.assertEqual(wall.playback_neighbors(), (oldest, None))
        finally:
            wall.pool.shutdown()

    def test_camera_groups_and_recent_window(self):
        events = [("b", 2000, "motion"), ("a", 1900, "person"), ("b", 1100, "motion"),
                  ("b", 1099, "person"), ("a", 900, "motion"), ("c", 100, "motion")]
        visible, headers = display.grouped_clips(events, set(), 2000)
        self.assertEqual(visible, [events[i] for i in (0, 2, 1, 5)])
        self.assertEqual(headers, {events[0]: 3, events[1]: 2, events[5]: 1})
        folded, _ = display.grouped_clips(events, set(), 2000, show_recents=False)
        self.assertEqual(folded, [events[i] for i in (0, 1, 5)])
        folded, _ = display.grouped_clips(events, {"b"}, 2000, show_recents=False)
        self.assertEqual(folded, [events[i] for i in (0, 2, 3, 1, 5)])
        visible, _ = display.grouped_clips(events, {"a"}, 2001)
        self.assertEqual(visible, [events[i] for i in (0, 1, 4, 5)])

    def test_click_opens_full_history_across_recorders(self):
        now = time.time()
        camera = "front"
        src = Mock(api="http://example.invalid")
        src.frigate_cameras.return_value = {camera: 5}
        src.objects.return_value = [(camera, now - 30, "person"), (camera, now - 60, "person")]
        src.motion.return_value = [(camera, now - 86401, "motion")]
        src.archive.side_effect = lambda action, *args: (
            [camera] if action == "cameras" else [] if action == "boxes"
            else [(camera, now - 10, "motion")]
        )
        src.thumbnail.return_value = Image.new("RGB", (16, 9), "red")
        src.snapshot.return_value = Image.new("RGB", (32, 24))
        old = (now - 200000, now - 199990, "Recording", "old", "Frigate")
        hit = (now - 35, now - 20, "Motion clip", "hit", "Kilix")
        src.history.side_effect = lambda _, origin, after=0: (
            [hit] if origin == "Kilix" else [old]
        )
        wall = display.Wall(src)
        wall.player = Mock(frame=None, status="", duration=15, position=0)
        font = ImageFont.truetype("DejaVuSans.ttf", 16)

        def wait_for(condition):
            until = time.monotonic() + 2
            while time.monotonic() < until:
                wall.tick()
                if condition():
                    return
                time.sleep(0.01)
            self.fail("timed out waiting for display data")

        try:
            wait_for(lambda: len(wall.events) == 4 and bool(wall.record_rows))
            self.assertEqual(wall.record_rows, [(camera, None)])
            self.assertEqual([e[2] for e in wall.events], ["motion", "person", "person", "motion"])
            wall.draw(800, 460, font)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                frame = wall.draw(800, 460, font)
                if frame.getpixel((545, 60))[:3] == (255, 0, 0):
                    break
                time.sleep(0.01)
            self.assertEqual(frame.getpixel((545, 60))[:3], (255, 0, 0))
            box, name = wall.camera_tiles[0]
            wait_for(lambda: ("frame", name) in wall.results)
            wall.draw(800, 460, font)
            wall.input(4, box[0] + 2, box[1] + 2, 0)
            self.assertEqual(wall.context[2], name)
            wall.draw(800, 460, font)
            box = next(b for b, action in wall.context_targets if action == "Save as…")
            wall.input(1, box[0]+1, box[1]+1, 0)
            self.assertEqual(wall.command[:2], ("Save as…", name))
            self.assertIsNone(wall.context)
            self.assertIsNone(wall.camera)
            self.assertGreater(wall.panel_boundary, wall.record_boundary - wall.custom_boundary)
            self.assertEqual(wall.subjects, src.objects.return_value)
            header = next(box for box, action, _ in wall.targets if action == wall.toggle_recordings)
            wall.input(1, header[0]+8, header[1]+4, 0)
            wait_for(lambda: (camera, old) in wall.record_rows)
            wall.input(1, header[0]+8, header[1]+4, 0)
            wait_for(lambda: wall.record_rows == [(camera, None)])
            wall.clips *= 30
            wall.record_rows *= 30
            wall.input(2, 600, 60, 1)
            self.assertEqual((wall.events_offset, wall.record_scroll), (3, 0))
            wall.input(2, 600, 400, 1)
            self.assertEqual((wall.events_offset, wall.record_scroll), (3, 3))
            wall.events_offset = wall.record_scroll = 0
            wall.draw(800, 460, font)
            recents = next(box for box, action, _ in wall.targets if action == wall.toggle_recents)
            wall.input(1, recents[0]+1, recents[1]+1, 0)
            wall.draw(800, 460, font)
            self.assertEqual(len(wall.clips), 1)
            wall.input(1, recents[0]+1, recents[1]+1, 0)
            wall.draw(800, 460, font)
            self.assertGreater(len(wall.clips), 1)
            header = next(box for box, action, _ in wall.targets if action == wall.toggle_group)
            wall.input(1, header[0]+8, header[1]+4, 0)
            self.assertIn(camera, wall.expanded_cameras)
            wall.draw(800, 460, font)
            wall.events_offset = 1
            wall.draw(800, 460, font)
            def clicked_box():
                return next(box for box, action, args in wall.targets
                            if action == wall.open_clip and args[0][1] == now - 30)
            clip = clicked_box()
            before = wall.clips[:]

            wall.input(1, clip[0] + 8, clip[1] + 1, 0)
            wait_for(lambda: wall.selected == hit)
            self.assertEqual(wall.history, [hit, old])
            wall.player.play.assert_called_with(hit, 5)
            wall.draw(800, 460, font)
            self.assertEqual(wall.clips, before)
            self.assertEqual(clicked_box(), clip)
            wall.events.insert(0, (camera, now, "motion"))
            wall.draw(800, 460, font)
            self.assertEqual(clicked_box(), clip)
            for control, args in ((wall.player.toggle_pause, ()), (wall.player.rewind, ()),
                                  (wall.player.set_speed, (0.25,)), (wall.player.set_speed, (4,))):
                box = next(box for box, action, values in wall.targets if action == control and values == args)
                wall.input(1, box[0] + 1, box[1] + 1, 0)
                control.assert_called_with(*args)
            def click_neighbor(stamp):
                box = next(box for box, action, args in wall.targets
                           if action == wall.navigate_playback and args[0][1] == stamp)
                wall.input(1, box[0]+1, box[1]+1, 0)
                wait_for(lambda: wall.selected is not None)
                wall.draw(800, 460, font)
                self.assertEqual(wall.playing_event[1], stamp)
            src.object_clips = {False: {(camera, now - 60, "person"):
                                (now - 60, now - 50, "Motion clip", "event.mp4", "Frigate")}, True: {}}
            click_neighbor(now - 60)
            click_neighbor(now - 30)
            self.assertEqual(clicked_box(), clip)
            wall.input(2, 200, 150, 1)
            self.assertEqual(wall.selected, old)
            wall.input(3, 0, 0, 27)
            self.assertIsNone(wall.camera)
            wait_for(lambda: bool(wall.recordings))
            wall.draw(800, 460, font)
            recording = next(box for box, action, _ in wall.targets if action == wall.open_recording)
            wall.input(1, recording[0] + 8, recording[1] + 1, 0)
            self.assertEqual(wall.selected, old)
            self.assertEqual(wall.camera, camera)
            # From a recording, Live returns to the camera's live picture.
            wall.draw(800, 460, font)
            live = next(box for box, action, _ in wall.targets if action == wall.go_live)
            wall.input(1, live[0] + 1, live[1] + 1, 0)
            self.assertTrue(wall.live)
            self.assertIsNone(wall.selected)
            # A camera tile opens live, its motion clips listed on the right.
            wall.input(3, 0, 0, 27)
            self.assertFalse(wall.live)
            wall.draw(800, 460, font)
            tile, name = wall.camera_tiles[0]
            wall.input(1, tile[0] + 4, tile[1] + 4, 0)   # on its name: a click, once released
            wall.input(6, tile[0] + 4, tile[1] + 4, 0)
            self.assertEqual((wall.camera, wall.live, wall.motion_camera), (name, True, name))
            src.snapshot.return_value = Image.new("RGB", (32, 24), "blue")
            wall.next[("frame", name)] = 0
            wait_for(lambda: (wall.results.get(("frame", name)) or Image.new("RGB", (1, 1))
                              ).getpixel((0, 0)) == (0, 0, 255))
            self.assertIsNone(wall.selected)
            frame = wall.draw(800, 460, font)
            self.assertEqual(frame.getpixel((wall.split // 2, 230))[:3], (0, 0, 255))
            self.assertTrue(all(e[0] == name for e in wall.clips))
            clip = next(box for box, action, _ in wall.targets if action == wall.open_clip)
            wall.input(1, clip[0] + 8, clip[1] + 1, 0)
            self.assertFalse(wall.live)
        finally:
            wall.pool.shutdown(cancel_futures=True)


if __name__ == "__main__":
    unittest.main()

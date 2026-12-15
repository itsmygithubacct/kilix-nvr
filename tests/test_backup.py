"""Backup and restore of a recorder home, event history included."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
COMMAND = Path(sys.argv.pop(1)).resolve() if len(sys.argv) > 1 else ROOT / "build/kilix-nvr"


class Backup(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name)
        self.home = self.scratch / "nvr"
        self.env = {**os.environ, "KILIX_NVR_HOME": str(self.home), "TZ": "UTC"}
        self.cli("add", "cam1")
        self.cli("events")
        # A recorder that is still running: its connection holds the
        # write-ahead log open, so the newest rows are not yet in the
        # database file itself.
        self.live = sqlite3.connect(self.home / "state/events.db")
        self.addCleanup(self.live.close)
        self.live.execute("PRAGMA journal_mode=WAL")
        self.live.execute("PRAGMA wal_autocheckpoint=0")
        clip = self.home / "media/cam1/1.mkv"
        clip.parent.mkdir(parents=True, exist_ok=True)
        clip.write_bytes(b"recorded footage")
        clip.chmod(0o600)
        self.clip = clip
        with self.live:
            event = self.live.execute(
                "INSERT INTO event(camera,started,ended) VALUES('cam1',100,160)").lastrowid
            self.live.execute("INSERT INTO media(event,kind,path,bytes) VALUES(?,?,?,?)",
                              (event, "clip", str(clip), clip.stat().st_size))
        self.event = event

    def cli(self, *args, check=True, env=None):
        return subprocess.run([COMMAND, *map(str, args)], env=env or self.env, check=check,
                              capture_output=True, text=True)

    def listed(self):
        return [line.split()[0] for line in self.cli("events", "--since", 10 ** 10).stdout
                .splitlines() if line[:1].isdigit()]

    def test_restore_keeps_history_held_in_the_write_ahead_log(self):
        self.assertIn(str(self.event), self.listed())
        # What a plain copy of the database file alone would have kept.
        plain = sqlite3.connect(self.scratch / "plain.db")
        plain.executescript("")
        plain.close()
        (self.scratch / "plain.db").write_bytes((self.home / "state/events.db").read_bytes())
        with closing(sqlite3.connect(self.scratch / "plain.db")) as copy:
            self.assertEqual(copy.execute("SELECT count(*) FROM event").fetchone(), (0,))

        backup = self.scratch / "backup"
        result = self.cli("backup", backup)
        self.assertIn("cameras.conf", result.stdout)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o700)
        self.assertFalse(list(backup.rglob("*-wal")))
        self.cli("restore", "--check", backup)

        self.live.close()
        self.home.rename(self.scratch / "moved-aside")
        self.cli("restore", backup)
        self.assertEqual(stat.S_IMODE(self.home.stat().st_mode), 0o700)
        self.assertEqual(self.clip.read_bytes(), b"recorded footage")
        self.assertEqual(stat.S_IMODE(self.clip.stat().st_mode), 0o600)
        self.assertIn(str(self.event), self.listed())
        played = self.cli("play", self.event).stdout.strip()
        self.assertEqual(played, str(self.clip))

    def test_linked_store_is_a_standalone_backup(self):
        self.live.close()
        link = self.home / "state/events.db"
        db = link.rename(self.scratch / "ssd.db")
        link.symlink_to(db)
        with closing(sqlite3.connect(db)) as live:
            live.execute("UPDATE event SET motion_frames=42")
            live.commit()
            target = self.scratch / "backup"
            self.cli("backup", target)
            copy = target / "home/state/events.db"
            self.assertFalse(copy.is_symlink())
            with closing(sqlite3.connect(copy)) as saved:
                self.assertEqual(saved.execute("SELECT motion_frames FROM event").fetchone(), (42,))
        db.unlink()
        self.cli("restore", "--check", target)

    def test_backup_preserves_literal_database_paths(self):
        # A camera library and backup folder can contain URI punctuation.
        self.live.close()
        link = self.home / "state/events.db"
        db = link.rename(self.scratch / "library #1 (100%).db")
        link.symlink_to(db)
        target = self.scratch / "backup #2"
        self.cli("backup", target)
        self.cli("restore", "--check", target)
        with closing(sqlite3.connect(target / "home/state/events.db")) as copy:
            self.assertEqual(copy.execute("SELECT id FROM event").fetchall(), [(self.event,)])

    def test_empty_sqlite_copy_is_not_a_recorder_database(self):
        # An older backup could have a valid checksum for a newly created
        # SQLite file if a URI delimiter truncated the name of the source.
        empty = self.scratch / "empty.db"
        with closing(sqlite3.connect(empty)) as db:
            db.execute("PRAGMA user_version=1")
        data = empty.read_bytes()
        for name, table in (("events.db", "event"), ("cameras.db", "camera")):
            with self.subTest(name=name):
                target = self.scratch / table
                self.cli("backup", target)
                relative = f"state/{name}"
                (target / "home" / relative).write_bytes(data)
                manifest = target / "manifest.json"
                contents = json.loads(manifest.read_text())
                entry = next(e for e in contents["entries"] if e["path"] == relative)
                entry.update(size=len(data), sha256=hashlib.sha256(data).hexdigest())
                manifest.write_text(json.dumps(contents))
                result = self.cli("restore", "--check", target, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"missing the {table} table", result.stderr)

    def test_refuses_to_overwrite_or_relocate(self):
        backup = self.scratch / "backup"
        self.cli("backup", backup)
        again = self.cli("backup", backup, check=False)
        self.assertNotEqual(again.returncode, 0)
        self.assertIn("already exists", again.stderr)

        # The original home is still there: never merge into it.
        before = sorted(p.relative_to(self.home) for p in self.home.rglob("*"))
        busy = self.cli("restore", backup, check=False)
        self.assertNotEqual(busy.returncode, 0)
        self.assertIn("move it aside", busy.stderr)
        self.assertEqual(sorted(p.relative_to(self.home) for p in self.home.rglob("*")), before)

        # Media rows hold absolute paths, so a different home is refused.
        other = {**self.env, "KILIX_NVR_HOME": str(self.scratch / "elsewhere")}
        moved = self.cli("restore", backup, check=False, env=other)
        self.assertNotEqual(moved.returncode, 0)
        self.assertIn(str(self.home), moved.stderr)
        self.assertFalse((self.scratch / "elsewhere").exists())

        inside = self.cli("backup", self.home / "inner", check=False)
        self.assertNotEqual(inside.returncode, 0)

    def test_damaged_backup_restores_nothing(self):
        backup = self.scratch / "backup"
        self.cli("backup", backup)
        copied = backup / "home/media/cam1/1.mkv"
        copied.write_bytes(b"recorded footagE")
        check = self.cli("restore", "--check", backup, check=False)
        self.assertNotEqual(check.returncode, 0)
        self.assertIn("does not match", check.stderr)

        self.live.close()
        self.home.rename(self.scratch / "moved-aside")
        failed = self.cli("restore", backup, check=False)
        self.assertNotEqual(failed.returncode, 0)
        self.assertFalse(self.home.exists())
        self.assertEqual([p.name for p in self.scratch.iterdir() if "restore" in p.name], [])

        # A backup cut short before its manifest was written is incomplete.
        partial = self.scratch / "partial"
        (partial / "home").mkdir(parents=True)
        incomplete = self.cli("restore", "--check", partial, check=False)
        self.assertIn("incomplete", incomplete.stderr)

    def test_manifest_cannot_write_outside_the_home(self):
        backup = self.scratch / "backup"
        self.cli("backup", backup)
        manifest = json.loads((backup / "manifest.json").read_text())
        manifest["entries"].append({"path": "../escape", "kind": "dir", "mode": 0o700})
        (backup / "manifest.json").write_text(json.dumps(manifest))
        result = self.cli("restore", "--check", backup, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unsafe path", result.stderr)


if __name__ == "__main__":
    unittest.main()

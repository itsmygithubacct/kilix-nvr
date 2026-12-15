"""Back up and restore a recorder home with its event history.

`backup DEST` copies the whole recorder home (KILIX_NVR_HOME) into a new
private directory. Every SQLite database is copied through SQLite's online
backup API, so committed rows still waiting in a write-ahead log are kept
even while the recorder runs; a plain file copy can lose them. Media and
other files are copied as they are. A manifest with each file's size and
SHA-256 is written last, so a backup without one is incomplete.

`restore SRC` checks every file against that manifest and the databases
with SQLite's integrity check before it writes anything, then puts the home
back in one rename. It restores only to the path the backup was taken from
(media rows hold absolute paths) and only where no recorder home exists
yet. `restore --check SRC` verifies without restoring.

Camera URLs live in kilix-rtsp's cameras.conf, outside the recorder home.
They carry credentials, so they are not part of this backup; keep a
separate private copy.
"""

import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import sys
import tempfile
from contextlib import closing

FORMAT = 1
MANIFEST = "manifest.json"
DATA = "home"
STATE_TABLES = {Path("state/events.db"): "event", Path("state/cameras.db"): "camera"}
SQLITE_MAGIC = b"SQLite format 3\0"
# Live companions of a database; the online backup already holds their rows.
SIDECARS = ("-wal", "-shm", "-journal")
CHUNK = 1 << 20


class Problem(Exception):
    pass


def home():
    env = os.environ.get("KILIX_NVR_HOME")
    if env and not Path(env).is_absolute():
        raise Problem("KILIX_NVR_HOME must be absolute")
    return Path(env) if env else Path.home() / ".local/gpu_terminal/kilix-nvr"


def is_database(path):
    try:
        with open(path, "rb") as stream:
            return stream.read(len(SQLITE_MAGIC)) == SQLITE_MAGIC
    except OSError:
        return False


def sidecar(name, names):
    return any(name.endswith(s) and name[: -len(s)] in names for s in SIDECARS)


def digest(path):
    hasher = hashlib.sha256()
    size = 0
    with open(path, "rb") as stream:
        while chunk := stream.read(CHUNK):
            hasher.update(chunk)
            size += len(chunk)
    return size, hasher.hexdigest()


def copy_file(source, target):
    """Copy what the file holds now and describe the copy, not the source."""
    hasher = hashlib.sha256()
    size = 0
    with open(source, "rb") as src, open(target, "xb") as dst:
        while chunk := src.read(CHUNK):
            dst.write(chunk)
            hasher.update(chunk)
            size += len(chunk)
        dst.flush()
        os.fsync(dst.fileno())
    return size, hasher.hexdigest()


def read_database(path):
    # Quote the whole filesystem path before adding SQLite URI parameters.
    # Otherwise a literal # or ? can select a different, empty database.
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30))


def integrity(path, relative):
    with read_database(path) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise Problem(f"{path.name} failed SQLite's integrity check")
        # A new, empty SQLite file also passes integrity_check.
        table = STATE_TABLES.get(relative)
        if table and not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            raise Problem(f"{relative} is missing the {table} table")


def copy_database(source, target, relative):
    with read_database(source) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst)
        # Keep the backup self-contained without a separate write-ahead log.
        dst.execute("PRAGMA journal_mode=DELETE")
    integrity(target, relative)
    with open(target, "rb") as stream:
        os.fsync(stream.fileno())
    return digest(target)


def write_json(path, value):
    temporary = path.with_name(path.name + ".tmp")
    with open(temporary, "x") as stream:
        json.dump(value, stream, indent=1, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(temporary, 0o600)
    os.rename(temporary, path)
    fsync_directory(path.parent)


def fsync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def backup(destination, out=sys.stdout):
    root = home()
    if not root.is_dir():
        raise Problem(f"no recorder home at {root}")
    root = root.resolve()
    destination = Path(destination).absolute()
    if destination == root or root in destination.parents:
        raise Problem("the backup must be outside the recorder home")
    try:
        os.mkdir(destination, 0o700)
    except FileExistsError:
        raise Problem(f"{destination} already exists; choose a new directory") from None
    data = destination / DATA
    os.mkdir(data, 0o700)
    entries = []
    vanished = 0
    for current, directories, files in os.walk(root):
        relative = Path(current).relative_to(root)
        directories.sort()
        for name in list(directories):
            path = Path(current) / name
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode):
                # os.walk does not descend into a linked directory; keep the link.
                files.append(name)
                continue
            os.mkdir(data / relative / name, 0o700)
            entries.append({"path": str(relative / name), "kind": "dir",
                            "mode": stat.S_IMODE(info.st_mode)})
        names = set(files)
        for name in sorted(files):
            path = Path(current) / name
            target = data / relative / name
            try:
                info = os.lstat(path)
                if stat.S_ISLNK(info.st_mode) and relative / name == Path("state/events.db"):
                    # An SSD-backed event store must restore independently
                    # of the live path, including its uncheckpointed WAL.
                    path = path.resolve()
                    if not path.is_file() or not is_database(path):
                        raise Problem("linked event store is missing or invalid")
                    info = path.stat()
                if stat.S_ISLNK(info.st_mode):
                    link = os.readlink(path)
                    os.symlink(link, target)
                    entries.append({"path": str(relative / name), "kind": "link",
                                    "target": link})
                    continue
                if not stat.S_ISREG(info.st_mode) or sidecar(name, names):
                    continue
                if relative / name in STATE_TABLES or is_database(path):
                    kind = "db"
                    size, sha = copy_database(path, target, relative / name)
                else:
                    kind = "file"
                    size, sha = copy_file(path, target)
            except FileNotFoundError:
                # Retention removed it while we walked; it was due to go.
                vanished += 1
                continue
            os.chmod(target, stat.S_IMODE(info.st_mode))
            entries.append({"path": str(relative / name), "kind": kind, "size": size,
                            "sha256": sha, "mode": stat.S_IMODE(info.st_mode)})
    for current, _, _ in os.walk(data):
        fsync_directory(current)
    write_json(destination / MANIFEST, {
        "format": FORMAT,
        "root": str(root),
        "root_mode": stat.S_IMODE(os.stat(root).st_mode),
        "created": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "entries": entries,
    })
    databases = sum(e["kind"] == "db" for e in entries)
    files = sum(e["kind"] == "file" for e in entries)
    print(f"backed up {root} to {destination}: {databases} databases, {files} other files"
          + (f" ({vanished} removed by retention while copying)" if vanished else ""),
          file=out)
    print("cameras.conf (camera URLs and credentials) is not included; "
          "keep a separate private copy", file=out)


def load(source):
    source = Path(source).absolute()
    try:
        with open(source / MANIFEST) as stream:
            manifest = json.load(stream)
    except FileNotFoundError:
        raise Problem(f"{source} has no {MANIFEST}; the backup is incomplete") from None
    except ValueError:
        raise Problem(f"{source / MANIFEST} is not valid JSON") from None
    if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
        raise Problem(f"{source / MANIFEST} is not a format {FORMAT} kilix-nvr backup")
    return source, manifest


def safe_relative(text):
    path = Path(text)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise Problem(f"backup manifest names an unsafe path {text!r}")
    return path


def verify(source, manifest):
    data = source / DATA
    listed = set()
    for entry in manifest["entries"]:
        relative = safe_relative(entry["path"])
        listed.add(relative)
        path = data / relative
        kind = entry["kind"]
        if kind == "dir":
            if not path.is_dir() or path.is_symlink():
                raise Problem(f"{relative} is missing from the backup")
        elif kind == "link":
            if not path.is_symlink() or os.readlink(path) != entry["target"]:
                raise Problem(f"{relative} does not match the backup manifest")
        elif kind in ("file", "db"):
            if path.is_symlink() or not path.is_file():
                raise Problem(f"{relative} is missing from the backup")
            if digest(path) != (entry["size"], entry["sha256"]):
                raise Problem(f"{relative} does not match the backup manifest")
            if kind == "db" or relative in STATE_TABLES:
                integrity(path, relative)
        else:
            raise Problem(f"backup manifest has an unknown entry kind {kind!r}")
    for current, directories, files in os.walk(data):
        for name in directories + files:
            relative = (Path(current) / name).relative_to(data)
            if relative not in listed:
                raise Problem(f"{relative} is in the backup but not in its manifest")


def restore(source, check=False, out=sys.stdout):
    source, manifest = load(source)
    root = home().absolute()
    original = Path(manifest["root"])
    if not check and root != original and root.resolve() != original:
        raise Problem(
            f"this backup is of {original}; event media rows hold absolute paths, so "
            f"restore it there (KILIX_NVR_HOME={original}), not to {root}")
    verify(source, manifest)
    if check:
        print(f"backup of {original} taken {manifest['created']} is complete and intact",
              file=out)
        return
    if root.is_symlink() or (root.exists() and (not root.is_dir() or any(root.iterdir()))):
        raise Problem(f"{root} already holds a recorder home; move it aside before restoring")
    root.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    staging = Path(tempfile.mkdtemp(prefix=f".{root.name}.restore-", dir=root.parent))
    try:
        data = source / DATA
        for entry in manifest["entries"]:
            relative = safe_relative(entry["path"])
            target = staging / relative
            if entry["kind"] == "dir":
                os.mkdir(target, 0o700)
            elif entry["kind"] == "link":
                os.symlink(entry["target"], target)
            else:
                if copy_file(data / relative, target) != (entry["size"], entry["sha256"]):
                    raise Problem(f"{relative} changed while it was restored")
                os.chmod(target, entry["mode"])
        for entry in reversed(manifest["entries"]):
            if entry["kind"] == "dir":
                os.chmod(staging / entry["path"], entry["mode"])
        for current, _, _ in os.walk(staging):
            fsync_directory(current)
        os.chmod(staging, manifest.get("root_mode", 0o700) & 0o700 or 0o700)
        if root.exists():
            root.rmdir()
        os.rename(staging, root)
        fsync_directory(root.parent)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    databases = sum(e["kind"] == "db" for e in manifest["entries"])
    print(f"restored {root} from the backup taken {manifest['created']} "
          f"({databases} databases); restore cameras.conf separately", file=out)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    command = os.environ.get("KILIX_NVR_COMMAND")
    if command not in ("backup", "restore"):
        # Run directly: python3 backup.py backup|restore ...
        if argv[:1] not in (["backup"], ["restore"]):
            print("usage: backup.py backup|restore ...", file=sys.stderr)
            return 2
        command, argv = argv[0], argv[1:]
    parser = argparse.ArgumentParser(prog=f"kilix-nvr {command}", description=__doc__.split("\n\n")[1 if command == "backup" else 2],
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    if command == "backup":
        parser.add_argument("destination", help="a new directory to create for the backup")
    else:
        parser.add_argument("--check", action="store_true",
                            help="verify the backup without restoring it")
        parser.add_argument("source", help="a directory made by kilix-nvr backup")
    args = parser.parse_args(argv)
    try:
        if command == "backup":
            backup(args.destination)
        else:
            restore(args.source, check=args.check)
    except (Problem, OSError, sqlite3.Error) as error:
        print(f"kilix-nvr {command}: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

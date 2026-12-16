#!/bin/sh
set -eu

command_path=${1:?kilix-nvr command required}
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT HUP INT TERM
export KILIX_NVR_HOME="$scratch/state"

expect_rejected_cap() {
    value=$1
    if "$command_path" prune --cap-mb "$value" >"$scratch/out" 2>"$scratch/err"; then
        printf 'accepted invalid --cap-mb value: %s\n' "$value" >&2
        exit 1
    fi
    grep -q -- '--cap-mb' "$scratch/err"
    if "$command_path" prune --dry-run --cap-mb "$value" \
        >"$scratch/out" 2>"$scratch/err"; then
        printf 'dry run accepted invalid --cap-mb value: %s\n' "$value" >&2
        exit 1
    fi
    grep -q -- '--cap-mb' "$scratch/err"
}

for invalid in 0 -1 +1 abc 1x 1.5 18446744073709551615 999999999999999999999999; do
    expect_rejected_cap "$invalid"
done

"$command_path" prune --dry-run --cap-mb 1 >"$scratch/dry"
grep -q '^would remove ' "$scratch/dry"
"$command_path" prune --cap-mb 1 >"$scratch/live"
grep -q '^removed ' "$scratch/live"

# Exercise the parsed limit through both store paths with real scratch media.
# The first prune calls above created the current schema for us.
media="$scratch/recording.bin"
dd if=/dev/zero of="$media" bs=1048576 count=2 status=none
python3 - "$scratch/state/state/events.db" "$media" <<'PY'
import sqlite3
import sys

database, media = sys.argv[1:]
connection = sqlite3.connect(database)
connection.execute(
    "INSERT INTO event (camera, started, ended) VALUES (?, ?, ?)",
    ("boundary-camera", 1, 2),
)
event = connection.execute("SELECT last_insert_rowid()").fetchone()[0]
connection.execute(
    "INSERT INTO media (event, kind, path, bytes) VALUES (?, ?, ?, ?)",
    (event, "clip", media, 2 * 1024 * 1024),
)
connection.commit()
connection.close()
PY
"$command_path" prune --dry-run --cap-mb 1 >"$scratch/dry-media"
grep -q '^would remove 1 event' "$scratch/dry-media"
test -f "$media"
"$command_path" prune --cap-mb 1 >"$scratch/live-media"
grep -q '^removed 1 event' "$scratch/live-media"
test ! -e "$media"

# floor(UINT64_MAX / 1 MiB) is the largest value whose conversion to bytes
# cannot wrap.  The next integer is covered by the hostile-value loop above.
"$command_path" prune --dry-run --cap-mb 17592186044415 \
    >"$scratch/boundary"
grep -q '^would remove ' "$scratch/boundary"

# Custom detectors: policy, refusals, findings and an empty sweep.
export KILIX_RTSP_HOME="$scratch/rtsp"
"$command_path" add porch >/dev/null 2>&1
"$command_path" detector add porch plates mode=motion labels=plate >"$scratch/det"
# New cameras have motion on, so a motion detector needs no note.
if grep -q 'motion=off' "$scratch/det"; then
    printf 'a motion note on a camera with motion on\n' >&2; exit 1
fi
"$command_path" set porch motion=off
"$command_path" detector set porch plates >"$scratch/det"
grep -q 'note: porch has motion=off' "$scratch/det"
if "$command_path" detector add porch plates >/dev/null 2>&1; then
    printf 'a duplicate detector was accepted\n' >&2; exit 1
fi
if "$command_path" detector add porch plates2 mode=always >/dev/null 2>&1; then
    printf 'an unknown mode was accepted\n' >&2; exit 1
fi
if "$command_path" detector add nowhere plates >/dev/null 2>&1; then
    printf 'a detector on an unknown camera was accepted\n' >&2; exit 1
fi
"$command_path" detector set porch plates mode=sweep interval=5 >/dev/null
test "$("$command_path" detector list porch --tsv)" = \
    "$(printf 'porch\tplates\tsweep\t0.50\t5\tplate\t30')"
"$command_path" findings | grep -q '^no findings'
# Verdicts need a real finding id; refusals say why.
if "$command_path" verdict 7 agree 2>"$scratch/verdict.err"; then exit 1; fi
grep -q "no finding has that id" "$scratch/verdict.err"
if "$command_path" verdict seven agree 2>/dev/null; then exit 1; fi
if "$command_path" verdict 7 maybe 2>/dev/null; then exit 1; fi
"$command_path" retrain plates | grep -q '^asked for plates'
if "$command_path" retrain 2>/dev/null; then exit 1; fi
# A box drawn by hand: the frame is kept and the finding is confirmed.
python3 -c 'import sys,zlib,struct
def chunk(k,b): return struct.pack(">I",len(b))+k+b+struct.pack(">I",zlib.crc32(k+b))
raw=b"".join(b"\0"+b"\0\0\0"*32 for _ in range(18))
sys.stdout.buffer.write(b"\x89PNG\r\n\x1a\n"+chunk(b"IHDR",struct.pack(">IIBBBBB",32,18,8,2,0,0,0))+chunk(b"IDAT",zlib.compress(raw))+chunk(b"IEND",b""))' > "$scratch/drawn.png"
"$command_path" label porch plates plate 4,2,10,8 --frame 32x18 --at 1700000000 \
    < "$scratch/drawn.png" | grep -q 'drawn by hand'
cmp -s "$scratch/drawn.png" "$KILIX_NVR_HOME/labels/porch-1700000000.png"
"$command_path" findings --tsv | grep -q 'plate'
if "$command_path" label porch plates plate 30,2,10,8 --frame 32x18 < "$scratch/drawn.png" 2>/dev/null; then exit 1; fi
# A fractional --at is accepted; a second already labelled is not
# overwritten, the new label takes the next free second and says so.
"$command_path" label porch plates plate 4,2,10,8 --frame 32x18 --at 1700000000.6 \
    < "$scratch/drawn.png" 2>"$scratch/label.err" | grep -q 'drawn by hand'
grep -q 'this one is at 1700000001' "$scratch/label.err"
test -f "$KILIX_NVR_HOME/labels/porch-1700000001.png"
if "$command_path" label porch plates plate 4,2,10,8 --frame 32x18 --at soon \
    < "$scratch/drawn.png" 2>"$scratch/label.err"; then exit 1; fi
grep -q -- '--at takes a Unix time' "$scratch/label.err"
if echo nope | "$command_path" label porch plates plate 4,2,10,8 --frame 32x18 2>/dev/null; then exit 1; fi
if "$command_path" label nobody plates plate 4,2,10,8 --frame 32x18 < "$scratch/drawn.png" 2>/dev/null; then exit 1; fi
"$command_path" sweep --budget 5 | grep -q '^swept 0 segments'
"$command_path" remove porch
test -z "$("$command_path" detector list --tsv)"

(
    export HOME="$scratch/home" XDG_CONFIG_HOME="$scratch/units"
    export KILIX_NVR_HOME="$scratch/help-state"
    mkdir -p "$HOME" "$scratch/bin"
    printf '%s\n' '#!/bin/sh' 'touch "$HOME/service-called"' > "$scratch/bin/systemctl"
    chmod +x "$scratch/bin/systemctl"
    export PATH="$scratch/bin:$PATH"
    for action in install remove; do
        "$command_path" service "$action" --help > "$scratch/help"
        grep -q 'service' "$scratch/help"
        test ! -e "$HOME/service-called"
        test ! -e "$KILIX_NVR_HOME"
    done
)

# Exercise the documented SQLite backup and restore in a fresh home.
python3 - "$KILIX_NVR_HOME" "$scratch/restored" <<'PYTEST'
from contextlib import closing
from pathlib import Path
import sqlite3, sys, shutil
root, restored = map(Path, sys.argv[1:])
assert 'sqlite3.Connection.backup' in Path('docs/configuration.md').read_text()
(restored / 'state').mkdir(parents=True)
db = 'state/events.db'
with closing(sqlite3.connect(root / db)) as source, closing(sqlite3.connect(restored / db)) as target:
    event = source.execute("INSERT INTO event(camera,started) VALUES('cam1',100)").lastrowid
    source.execute("INSERT INTO detection(event,at,label,score,x,y,w,h) VALUES(?,100,'person',1,1,2,3,4)",(event,))
    source.execute("INSERT INTO object(event,track,camera,label,first_seen,last_seen) VALUES(?,1,'cam1','person',100,101)",(event,))
    finding = source.execute("INSERT INTO finding(camera,detector,at,label) VALUES('cam1','fixture',100,'person')").lastrowid
    source.execute("INSERT INTO verdict(finding,verdict,at) VALUES(?,'agree',101)",(finding,))
    source.commit()
    source.backup(target)
    for table in ('event', 'detection', 'object', 'finding', 'verdict'):
        query = 'SELECT * FROM ' + table + ' ORDER BY rowid'
        assert list(source.execute(query)) == list(target.execute(query))
shutil.copytree(root / 'labels', restored / 'labels')
assert list((restored / 'labels').glob('*.png'))
PYTEST

python3 - "$KILIX_NVR_HOME/state/events.db" <<'PYTEST'
from contextlib import closing
import sqlite3, sys
with closing(sqlite3.connect(sys.argv[1])) as db, db:
    db.execute("INSERT INTO event(id,camera,started) VALUES(80001,'cam1',1)")
PYTEST
"$command_path" objects 80001 | grep -q 'tracked nothing'
if "$command_path" objects 80002 2>"$scratch/err"; then exit 1; fi
grep -q 'no event 80002' "$scratch/err"

printf "test footage" > "$scratch/fixture.mkv"
printf "later" > "$scratch/second.mkv"
python3 - "$KILIX_NVR_HOME/state/events.db" "$scratch/fixture.mkv" "$scratch/second.mkv" <<'PYTEST'
from contextlib import closing
import sqlite3,sys
with closing(sqlite3.connect(sys.argv[1])) as db, db:
    db.execute("INSERT INTO event(id,camera,started) VALUES(2026,'cam1',2000000000)")
    db.execute("INSERT INTO media(event,kind,path) VALUES(2026,'clip',?)",(sys.argv[2],))
    db.execute("INSERT INTO event(id,camera,started) VALUES(2027,'cam1',2000000040)")
    db.executemany("INSERT INTO media(event,kind,path) VALUES(2027,'partial',?)",
                   [(sys.argv[2],), (sys.argv[3],)])
PYTEST
if "$command_path" play 2026-12-01 >"$scratch/out" 2>"$scratch/err"; then exit 1; fi
grep -q 'event ID' "$scratch/err"
"$command_path" play 2026 | grep -Fxq "$scratch/fixture.mkv"
"$command_path" play 2027 2>"$scratch/err" | grep -Fxq "$scratch/fixture.mkv"
grep -q 'partial clip' "$scratch/err"

python3 - "$command_path" "$KILIX_NVR_HOME/state/events.db" <<'PYTEST'
from contextlib import closing
import sqlite3, subprocess, sys
with closing(sqlite3.connect(sys.argv[2])) as db, db:
    db.executemany("INSERT INTO event(id,camera,started) VALUES(?,'page-cam1',10)", [(i,) for i in range(90000,90201)])
args = [sys.argv[1], 'events', '--camera','page-cam1']
first = subprocess.check_output(args,text=True).splitlines()
cursor = first[-1].split('--before ')[1]
second = subprocess.check_output(args + ['--before',cursor],text=True).splitlines()
ids = [int(row.split()[0]) for row in first[1:-1] + second[1:]]
assert ids == list(range(90200,89999,-1))
PYTEST

# Review state: alerts and detections are new until someone marks them.
python3 - "$command_path" "$KILIX_NVR_HOME/state/events.db" <<'PYTEST'
from contextlib import closing
import sqlite3, subprocess, sys
exe, path = sys.argv[1:]
with closing(sqlite3.connect(path)) as db, db:
    db.executemany("INSERT INTO event(id,camera,started,severity) VALUES(?,?,?,?)",
                   [(70001,'rev-cam1',50,'alert'),(70002,'rev-cam1',51,'detection'),
                    (70003,'rev-cam2',52,'detection')])
    finding = db.execute("INSERT INTO finding(camera,detector,at,label) "
                         "VALUES('rev-cam1','fixture',53,'cat')").lastrowid
def ids(*args):
    out = subprocess.check_output([exe, 'events', *args], text=True).splitlines()
    return [int(row.split()[0]) for row in out[1:] if row[:1].isdigit() and 70000 < int(row.split()[0]) < 70010]
def run(*args, ok=True):
    proc = subprocess.run([exe, *args], capture_output=True, text=True)
    assert (proc.returncode == 0) == ok, (args, proc.stdout, proc.stderr)
    return proc.stdout + proc.stderr
assert ids('--unreviewed') == [70003, 70002, 70001]
header = subprocess.check_output([exe, 'events', '--camera', 'rev-cam1'], text=True).splitlines()
assert 'REVIEWED' in header[0] and all(' new ' in row for row in header[1:])
assert 'marked 2 reviewed' in run('reviewed', '70001', '70003')
assert ids('--reviewed') == [70003, 70001]
assert ids('--unreviewed', '--severity', 'detection') == [70002]
assert 'marked 1 unreviewed' in run('reviewed', '--clear', '70003')
assert 'no event 79999' in run('reviewed', '79999', ok=False)
run('reviewed', ok=False)
run('reviewed', 'x', ok=False)
assert 'marked 1 reviewed' in run('reviewed', '--all', '--camera', 'rev-cam2', '--severity', 'detection')
assert ids('--unreviewed') == [70002]
run('reviewed', '--finding', str(finding))
with closing(sqlite3.connect(path)) as db, db:
    assert db.execute("SELECT reviewed>0 FROM finding WHERE id=?", (finding,)).fetchone()[0]
    db.execute("DELETE FROM event WHERE id BETWEEN 70001 AND 70003")
PYTEST

python3 - "$command_path" <<'PYTEST'
import re, subprocess, sys
from pathlib import Path
doc = Path('README.md').read_text().split('## What you configure')[1].split('## ')[0]
rows = [s.split('|')[1].strip() for s in doc.splitlines() if s.startswith('|')]
assert not {'container','pre-roll','decode size'} & set(rows)
subprocess.run([sys.argv[1],"add","cam1"],check=True)
examples = {'motion detection':'motion=on','object detection':'detect=on-view',
            'object classes':'objects=person','audio record':'audio=on',
            'audio detection':'sound_events=on','zone map':'zones=/tmp/zones.png','retain days':'retain_days=7',
            'retain mode':'retain_mode=motion',
            'sound labels and thresholds':'sound_thresholds=dog:0.6'}
assert set(rows[2:]) == set(examples) | {'record'}
for label in examples:
    subprocess.run([sys.argv[1],'set','cam1',examples[label]], check=True)
for mode in re.findall(r'`([a-z]+)`',next(s for s in doc.splitlines() if s.startswith('| record |')).split('|')[2]):
    subprocess.run([sys.argv[1],'set','cam1','record='+mode],check=True)
PYTEST

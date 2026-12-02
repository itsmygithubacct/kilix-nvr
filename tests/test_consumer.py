"""C raw scores and policy agree with the provider's Python policy."""
from pathlib import Path
import struct
import subprocess
import sys

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / 'third_party/kilix-sound-detect/tools'))
from kilix_sound_common import CLASSES, thresholds

# The binary under test and the directory whose build/ holds its fixtures;
# both come from the selected build so a stale default build is never used.
binary = Path(sys.argv[1]) if len(sys.argv) > 1 else root/'build/test-consumer'
work = Path(sys.argv[2]) if len(sys.argv) > 2 else root
subprocess.run([sys.executable, '-B', str(root/'tests/fixture_providers.py'), 'prepare'], cwd=work, check=True)
result = subprocess.run([str(binary)], cwd=work, capture_output=True, text=True)
print(result.stdout, end='')
print(result.stderr, file=sys.stderr, end='')
assert result.returncode == 0
expected = thresholds(work/'build/thresholds.txt', .6)
rows = [line.split() for line in result.stdout.splitlines() if line.startswith('policy ')]
assert [row[1] for row in rows] == CLASSES
for _, name, raw, policy in rows:
    assert float(raw) == .5
    assert struct.pack('<f', float(policy)) == struct.pack('<f', expected[name])
print('ok C/Python float32 policy and raw-score agreement')

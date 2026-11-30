"""A stand-in for kilix-yolox-detect --image: one box of class 0, and a
second of class 1 when the model's labels name two classes."""
import json
from pathlib import Path
import sys

args = sys.argv[2:]   # argv[1] is the real runtime's path, ignored
model = Path(args[args.index("--model") + 1])
classes = (model / "labels.txt").read_text().split()
rows = [[0, 0.9, 10, 10, 40, 30]]
if len(classes) > 1:
    rows.append([1, 0.4, 60, 20, 30, 30])
print(json.dumps(rows))

"""A stand-in for kilix-train-yolox that keeps its contract and nothing else.

FAKE_TRAINER_FAIL=train|evaluate|export makes that step exit 3.
"""
import json
import os
from pathlib import Path
import sys

command, first, second = sys.argv[1:4]
if os.environ.get("FAKE_TRAINER_FAIL") == command:
    print("progress 0.5 halfway, then trouble", flush=True)
    sys.exit(3)
if command == "train":
    dataset, model = Path(first), Path(second)
    classes = (dataset / "labels.txt").read_text().split()
    epochs = int(sys.argv[sys.argv.index("--epochs") + 1])
    for e in range(1, epochs + 1):
        print(f"progress {e / epochs:.3f} epoch {e}/{epochs}", flush=True)
    (model / "checkpoint.pth").write_bytes(b"weights " + dataset.name.encode()
                                           + (b" base" if "--base" in sys.argv else b""))
    (model / "labels.txt").write_text("\n".join(classes) + "\n")
elif command == "evaluate":
    model, dataset = Path(first), Path(second)
    classes = (dataset / "labels.txt").read_text().split()
    (model / "evaluation.json").write_text(json.dumps({
        "AP50": 0.5, "AP50_95": 0.3,
        "per_class": {c: {"AP50": 0.5, "AP50_95": 0.3} for c in classes},
        "operating_points": {"0.3": {c: {"recall": 0.75} for c in classes}}}))
elif command == "export":
    model, dataset = Path(first), Path(second)
    (model / "model.onnx").write_bytes(b"onnx " + (model / "checkpoint.pth").read_bytes())
    (model / "manifest.json").write_text(json.dumps({
        "dataset": json.loads((dataset / "audit.json").read_text())["version"],
        "input_shape": [1, 3, 384, 640]}))
print("progress 1 done", flush=True)

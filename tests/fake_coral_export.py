"""A stand-in for kilix-coral-export: MODEL_DIR DATASET_DIR -> the files it
writes, or exit 4 when FAKE_CORAL_FAIL is set (after leaving a half-built
file, which the caller must clear)."""
import json
import os
from pathlib import Path
import sys

model, dataset = Path(sys.argv[1]), Path(sys.argv[2])
assert (model / "model.onnx").is_file() and (dataset / "manifest.jsonl").is_file()
(model / "model_int8.tflite").write_bytes(b"int8")
if os.environ.get("FAKE_CORAL_FAIL"):
    print("kilix-coral-export: edgetpu_compiler failed")
    sys.exit(4)
(model / "model_edgetpu.tflite").write_bytes(b"edgetpu")
(model / "coral.json").write_text(json.dumps({"usable": True, "dataset": dataset.name}))
print("progress 1.0 done")

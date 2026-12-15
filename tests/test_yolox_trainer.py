"""Offline checks for the bundled trainer."""
import importlib.machinery
import importlib.util
import io
import json
import sys
from contextlib import ExitStack, nullcontext
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    loader = importlib.machinery.SourceFileLoader(name, str(ROOT / "tools" / name))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class TrainerTests(unittest.TestCase):
    def test_relative_training_paths_reach_upstream(self):
        trainer = load("kilix-train-yolox")
        with tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
            root = Path(folder)
            (root/"dataset").mkdir()
            (root/"dataset/labels.txt").write_text("parcel\n")
            (root/"base.pth").touch()
            tools = root/"upstream/tools"
            tools.mkdir(parents=True)
            (tools/"train.py").write_text("""from pathlib import Path
import sys
assert Path(sys.argv[sys.argv.index('-f')+1]).is_file()
assert Path(sys.argv[sys.argv.index('-c')+1]).is_file()
out = Path('runs/train')
out.mkdir(parents=True)
(out/'best_ckpt.pth').write_bytes(b'trained')
""")
            stack.callback(os.chdir, Path.cwd())
            os.chdir(root)
            stack.enter_context(patch.dict(os.environ, {"KILIX_YOLOX_SRC":"upstream"}))
            stack.enter_context(patch.object(sys,"path", sys.path.copy()))
            stack.enter_context(patch.dict(sys.modules, {"torch": SimpleNamespace(
                cuda=SimpleNamespace(is_available=lambda:False))}))
            args = SimpleNamespace(dataset="dataset", model="model", base="base.pth",
                                   arch="tiny", size=(32,32), epochs=2, batch=1)
            launch = trainer.subprocess.Popen
            children = []
            def record_child(*argv, **options):
                child = launch(*argv, **options)
                children.append(child)
                return child
            with patch.object(trainer.subprocess, "Popen", record_child):
                trainer.train(args)
            self.assertTrue(children[-1].stdout.closed)
            self.assertEqual((root/"model/checkpoint.pth").read_bytes(), b"trained")

    def test_evaluation_maps_model_channels_to_validation_categories(self):
        import numpy as np
        from PIL import Image
        trainer = load("kilix-train-yolox")
        with tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
            root = Path(folder)
            model = root/"model"
            model.mkdir()
            (model/"labels.txt").write_text("parcel\nanimal\n")
            (model/"checkpoint.pth").touch()
            (root/"labels.txt").write_text("animal\nparcel\n")
            (root/"images").mkdir()
            Image.new("RGB", (8,8)).save(root/"images/one.png")
            (root/"annotations").mkdir()
            truth = {"images":[{"id":1,"file_name":"one.png"}],
                     "categories":[{"id":3,"name":"animal"},{"id":9,"name":"parcel"}],
                     "annotations":[{"image_id":1,"category_id":9,"bbox":[1,1,3,3]}]}
            (root/"annotations/instances_val.json").write_text(json.dumps(truth))
            prediction = Mock()
            prediction.cpu.return_value.numpy.return_value = np.array([[1,1,4,4,1,1,0]])
            coco = Mock()
            evaluation = Mock(stats=[1.,1.], eval={"precision":np.ones((1,1,2,1,1))})
            modules = {"torch":SimpleNamespace(cuda=SimpleNamespace(is_available=lambda:False),
                                               inference_mode=nullcontext, from_numpy=Mock()),
                       "yolox.data.data_augment":SimpleNamespace(preproc=lambda im,size:(im,1)),
                       "yolox.utils":SimpleNamespace(postprocess=Mock(return_value=[prediction])),
                       "pycocotools.coco":SimpleNamespace(COCO=Mock(return_value=coco)),
                       "pycocotools.cocoeval":SimpleNamespace(COCOeval=Mock(return_value=evaluation))}
            stack.enter_context(patch.dict(sys.modules, modules))
            build = stack.enter_context(patch.object(trainer,"load", return_value=Mock()))
            trainer.evaluate(SimpleNamespace(model=model,dataset=root))
            self.assertEqual(build.call_args.args[1], ["parcel","animal"])
            self.assertEqual(coco.loadRes.call_args.args[0][0]["category_id"], 9)
            report = json.loads((model/"evaluation.json").read_text())
            self.assertEqual(report["operating_points"]["0.5"]["parcel"]["tp"], 1)
            self.assertEqual(report["boxes"]["parcel"], 1)

    def test_failed_graph_validation_preserves_the_export_picker(self):
        trainer = load("kilix-train-yolox")
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            model = root / "models/m001"
            model.mkdir(parents=True)
            (root / "labels.txt").write_text("parcel\n")
            args = SimpleNamespace(dataset=root, model=model)
            class Module:
                def eval(self):
                    return self
            def write_graph(heads, tensor, path, **kwargs):
                Path(path).write_bytes(b"rejected")
            torch = SimpleNamespace(nn=SimpleNamespace(Module=Module), inference_mode=nullcontext,
                                    full=Mock(), onnx=SimpleNamespace(export=write_graph))
            onnx = SimpleNamespace(load=Mock(), checker=SimpleNamespace(
                check_model=Mock(side_effect=ValueError("rejected graph"))))
            modules = {"torch":torch, "onnx":onnx, "onnxruntime":Mock(),
                       "yolox.data.data_augment":SimpleNamespace(preproc=Mock())}
            with patch.dict(sys.modules, modules), patch.object(trainer, "load", return_value=Mock()), \
                 patch.object(sys, "path", [str(ROOT/"display"), *sys.path]):
                import training
                project = SimpleNamespace(root=root, model_dir=lambda version:model)
                for previous in (False, True):
                    if previous:
                        (model/"model.onnx").write_bytes(b"accepted")
                        (model/"manifest.json").write_text(json.dumps({"onnx_sha256":trainer.sha256(model/"model.onnx")}))
                    with self.assertRaisesRegex(ValueError, "rejected graph"):
                        trainer.export(args)
                    self.assertEqual(training.Project.models(project)[0]["onnx"], previous)
                    if previous:
                        self.assertEqual((model/"model.onnx").read_bytes(), b"accepted")

                (model / "model.onnx").write_bytes(b"partial replacement")
                self.assertFalse(training.Project.models(project)[0]["onnx"])
                with self.assertRaisesRegex(training.Problem, "Export the model"):
                    training.Project.select(project, "m001", "fixture")
                with self.assertRaisesRegex(training.Problem, "Export the model"):
                    training.Project.install(project, "m001", "fixture", {}, {"recorder_python":"python3"})

    def test_coral_export_requires_measured_validation(self):
        coral = load("kilix-coral-export")
        with tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
            model = Path(folder)
            (model/"manifest.json").write_text(json.dumps({"input_shape":[1,3,32,32]}))
            (model/"model.onnx").touch()
            (model/"annotations").mkdir()
            (model/"annotations/instances_val.json").write_text('{"images": [], "annotations": []}')
            def converted(argv, **kwargs):
                directory = Path(argv[argv.index("-o")+1])
                directory.mkdir()
                (directory/"model_full_integer_quant.tflite").touch()
                return SimpleNamespace(returncode=0)
            for name, value in {
                "find_compiler":Mock(return_value="compiler"), "detector_module":Mock(return_value=Mock()),
                "rewrite":Mock(return_value=True), "parity":Mock(return_value=0.0),
                "calibration":Mock(return_value=[1]), "untranspose":lambda src,dst:dst.touch(),
                "compile_tpu":lambda compiler,path,target:(path, {"subgraphs":1,"cpu_operations":[]}),
                "Int8Runner":Mock(), "subprocess":SimpleNamespace(run=converted),
            }.items():
                stack.enter_context(patch.object(coral, name, value))
            stack.enter_context(patch.dict(sys.modules, {"pycocotools.coco":SimpleNamespace(COCO=Mock()),
                                        "pycocotools.cocoeval":SimpleNamespace(COCOeval=Mock())}))
            stack.enter_context(patch.object(sys, "argv", ["export", folder, folder]))
            coral.main()
            report = json.loads((model/"coral.json").read_text())
            self.assertIsNone(report["ap50"]["int8"])
            self.assertFalse(report["usable"])

    def test_mismatching_release_weights_never_start_training(self):
        trainer = load("kilix-train-yolox")
        for cached in (True, False):
            with self.subTest(cached=cached), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                cache = root / ".cache/kilix-nvr-train"
                cache.mkdir(parents=True)
                path = cache / "yolox_tiny.pth"
                if cached:
                    path.write_bytes(b"incomplete")
                data = root / "data"
                data.mkdir()
                (data / "labels.txt").write_text("parcel\n")
                args = SimpleNamespace(dataset=data, model=root/"model", base=None, arch="tiny",
                                       size=(32,32), epochs=2, batch=1)
                with patch.dict(os.environ, {"HOME":folder}, clear=True), \
                     patch.object(trainer.urllib.request, "urlopen", return_value=io.BytesIO(b"incomplete")), \
                     patch.object(trainer.subprocess, "Popen") as launch:
                    with self.assertRaisesRegex(SystemExit, "SHA-256"):
                        trainer.train(args)
                    launch.assert_not_called()
                if not cached:
                    self.assertEqual(list(cache.iterdir()), [])


if __name__ == "__main__":
    unittest.main()

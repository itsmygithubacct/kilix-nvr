"""Exercise installed-style management commands using isolated recorder state."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

binary = Path(sys.argv[1]).resolve()
with tempfile.TemporaryDirectory() as temp:
    root = Path(temp)
    env = dict(os.environ, KILIX_RTSP_HOME=str(root / "rtsp"), KILIX_NVR_HOME=str(root / "nvr"))

    def camera(*args, data="", ok=True):
        p = subprocess.run([binary, "camera", *args], input=data, text=True,
                           capture_output=True, env=env)
        assert (p.returncode == 0) == ok, (args, p.stderr)
        assert "sample-password" not in p.stdout + p.stderr
        return p.stdout

    camera("add", "front", "--stdin", data="rtsp://user:sample-password@example.invalid/main\n")
    assert json.loads(camera("list", "--json"))["front"]["policy"]["strict_decode"] == "off"
    assert json.loads(camera("list", "--json"))["front"]["policy"]["car_repeat_seconds"] == "0"
    camera("configure", "front", "record=clips", "motion=on", "retain_days=7",
           "strict_decode=on", "car_repeat_seconds=300")
    inventory = json.loads(camera("list", "--json"))
    assert inventory["front"]["policy"]["motion"] == "on"
    assert inventory["front"]["policy"]["strict_decode"] == "on"
    assert inventory["front"]["policy"]["car_repeat_seconds"] == "300"
    config = root / "rtsp/config/cameras.conf"
    assert config.stat().st_mode & 0o077 == 0
    previous = config.read_bytes()
    camera("streams", "front", "--stdin", data="invalid-sample-password", ok=False)
    camera("remove", "front", ok=False)
    assert config.read_bytes() == previous
    camera("add", "side", "--stdin", data="rtsp://example.invalid/video")
    with config.open("a") as f:
        f.write('\n[group "both"]\ncameras = front,side\n')
    camera("remove", "front", "--yes")
    assert "front" not in config.read_text()
    assert '[group "both"]' in config.read_text()
    assert list(json.loads(camera("list", "--json"))) == ["side"]

    # Editing a camera's URLs keeps how its certificate is checked.
    camera("add", "secure", "--stdin", data="rtsps://example.invalid/a\n")
    pin = "sha256:" + ":".join(["AB"] * 32)
    with config.open("a") as f:
        f.write(f"tls_pin = {pin}\n")
    camera("streams", "secure", "--stdin", data="rtsps://example.invalid/b\n")
    section = config.read_text().split('[camera "secure"]', 1)[1]
    assert "main = rtsps://example.invalid/b" in section, section
    assert f"tls_pin = {pin}" in section, section
    camera("remove", "secure", "--yes")
    assert "tls_pin" not in config.read_text()

    # Custom detectors through the manager, as both front ends drive it.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "display"))
    os.environ.update(env, KILIX_NVR_EXECUTABLE=str(binary))
    from camera_config import Manager, Problem
    import manage_ui

    class Scripted:
        def __init__(self, *answers):
            self.answers, self.notices, self.prompts = list(answers), [], []

        def entry(self, title, prompt, secret=False, initial=""):
            self.prompts.append(prompt)
            return self.answers.pop(0)

        def confirm(self, title, message):
            pass

        def notice(self, title, message):
            self.notices.append(message)

    # Older recorders end the settings row after strict_decode.
    old = Manager()
    previous_row = "side" + "\t0" * 17 + "\ton"
    old.native = lambda *args: previous_row
    assert old.policies()["side"]["strict_decode"] == "on"
    assert old.policies()["side"]["car_repeat_seconds"] == "0"

    mgr = Manager()
    assert "Detectors" in manage_ui.actions(mgr.list()["side"])
    assert mgr.detectors("side") == []
    ui = Scripted("add plates mode=sweep labels=plate")
    manage_ui.camera_action(mgr, ui, "Detectors", "side", mgr.list())
    assert "keeps no full video" not in ui.notices[0]  # side records continuously
    assert mgr.detectors("side")[0]["mode"] == "sweep"
    ui = Scripted("set plates mode=live")
    manage_ui.edit_detectors(mgr, ui, "side")
    assert "plates: sweep" in ui.prompts[0]
    assert mgr.detectors("side")[0]["mode"] == "live"
    for bad in ("add plates mode=always", "frobnicate plates", "add Bad/Name"):
        try:
            manage_ui.edit_detectors(mgr, Scripted(bad), "side")
        except Problem:
            pass
        else:
            raise AssertionError(bad)
    manage_ui.edit_detectors(mgr, Scripted("remove plates"), "side")
    assert mgr.detectors("side") == []
    manage_ui.edit_detectors(mgr, Scripted(""), "side")

    # The wall's motion toggle, through the same manager action.
    manage_ui.camera_action(mgr, Scripted(), "Disable motion", "side", mgr.list())
    assert mgr.list()["side"]["policy"]["motion"] == "off"
    manage_ui.camera_action(mgr, Scripted(), "Enable motion", "side", mgr.list())
    assert mgr.list()["side"]["policy"]["motion"] == "on"
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "display"))
    import archive
    archive.ROOT = root / "nvr"
    assert archive.read_archive("policies")["side"] == {"motion": True}

    # Right-click use/stop of an installed detector.
    tools = root / "bin"
    tools.mkdir()
    (tools / "kilix-detect-dogs").write_text("#!/bin/sh\n")
    (tools / "kilix-detect-dogs").chmod(0o755)
    os.environ["PATH"] = str(tools) + os.pathsep + os.environ["PATH"]
    os.environ["KILIX_DETECTOR_PLATES"] = "true"
    manage_ui.camera_action(mgr, Scripted(), "Use detector dogs", "side", mgr.list())
    assert [(d["name"], d["mode"]) for d in mgr.detectors("side")] == [("dogs", "motion")]
    found = archive.read_archive("detectors")
    assert {"dogs", "plates"} <= set(found["available"])
    assert found["attached"] == {"side": ["dogs"]}
    manage_ui.camera_action(mgr, Scripted(), "Stop detector dogs", "side", mgr.list())
    assert mgr.detectors("side") == []
    import manage
    assert manage.menu_action("Use detector dogs") == "Use detector dogs"
    for bad in ("Use detector ../x", "Frobnicate"):
        try:
            manage.menu_action(bad)
        except Exception:
            pass
        else:
            raise AssertionError(bad)

    # An open manager window comes forward when the wall asks again
    # (SIGUSR1) rather than being ended by the signal.
    if os.environ.get("DISPLAY"):
        import signal
        import time
        gui = subprocess.Popen([binary, "camera", "gui"], env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            time.sleep(3)
            assert gui.poll() is None, gui.stderr.read()
            gui.send_signal(signal.SIGUSR1)
            time.sleep(1)
            assert gui.poll() is None, "the manager ended on SIGUSR1"
        finally:
            gui.terminate()
            gui.wait(timeout=10)

    # An action from the camera wall gets the wall's terminal for its
    # dialogs, even on a desktop: a window would open behind the wall.
    sys.path.insert(0, str(binary.parent / "display"))
    import manage_ui
    from unittest.mock import patch
    with patch.dict(os.environ, {"DISPLAY": ":0"}), patch.object(sys.stdin, "isatty", return_value=True):
        assert isinstance(manage_ui.action_ui(None, "front"), manage_ui.Terminal)
    with patch.dict(os.environ, {}, clear=True), patch.object(sys.stdin, "isatty", return_value=False):
        assert isinstance(manage_ui.action_ui(None, "front"), manage_ui.Terminal)

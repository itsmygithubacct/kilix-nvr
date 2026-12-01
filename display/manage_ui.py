"""Interactive front ends for the recorder's camera manager."""

import os
from pathlib import Path
import tempfile
import shutil
import signal
import socket
import subprocess
import sys

from camera_config import DAY_FIELDS, FIELDS, Problem


class Cancel(Exception):
    pass


def camera_label(row):
    policy = row["policy"]
    if not policy:
        return "Stream only · add to recorder"
    if not row["stream"]:
        return "Missing stream"
    return f"{policy['record']} · motion {policy['motion']} · " + (
        policy["retain_days"] + " days"
        if policy["retain_days"] != "0"
        else "unlimited retention"
    ) + (
        f" · snapshots {policy['snapshot_days']}d"
        if policy.get("snapshot_days", "0") != "0"
        else ""
    ) + (
        f" · full video {policy['video_days']}d"
        if policy.get("video_days", "0") != "0"
        else ""
    )


class Terminal:
    def dialog(self, title, parts):
        r, w = os.pipe()
        try:
            proc = subprocess.run(
                [
                    "whiptail",
                    "--backtitle",
                    "Kilix NVR · " + socket.gethostname(),
                    "--title",
                    title,
                    "--output-fd",
                    str(w),
                    *parts,
                ],
                pass_fds=(w,),
            )
        finally:
            os.close(w)
        with os.fdopen(r) as output:
            value = output.read()
        if proc.returncode in (1, 255):
            raise Cancel
        if proc.returncode:
            raise Problem("Terminal dialog failed.")
        return value

    def choose(self, title, description, options):
        height, width = (
            shutil.get_terminal_size().lines,
            shutil.get_terminal_size().columns,
        )
        if height < 15 or width < 45:
            raise Problem("Enlarge the terminal to at least 45 columns and 15 rows.")
        return self.dialog(
            title,
            [
                "--menu",
                description,
                str(min(28, height - 1)),
                str(min(88, width - 2)),
                str(min(18, height - 10)),
                *(v for pair in options for v in pair),
            ],
        )

    def entry(self, title, prompt, secret=False, initial=""):
        return self.dialog(
            title,
            ["--passwordbox" if secret else "--inputbox", prompt, "10", "58", initial],
        )

    def confirm(self, title, message):
        self.dialog(title, ["--defaultno", "--yesno", message, "10", "64"])

    def notice(self, title, message):
        self.dialog(title, ["--msgbox", message, "11", "64"])

    def settings(self, name, current):
        values = current.copy()
        while True:
            key = self.choose(
                name,
                "Choose a setting, then Save.",
                [(k, f"{title}: {values[k]}") for k, (title, _) in FIELDS.items()]
                + [("Save", "Save changed settings")],
            )
            if key == "Save":
                return [f"{k}={v}" for k, v in values.items() if current[k] != v]
            title, choices = FIELDS[key]
            if choices:
                values[key] = self.choose(
                    title,
                    "Choose a value.",
                    [(v, "Current" if values[key] == v else "") for v in choices],
                )
            else:
                values[key] = self.entry(name, title, initial=values[key])

    def camera_menu(self, mgr, name):
        while True:
            rows = mgr.list()
            if name not in rows:
                self.notice(name, "This camera is not managed by this Kilix recorder.")
                return
            options = actions(rows[name])
            if rows[name]["policy"]:
                options = ["Paint motion mask", *options, "List zones", "Add zone",
                           "Paint zones", "Remove zone", "Apply changes"]
            try:
                action = self.choose(name, "Choose a camera option. Esc returns to the wall.",
                                     [(label, "") for label in options])
            except Cancel:
                return
            try:
                camera_action(mgr, self, action, name, rows)
                if action == "Remove":
                    return
            except Cancel:
                continue
            except (Problem, OSError, subprocess.SubprocessError) as exc:
                self.notice(name, str(exc))

    def run(self, mgr, name=None):
        if not shutil.which("whiptail"):
            raise Problem("Install whiptail or use the camera CLI.")
        if name:
            return self.camera_menu(mgr, name)
        while True:
            rows = mgr.list()
            try:
                item = self.choose(
                    "Cameras",
                    "Choose a camera or action.",
                    [
                        ("+ Add", "Register a camera"),
                        ("✓ Apply", "Reload the active recorder"),
                    ]
                    + [(name, camera_label(row)) for name, row in rows.items()],
                )
            except Cancel:
                return
            try:
                if item in ("+ Add", "✓ Apply"):
                    action = "Add" if item == "+ Add" else "Apply"
                    perform(mgr, self, action, None, rows)
                else:
                    action = self.choose(
                        item, "Camera actions.", [(a, "") for a in actions(rows[item])]
                    )
                    perform(mgr, self, action, item, rows)
            except Cancel:
                continue
            except (Problem, OSError, subprocess.SubprocessError) as exc:
                self.notice("Camera manager", str(exc))


def camera_action(mgr, ui, action, name, rows):
    editor = Path(__file__).resolve().with_name("kilix-mask")
    if action == "Paint motion mask":
        with tempfile.TemporaryDirectory() as temp:
            frame = Path(temp) / "frame.ppm"
            info = mgr.native("mask-frame", name, frame).splitlines()
            directory = Path(info[0])
            filename = info[1] if len(info) > 1 else name + ".png"
            if Path(filename).name != filename:
                raise Problem("The configured mask must be a filename in the mask directory.")
            target = directory / filename
            with tempfile.TemporaryDirectory(dir=directory) as staging:
                draft = Path(staging) / "mask.png"
                if target.exists():
                    shutil.copyfile(target, draft)
                before = draft.read_bytes() if draft.exists() else None
                subprocess.run([editor, "--image", frame, draft], check=True)
                if draft.exists() and draft.read_bytes() != before:
                    os.replace(draft, target)
                    ui.notice(name, mgr.configure(name, ["mask=" + filename]))
    elif action == "List zones":
        ui.notice(name, mgr.native("zones", name))
    elif action in ("Add zone", "Remove zone"):
        zone = ui.entry(name, "Zone name")
        if action == "Remove zone":
            ui.confirm(name, f"Remove zone {zone}?")
            ui.notice(name, mgr.native("zone", "remove", name, zone))
        else:
            settings = ui.entry(name, "Optional: inertia=N preclusive=yes loiter=S")
            ui.notice(name, mgr.native("zone", "add", name, zone, *settings.split()))
    elif action == "Detectors":
        edit_detectors(mgr, ui, name)
    elif action.startswith(("Use detector ", "Stop detector ")):
        detector = action.split()[-1]
        if action.startswith("Use"):
            ui.notice(name, mgr.detector("add", name, detector, ["mode=motion"]))
        else:
            ui.confirm(name, f"Stop detector {detector}? Its findings are kept until they expire.")
            ui.notice(name, mgr.detector("remove", name, detector))
    elif action in ("Enable motion", "Disable motion"):
        state = "on" if action == "Enable motion" else "off"
        ui.notice(name, mgr.configure(name, ["motion=" + state]))
    elif action == "Paint zones":
        env = dict(os.environ, PATH=str(editor.parent) + os.pathsep + os.environ["PATH"])
        subprocess.run([mgr.binary, "zone", "paint", name], env=env, check=True)
    else:
        perform(mgr, ui, "Apply" if action == "Apply changes" else action, name, rows)


def detector_summary(rows):
    if not rows:
        return "No custom detectors."
    return "\n".join(
        f"{r['name']}: {r['mode']}, min_score {r['min_score']}, every {r['interval']}s,"
        f" repeat {r['repeat']}s"
        + (f", labels {r['labels']}" if r["labels"] else "")
        for r in rows
    )


def edit_detectors(mgr, ui, name):
    """List, add, change or remove one custom detector.  Prompts only, so
    the terminal and graphical managers share it."""
    current = detector_summary(mgr.detectors(name))
    words = ui.entry(
        name,
        current + "\n\nType add NAME mode=live|motion|sweep [labels=a,b] "
        "[min_score=S] [interval=N] [repeat=S], set NAME k=v..., or remove NAME.",
    ).split()
    if not words:
        return
    if len(words) < 2 or words[0] not in ("add", "set", "remove"):
        raise Problem("Start with add, set or remove, then the detector name.")
    verb, detector, settings = words[0], words[1], words[2:]
    if verb == "remove":
        ui.confirm(name, f"Remove detector {detector}? Its findings are kept until they expire.")
    ui.notice(name, mgr.detector(verb, name, detector, settings))


def actions(row):
    return (["Configure", "Detectors"] if row["policy"] else ["Adopt"]) + [
        "Edit streams",
        "Check video",
        "Remove",
    ]


def perform(mgr, ui, action, name, rows):
    if action == "Detectors":
        return edit_detectors(mgr, ui, name)
    if action == "Apply":
        ui.confirm(
            "Apply saved settings",
            "Reload the shared recorder now? Active cameras briefly reconnect.",
        )
        message = mgr.apply()
    elif action == "Configure":
        assignments = ui.settings(name, rows[name]["policy"])
        if not assignments:
            return
        message = mgr.configure(name, assignments)
    elif action == "Remove":
        ui.confirm(
            "Remove camera",
            f"Remove {name} from the recorder and its RTSP groups? Existing footage is kept.",
        )
        message = mgr.change("remove", name)
    elif action == "Check video":
        message = mgr.check(name)
    elif action == "Adopt":
        message = mgr.change("add", name)
    else:
        if action == "Add":
            name = ui.entry("Add camera", "Camera name (letters, digits, - or _)")
            if name in rows:
                raise Problem(
                    "Select the existing camera to configure it or adopt its stream."
                )
        urls = [
            ui.entry(name, "Main RTSP URL", secret=True),
            ui.entry(name, "Substream URL (optional)", secret=True),
        ]
        message = mgr.change("add" if action == "Add" else "streams", name, urls)
    ui.notice(name or "Recorder", message)


class Graphical:
    def bring_forward(self):
        self.root.deiconify()
        self.root.lift()
        self.root.attributes("-topmost", True)
        self.root.after(500, lambda: self.root.attributes("-topmost", False))
        self.root.after(50, self.root.focus_force)

    def keep_signals(self):
        self.root.after(250, self.keep_signals)

    def __init__(self, mgr):
        import tkinter as tk
        from tkinter import ttk, messagebox, simpledialog

        self.tk, self.ttk, self.box, self.dialog = tk, ttk, messagebox, simpledialog
        self.root = tk.Tk()
        self.root.title("Kilix NVR · Cameras")
        self.root.minsize(620, 340)
        # Opened from the full-screen camera wall, a new window lands
        # behind it; bring it to the front and give it focus.
        self.bring_forward()
        # The wall asks again (SIGUSR1) when Manage cameras is chosen while
        # this window is open.  Tk's loop runs no Python of its own, so a
        # short timer gives the handler a chance to run.
        signal.signal(signal.SIGUSR1,
                      lambda *_: self.root.after_idle(self.bring_forward))
        self.root.after(250, self.keep_signals)
        self.mgr = mgr
        self.busy = False
        outer = ttk.Frame(self.root, padding=16)
        outer.pack(fill="both", expand=True)
        top = ttk.Frame(outer)
        top.pack(fill="x", pady=(0, 10))
        ttk.Label(
            top, text=f"Cameras on {socket.gethostname()}", font=("sans", 15, "bold")
        ).pack(side="left")
        self.add = ttk.Button(
            top, text="Add camera", command=lambda: self.action("Add")
        )
        self.add.pack(side="right")
        self.tree = ttk.Treeview(
            outer, columns=("camera", "policy"), show="headings", selectmode="browse"
        )
        self.tree.heading("camera", text="Camera")
        self.tree.heading("policy", text="Recording policy")
        self.tree.column("camera", width=145)
        self.tree.column("policy", width=360)
        self.tree.pack(fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", lambda _: self.buttons())
        self.tree.bind("<Double-1>", lambda _: self.action("Configure"))
        bar = ttk.Frame(outer)
        bar.pack(fill="x", pady=10)
        self.controls = {}
        for label in ("Configure", "Detectors", "Edit streams", "Check video", "Remove"):
            btn = ttk.Button(bar, text=label, command=lambda a=label: self.action(a))
            btn.pack(side="left", padx=(0, 4))
            self.controls[label] = btn
        self.apply_btn = ttk.Button(
            bar, text="Apply changes", command=lambda: self.action("Apply")
        )
        self.apply_btn.pack(side="right")
        self.status = tk.StringVar()
        ttk.Label(outer, textvariable=self.status, wraplength=630).pack(anchor="w")
        self.refresh()

    def refresh(self):
        previous = self.tree.selection()
        self.rows = self.mgr.list()
        self.tree.delete(*self.tree.get_children())
        for name, row in self.rows.items():
            self.tree.insert("", "end", iid=name, values=(name, camera_label(row)))
        if previous and previous[0] in self.rows:
            self.tree.selection_set(previous[0])
        self.buttons()

    def buttons(self):
        chosen = self.tree.selection()
        for btn in self.controls.values():
            btn.state(["!disabled" if chosen and not self.busy else "disabled"])
        if chosen and chosen[0] in self.rows:
            self.controls["Configure"].configure(
                text="Configure" if self.rows[chosen[0]]["policy"] else "Adopt"
            )
        for btn in (self.add, self.apply_btn):
            btn.state(["disabled" if self.busy else "!disabled"])

    def entry(self, title, prompt, secret=False, initial=""):
        result = self.dialog.askstring(
            title,
            prompt,
            parent=self.root,
            initialvalue=initial,
            show="*" if secret else "",
        )
        if result is None:
            raise Cancel
        return result

    def settings(self, name, current):
        tk, ttk = self.tk, self.ttk
        win = tk.Toplevel(self.root)
        win.title("Configure " + name)
        if self.root.state() != "withdrawn":
            win.transient(self.root)
        body = ttk.Frame(win, padding=14)
        body.pack(fill="both", expand=True)
        values = {}
        result = []
        for i, (k, (title, choices)) in enumerate(FIELDS.items()):
            ttk.Label(body, text=title).grid(
                row=i, column=0, sticky="w", padx=(0, 15), pady=4
            )
            var = tk.StringVar(value=current[k])
            values[k] = var
            if choices:
                widget = ttk.Combobox(body, state="readonly", values=choices, textvariable=var)
            elif k in DAY_FIELDS:
                widget = ttk.Spinbox(body, from_=0, to=3650, textvariable=var)
            else:
                widget = ttk.Entry(body, textvariable=var, width=40)
            widget.grid(row=i, column=1, sticky="ew")

        def save():
            result.extend(
                f"{k}={v.get()}" for k, v in values.items() if current[k] != v.get()
            )
            win.destroy()

        bar = ttk.Frame(body)
        bar.grid(row=len(values), column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(bar, text="Cancel", command=win.destroy).pack(side="left")
        ttk.Button(bar, text="Save settings", command=save).pack(side="left", padx=4)
        win.bind("<Escape>", lambda _: win.destroy())
        win.grab_set()
        self.root.wait_window(win)
        return result

    def confirm(self, title, message):
        if not self.box.askyesno(title, message, parent=self.root, default="no"):
            raise Cancel

    def notice(self, title, message):
        self.status.set(message)

    def action(self, action):
        if self.busy:
            return
        selected = self.tree.selection()
        name = selected[0] if selected else None
        if action not in ("Add", "Apply") and not name:
            return
        if action == "Configure" and not self.rows[name]["policy"]:
            action = "Adopt"
        try:
            if action in ("Check video", "Apply"):
                from concurrent.futures import ThreadPoolExecutor

                if action == "Apply":
                    self.confirm(
                        "Apply changes",
                        "Restart the active recorder? All cameras briefly reconnect.",
                    )
                pool = ThreadPoolExecutor(max_workers=1)
                future = (
                    pool.submit(self.mgr.check, name)
                    if action == "Check video"
                    else pool.submit(self.mgr.apply)
                )
                self.busy = True
                self.buttons()
                self.status.set(
                    "Checking video…"
                    if action == "Check video"
                    else "Applying settings…"
                )

                def finished():
                    if not future.done():
                        self.root.after(100, finished)
                        return
                    self.busy = False
                    self.buttons()
                    pool.shutdown(wait=False)
                    try:
                        self.status.set(future.result())
                    except (Problem, OSError, subprocess.SubprocessError) as exc:
                        self.status.set(str(exc))

                self.root.after(100, finished)
                return
            perform(self.mgr, self, action, name, self.rows)
            self.refresh()
        except Cancel:
            pass
        except (Problem, OSError, subprocess.SubprocessError) as exc:
            self.box.showerror("Camera manager", str(exc), parent=self.root)


def front_dialogs(root, seen):
    """Raise and focus each top-level window (Tk's own dialogs included)
    once, as it appears; keep looking while the action runs."""
    from tkinter import TclError

    try:
        for window in root.tk.splitlist(root.tk.call("winfo", "children", ".")):
            if (window in seen or root.tk.call("winfo", "toplevel", window) != window
                    or not int(root.tk.call("winfo", "ismapped", window))):
                continue
            seen.add(window)
            root.tk.call("wm", "attributes", window, "-topmost", 1)
            root.tk.call("raise", window)
            root.tk.call("focus", "-force", root.tk.call("focus", "-lastfor", window))
        root.after(200, front_dialogs, root, seen)
    except TclError:  # the window went away mid-look
        pass


def interface(mgr, mode, name=None, action=None):
    if action:
        rows = mgr.list()
        if name not in rows:
            raise Problem("This camera is not managed by the Kilix recorder.")
        ui = Terminal()
        if os.environ.get("DISPLAY"):
            ui = Graphical(mgr)
            ui.root.title(name)
            ui.root.withdraw()
            ui.notice = lambda title, message: ui.box.showinfo(title, message, parent=ui.root)
            # Run from the full-screen camera wall, which has blanked itself
            # and waits for this to finish: a dialog opening behind it would
            # leave a black screen.  Bring each new dialog to the front.
            ui.root.after(100, front_dialogs, ui.root, set())
        try:
            if action == "Configure" and not rows[name]["policy"]:
                action = "Adopt"
            camera_action(mgr, ui, action, name, rows)
        except Cancel:
            pass
        finally:
            if isinstance(ui, Graphical):
                ui.root.destroy()
        return
    if mode == "tui":
        if not sys.stdin.isatty():
            raise Problem("The terminal manager needs a terminal. For SSH, use ssh -t.")
        Terminal().run(mgr, name)
    else:
        try:
            from tkinter import TclError
        except ImportError as exc:
            raise Problem("Install python3-tk or use kilix nvr camera tui.") from exc
        try:
            Graphical(mgr).root.mainloop()
        except TclError as exc:
            raise Problem(
                "A graphical desktop is required. Over SSH use kilix nvr camera tui."
            ) from exc

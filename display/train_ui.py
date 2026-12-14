"""kilix-nvr train: the custom detector training GUI (docs/custom-detectors.md).

Five tabs, in workflow order:

  Frames  pull candidate frames from the recorder for a camera and time
          range (motion clips, detections, findings, full video), or import;
  Label   draw and correct boxes, name classes, mark negatives, and accept
          or reject the current model's proposals;
  Train   freeze datasets, run train / evaluate / export / video review as
          background jobs with progress;
  Models  compare versions, record why one is selected, and install it as
          a custom detector per camera and mode with a confidence slider;
  Sightings  what an installed detector has reported lately, pulled back
          into Label for review.

All logic is in training.py; this file is the Tk front end only.
"""

import argparse
import datetime
import json
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import training  # noqa: E402
from training import Problem  # noqa: E402

COLOURS = ("#f5c542", "#4fc3f7", "#ef5350", "#66bb6a", "#ab47bc", "#ff8a65", "#26a69a", "#d4e157")
MODES = ("keep current", "off", "motion", "live", "sweep")
KINDS = ("motion", "detection", "finding", "recording")


def parse_time(text):
    text = text.strip()
    if not text:
        return None
    for form in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.datetime.strptime(text, form).timestamp()
        except ValueError:
            continue
    raise Problem("Times are YYYY-MM-DD or YYYY-MM-DD HH:MM.")


def stamp(seconds):
    return datetime.datetime.fromtimestamp(seconds).strftime("%Y-%m-%d %H:%M:%S") if seconds else ""


def model_summary(info):
    """One line per model for the Models tab: what it scored and whether
    it is usable."""
    evaluation = info.get("evaluation") or {}
    per = evaluation.get("per_class") or {}
    point = (evaluation.get("operating_points") or {}).get("0.3") or {}
    parts = [f"AP50 {evaluation['AP50']:.2f}"] if "AP50" in evaluation else ["not evaluated"]
    for name, values in per.items():
        recall = point.get(name, {}).get("recall")
        parts.append(f"{name} AP50 {values['AP50']:.2f}"
                     + (f" recall@0.3 {recall:.2f}" if recall is not None else ""))
    review = info.get("review") or {}
    if review:
        parts.append("video: " + ", ".join(f"{k} in {v}" for k, v in review.get("frames_with", {}).items())
                     + f" of {review.get('sampled_frames', 0)} frames")
    return "; ".join(parts)


class App:
    def __init__(self, root, project=None):
        import tkinter as tk
        from tkinter import ttk
        self.tk, self.ttk = tk, ttk
        self.root = root
        self.settings = training.load_settings()
        self.recorder = training.Recorder(self.settings.get("recorder_ssh") or "")
        self.project = None
        self.image_id = None
        self.selected = None          # ("box"|"proposal", id)
        self.drag = None
        self.photo = None
        self.scale = 1.0
        self.task = None              # (thread, cancel Event, label) of a GUI-side task
        self.task_progress = (0.0, "")
        root.title("kilix-nvr: train custom detectors")
        root.geometry("1280x820")

        top = ttk.Frame(root, padding=6)
        top.pack(fill="x")
        ttk.Label(top, text="Project").pack(side="left")
        self.project_var = tk.StringVar()
        self.project_box = ttk.Combobox(top, textvariable=self.project_var, width=24, state="readonly",
                                        values=training.projects())
        self.project_box.pack(side="left", padx=4)
        self.project_box.bind("<<ComboboxSelected>>", lambda _: self.open(self.project_var.get()))
        ttk.Button(top, text="New project…", command=self.new_project).pack(side="left")
        ttk.Button(top, text="Settings…", command=self.edit_settings).pack(side="left", padx=4)
        self.counts = ttk.Label(top, text="")
        self.counts.pack(side="left", padx=12)
        self.status = ttk.Label(top, text="", foreground="#555")
        self.status.pack(side="right")

        self.tabs = ttk.Notebook(root)
        self.tabs.pack(fill="both", expand=True)
        self.build_frames()
        self.build_label()
        self.build_train()
        self.build_models()
        self.build_sightings()
        self.task_bar = ttk.Progressbar(root, maximum=1.0)
        self.task_bar.pack(fill="x", side="bottom")
        if project:
            self.open(project)
        elif training.projects():
            self.open(training.projects()[0])
        self.root.after(500, self.poll)

    # ------------------------------------------------------------ helpers

    def error(self, exc):
        from tkinter import messagebox
        messagebox.showerror("Training", str(exc), parent=self.root)

    def need_project(self):
        if not self.project:
            raise Problem("Open or create a project first.")
        return self.project

    def guarded(self, fn):
        def run(*args):
            try:
                return fn(*args)
            except (Problem, OSError, ValueError) as exc:
                self.error(exc)
        return run

    def background(self, label, fn, done=None):
        """Run fn(progress, cancel) off the GUI thread; one at a time."""
        if self.task and self.task[0].is_alive():
            raise Problem(f"Still {self.task[2]}.")
        cancel = threading.Event()

        def progress(fraction, text):
            self.task_progress = (fraction, f"{label}: {text}")

        def body():
            try:
                result = fn(progress, cancel)
                self.task_progress = (1.0, f"{label}: done")
                if done:
                    self.root.after(0, lambda: done(result))
            except Exception as exc:  # shown, not swallowed
                self.task_progress = (0.0, f"{label}: {exc}")
                self.root.after(0, lambda error=exc: self.error(error))
            self.root.after(0, self.refresh)

        thread = threading.Thread(target=body, daemon=True)
        self.task = (thread, cancel, label)
        thread.start()

    def poll(self):
        fraction, text = self.task_progress
        self.task_bar["value"] = fraction
        self.status["text"] = text
        if self.project:
            self.refresh_jobs()
        self.root.after(700, self.poll)

    def open(self, name):
        if self.task and self.task[0].is_alive():
            self.project_var.set(self.project.name if self.project else "")
            if getattr(self, "pending_project", None) is None:
                self.root.after(100, self.open_pending)
            self.pending_project = name
            return
        self.pending_project = None
        try:
            project = training.Project(name)
            if self.project:
                self.project.close()
            self.project = project
        except Problem as exc:
            return self.error(exc)
        self.project_var.set(name)
        self.detector_var.set(name)
        self.mode_vars.clear()
        self.refresh_install()
        self.selected = self.drag = None
        self.sight_tree.delete(*self.sight_tree.get_children())
        self.image_id = None
        self.refresh()

    def open_pending(self):
        name = self.pending_project
        self.pending_project = None
        if name:
            self.open(name)

    def new_project(self):
        from tkinter import simpledialog
        name = simpledialog.askstring("New project", "Project (and detector) name, e.g. dogs:",
                                      parent=self.root)
        if not name:
            return
        classes = simpledialog.askstring("New project", "Class names, comma separated:",
                                         parent=self.root) or ""
        try:
            project = training.Project(name.strip(), create=True,
                                       classes=[c.strip() for c in classes.split(",") if c.strip()])
            project.close()
        except Problem as exc:
            return self.error(exc)
        self.project_box["values"] = training.projects()
        self.open(name.strip())

    def edit_settings(self):
        tk, ttk = self.tk, self.ttk
        win = tk.Toplevel(self.root)
        win.title("Training settings")
        hints = {
            "train_host": "ssh host for training (blank: this machine)",
            "remote_dir": "work directory on that host",
            "trainer": "trainer command (train/evaluate/export)",
            "runtime_python": "python with onnxruntime, here and on the recorder",
            "recorder_ssh": "ssh host of the recorder (blank: this machine)",
        }
        values = {}
        for row, key in enumerate(hints):
            ttk.Label(win, text=hints[key]).grid(row=row, column=0, sticky="w", padx=6, pady=3)
            values[key] = tk.StringVar(value=self.settings.get(key) or "")
            ttk.Entry(win, textvariable=values[key], width=48).grid(row=row, column=1, padx=6)

        def save():
            self.settings.update({k: v.get().strip() for k, v in values.items()})
            training.save_settings(self.settings)
            self.recorder = training.Recorder(self.settings.get("recorder_ssh") or "")
            win.destroy()
        ttk.Button(win, text="Save", command=save).grid(row=len(hints), column=1, sticky="e", pady=6)

    def refresh(self):
        if not self.project:
            return
        counts = self.project.counts()
        per = ", ".join(f"{n} {v['boxes']} boxes/{v['images']} frames"
                        for n, v in counts["classes"].items()) or "no classes yet"
        self.counts["text"] = (f"{counts['images']} frames: {per}; {counts['negatives']} negatives, "
                               f"{counts['todo']} to label, {counts['review']} to review")
        self.refresh_classes()
        self.refresh_images()
        self.refresh_datasets()
        self.refresh_models()
        self.show()

    # ------------------------------------------------------------- Frames

    def build_frames(self):
        tk, ttk = self.tk, self.ttk
        tab = ttk.Frame(self.tabs, padding=10)
        self.tabs.add(tab, text="Frames")
        self.camera_var = tk.StringVar()
        today = datetime.date.today()
        self.from_var = tk.StringVar(value=str(today - datetime.timedelta(days=1)))
        self.to_var = tk.StringVar(value="")
        self.limit_var = tk.IntVar(value=60)
        self.step_var = tk.IntVar(value=30)
        self.kind_vars = {k: tk.BooleanVar(value=k != "recording") for k in KINDS}
        grid = [("Camera", ttk.Combobox(tab, textvariable=self.camera_var, width=24)),
                ("From (YYYY-MM-DD [HH:MM])", ttk.Entry(tab, textvariable=self.from_var)),
                ("To (blank: now)", ttk.Entry(tab, textvariable=self.to_var)),
                ("Most frames", ttk.Spinbox(tab, from_=1, to=2000, textvariable=self.limit_var, width=8)),
                ("Seconds between full-video frames", ttk.Spinbox(tab, from_=1, to=3600,
                                                                  textvariable=self.step_var, width=8))]
        self.camera_combo = grid[0][1]
        for row, (label, widget) in enumerate(grid):
            ttk.Label(tab, text=label).grid(row=row, column=0, sticky="w", pady=3)
            widget.grid(row=row, column=1, sticky="w", pady=3)
        kinds = ttk.Frame(tab)
        kinds.grid(row=len(grid), column=1, sticky="w")
        ttk.Label(tab, text="From").grid(row=len(grid), column=0, sticky="w")
        names = {"motion": "motion clips", "detection": "object detections",
                 "finding": "custom detector findings", "recording": "full video"}
        for kind in KINDS:
            ttk.Checkbutton(kinds, text=names[kind], variable=self.kind_vars[kind]).pack(side="left")
        bar = ttk.Frame(tab)
        bar.grid(row=len(grid) + 1, column=1, sticky="w", pady=10)
        ttk.Button(bar, text="Pull frames", command=self.guarded(self.pull)).pack(side="left")
        ttk.Button(bar, text="Import files…", command=self.guarded(self.import_files)).pack(side="left", padx=4)
        ttk.Button(bar, text="Cancel", command=self.cancel_task).pack(side="left")
        ttk.Button(bar, text="List cameras", command=self.guarded(self.load_cameras)).pack(side="left", padx=4)
        ttk.Label(tab, foreground="#555", wraplength=700, justify="left", text=(
            "Frames are kept once each, at full resolution, in the project's private folder. "
            "Pull from more than one day: datasets hold whole days out for validation.")
        ).grid(row=len(grid) + 2, column=0, columnspan=2, sticky="w")

    def load_cameras(self):
        def fn(progress, cancel):
            return self.recorder.archive("cameras")

        def done(names):
            self.camera_combo["values"] = names or []
            self.sight_camera["values"] = [""] + list(names or [])
            if names and not self.camera_var.get():
                self.camera_var.set(names[0])
            self.cameras = names or []
            self.refresh_install()
        self.background("listing cameras", fn, done)

    def pull(self):
        project = self.need_project()
        camera = self.camera_var.get().strip()
        if not camera:
            raise Problem("Pick a camera (List cameras fetches them).")
        start = parse_time(self.from_var.get()) or 0
        end = parse_time(self.to_var.get()) or time.time()
        kinds = "+".join(k for k in KINDS if self.kind_vars[k].get())
        if not kinds:
            raise Problem("Pick at least one source.")
        limit, step = int(self.limit_var.get()), int(self.step_var.get())

        def fn(progress, cancel):
            return project.pull(self.recorder, camera, start, end, kinds, limit, step, progress, cancel)
        self.background("pulling frames", fn,
                        lambda r: self.message(f"{r[0]} new frames of {r[1]} candidates."))

    def import_files(self):
        from tkinter import filedialog
        project = self.need_project()
        paths = filedialog.askopenfilenames(parent=self.root, title="Import frames",
                                            filetypes=[("Images", "*.png *.jpg *.jpeg"), ("All", "*")])
        if paths:
            self.message(f"{project.import_files(paths, self.camera_var.get().strip())} new frames.")
            self.refresh()

    def cancel_task(self):
        if self.task:
            self.task[1].set()

    def message(self, text):
        self.task_progress = (self.task_progress[0], text)

    # -------------------------------------------------------------- Label

    def build_label(self):
        tk, ttk = self.tk, self.ttk
        tab = ttk.Frame(self.tabs)
        self.tabs.add(tab, text="Label")
        left = ttk.Frame(tab, padding=4)
        left.pack(side="left", fill="y")
        self.filter_var = tk.StringVar(value="todo")
        flt = ttk.Combobox(left, textvariable=self.filter_var, state="readonly", width=12,
                           values=("todo", "review", "labelled", "negative", "all"))
        flt.pack(fill="x")
        flt.bind("<<ComboboxSelected>>", lambda _: self.refresh_label_filter())
        self.image_list = tk.Listbox(left, width=34, exportselection=False)
        self.image_list.pack(fill="y", expand=True)
        self.image_list.bind("<<ListboxSelect>>", lambda _: self.pick_image())
        right = ttk.Frame(tab, padding=4)
        right.pack(side="right", fill="y")
        ttk.Label(right, text="Class for new boxes (1-9)").pack(anchor="w")
        self.class_list = tk.Listbox(right, height=8, exportselection=False)
        self.class_list.pack(fill="x")
        self.class_list.bind("<<ListboxSelect>>", lambda _: self.relabel_selected())
        row = ttk.Frame(right)
        row.pack(fill="x", pady=2)
        ttk.Button(row, text="Add class", command=self.guarded(self.add_class)).pack(side="left")
        ttk.Button(row, text="Rename", command=self.guarded(self.rename_class)).pack(side="left")
        for text, fn in (("Accept proposal  (Enter)", self.accept_selected),
                         ("Accept all  (a)", self.accept_all),
                         ("Reject proposal  (x)", self.reject_selected),
                         ("Reject all  (r)", self.reject_all),
                         ("Delete box  (Del)", self.delete_selected),
                         ("Negative: none here  (n)", self.negative),
                         ("Skip frame  (s)", self.skip),
                         ("Remove frame", self.remove_frame),
                         ("Propose: this frame", lambda: self.propose(False)),
                         ("Propose: every listed frame", lambda: self.propose(True))):
            ttk.Button(right, text=text, command=self.guarded(fn)).pack(fill="x", pady=1)
        self.model_for_proposals = tk.StringVar()
        ttk.Label(right, text="Proposals from model").pack(anchor="w", pady=(8, 0))
        self.proposal_model = ttk.Combobox(right, textvariable=self.model_for_proposals, state="readonly")
        self.proposal_model.pack(fill="x")
        self.frame_info = ttk.Label(right, wraplength=220, justify="left", foreground="#555")
        self.frame_info.pack(anchor="w", pady=8)
        ttk.Label(right, foreground="#555", wraplength=220, justify="left", text=(
            "Drag to draw a box. Click a box or a dashed proposal to select it; "
            "drag a selected box to move it. PageDown/PageUp: next/previous frame.")).pack(anchor="w")
        self.canvas = tk.Canvas(tab, background="#202020", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<ButtonPress-1>", self.press)
        self.canvas.bind("<B1-Motion>", self.motion)
        self.canvas.bind("<ButtonRelease-1>", self.guarded(self.release))
        self.canvas.bind("<Configure>", lambda _: self.show())
        for key, fn in (("<Return>", self.accept_selected), ("a", self.accept_all),
                        ("x", self.reject_selected), ("r", self.reject_all),
                        ("<Delete>", self.delete_selected), ("<BackSpace>", self.delete_selected),
                        ("n", self.negative), ("s", self.skip),
                        ("<Next>", lambda: self.step(1)), ("<Prior>", lambda: self.step(-1))):
            self.root.bind(key, lambda e, f=fn: self.key(f))
        for digit in range(1, 10):
            self.root.bind(str(digit), lambda e, d=digit: self.key(lambda: self.choose_class(d - 1)))

    def key(self, fn):
        if self.tabs.index("current") == 1:
            self.guarded(fn)()

    def refresh_classes(self):
        names = self.project.classes()
        current = self.class_list.curselection()
        self.class_list.delete(0, "end")
        for i, name in enumerate(names):
            self.class_list.insert("end", f"{i + 1}  {name}")
            self.class_list.itemconfig(i, foreground=COLOURS[i % len(COLOURS)])
        if names:
            self.class_list.selection_set(current[0] if current and current[0] < len(names) else 0)

    def current_class(self):
        names = self.project.classes()
        chosen = self.class_list.curselection()
        if not names:
            raise Problem("Add a class first.")
        return names[chosen[0] if chosen else 0]

    def choose_class(self, index):
        if index < self.class_list.size():
            self.class_list.selection_clear(0, "end")
            self.class_list.selection_set(index)
            self.relabel_selected()

    def relabel_selected(self):
        """Picking a class while a box is selected changes that box."""
        if self.selected and self.selected[0] == "box":
            self.project.move_box(self.selected[1], label=self.current_class())
            self.refresh()

    def add_class(self):
        from tkinter import simpledialog
        name = simpledialog.askstring("Add class", "Class name:", parent=self.root)
        if name:
            self.need_project().add_class(name.strip())
            self.refresh()

    def rename_class(self):
        from tkinter import simpledialog
        old = self.current_class()
        new = simpledialog.askstring("Rename class", f"New name for {old}:", parent=self.root)
        if new:
            self.project.rename_class(old, new.strip())
            self.refresh()

    def refresh_images(self):
        if not self.project:
            return
        self.rows = self.project.images(self.filter_var.get())
        self.image_list.delete(0, "end")
        for row in self.rows:
            mark = "∅" if row["negative"] else "✓" if row["done"] else "·"
            self.image_list.insert("end", f"{mark} {row['camera'] or '-'} {stamp(row['captured'])[5:16]} "
                                          f"{row['source']}")
        ids = [r["id"] for r in self.rows]
        if self.image_id in ids:
            self.image_list.selection_set(ids.index(self.image_id))
            self.image_list.see(ids.index(self.image_id))
        else:
            self.selected = self.drag = None
            self.image_id = ids[0] if ids else None
            if ids:
                self.image_list.selection_set(0)

    def refresh_label_filter(self):
        self.refresh_images()
        self.show()

    def pick_image(self):
        chosen = self.image_list.curselection()
        if chosen:
            self.image_id = self.rows[chosen[0]]["id"]
            self.selected = None
            self.show()

    def step(self, direction):
        ids = [r["id"] for r in self.rows]
        if not ids:
            return
        at = ids.index(self.image_id) if self.image_id in ids else -1
        at = max(0, min(len(ids) - 1, at + direction))
        self.image_id = ids[at]
        self.image_list.selection_clear(0, "end")
        self.image_list.selection_set(at)
        self.image_list.see(at)
        self.selected = None
        self.show()

    def advance(self):
        """After a frame is decided, move on in a filtered list."""
        self.refresh()
        if self.filter_var.get() in ("todo", "review") and self.rows:
            ids = [r["id"] for r in self.rows]
            if self.image_id not in ids:
                self.image_id = ids[0]
                self.image_list.selection_set(0)
                self.show()

    def show(self):
        canvas = self.canvas
        canvas.delete("all")
        if not self.project or self.image_id is None:
            return
        try:
            image = self.project.image(self.image_id)
        except Problem:
            self.image_id = None
            return
        from PIL import Image, ImageTk
        width, height = max(50, canvas.winfo_width()), max(50, canvas.winfo_height())
        try:
            with Image.open(self.project.root / "images" / image["file"]) as source:
                if source.size != (image["width"], image["height"]):
                    raise ValueError("frame dimensions changed")
                self.scale = min(width / source.width, height / source.height)
                picture = source.resize((max(1, int(source.width * self.scale)),
                                         max(1, int(source.height * self.scale))))
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            self.photo = self.selected = self.drag = None
            self.scale = 0
            self.frame_info["text"] = "Unreadable project image. Use Remove frame and import it again."
            return
        self.photo = ImageTk.PhotoImage(picture)
        canvas.create_image(0, 0, anchor="nw", image=self.photo)
        names = self.project.classes()
        for box in self.project.boxes(self.image_id):
            x, y, w, h = (v * self.scale for v in box["box"])
            colour = COLOURS[box["class"] % len(COLOURS)]
            chosen = self.selected == ("box", box["id"])
            canvas.create_rectangle(x, y, x + w, y + h, outline=colour, width=4 if chosen else 2)
            canvas.create_text(x + 3, y + 2, anchor="nw", fill=colour, text=box["label"],
                               font=("TkDefaultFont", 11, "bold"))
        for p in self.project.proposals(self.image_id):
            x, y, w, h = (v * self.scale for v in p["box"])
            colour = COLOURS[p["class"] % len(COLOURS)] if p["class"] < len(names) else "#ffffff"
            chosen = self.selected == ("proposal", p["id"])
            canvas.create_rectangle(x, y, x + w, y + h, outline=colour, dash=(6, 4),
                                    width=4 if chosen else 2)
            canvas.create_text(x + 3, y + h - 2, anchor="sw", fill=colour,
                               text=f"{p['label']}? {p['score']:.2f}")
        state = "negative" if image["negative"] else "labelled" if image["done"] else "to label"
        self.frame_info["text"] = (f"{image['camera']}  {stamp(image['captured'])}\n"
                                   f"from {image['source']} {image['hint']}\n"
                                   f"{image['width']}x{image['height']}, {state}")

    def hit(self, x, y):
        """The box or proposal under the pointer, smallest first."""
        found = []
        for box in self.project.boxes(self.image_id):
            bx, by, bw, bh = box["box"]
            if bx <= x <= bx + bw and by <= y <= by + bh:
                found.append((bw * bh, ("box", box["id"]), box["box"]))
        for p in self.project.proposals(self.image_id):
            bx, by, bw, bh = p["box"]
            if bx <= x <= bx + bw and by <= y <= by + bh:
                found.append((bw * bh, ("proposal", p["id"]), p["box"]))
        return min(found)[1:] if found else (None, None)

    def press(self, event):
        if not self.project or self.image_id is None or not self.scale:
            return
        x, y = event.x / self.scale, event.y / self.scale
        target, box = self.hit(x, y)
        if target and target[0] == "box" and self.selected == target:
            self.drag = ("move", x, y, box)
        elif target:
            self.selected = target
            self.drag = None
            self.show()
        else:
            self.selected = None
            self.drag = ("draw", x, y, None)

    def motion(self, event):
        if not self.drag:
            return
        x, y = event.x / self.scale, event.y / self.scale
        kind, x0, y0, box = self.drag
        self.canvas.delete("drag")
        s = self.scale
        if kind == "draw":
            self.canvas.create_rectangle(x0 * s, y0 * s, x * s, y * s, outline="#ffffff",
                                         width=2, tags="drag")
        else:
            bx, by, bw, bh = box
            dx, dy = x - x0, y - y0
            self.canvas.create_rectangle((bx + dx) * s, (by + dy) * s, (bx + dx + bw) * s,
                                         (by + dy + bh) * s, outline="#ffffff", width=2, tags="drag")

    def release(self, event):
        if not self.drag:
            return
        x, y = event.x / self.scale, event.y / self.scale
        kind, x0, y0, box = self.drag
        self.drag = None
        if kind == "draw":
            if abs(x - x0) * self.scale < 4 or abs(y - y0) * self.scale < 4:
                self.show()
                return
            box_id = self.project.add_box(self.image_id, self.current_class(),
                                          (min(x0, x), min(y0, y), abs(x - x0), abs(y - y0)))
            self.selected = ("box", box_id)
        else:
            bx, by, bw, bh = box
            self.project.move_box(self.selected[1], (bx + x - x0, by + y - y0, bw, bh))
        self.refresh()

    def accept_selected(self):
        if self.selected and self.selected[0] == "proposal":
            proposal = [p for p in self.project.proposals(self.image_id) if p["id"] == self.selected[1]]
            names = self.project.classes()
            label = None if proposal and proposal[0]["class"] < len(names) else self.current_class()
            self.selected = ("box", self.project.accept(self.selected[1], label))
            self.refresh()

    def accept_all(self):
        for p in self.project.proposals(self.image_id):
            self.project.accept(p["id"])
        self.selected = None
        self.advance()

    def reject_selected(self):
        if self.selected and self.selected[0] == "proposal":
            self.project.reject(self.selected[1])
            self.selected = None
            self.refresh()

    def reject_all(self):
        for p in self.project.proposals(self.image_id):
            self.project.reject(p["id"])
        self.selected = None
        self.advance()

    def delete_selected(self):
        if self.selected and self.selected[0] == "box":
            self.project.remove_box(self.selected[1])
        elif self.selected and self.selected[0] == "proposal":
            self.project.reject(self.selected[1])
        self.selected = None
        self.refresh()

    def negative(self):
        if self.image_id is not None:
            self.project.mark_negative(self.image_id)
            self.advance()

    def skip(self):
        if self.image_id is not None:
            self.project.skip(self.image_id)
            self.step(1)

    def remove_frame(self):
        from tkinter import messagebox
        if self.image_id is not None and messagebox.askyesno(
                "Remove frame", "Delete this frame and its labels from the project?", parent=self.root):
            self.project.remove_image(self.image_id)
            self.image_id = None
            self.refresh()

    def propose(self, every):
        project = self.need_project()
        model = self.model_for_proposals.get() or project.selected()
        if not model:
            raise Problem("Pick a model (export one in Train first).")
        ids = [r["id"] for r in self.rows] if every else [self.image_id]
        if not ids or ids == [None]:
            raise Problem("No frames to run on.")

        def fn(progress, cancel):
            return project.propose(model, ids, self.settings, progress=progress, cancel=cancel)
        self.background(f"proposing with {model}", fn)

    # -------------------------------------------------------------- Train

    def build_train(self):
        tk, ttk = self.tk, self.ttk
        tab = ttk.Frame(self.tabs, padding=8)
        self.tabs.add(tab, text="Train")
        top = ttk.Frame(tab)
        top.pack(fill="x")
        ttk.Button(top, text="Freeze dataset…", command=self.guarded(self.freeze)).pack(side="left")
        ttk.Label(top, text="   Train on").pack(side="left")
        self.dataset_var = tk.StringVar()
        self.dataset_box = ttk.Combobox(top, textvariable=self.dataset_var, state="readonly", width=8)
        self.dataset_box.pack(side="left")
        ttk.Label(top, text=" from").pack(side="left")
        self.base_var = tk.StringVar(value="COCO YOLOX-s")
        self.base_box = ttk.Combobox(top, textvariable=self.base_var, state="readonly", width=14)
        self.base_box.pack(side="left")
        ttk.Label(top, text=" epochs").pack(side="left")
        self.epochs_var = tk.IntVar(value=60)
        ttk.Spinbox(top, from_=1, to=1000, textvariable=self.epochs_var, width=6).pack(side="left")
        ttk.Button(top, text="Train", command=self.guarded(self.train)).pack(side="left", padx=6)
        self.datasets_tree = ttk.Treeview(tab, columns=("train", "val", "boxes", "sha", "note"),
                                          height=6)
        for column, text, width in (("#0", "dataset", 70), ("train", "train frames", 90),
                                    ("val", "held-out frames", 110), ("boxes", "boxes train / val", 260),
                                    ("sha", "sha256", 120), ("note", "note / warnings", 400)):
            self.datasets_tree.heading(column, text=text)
            self.datasets_tree.column(column, width=width, stretch=column == "note")
        self.datasets_tree.pack(fill="x", pady=6)
        bar = ttk.Frame(tab)
        bar.pack(fill="x")
        ttk.Label(bar, text="Jobs").pack(side="left")
        for text, fn in (("Evaluate model", lambda: self.job("evaluate")),
                         ("Export model", lambda: self.job("export")),
                         ("Review on video…", self.review),
                         ("Cancel job", self.cancel_job), ("Show log", self.show_log)):
            ttk.Button(bar, text=text, command=self.guarded(fn)).pack(side="left", padx=2)
        self.jobs_tree = ttk.Treeview(tab, columns=("kind", "model", "state", "progress", "message"))
        for column, text, width in (("#0", "job", 160), ("kind", "kind", 70), ("model", "model", 70),
                                    ("state", "state", 80), ("progress", "progress", 80),
                                    ("message", "message", 500)):
            self.jobs_tree.heading(column, text=text)
            self.jobs_tree.column(column, width=width, stretch=column == "message")
        self.jobs_tree.pack(fill="both", expand=True, pady=6)
        ttk.Label(tab, foreground="#555", wraplength=1100, justify="left", text=(
            "Datasets are frozen: the images, labels, split and a sha256 never change. Days used "
            "for validation stay held out in every later dataset. Training runs where Settings "
            "says (this machine or a GPU host); evaluate scores the held-out frames, export "
            "writes ONNX and checks it against the trained weights, review runs it over "
            "recorded video for you to look at.")).pack(anchor="w")

    def freeze(self):
        from tkinter import simpledialog
        project = self.need_project()
        note = simpledialog.askstring("Freeze dataset", "Note (what changed since the last one):",
                                      parent=self.root)
        if note is None:
            return
        version, audit = project.freeze(note)
        self.message(f"Froze {version}" + (": " + "; ".join(audit["warnings"]) if audit["warnings"] else ""))
        self.refresh()

    def refresh_datasets(self):
        tree = self.datasets_tree
        tree.delete(*tree.get_children())
        rows = self.project.datasets()
        for audit in rows:
            train, val = audit["splits"]["train"], audit["splits"]["val"]
            boxes = ", ".join(f"{n} {train['boxes'][n]}/{val['boxes'][n]}" for n in audit["classes"])
            tree.insert("", "end", text=audit["version"], values=(
                f"{train['images']} ({train['negatives']} neg)", f"{val['images']} ({val['negatives']} neg)",
                boxes, audit.get("sha256", "")[:12],
                " | ".join([audit.get("note", "")] + audit.get("warnings", []))))
        versions = [a["version"] for a in rows]
        self.dataset_box["values"] = versions
        if versions and self.dataset_var.get() not in versions:
            self.dataset_var.set(versions[-1])

    def train(self):
        project = self.need_project()
        base = self.base_var.get()
        job = project.start_job("train", self.settings, dataset=self.dataset_var.get() or None,
                                base=None if base.startswith("COCO") else base,
                                epochs=int(self.epochs_var.get()))
        self.message(f"Training {job.args['model']}")
        self.refresh()

    def chosen_model(self):
        chosen = self.jobs_tree.selection()
        if chosen:
            model = self.jobs_tree.item(chosen[0])["values"][1]
            if model:
                return str(model)
        chosen = self.models_tree.selection()
        if chosen:
            return self.models_tree.item(chosen[0])["text"]
        models = self.project.models()
        if not models:
            raise Problem("Train a model first.")
        return models[-1]["version"]

    def job(self, kind):
        project = self.need_project()
        project.start_job(kind, self.settings, model=self.chosen_model())
        self.refresh_jobs()

    def review(self):
        from tkinter import simpledialog
        project = self.need_project()
        model = self.chosen_model()
        camera = self.camera_var.get().strip()
        if not camera:
            raise Problem("Pick a camera in Frames first; review samples its recorded video.")
        hours = simpledialog.askinteger("Review on video",
                                        f"Sample {camera}'s recorded video from the last how many hours?",
                                        parent=self.root, initialvalue=6, minvalue=1, maxvalue=24 * 30)
        if not hours:
            return
        end = parse_time(self.to_var.get()) or time.time()

        def fn(progress, cancel):
            rows = self.recorder.archive("candidates", camera,
                                         f"{end - hours * 3600},{end},recording+motion,150,20")
            for row in rows:
                row["camera"] = camera
            return project.start_job("review", self.settings, model=model, videos=rows,
                                     sources=self.recorder)
        self.background("starting video review", fn)

    def selected_job(self):
        chosen = self.jobs_tree.selection()
        if not chosen:
            raise Problem("Pick a job.")
        return chosen[0]

    def cancel_job(self):
        job = self.project.jobs.get(self.selected_job())
        if job:
            job.cancel()

    def show_log(self):
        tk = self.tk
        job_id = self.selected_job()
        path = self.project.root / "jobs" / job_id / "log.txt"
        win = tk.Toplevel(self.root)
        win.title(f"Job {job_id}")
        text = tk.Text(win, width=120, height=40)
        text.pack(fill="both", expand=True)
        text.insert("end", path.read_text() if path.exists() else "(no output yet)")
        text.see("end")

    def refresh_jobs(self):
        tree = self.jobs_tree
        selected = tree.selection()
        tree.delete(*tree.get_children())
        recent = self.project.job_history(limit=50)
        for status in recent:
            live = self.project.jobs.get(status["id"])
            if status["state"] == "running" and not live:
                status["state"] = "stopped"   # from a GUI that has since closed
            tree.insert("", "end", iid=status["id"], text=status["id"], values=(
                status["kind"], status.get("model") or "", status["state"],
                f"{status['progress']:.0%}", status.get("message", "")))
        for iid in selected:
            if tree.exists(iid):
                tree.selection_add(iid)
        finished = {s["id"] for s in recent if s["state"] == "done"}
        if finished - getattr(self, "seen_done", set()):
            self.seen_done = finished
            self.refresh_models()

    # ------------------------------------------------------------- Models

    def build_models(self):
        tk, ttk = self.tk, self.ttk
        tab = ttk.Frame(self.tabs, padding=8)
        self.tabs.add(tab, text="Models")
        self.models_tree = ttk.Treeview(tab, columns=("dataset", "onnx", "selected", "scores"), height=8)
        for column, text, width in (("#0", "model", 70), ("dataset", "dataset", 70),
                                    ("onnx", "exported", 70), ("selected", "selected because", 300),
                                    ("scores", "held-out and video results", 600)):
            self.models_tree.heading(column, text=text)
            self.models_tree.column(column, width=width, stretch=column == "scores")
        self.models_tree.pack(fill="x")
        ttk.Button(tab, text="Select model…", command=self.guarded(self.select)).pack(anchor="w", pady=4)
        install = ttk.LabelFrame(tab, text="Install as a custom detector", padding=8)
        install.pack(fill="both", expand=True, pady=6)
        row = ttk.Frame(install)
        row.pack(fill="x")
        ttk.Label(row, text="Detector name").pack(side="left")
        self.detector_var = tk.StringVar()
        ttk.Entry(row, textvariable=self.detector_var, width=20).pack(side="left", padx=4)
        ttk.Label(row, text="   confidence").pack(side="left")
        self.confidence_var = tk.DoubleVar(value=0.5)
        self.confidence_label = ttk.Label(row, text="0.50", width=5)
        ttk.Scale(row, from_=0.1, to=0.95, variable=self.confidence_var, length=200,
                  command=lambda v: self.confidence_label.configure(text=f"{float(v):.2f}")).pack(side="left")
        self.confidence_label.pack(side="left")
        ttk.Button(row, text="Install", command=self.guarded(self.install)).pack(side="left", padx=8)
        ttk.Button(row, text="List cameras", command=self.guarded(self.load_cameras)).pack(side="left")
        self.camera_modes = ttk.Frame(install)
        self.camera_modes.pack(fill="x", pady=6)
        self.mode_vars = {}
        self.cameras = []
        ttk.Label(install, foreground="#555", wraplength=1000, justify="left", text=(
            "Installing copies the exported model to the recorder as kilix-detect-NAME and sets "
            "each camera's mode: motion runs on movement, live on the whole frame every few "
            "seconds, sweep over retained video afterwards. Apply changes in the camera manager "
            "to start it.")).pack(anchor="w")

    def refresh_models(self):
        tree = self.models_tree
        selected = self.project.selected()
        tree.delete(*tree.get_children())
        versions = []
        for info in self.project.models():
            versions.append(info["version"])
            dataset = (info.get("manifest") or {}).get("dataset") or ""
            reason = (info.get("selection") or {}).get("reason", "")
            tree.insert("", "end", iid=info["version"], text=info["version"], values=(
                dataset, "yes" if info["onnx"] else "no",
                ("★ " if info["version"] == selected else "") + reason, model_summary(info)))
        exported = [i["version"] for i in self.project.models() if i["onnx"]]
        self.proposal_model["values"] = exported
        if exported and self.model_for_proposals.get() not in exported:
            self.model_for_proposals.set(selected if selected in exported else exported[-1])
        self.base_box["values"] = ["COCO YOLOX-s"] + versions
        if not self.detector_var.get():
            self.detector_var.set(self.project.name)

    def refresh_install(self):
        for child in self.camera_modes.winfo_children():
            child.destroy()
        self.mode_vars.clear()
        for i, camera in enumerate(self.cameras):
            var = self.tk.StringVar(value="keep current")
            self.mode_vars[camera] = var
            self.ttk.Label(self.camera_modes, text=camera).grid(row=i // 4, column=(i % 4) * 2, sticky="e", padx=4)
            self.ttk.Combobox(self.camera_modes, textvariable=var, values=MODES, state="readonly",
                              width=8).grid(row=i // 4, column=(i % 4) * 2 + 1, sticky="w", padx=4)

    def select(self):
        from tkinter import simpledialog
        chosen = self.models_tree.selection()
        if not chosen:
            raise Problem("Pick a model.")
        note = simpledialog.askstring("Select model", "Why this one? (kept with the model)",
                                      parent=self.root)
        if note:
            self.project.select(chosen[0], note)
            self.refresh()

    def install(self):
        project = self.need_project()
        version = (self.models_tree.selection() or [project.selected()])[0]
        if not version:
            raise Problem("Pick or select a model.")
        cameras = {c: v.get() for c, v in self.mode_vars.items() if v.get() != "keep current"}
        detector = self.detector_var.get().strip()
        confidence = float(self.confidence_var.get())

        def fn(progress, cancel):
            return project.install(version, detector, cameras, self.settings, self.recorder, confidence)
        from tkinter import messagebox
        self.background("installing", fn, lambda text: messagebox.showinfo("Installed", text, parent=self.root))

    # ---------------------------------------------------------- Sightings

    def build_sightings(self):
        tk, ttk = self.tk, self.ttk
        tab = ttk.Frame(self.tabs, padding=8)
        self.tabs.add(tab, text="Sightings")
        row = ttk.Frame(tab)
        row.pack(fill="x")
        ttk.Label(row, text="Camera").pack(side="left")
        self.sight_var = tk.StringVar()
        self.sight_camera = ttk.Combobox(row, textvariable=self.sight_var, width=20)
        self.sight_camera.pack(side="left", padx=4)
        ttk.Button(row, text="Refresh", command=self.guarded(self.sightings)).pack(side="left")
        ttk.Button(row, text="Pull checked sightings into Label",
                   command=self.guarded(self.pull_sightings)).pack(side="left", padx=6)
        ttk.Button(row, text="Import verdicts from the camera wall",
                   command=self.guarded(self.import_verdicts)).pack(side="left")
        self.sight_tree = ttk.Treeview(tab, columns=("camera", "label", "detector", "verdict"),
                                       selectmode="extended")
        for column, text, width in (("#0", "when", 180), ("camera", "camera", 120),
                                    ("label", "label", 160), ("detector", "detector", 160),
                                    ("verdict", "your verdict", 200)):
            self.sight_tree.heading(column, text=text)
            self.sight_tree.column(column, width=width)
        self.sight_tree.pack(fill="both", expand=True, pady=6)
        ttk.Label(tab, foreground="#555", wraplength=1000, justify="left", text=(
            "What installed detectors reported recently. Pull a selection into Label: each "
            "comes back with the model's proposals to accept, correct or reject, which is "
            "how the dataset grows where the model is weakest.")).pack(anchor="w")

    def sightings(self):
        project = self.need_project()
        detector = self.detector_var.get().strip() or project.name

        camera = self.sight_var.get().strip()

        def fn(progress, cancel):
            return self.recorder.archive("findings", camera, detector)

        def done(rows):
            tree = self.sight_tree
            tree.delete(*tree.get_children())
            for i, row in enumerate(r for r in rows or [] if len(r) >= 4):
                cam, at, label, name = row[:4]
                verdict = row[5] if len(row) > 5 else ""
                said = ("right" if verdict == "agree" else
                        f"wrong: {row[6]}" if verdict and row[6] else "wrong" if verdict else "")
                if name == detector and (not camera or cam == camera):
                    tree.insert("", "end", iid=f"{i}", text=stamp(at), values=(cam, label, name, said),
                                tags=(json.dumps([cam, at, row[4] if len(row) > 4 else 0, label]),))
        self.background("reading sightings", fn, done)

    def import_verdicts(self):
        project = self.need_project()
        detector = self.detector_var.get().strip() or project.name

        def fn(progress, cancel):
            return project.import_verdicts(self.recorder, detector, progress, cancel)

        def done(outcome):
            self.message("Verdicts: " + (", ".join(f"{n} {k}" for k, n in outcome.items())
                                         or "none new"))
            self.filter_var.set("all")
        self.background("importing verdicts", fn, done)

    def pull_sightings(self):
        project = self.need_project()
        picked = [json.loads(self.sight_tree.item(i)["tags"][0]) for i in self.sight_tree.selection()]
        if not picked:
            raise Problem("Select some sightings.")
        model = project.selected()

        def fn(progress, cancel):
            added = []
            for index, (camera, at, finding, label) in enumerate(picked):
                if cancel.is_set():
                    break
                stamp = f"{finding}|{at}" if finding else at
                data = self.recorder.archive("finding_frame", camera, stamp)
                image_id, _ = project.add_frame(data, camera, at, "finding", label)
                added.append(image_id)
                progress((index + 1) / len(picked), f"{index + 1}/{len(picked)}")
            if model and added:
                project.propose(model, added, self.settings)
            return len(added)

        def done(count):
            self.filter_var.set("review" if model else "todo")
            self.tabs.select(1)
            self.message(f"{count} sightings ready to review.")
        self.background("pulling sightings", fn, done)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="kilix-nvr train", description=__doc__.split("\n\n")[0])
    parser.add_argument("project", nargs="?", help="Open this training project")
    parser.add_argument("--list", action="store_true", help="List training projects and exit")
    parser.add_argument("--auto", action="store_true",
                        help="Retrain automatically from camera-wall verdicts (no GUI)")
    parser.add_argument("--once", action="store_true", help="With --auto: one look, then exit")
    parser.add_argument("--detector", help="With --auto: the installed detector (default: project)")
    parser.add_argument("--every", type=int, default=120, help="With --auto: seconds between looks")
    args = parser.parse_args(argv)
    if args.list:
        for name in training.projects():
            print(name)
        return 0
    if args.auto:
        if not args.project:
            parser.error("--auto needs a project")
        try:
            auto = training.Auto(training.Project(args.project), detector=args.detector,
                                 log=lambda text: print(text, flush=True))
            if args.once:
                print(auto.step(), flush=True)
            else:
                auto.loop(args.every)
        except Problem as exc:
            print(f"kilix-nvr train: {exc}", file=sys.stderr)
            return 1
        return 0
    import tkinter as tk
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        print(f"kilix-nvr train needs a display: {exc}", file=sys.stderr)
        return 1
    try:
        App(root, args.project)
    except Problem as exc:
        root.destroy()
        print(f"kilix-nvr train: {exc}", file=sys.stderr)
        return 1
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())

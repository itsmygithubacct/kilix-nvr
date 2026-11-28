"""Run the Kilix desktop's shared file-manager Save As dialog in this pane."""
import os
from pathlib import Path
import shutil
import sys


def main(filename, result):
    roots = [Path(p) for p in (os.environ.get("KILIX_HOME"), "/usr/share/kilix",
                              "/usr/local/share/kilix") if p]
    if command := shutil.which("kilix"):
        roots.append(Path(command).resolve().parent)
    desktop = next((root / "desktop" for root in roots
                    if (root / "desktop/filedialog.py").is_file()), None)
    if desktop is None:
        raise SystemExit("Kilix desktop file manager is unavailable.")
    sys.path.insert(0, str(desktop))
    from main import Desk, DeskTerm
    import filedialog

    class PickerDesktop(Desk):
        def _first_run_help(self):
            pass  # The standalone dialog has no desktop onboarding flow.

        def play_sound(self, *args, **kwargs):
            pass

    desk = PickerDesktop(term=DeskTerm(), draw_cursor=True)
    downloads = Path.home() / "Downloads"
    downloads.mkdir(exist_ok=True)

    def finish(path):
        if path:
            Path(result).write_text(path)
        desk.quit()

    filedialog.save_file(desk, "Save As", finish, start=str(downloads), filename=filename)
    blocking = os.get_blocking(desk.term.fd)
    sys.stdout.write("\033[22;0t")
    sys.stdout.flush()
    try:
        desk.run()
    finally:
        os.set_blocking(desk.term.fd, blocking)
        sys.stdout.write("\033[23;0t")
        sys.stdout.flush()


if __name__ == "__main__":
    main(*sys.argv[1:])

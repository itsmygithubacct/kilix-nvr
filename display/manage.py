"""Manage camera streams and recording policies on this recorder."""

import argparse
import getpass
import json
import re
import subprocess
import sys

from camera_config import Manager, Problem


def get_streams(stdin):
    if stdin:
        lines = sys.stdin.read().splitlines()
        if not 1 <= len(lines) <= 2:
            raise Problem(
                "Supply a main URL on line one and an optional substream URL on line two."
            )
        return (lines + [""])[:2]
    if not sys.stdin.isatty():
        raise Problem(
            "Use --stdin to supply stream URLs without an interactive terminal."
        )
    return [
        getpass.getpass("Main RTSP URL (hidden): "),
        getpass.getpass("Substream URL (optional, hidden): "),
    ]


MENU_ACTIONS = (
    "Configure", "Edit streams", "Check video", "Remove", "Paint motion mask",
    "List zones", "Add zone", "Paint zones", "Remove zone", "Apply changes", "Adopt", "Detectors",
    "Enable motion", "Disable motion")


def menu_action(value):
    if value in MENU_ACTIONS or re.fullmatch(r"(Use|Stop) detector [a-z0-9_-]{1,31}", value):
        return value
    raise argparse.ArgumentTypeError(f"unknown action {value!r}")


def main():
    parser = argparse.ArgumentParser(prog="kilix nvr camera", description=__doc__)
    subs = parser.add_subparsers(dest="action")
    for action, helptext in (
        ("list", "Show stream and policy status"),
        ("tui", "Open terminal manager"),
        ("gui", "Open graphical manager"),
        ("apply", "Reload the active shared recorder; briefly interrupts capture"),
    ):
        sub = subs.add_parser(action, help=helptext)
        if action == "tui":
            sub.add_argument("name", nargs="?", help="Open options for this camera")
            sub.add_argument("--action", dest="menu_action", type=menu_action,
                             metavar="ACTION", help="; ".join(MENU_ACTIONS)
                             + "; Use detector NAME; Stop detector NAME")
        if action == "list":
            sub.add_argument("--json", action="store_true")
    for action, helptext in (
        ("add", "Register with continuous recording, motion on and 14 days of retention"),
        ("streams", "Replace main and optional substream URLs"),
        ("configure", "Save recording and detection settings"),
        ("remove", "Unregister camera; preserve footage"),
        ("check", "Check for fresh video"),
    ):
        sub = subs.add_parser(action, help=helptext)
        sub.add_argument("name")
        if action in ("add", "streams"):
            group = sub.add_mutually_exclusive_group()
            group.add_argument(
                "--stdin", action="store_true", help="Read URLs from standard input"
            )
            if action == "add":
                group.add_argument(
                    "--existing",
                    action="store_true",
                    help="Adopt an existing kilix-rtsp definition",
                )
        if action == "configure":
            sub.add_argument(
                "settings",
                nargs="+",
                metavar="KEY=VALUE",
                help="record, motion, detect, audio, sound_events, strict_decode, retain_days, retain_mode, alert_labels, alert_zones, car_repeat_seconds, detection_labels, sound_labels, sound_thresholds, snapshot_days, video_days, min_score, threshold, objects, mask or zones",
            )
        if action == "remove":
            sub.add_argument(
                "--yes", action="store_true", help="Confirm removal in a script"
            )
    args = parser.parse_args()
    mgr = Manager()
    action = args.action or ("tui" if sys.stdin.isatty() else "list")
    if action in ("tui", "gui"):
        from manage_ui import interface

        return interface(mgr, action, getattr(args, "name", None), getattr(args, "menu_action", None))
    if action == "list":
        rows = mgr.list()
        if getattr(args, "json", False):
            print(json.dumps(rows))
            return
        if not rows:
            print("No cameras. Run kilix nvr camera add NAME.")
            return
        print(f"{'CAMERA':<20} {'STREAM':<9} {'RECORD':<11} {'MOTION':<7} RETENTION")
        for name, row in rows.items():
            pol = row["policy"] or {}
            print(
                f"{name:<20} {('set' if row['stream'] else 'missing'):<9} {pol.get('record', 'no policy'):<11} {pol.get('motion', '—'):<7} {pol.get('retain_days', '—')}"
            )
        return
    if action == "apply":
        print(mgr.apply())
        return
    if action == "configure":
        print(mgr.configure(args.name, args.settings))
        return
    if action == "check":
        print(mgr.check(args.name))
        return
    if action == "remove" and not args.yes:
        if not sys.stdin.isatty() or input(
            f"Remove {args.name} and keep its footage? [y/N] "
        ).lower() not in ("y", "yes"):
            raise Problem("Removal cancelled.")
    urls = (
        get_streams(args.stdin)
        if action in ("add", "streams") and not getattr(args, "existing", False)
        else None
    )
    print(mgr.change(action, args.name, urls))


if __name__ == "__main__":
    try:
        main()
    except (Problem, OSError, subprocess.SubprocessError, EOFError) as exc:
        sys.exit(str(exc))
    except KeyboardInterrupt:
        sys.exit(130)

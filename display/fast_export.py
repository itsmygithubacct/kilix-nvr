"""Export a stretch of retained footage, optionally sped up into a timelapse.

`kilix-nvr export front --from 08:00 --until 18:00 --speed 60 -o day.mp4`
turns ten hours of a camera's recordings into ten minutes of video. The
footage is the same the browser's range export uses: continuous segments
wherever they cover an instant, event clips filling the rest, gaps left out.
"""
import argparse
import datetime as dt
import math
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import web_archive as media

FPS = 30
MAX_SPEED = 3600


def parse_time(text, day=None):
    """Unix seconds, an ISO date and time, or HH:MM[:SS] on `day` (today when
    None), read in the recorder's local time."""
    text = text.strip()
    try:
        value = float(text)
    except ValueError:
        pass
    else:
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"not a time: {text}")
        return value
    try:
        clock = dt.time.fromisoformat(text)
    except ValueError:
        try:
            moment = dt.datetime.fromisoformat(text.replace(" ", "T", 1))
        except ValueError:
            raise ValueError(f"not a time: {text}") from None
    else:
        moment = dt.datetime.combine(day or dt.date.today(), clock)
    return moment.timestamp()


def even(value):
    return int(value) + int(value) % 2


def render(camera, start, end, speed, output, fps=FPS, width=0, every_frame=False):
    """Write the footage between start and end, `speed` times faster, to
    `output` (MP4, H.264). At 1x it is the ordinary export, sound included;
    sped up it is silent. Returns the seconds of footage covered."""
    if not (1 <= speed <= MAX_SPEED):
        raise ValueError(f"speed is 1 to {MAX_SPEED}")
    if not (1 <= fps <= 60):
        raise ValueError("fps is 1 to 60")
    if width and not (16 <= width <= 7680):
        raise ValueError("width is 16 to 7680 pixels")
    output = Path(output)
    folder = output.resolve().parent
    with tempfile.TemporaryDirectory(dir=folder, prefix=".kilix-export-") as tmp:
        tmp = Path(tmp)
        if speed == 1:
            made = media.export(camera, start, end, tmp)
            covered = sum(finish - begin for begin, finish, *_ in media.cuts(camera, start, end))
        else:
            made, covered = timelapse(camera, start, end, speed, tmp, fps, width, every_frame)
        os.chmod(made, 0o600)
        os.replace(made, output)
    return covered


def timelapse(camera, start, end, speed, folder, fps, width, every_frame):
    pieces_of = media.cuts(camera, start, end)
    w, h = pieces_of[0][4:6]
    if width:
        w, h = width, h * width / w
    w, h = even(w), even(h)
    # One decoder over every piece, so a day of minute-long segments is one
    # process rather than hundreds. The concat demuxer joins them on one
    # clock; the gaps between them are already left out.
    listing = folder / "pieces.txt"
    with listing.open("w") as out:
        for begin, finish, file, at, *_ in pieces_of:
            quoted = str(file).replace("'", "'\\''")
            out.write(f"file '{quoted}'\ninpoint {begin - at:.3f}\noutpoint {finish - at:.3f}\n")
    # Each output frame shows the footage `speed / fps` seconds after the
    # last. Once that is a second or more, keyframes alone carry enough
    # pictures: decoding only them is what makes a day at 60x take minutes
    # rather than the day's worth of decoding.
    keyframes = not every_frame and speed / fps >= 1
    made = folder / "timelapse.mp4"
    media.ffmpeg(
        "-f", "concat", "-safe", "0",
        *(["-skip_frame", "nokey"] if keyframes else []),
        "-i", listing, "-map", "0:v:0", "-an",
        "-vf", f"setpts=(PTS-STARTPTS)/{speed},fps={fps},"
               f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
               f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1",
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-threads", "2", "-movflags", "+faststart", made,
        timeout=6 * 3600)
    return made, sum(finish - begin for begin, finish, *_ in pieces_of)


def main(argv=None):
    p = argparse.ArgumentParser(
        prog="kilix-nvr export",
        description="Export a camera's retained footage between two times, "
                    "optionally sped up into a timelapse.")
    p.add_argument("camera")
    p.add_argument("--from", dest="start", required=True,
                   help="start: HH:MM[:SS] (on --date), YYYY-MM-DDTHH:MM or Unix seconds")
    p.add_argument("--until", dest="end", required=True, help="end, in the same forms")
    p.add_argument("--date", help="the day HH:MM times are on (default today)")
    p.add_argument("--speed", type=float, default=1,
                   help=f"how many times faster than real time, 1 to {MAX_SPEED} (default 1)")
    p.add_argument("--fps", type=int, default=FPS, help=f"frames per second when sped up (default {FPS})")
    p.add_argument("--width", type=int, default=0, help="scale to this width (default: the camera's)")
    p.add_argument("--every-frame", action="store_true",
                   help="decode every frame, not only keyframes, when sped up")
    p.add_argument("-o", "--output", help="MP4 to write (default CAMERA-FROM-xSPEED.mp4)")
    args = p.parse_args(argv)
    if Path(args.camera).name != args.camera or args.camera not in media.cameras():
        raise ValueError(f"no camera named {args.camera!r}")
    day = dt.date.fromisoformat(args.date) if args.date else None
    start, end = parse_time(args.start, day), parse_time(args.end, day)
    if end <= start and ":" in args.end and "-" not in args.end and not args.date:
        end += 86400   # 22:00 to 06:00 runs past midnight
    if end <= start:
        raise ValueError("--until must be after --from")
    output = args.output or "{}-{}-x{:g}.mp4".format(
        args.camera, dt.datetime.fromtimestamp(start).strftime("%Y-%m-%d_%H-%M"), args.speed)
    covered = render(args.camera, start, end, args.speed, output, args.fps, args.width,
                     args.every_frame)
    print(f"{output}: {covered:.0f}s of footage at {args.speed:g}x")


if __name__ == "__main__":
    os.umask(0o077)
    try:
        main()
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(f"kilix-nvr export: {exc}")
    except KeyboardInterrupt:
        sys.exit(130)

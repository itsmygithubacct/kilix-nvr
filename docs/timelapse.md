# Timelapse

Scheduled capture requires `kilix-nvr timelapse install-timer` or another scheduler running `timelapse capture`. The default schedule is one still per day at 15:00 when recorded video covers that time.

    kilix-nvr timelapse                         # each camera's times and picture count
    kilix-nvr timelapse set driveway --at 09:00,15:00
    kilix-nvr timelapse set garden --per-day 24          # hourly, from 00:00
    kilix-nvr timelapse set sideyard --per-day 2 --start 07:30
    kilix-nvr timelapse set default --at 12:00            # every camera without its own times
    kilix-nvr timelapse set cam-b --off                      # (--on resumes)
    kilix-nvr timelapse play driveway --fps 8 --since 2026-12-01
    kilix-nvr timelapse export driveway driveway.mp4

Stills are cut from the recorder's own segments, so no second camera
session is opened. `kilix-nvr timelapse capture` takes every due still of
the last two days whose video still exists; `kilix-nvr timelapse
install-timer` runs it every 10 minutes from a systemd user timer, which
is well inside the two hours of video even a motion-clips camera keeps.
A still is taken from the segment that contains its instant, by the
wall-clock times in the segment index (see [segments.md](segments.md)),
not by assuming segments are a nominal length. Where no segment contains
it, for example a recorder restart at 15:00, the nearest frame up to 5
seconds away is used: the last frame before the gap or the first after
it. With nothing that close, once later footage shows the recorder moved
past the instant, the run prints `<camera> <date> <time> skipped: no
footage`. That is not a failure, and the slot is looked at again on each
run while it is in the two-day catch-up window.
A camera whose still cannot be taken is reported on standard error (with
FFmpeg's message, indented) and retried on the next run; every other
camera still gets its pictures, and the run exits 1 once all are tried.
Stills are full-range JPEGs whatever range the camera's H.264 uses.

On the camera wall, right-click a camera and choose **Timelapse**: the
video is rendered where the pictures are (over SSH for a remote recorder)
and plays in the camera pane at 8 pictures a second, looping.

Stills are stored under `<KILIX_NVR_HOME>/timelapse/<camera>/` and
settings in `state/timelapse.json`. Retention never deletes them.

## A stretch of footage, sped up

`kilix-nvr export` turns any retained interval into an MP4, at real time or
sped up. A working day at 60x is ten minutes of video:

    kilix-nvr export driveway --from 08:00 --until 18:00 --speed 60 -o day.mp4
    kilix-nvr export driveway --date 2026-12-01 --from 08:00 --until 18:00 --speed 60
    kilix-nvr export driveway --from 2026-12-01T22:00 --until 2026-12-02T06:00 --speed 600
    kilix-nvr export driveway --from 08:00 --until 08:05 -o visitor.mp4    # real time

Times are the recorder's local time: `HH:MM[:SS]` on `--date` (today by
default; an end before the start runs past midnight), a full
`YYYY-MM-DDTHH:MM`, or Unix seconds. `--speed` is 1 to 3600. The footage is
the same the browser's range export uses: continuous segments wherever
they cover an instant, event clips filling the rest, and gaps left out, so
a night with no recordings does not become minutes of black.

At real time the export keeps the sound. Sped up it is silent H.264 at
`--fps` (default 30) frames a second, at the camera's size unless `--width`
says otherwise. When each output frame stands for a second or more of
footage (`speed / fps >= 1`) only keyframes are decoded, which is what makes
a day at 60x take minutes; a camera with a long keyframe interval then
repeats pictures, and `--every-frame` decodes everything instead. The file
is written beside the output under a temporary name and renamed when
complete, mode 0600. Without `-o` it is named after the camera, start and
speed in the current directory.

The browser's **Export MP4** form has the same choice as **Speed**.

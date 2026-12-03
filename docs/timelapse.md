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

On the camera wall, right-click a camera and choose **Timelapse**: the
video is rendered where the pictures are (over SSH for a remote recorder)
and plays in the camera pane at 8 pictures a second, looping.

Stills are stored under `<KILIX_NVR_HOME>/timelapse/<camera>/` and
settings in `state/timelapse.json`. Retention never deletes them.

# Segment files and their index

The recorder's segments, and the hidden index beside them, are a **stable
public format**. Programs outside kilix-nvr may read them directly to find
footage by wall-clock time without going through the recorder. Everything
on this page is pinned by `tests/test_segment_contract.c`; a change to any
of it fails the build. If the format ever has to change, the version number
in the index's first line changes with it and this page says so.

## Where

    <KILIX_NVR_HOME>/segments/<camera>/
        20261202T101500Z-3fa2c901-000000.mkv
        20261202T101500Z-3fa2c901-000001.mkv
        .20261202T101500Z-3fa2c901.kseg

## Sessions and names

Each start of a camera's recording process is one **session**. Its name is

    YYYYmmddTHHMMSSZ-xxxxxxxx

the UTC time (to the second) the session began, a `-`, and eight lowercase
hexadecimal digits chosen at random. No two sessions in one directory share
a name. The time in the name is only when the *session* began, never when a
segment began: read times from the index.

Segments of a session are numbered from zero in the order they were
written:

    <session>-NNNNNN.mkv

`NNNNNN` is the decimal number, zero-padded to at least six digits (after
999999 it simply grows). Segments are Matroska, with each file's timestamps
starting at zero.

Files named `YYYY-mm-dd_HH.MM.SS.mkv` are footage from before sessions
existed; their start is the local time in the name and they have no index.

## The index: `.<session>.kseg`

A text file, append-only, one record per line. Every line ends in `\n`
(LF); fields are separated by exactly one space; numbers are decimal
integers without sign or padding.

    kilix-segments 1 <session>
    open <n> <start_ns>
    done <n> <start_ns> <end_ns>

- The first line is the header. `1` is the format version.
- `open n start_ns`: segment *n* was opened.
- `done n start_ns end_ns`: segment *n* is closed and will not change
  again. `start_ns` repeats the `open` line's value.

**Units**: `start_ns` and `end_ns` are wall-clock nanoseconds since the Unix
epoch (UTC, `CLOCK_REALTIME`). `start_ns` is when the muxer created the file
(the filesystem's birth time; where the filesystem has none, when the
recorder first saw it, within its poll interval). Inside a session, a
segment's `end_ns` is the next segment's `start_ns`, because the muxer closes
one file and opens the next together. The last segment of a session ends at
its file's last write. The media timestamps inside a file run on the
camera's clock. The first segment can include pictures buffered during
input analysis before the file opened. The recorder limits the initial
frame rate probe on RTSP inputs to reduce this offset. Media duration
can still differ from the indexed wall-clock interval, particularly
after a reconnect.

Lines appear in the order things happened: `open 0`, then `done 0` and
`open 1` together when segment 1 appears, and so on, with `done` for the
last segment when the session ends.

## Liveness and crashes

- While a session runs, its index is held with an exclusive `flock()` by the
  recorder and its ffmpeg child. A reader that can take a shared lock on it
  knows the session is over. Readers that do not lock can rely on `done`
  lines alone: a segment with a `done` line is finished.
- Only the highest-numbered segment of a live session can still be growing.
- Each line is written whole and synced before the next. A writer killed
  mid-write can leave a last line without `\n`: ignore it.
- After a crash the last segment has an `open` line but no `done`. The next
  session started in the same directory seals the dead one: it ends a torn
  line with `\n` where it stands, then appends `done n start_ns end_ns` for
  each segment without one, `end_ns` being that file's last write. A reader
  must therefore skip any line that does not match the grammar above, and
  may see a `done` line with no `open` line before it.
- Retention deletes segment files but never rewrites an index. A finished
  session's index is removed once none of its segments is left.
- A transient `.<session>.kseg.<pid>.tmp` exists for an instant while a
  session claims its name; ignore it.

## Reading it

A minimal reader for finished footage: list `*.kseg` in the camera
directory, take the session from the file name, and for each line matching
`^done ([0-9]+) ([0-9]+) ([0-9]+)$` map `<session>-<n zero-padded to 6>.mkv`
to `[start_ns, end_ns)`, skipping numbers whose file is gone. C programs can
call `krtsp_segments_list()` from kilix-rtsp instead, which applies all of
the rules above.

The archive and browser use the indexed end when looking up a frame or
displaying a numbered recording. An interrupted file may declare a video
track but hold only audio. For files with a span of one second or less or
a size of at most 8 KiB, the reader checks up to 256 packets with FFprobe.
If the complete video fits in this sample, the reader can recover a missing
duration from packet timestamps. A file with only one video packet also
gets a decoding check. A decoding error that produces only a uniform gray
picture is treated as missing video. Clean single frames remain available.

Cached probe results follow the file's identity, size and change and
modification times. For files up to 8 KiB the reader also checks the
contents. This lets a completed recording replace an incomplete one even
when the name, length and timestamps stay the same.

The final file of a closed session can stay open while the camera stops
sending pictures. For a numbered file outside the short-file checks above,
the reader looks in the first 32 KiB for the Matroska duration tag of the
video track. It uses that time as an upper bound even if the audio or the
index continues. If the tag or frame duration is unavailable or the frame
duration rounds below one clock tick, the reader checks up to 8,192 video
packets. The web player and exporter use the same check when a file
without a container duration fills the initial 256-packet sample. A full
8,192-packet sample may be only a prefix, so it cannot shorten coverage.
With no usable measurement the index still applies.
When pruning removes the last file, earlier rotations keep their own times.

When the indexed times coincide, the reader uses the measured duration.
A positive indexed end still limits coverage. Range exports skip unreadable
headers and intervals without video. The original files and indexes stay
unchanged. A time span in the index does not guarantee that the camera
supplied every frame in it.

When exporting MP4, the player uses a 90 kHz video clock and preserves
the spacing between recorded pictures. A delayed burst can contain
several pictures within one nominal camera frame interval. Encoding in
display order also keeps the final picture in a burst within the reported
video duration. This conversion only affects exports and web playback.

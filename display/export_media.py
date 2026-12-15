"""Copy the selected archive file or wall snapshot to an operator-selected path."""
from pathlib import Path
import datetime
import os
import shlex
import shutil
import subprocess
import tempfile
import urllib.parse
import urllib.request


def media_item(sources, camera, selection, local_events):
    if selection[0] == "snapshot":
        return "snapshot", selection[1], ".jpg"
    if selection[0] == "event":
        event = selection[1]
        stamp = event[1]
        # Without a configured Frigate every event is this recorder's.
        frigate = bool(sources.api) and event not in local_events
        if frigate:
            eid = sources.object_ids[False].get(event) or sources.object_ids[True].get(event)
            if eid:
                url = sources.api + "/api/events/" + urllib.parse.quote(eid, safe="") + "/clip.mp4"
                return "Frigate", url, ".mp4"
        origin = "Frigate" if frigate else "Kilix"
        rows = sources.history(camera, origin, max(0, stamp - 60))
        matching = [r for r in rows if r[0] <= stamp < r[1]]
        if not matching:
            raise FileNotFoundError("The footage for this detection is no longer available.")
        row = min(matching, key=lambda r: (r[2] != "Motion clip", r[2] == "Partial clip",
                                           abs(r[0] - stamp)))
    else:
        row = selection[1]
    return row[4], row[3], Path(row[3]).suffix or ".mkv"


def suggested_name(camera, stamp, suffix):
    date = datetime.datetime.fromtimestamp(stamp).strftime("%Y-%m-%d_%H-%M-%S")
    return f"{Path(camera).name}-{date}{suffix}"


def copy_media(item, destination, sources):
    origin, source, _ = item
    destination = Path(destination)
    if origin == "Kilix" and not sources.host and destination.exists() and os.path.samefile(source, destination):
        raise ValueError("Choose a different destination from the original recording.")
    with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".kilix-export-", delete=False) as out:
        temp = Path(out.name)
        try:
            if origin == "snapshot":
                source.save(out, format="JPEG", quality=95)
            elif origin == "Frigate":
                if not sources.api:
                    raise FileNotFoundError("No Frigate is configured")
                with urllib.request.urlopen(source, timeout=30) as stream:
                    size = stream.headers.get("Content-Length")
                    shutil.copyfileobj(stream, out)
                    if size and out.tell() != int(size):
                        raise OSError("Incomplete video download.")
            elif sources.host and origin != "Timelapse":
                subprocess.run(sources.ssh + [shlex.join(["cat", "--", source])], stdout=out,
                               stderr=subprocess.DEVNULL, check=True, timeout=180)
            else:
                with open(source, "rb") as stream:
                    shutil.copyfileobj(stream, out)
            if not out.tell():
                raise OSError("The selected file is empty.")
            out.flush()
            os.fsync(out.fileno())
            os.replace(temp, destination)
        finally:
            temp.unlink(missing_ok=True)

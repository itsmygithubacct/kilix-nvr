"""One description of events and findings, for MQTT messages and the HTTP API.

Rows are sqlite3.Row objects from the recorder's event index.
"""

# An event's detections by label and zone: boxed rows are objects, the
# others sound classes.  Loiter rows restate an object's dwell in a zone.
DETECTIONS = """SELECT label, zone, MAX(score) AS score, (track>0 OR w>0) AS boxed
    FROM detection WHERE event=? AND label<>'loiter'
    GROUP BY label, zone, (track>0 OR w>0)"""


def summarize(db, row):
    """describe_event() for an event row, reading its detections."""
    objects, sounds = {}, {}
    for found in db.execute(DETECTIONS, (row["id"],)):
        target = objects if found["boxed"] else sounds
        target[found["label"]] = max(found["score"], target.get(found["label"], 0.0))
    snapshot = db.execute("SELECT path FROM snapshot WHERE event=?", (row["id"],)).fetchone()
    return describe_event(db, row, objects, sounds, snapshot[0] if snapshot else None)


def describe_event(db, row, objects, sounds, snapshot):
    """Frigate's event fields where they have a meaning here."""
    keys = row.keys()
    zones = sorted({z for z, in db.execute(
        "SELECT DISTINCT zone FROM detection WHERE event=? AND zone<>''", (row["id"],))})
    if objects:
        label = max(objects, key=objects.get)
        kind = "object"
    elif sounds:
        label = max(sounds, key=sounds.get)
        kind = "sound"
    elif row["trigger"] == 2:
        found = db.execute("SELECT label FROM finding WHERE event=? ORDER BY score DESC LIMIT 1",
                           (row["id"],)).fetchone()
        label, kind = (found[0] if found else "custom"), "custom"
    else:
        label, kind = "motion", "motion"
    media = {kind for kind, in db.execute("SELECT kind FROM media WHERE event=?", (row["id"],))}
    score = max([*objects.values(), *sounds.values(), 0.0])
    return dict(id=str(row["id"]), camera=row["camera"], label=label, sub_label=None,
                kind=kind, score=score, top_score=score,
                start_time=row["started"], end_time=row["ended"] or None,
                labels=sorted(objects), sounds=sorted(sounds),
                zones=zones, entered_zones=zones, current_zones=[],
                severity=row["severity"] if "severity" in keys else None,
                has_snapshot=bool(snapshot), has_clip="clip" in media,
                has_partial_clip="partial" in media, false_positive=False)


def describe_finding(row):
    return dict(id=f"finding-{row['id']}", camera=row["camera"], label=row["label"],
                sub_label=row["detector"], kind="custom", score=row["score"],
                top_score=row["score"], start_time=row["at"], end_time=row["at"],
                labels=[row["label"]], sounds=[], zones=[], entered_zones=[], current_zones=[],
                severity=row["severity"] or None, event=row["event"] or None,
                has_snapshot=False, has_clip=False, false_positive=False)

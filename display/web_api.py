"""Read-only JSON API of `kilix-nvr web`, under /api/v1/.

Clients authenticate with a bearer token from `kilix-nvr web token add`, or
with a browser session.  Every route is GET; nothing here changes the
recorder or its index.  docs/web.md lists the routes.
"""
import re
import sqlite3
import time
from contextlib import contextmanager
from urllib.parse import quote, unquote

import web_archive as media
from event_json import describe_finding, summarize

LIMIT_MAX = 1000
EVENT = re.compile(r"/api/v1/events/(\d{1,18})(/snapshot\.jpg|/clip\.mp4)?")
FINDING = re.compile(r"/api/v1/findings/(\d{1,18})/snapshot\.jpg")
LATEST = re.compile(r"/api/v1/cameras/([^/]+)/latest\.jpg")


def page(q):
    limit = int(q.get("limit", 100))
    offset = int(q.get("offset", 0))
    if not 1 <= limit <= LIMIT_MAX or offset < 0:
        raise ValueError("limit must be 1 to 1000 and offset not negative")
    return limit, offset


def window(q):
    return float(q.get("after", 0)), float(q.get("before", 1e14))


REVIEWED = {"true": True, "1": True, "false": False, "0": False}


def reviewed_filter(q):
    """reviewed=true|false (or 1|0); absent means either."""
    if "reviewed" not in q:
        return None
    try:
        return REVIEWED[q["reviewed"].lower()]
    except KeyError:
        raise ValueError("reviewed must be true or false") from None


def review_state(item, row):
    """The store's review mark: when a person marked the event reviewed,
    0 (or a store from before review state) meaning nobody has."""
    marked = row["reviewed"] if "reviewed" in row.keys() else 0
    item["reviewed"] = bool(marked)
    item["reviewed_at"] = marked or None
    return item


@contextmanager
def index():
    """The read-only event index with named columns."""
    with media.index() as db:
        if db is None:
            raise FileNotFoundError("No events recorded yet")
        db.row_factory = sqlite3.Row
        yield db


def urls(item, ident):
    base = f"/api/v1/events/{ident}"
    item["snapshot_url"] = base + "/snapshot.jpg"
    item["clip_url"] = base + "/clip.mp4"
    return item


def events(q):
    limit, offset = page(q)
    after, before = window(q)
    clauses, args = ["started>=? AND started<?"], [after, before]
    for key, sql in (("camera", "camera=?"),
                     ("severity", "severity=?"),
                     ("label", "(best_label=? OR EXISTS(SELECT 1 FROM detection d "
                               "WHERE d.event=event.id AND d.label=?))"),
                     ("zone", "EXISTS(SELECT 1 FROM detection d WHERE d.event=event.id "
                              "AND d.zone=?)")):
        if q.get(key):
            clauses.append(sql)
            args.extend([q[key]] * sql.count("?"))
    reviewed = reviewed_filter(q)
    with index() as db:
        if reviewed is not None:
            have = {c[1] for c in db.execute("PRAGMA table_info(event)")}
            clauses.append("(reviewed<>0)=?" if "reviewed" in have else "0=?")
            args.append(int(reviewed))
        rows = db.execute(f"SELECT * FROM event WHERE {' AND '.join(clauses)} "
                          "ORDER BY started DESC, id DESC LIMIT ? OFFSET ?",
                          (*args, limit + 1, offset)).fetchall()
        items = [review_state(urls(summarize(db, row), row["id"]), row) for row in rows[:limit]]
    return dict(items=items, more=len(rows) > limit)


def event(ident):
    with index() as db:
        row = db.execute("SELECT * FROM event WHERE id=?", (ident,)).fetchone()
        if row is None:
            raise FileNotFoundError("No such event")
        item = review_state(urls(summarize(db, row), ident), row)
        item["objects"] = [dict(track=o["track"], label=o["label"], score=o["score"],
                                first_seen=o["first_seen"], last_seen=o["last_seen"],
                                zone=o["zone"] or None)
                           for o in db.execute("SELECT * FROM object WHERE event=? "
                                               "ORDER BY first_seen, track", (ident,))]
        item["findings"] = [f["id"] for f in db.execute(
            "SELECT id FROM finding WHERE event=? ORDER BY at, id", (ident,))]
    return item


def findings(q):
    limit, offset = page(q)
    after, before = window(q)
    clauses, args = ["f.at>=? AND f.at<?"], [after, before]
    for key in ("camera", "detector", "label"):
        if q.get(key):
            clauses.append(f"f.{key}=?")
            args.append(q[key])
    with index() as db:
        rows = db.execute(
            "SELECT f.*, IFNULL(e.severity,'') AS severity FROM finding f "
            "LEFT JOIN event e ON e.id=f.event AND f.event<>0 "
            f"WHERE {' AND '.join(clauses)} ORDER BY f.at DESC, f.id DESC LIMIT ? OFFSET ?",
            (*args, limit + 1, offset)).fetchall()
    items = []
    for row in rows[:limit]:
        item = describe_finding(row)
        item["snapshot_url"] = f"/api/v1/findings/{row['id']}/snapshot.jpg"
        items.append(item)
    return dict(items=items, more=len(rows) > limit)


def clip_span(ident):
    with index() as db:
        row = db.execute("SELECT camera, started, ended FROM event WHERE id=?",
                         (ident,)).fetchone()
    if not row:
        raise FileNotFoundError("No such event")
    end = row["ended"] or time.time()
    return row["camera"], row["started"], max(end, row["started"] + 1)


def dispatch(handler, route, q):
    """Serve one /api/v1/ request for an authenticated client."""
    if route == "/api/v1/cameras":
        return handler.reply([dict(name=name,
                                   latest_url=f"/api/v1/cameras/{quote(name, safe='')}/latest.jpg")
                              for name in handler.server.cameras()])
    if route == "/api/v1/events":
        return handler.reply(events(q))
    if route == "/api/v1/findings":
        return handler.reply(findings(q))
    match = EVENT.fullmatch(route)
    if match:
        ident, tail = int(match[1]), match[2]
        if not tail:
            return handler.reply(event(ident))
        if tail == "/snapshot.jpg":
            return handler.reply(media.thumbnail("event", ident, width=None), "image/jpeg")
        camera, start, end = clip_span(ident)
        return handler.send_export(camera, start, end, "", f'inline; filename="event-{ident}.mp4"')
    match = FINDING.fullmatch(route)
    if match:
        return handler.reply(media.thumbnail("finding", int(match[1]), width=None), "image/jpeg")
    match = LATEST.fullmatch(route)
    if match:
        camera = unquote(match[1])
        if camera not in handler.server.cameras():
            raise FileNotFoundError
        return handler.live("/api/frame", camera)
    return handler.reply("Unknown endpoint", status=404)

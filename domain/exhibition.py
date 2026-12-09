"""Schedule galleries and publish optimistic, bounded exhibit plans."""
from runtime.errors import BusinessError
from domain.archive import number, text, timepoint

MAX_GALLERIES = 6


def schedule(conn, data, role=None):
    key = text(data, "tour")
    title = text(data, "title", limit=200)
    opens, closes = timepoint(data, "opens"), timepoint(data, "closes")
    if closes <= opens or closes - opens > 90 * 86400:
        raise BusinessError("Exhibition term must be positive and no longer than ninety days", 400)
    conn.execute("INSERT INTO tours(code,title,opens,closes) VALUES(?,?,?,?)", (key, title, opens, closes))
    return {"tour": key, "title": title, "opens": opens, "closes": closes, "epoch": 0}


def find(conn, key):
    row = conn.execute("SELECT * FROM tours WHERE code=?", (key,)).fetchone()
    if not row:
        raise BusinessError("Unknown tour", 404)
    return row


def compare(tour, data):
    version = number(data, "expected", 0, 1_000_000)
    if tour["epoch"] != version:
        raise BusinessError("Tour changed while the exhibit was being prepared", code="epoch_changed")
    return version


def assign_gallery(conn, data, role=None):
    key = text(data, "tour")
    tour = find(conn, key)
    compare(tour, data)
    gallery = text(data, "gallery")
    if not conn.execute("SELECT 1 FROM recordings WHERE gallery=? AND retired=0", (gallery,)).fetchone():
        raise BusinessError("No recording is registered for the gallery")
    starts, stops = timepoint(data, "starts"), timepoint(data, "stops")
    if starts < tour["opens"] or stops > tour["closes"] or starts >= stops:
        raise BusinessError("Gallery access window must fall inside the exhibition term")
    required = data.get("required")
    if type(required) is not bool:
        raise BusinessError("Required must be boolean", 400)
    emphasis = number(data, "emphasis", 1, 5)
    existing = conn.execute("SELECT gallery FROM galleries WHERE tour=?", (key,)).fetchall()
    if len(existing) >= MAX_GALLERIES and gallery not in {row[0] for row in existing}:
        raise BusinessError("Queue contract supports up to six galleries")
    conn.execute(
        "INSERT INTO galleries VALUES(?,?,?,?,?,?) ON CONFLICT(tour,gallery) DO UPDATE "
        "SET required=excluded.required,emphasis=excluded.emphasis,starts=excluded.starts,stops=excluded.stops",
        (key, gallery, int(required), emphasis, starts, stops)
    )
    conn.execute("UPDATE tours SET epoch=epoch+1 WHERE code=?", (key,))
    return {"tour": key, "gallery": gallery, "epoch": tour["epoch"] + 1, "required": required}


def publish(conn, data, role=None):
    key = text(data, "tour")
    tour = find(conn, key)
    compare(tour, data)
    rows = conn.execute(
        "SELECT g.*, exists(SELECT 1 FROM recordings r JOIN recording_heads h ON h.recording=r.code "
        "JOIN takes t USING(recording,revision) WHERE r.gallery=g.gallery AND r.retired=0 "
        "AND h.signed<g.stops AND t.observed<g.stops AND t.expires>g.starts) AS has_audio "
        "FROM galleries g WHERE tour=?", (key,)
    ).fetchall()
    uncovered = [row["gallery"] for row in rows if row["required"] and not row["has_audio"]]
    if not rows or not any(row["has_audio"] for row in rows) or uncovered:
        raise BusinessError(f"Exhibition lacks approved coverage for {', '.join(uncovered) or 'any gallery'}")
    conn.execute("UPDATE tours SET published=1,epoch=epoch+1 WHERE code=?", (key,))
    return {"tour": key, "epoch": tour["epoch"] + 1, "published": True}


def close(conn, data, role=None):
    key = text(data, "tour")
    tour = find(conn, key)
    compare(tour, data)
    conn.execute("UPDATE tours SET published=0,epoch=epoch+1 WHERE code=?", (key,))
    return {"tour": key, "epoch": tour["epoch"] + 1, "published": False}


def active(conn, key, now):
    tour = find(conn, key)
    if not tour["published"] or not tour["opens"] <= now < tour["closes"]:
        raise BusinessError("Tour is outside its published run", code="tour_unavailable")
    galleries = {
        row["gallery"]: dict(row)
        for row in conn.execute("SELECT * FROM galleries WHERE tour=? ORDER BY gallery", (key,))
    }
    attending = {
        name: dict(row) for name, row in galleries.items() if row["starts"] <= now < row["stops"]
    }
    interruptions = conn.execute(
        "SELECT gallery,begins,until FROM gallery_closures WHERE tour=? AND until>? ORDER BY begins",
        (key, now)
    )
    for notice in interruptions:
        name = notice["gallery"]
        if name not in attending:
            continue
        if notice["begins"] <= now:
            attending.pop(name)
        else:
            attending[name]["stops"] = min(attending[name]["stops"], notice["begins"])
    return tour, galleries, attending


def describe(conn, data, role=None):
    key = text(data, "tour")
    tour = find(conn, key)
    return {"tour": dict(tour), "galleries": [
        dict(row) for row in conn.execute("SELECT * FROM galleries WHERE tour=? ORDER BY gallery", (key,))
    ]}


def interrupt(conn, data, role=None):
    key = text(data, "tour")
    tour = find(conn, key)
    compare(tour, data)
    name = text(data, "gallery")
    calendar = conn.execute("SELECT * FROM galleries WHERE tour=? AND gallery=?", (key, name)).fetchone()
    if calendar is None:
        raise BusinessError("Gallery is outside this exhibition", 404)
    start, end = timepoint(data, "begins"), timepoint(data, "until")
    if not calendar["starts"] <= start < end <= calendar["stops"]:
        raise BusinessError("Interruption must fall inside gallery opening")
    notice = text(data, "notice")
    reason = text(data, "reason", limit=300)
    conflict = conn.execute(
        "SELECT notice FROM gallery_closures WHERE tour=? AND gallery=? AND begins<? AND until>?",
        (key, name, end, start)
    ).fetchone()
    if conflict:
        raise BusinessError(f"Gallery already has overlapping notice {conflict['notice']}")
    conn.execute("INSERT INTO gallery_closures VALUES(?,?,?,?,?,?)", (notice, key, name, start, end, reason))
    conn.execute("UPDATE tours SET epoch=epoch+1 WHERE code=?", (key,))
    return {"tour": key, "gallery": name, "notice": notice, "epoch": tour["epoch"]+1, "until": end}


def visitor_calendar(conn, data, role=None):
    key = text(data, "tour")
    at = timepoint(data, "now")
    tour, planned, available = active(conn, key, at)
    detail = {}
    for name, window in planned.items():
        closure = conn.execute(
            "SELECT begins,until,message FROM gallery_closures WHERE tour=? AND gallery=? AND until>? "
            "ORDER BY begins LIMIT 1", (key, name, at)
        ).fetchone()
        entry = {"open": name in available, "required": bool(window["required"]),
                 "regular": [window["starts"], window["stops"]]}
        if closure:
            entry["notice"] = dict(closure)
        if name in available:
            entry["play_until"] = available[name]["stops"]
        detail[name] = entry
    return {"tour": key, "epoch": tour["epoch"], "as_of": at, "galleries": detail}

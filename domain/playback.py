"""Recheck exact queue snapshots before issuing ordered playback receipts."""
import json

from domain import archive, exhibition, listeners
from runtime.errors import BusinessError

TICKET_TTL = 12 * 60


def read_queue(conn, ticket):
    row = conn.execute("SELECT * FROM listening_queues WHERE ticket=?", (ticket,)).fetchone()
    if row is None:
        raise BusinessError("Unknown listening queue", 404)
    return row


def current_segment(conn, queue, position, at):
    if conn.execute("SELECT 1 FROM playback_abandonments WHERE ticket=?", (queue["ticket"],)).fetchone():
        raise BusinessError("Visitor returned the player and closed this queue", code="queue_abandoned")
    timeline = json.loads(queue["timeline"])
    if position >= len(timeline):
        raise BusinessError("No segment at given position", 404)
    item = timeline[position]
    if not queue["as_of"] <= at < queue["as_of"] + TICKET_TTL:
        raise BusinessError("Playback window elapsed", code="queue_expired")
    tour, _, galleries = exhibition.active(conn, queue["tour"], at)
    if tour["epoch"] != queue["epoch"]:
        raise BusinessError("Exhibit plan changed", code="exhibit_changed")
    profile = listeners.current(conn, queue["alias"], at)
    if profile.revision != queue["profile_revision"]:
        raise BusinessError("Listening preferences changed", code="profile_changed")
    if not profile.personalized:
        start = listeners.current(conn, queue["alias"], queue["as_of"])
        if start.personalized:
            raise BusinessError("Consent expired since queue issuance", code="consent_expired")
    current = next(
        (take for take in archive.available(conn, at) if take["recording"] == item["recording"]), None
    )
    if current is None or current["revision"] != item["revision"]:
        raise BusinessError("Take was replaced, retired or expired", code="take_changed")
    gallery = galleries.get(item["gallery"])
    if not gallery or at + current["seconds"] > min(gallery["stops"], current["expires"]):
        raise BusinessError("Segment cannot finish before access ends", code="segment_window")
    return item, current


def position_data(data):
    return archive.text(data, "ticket"), archive.number(data, "position", 0, 5), archive.timepoint(data, "now")


def offer(conn, data, role=None):
    ticket, position, now = position_data(data)
    device = archive.text(data, "device")
    queue = read_queue(conn, ticket)
    item, current = current_segment(conn, queue, position, now)
    if position:
        previous = conn.execute(
            "SELECT * FROM listening_receipts WHERE ticket=? AND position=? AND heard>0", (ticket, position-1)
        ).fetchone()
        if not previous or previous["device"] != device or previous["heard"] > now:
            raise BusinessError("A prior segment has not finished on this device", code="out_of_order")
    existing = conn.execute(
        "SELECT * FROM listening_receipts WHERE ticket=? AND position=?", (ticket, position)
    ).fetchone()
    if existing and existing["device"] != device:
        raise BusinessError("Queue position is already leased to another device", code="device_conflict")
    if not existing:
        conn.execute("INSERT INTO listening_receipts VALUES(?,?,?,?,?,0,?)",
                     (ticket, position, item["recording"], item["revision"], device, now))
    return {"ticket": ticket, "position": position, "recording": item["recording"], "revision": item["revision"],
            "caption": current["caption"], "transcript": current["transcript"], "seconds": current["seconds"],
            "issued": existing["offered_at"] if existing else now}


def acknowledge(conn, data, role=None):
    ticket, position, now = position_data(data)
    device = archive.text(data, "device")
    queue = read_queue(conn, ticket)
    existing = conn.execute("SELECT * FROM listening_receipts WHERE ticket=? AND position=?",
                            (ticket, position)).fetchone()
    if not existing or existing["device"] != device:
        raise BusinessError("No segment offer was issued to this device")
    if existing["heard"]:
        return {"ticket": ticket, "position": position, "heard": existing["heard"]}
    if conn.execute("SELECT 1 FROM playback_abandonments WHERE ticket=?", (ticket,)).fetchone():
        raise BusinessError("Visitor returned the player and closed this queue", code="queue_abandoned")
    duration = json.loads(queue["timeline"])[position]["seconds"]
    elapsed = now - existing["offered_at"]
    if elapsed < duration:
        raise BusinessError("Acknowledgement precedes the end of this segment")
    if not queue["as_of"] <= now < queue["as_of"] + TICKET_TTL:
        raise BusinessError("Acknowledgement is outside the queue window")
    conn.execute("UPDATE listening_receipts SET heard=? WHERE ticket=? AND position=?", (now, ticket, position))
    return {"ticket": ticket, "position": position, "heard": now}


def history(conn, data, role=None):
    ticket = archive.text(data, "ticket")
    queue = read_queue(conn, ticket)
    events = [dict(row) for row in conn.execute(
        "SELECT position,recording,revision,device,heard FROM listening_receipts WHERE ticket=? ORDER BY position", (ticket,)
    )]
    return {"ticket": ticket, "tour": queue["tour"], "planned": len(json.loads(queue["timeline"])),
            "heard": sum(row["heard"] > 0 for row in events), "events": events}


def return_player(conn, data, role=None):
    ticket = archive.text(data, "ticket")
    queue = read_queue(conn, ticket)
    moment = archive.timepoint(data, "now")
    device = archive.text(data, "device")
    reason = archive.text(data, "reason", limit=300)
    last = conn.execute(
        "SELECT device,offered_at,heard FROM listening_receipts WHERE ticket=? ORDER BY position DESC LIMIT 1",
        (ticket,)
    ).fetchone()
    if not last or last["device"] != device:
        raise BusinessError("A playback lease must belong to the returning player")
    if moment < max(queue["as_of"], last["offered_at"], last["heard"]):
        raise BusinessError("Return cannot precede the last playback event")
    old = conn.execute("SELECT * FROM playback_abandonments WHERE ticket=?", (ticket,)).fetchone()
    if old:
        return dict(old)
    conn.execute("INSERT INTO playback_abandonments VALUES(?,?,?,?)", (ticket, device, moment, reason))
    return {"ticket": ticket, "device": device, "noted": moment, "reason": reason}


def device_summary(conn, data, role=None):
    device = archive.text(data, "device")
    start, stop = archive.timepoint(data, "starts"), archive.timepoint(data, "stops")
    if start >= stop or stop - start > 90 * 86400:
        raise BusinessError("Device summary interval exceeds the archive desk limit", 400)
    rows = conn.execute(
        "SELECT r.ticket, count(*) AS offers, sum(r.heard>0 AND r.heard<?) AS played, "
        "coalesce(max(a.noted<?),0) AS returned FROM listening_receipts r "
        "LEFT JOIN playback_abandonments a ON a.ticket=r.ticket "
        "WHERE r.device=? AND r.offered_at>=? AND r.offered_at<? "
        "GROUP BY r.ticket ORDER BY r.ticket", (stop, stop, device, start, stop)
    ).fetchall()
    return {"device": device, "offered_in": [start, stop], "queues": [dict(row) for row in rows]}

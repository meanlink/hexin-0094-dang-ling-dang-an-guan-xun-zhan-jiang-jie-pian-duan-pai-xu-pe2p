"""Bounded listening profiles and preference consent renewal."""
from dataclasses import dataclass

from domain.archive import language, number, text, timepoint
from runtime.errors import BusinessError

DEFAULT_BUDGET = 180


@dataclass(frozen=True)
class Preferences:
    revision: int
    language: str
    transcripts: bool
    intensity: int
    budget: int
    interests: dict[str, int]
    personalized: bool


def get(conn, key):
    row = conn.execute("SELECT * FROM listener_profiles WHERE alias=?", (key,)).fetchone()
    if row is None:
        raise BusinessError("Listener does not exist", 404)
    return row


def parse_interests(data):
    interests = data.get("interests", [])
    if not isinstance(interests, list) or len(interests) > 8:
        raise BusinessError("At most eight subject preferences are allowed", 400)
    result = {}
    for item in interests:
        if not isinstance(item, dict):
            raise BusinessError("Each interested subject needs a weight", 400)
        subject = text(item, "subject").casefold()
        if subject in result:
            raise BusinessError("Subject weights are ambiguous after normalization", 400)
        result[subject] = number(item, "weight", 1, 5)
    return result


def set_profile(conn, data, role=None):
    key = text(data, "alias")
    previous = conn.execute("SELECT revision FROM listener_profiles WHERE alias=?", (key,)).fetchone()
    revision = 0 if previous is None else previous["revision"]
    if number(data, "expected", 0, 1_000_000) != revision:
        raise BusinessError("Listener preferences changed; refresh the profile")
    locale = language(data)
    consent, now = timepoint(data, "consent_until"), timepoint(data, "now")
    if not now < consent <= now + 366 * 86400:
        raise BusinessError("Consent must be renewed for a future period of at most one year")
    transcripts = data.get("transcripts")
    if type(transcripts) is not bool:
        raise BusinessError("Transcript requirement must be boolean", 400)
    maximum = number(data, "intensity", 0, 5)
    budget = number(data, "budget", 30, 2400)
    values = parse_interests(data)
    conn.execute(
        "INSERT INTO listener_profiles VALUES(?,?,?,?,?,?,?,0) ON CONFLICT(alias) DO UPDATE SET "
        "revision=excluded.revision,language=excluded.language,transcripts=excluded.transcripts,"
        "intensity=excluded.intensity,budget=excluded.budget,consent_until=excluded.consent_until,revoked=0",
        (key, revision+1, locale, int(transcripts), maximum, budget, consent)
    )
    conn.execute("DELETE FROM listener_interests WHERE alias=?", (key,))
    conn.executemany("INSERT INTO listener_interests VALUES(?,?,?)",
                     [(key, subject, weight) for subject, weight in values.items()])
    conn.execute("INSERT INTO consent_receipts VALUES(?,?,'granted',?)", (key, revision+1, consent))
    return {"alias": key, "revision": revision+1, "consent_until": consent}


def revoke(conn, data, role=None):
    key = text(data, "alias")
    row = get(conn, key)
    if number(data, "expected", 1, 1_000_000) != row["revision"]:
        raise BusinessError("Listener preferences changed; refresh the profile")
    conn.execute("DELETE FROM listener_interests WHERE alias=?", (key,))
    conn.execute("UPDATE listener_profiles SET revision=revision+1,revoked=1 WHERE alias=?", (key,))
    conn.execute("INSERT INTO consent_receipts VALUES(?,?,'withdrawn',?)",
                 (key, row["revision"]+1, row["consent_until"]))
    return {"alias": key, "revision": row["revision"]+1, "interests_removed": True}


def current(conn, key, now):
    row = get(conn, key)
    personalize = not row["revoked"] and now < row["consent_until"]
    interest = dict(conn.execute("SELECT subject,weight FROM listener_interests WHERE alias=?", (key,))) if personalize else {}
    return Preferences(
        revision=row["revision"],
        language=row["language"],
        transcripts=bool(row["transcripts"]),
        intensity=row["intensity"],
        budget=row["budget"] if personalize else min(DEFAULT_BUDGET, row["budget"]),
        interests=interest,
        personalized=personalize,
    )


def explain(conn, data, role=None):
    key = text(data, "alias")
    result = current(conn, key, timepoint(data, "now"))
    return {"alias": key, "revision": result.revision, "personalized": result.personalized,
            "language": result.language, "budget": result.budget, "transcripts": result.transcripts,
            "intensity": result.intensity}


def consent_history(conn, data, role=None):
    alias = text(data, "alias")
    profile = get(conn, alias)
    after = number(data, "after", 0, 1_000_000) if "after" in data else 0
    limit = number(data, "limit", 1, 25) if "limit" in data else 10
    history = [
        dict(row) for row in conn.execute(
            "SELECT revision,kind,consent_until FROM consent_receipts "
            "WHERE alias=? AND revision>? ORDER BY revision LIMIT ?", (alias, after, limit + 1)
        )
    ]
    return {"alias": alias, "current_revision": profile["revision"], "events": history[:limit],
            "next_after": history[limit-1]["revision"] if len(history) > limit else None}


def upcoming_expirations(conn, data, role=None):
    now = timepoint(data, "now")
    horizon = number(data, "within", 60, 7 * 86400)
    rows = conn.execute(
        "SELECT alias,revision,consent_until FROM listener_profiles "
        "WHERE revoked=0 AND consent_until>? AND consent_until<=? ORDER BY consent_until,alias",
        (now, now + horizon)
    )
    return {"from": now, "through": now + horizon, "renewals": [dict(row) for row in rows]}

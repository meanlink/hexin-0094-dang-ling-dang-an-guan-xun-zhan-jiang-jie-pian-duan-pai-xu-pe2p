"""Immutable recordings, version approval and terminal withdrawal."""
from hashlib import sha256
from unicodedata import normalize

from runtime.errors import BusinessError

LANGUAGES = {"en", "es", "fr", "zh"}
MAX_CLOCK = 4_102_444_800


def text(data, key, *, limit=80):
    value = data.get(key)
    if not isinstance(value, str):
        raise BusinessError(f"{key} must be text", 400)
    value = normalize("NFKC", value).strip()
    if not value or len(value) > limit or any(ord(character) < 32 for character in value):
        raise BusinessError(f"{key} must contain 1 through {limit} printable characters", 400)
    return value


def number(data, key, lower, upper):
    value = data.get(key)
    if type(value) is not int or not lower <= value <= upper:
        raise BusinessError(f"{key} must be an integer between {lower} and {upper}", 400)
    return value


def timepoint(data, key):
    return number(data, key, 1, MAX_CLOCK)


def language(data):
    locale = text(data, "language", limit=5).lower()
    if locale not in LANGUAGES:
        raise BusinessError("Language is outside the recording catalogue", 400)
    return locale


def register(conn, data, role=None):
    key = text(data, "recording")
    gallery = text(data, "gallery")
    subject = text(data, "subject").casefold()
    conn.execute("INSERT INTO recordings(code,gallery,subject) VALUES(?,?,?)", (key, gallery, subject))
    return {"recording": key, "gallery": gallery, "subject": subject}


def recording(conn, key):
    result = conn.execute("SELECT * FROM recordings WHERE code=?", (key,)).fetchone()
    if result is None:
        raise BusinessError("Unknown recording", 404)
    return result


def add_take(conn, data, role=None):
    key = text(data, "recording")
    original = recording(conn, key)
    if original["retired"]:
        raise BusinessError("Withdrawn recordings cannot receive new takes")
    caption = text(data, "caption", limit=400)
    seconds = number(data, "seconds", 15, 720)
    start, end = timepoint(data, "observed"), timepoint(data, "expires")
    if start >= end:
        raise BusinessError("Recording approval window must have positive duration", 400)
    locale = language(data)
    transcript = data.get("transcript")
    if transcript is not None:
        transcript = text(data, "transcript", limit=4000)
    intensity = number(data, "intensity", 0, 5)
    index = conn.execute(
        "SELECT coalesce(max(revision),0)+1 FROM takes WHERE recording=?", (key,)
    ).fetchone()[0]
    digest = sha256(str((key, caption, seconds, locale, transcript, intensity, start, end)).encode()).hexdigest()
    conn.execute(
        "INSERT INTO takes VALUES(?,?,?,?,?,?,?,?,?,?)",
        (key, index, caption, seconds, locale, transcript, intensity, start, end, digest),
    )
    return {"recording": key, "revision": index, "checksum": digest, "expires": end}


def approve(conn, data, role=None):
    key = text(data, "recording")
    if recording(conn, key)["retired"]:
        raise BusinessError("Withdrawn recordings cannot publish")
    revision = number(data, "revision", 1, 1_000_000)
    expected = number(data, "expected", 0, 1_000_000)
    moment = timepoint(data, "now")
    current = conn.execute("SELECT revision,signed FROM recording_heads WHERE recording=?", (key,)).fetchone()
    if expected != (current["revision"] if current else 0) or revision <= expected:
        raise BusinessError("Recording head changed or proposed revision is older", code="head_changed")
    if current and current["signed"] > moment:
        raise BusinessError("Approval timestamp is behind the existing revision")
    new = conn.execute("SELECT * FROM takes WHERE recording=? AND revision=?", (key, revision)).fetchone()
    if new is None:
        raise BusinessError("Unknown take", 404)
    if not new["observed"] <= moment < new["expires"]:
        raise BusinessError("Take is outside its approval window")
    if text(data, "checksum", limit=64) != new["checksum"]:
        raise BusinessError("Approval refers to a different take digest")
    conn.execute(
        "INSERT INTO recording_heads VALUES(?,?,?) ON CONFLICT(recording) "
        "DO UPDATE SET revision=excluded.revision,signed=excluded.signed", (key, revision, moment)
    )
    return {"recording": key, "revision": revision, "signed": moment}


def retire(conn, data, role=None):
    key = text(data, "recording")
    recording(conn, key)
    conn.execute("UPDATE recordings SET retired=1 WHERE code=?", (key,))
    return {"recording": key, "retired": True}


def available(conn, moment):
    return conn.execute(
        "SELECT t.*, r.gallery, r.subject FROM recording_heads h "
        "JOIN recordings r ON r.code=h.recording JOIN takes t USING(recording,revision) "
        "WHERE r.retired=0 AND h.signed<=? AND t.observed<=? AND t.expires>? "
        "ORDER BY t.recording", (moment, moment, moment)
    ).fetchall()


def catalogue(conn, data, role=None):
    return [
        {key: row[key] for key in ("recording", "gallery", "subject", "revision", "caption", "language", "expires")}
        for row in available(conn, timepoint(data, "now"))
    ]

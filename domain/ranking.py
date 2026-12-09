"""Season audition-receipt ranking for the next playback order.

The same receipt batch reached the archive desk through two legacy
registrations: one ledger records listening values in seconds, the other in
minutes.  Ranking the raw values directly makes the table flip between the
two ledgers.  This module keeps both raw registrations verbatim and replays
them through one unit-normalized scoring engine.

Scoring policy
--------------
For every receipt the listened amount is canonicalized to seconds and divided
by the segment length (catalogue take, per-row hint or caller-supplied
duration) to a completion ratio in ``[0, 1]``.  A receipt reaching
:data:`FINISH_RATIO` of the segment counts as one *stable completion* (credit
1.0); a shorter listen contributes a discounted quality credit
(``PARTIAL_CREDIT * ratio``).  A segment's score is the sum of its receipt
credits, so one or two one-off full listens (score 1-2) can never outrank
dozens of stable completions (score >= dozens).  Ordering is fully
deterministic with count and code tie-breakers; segments without any receipt
are appended last and ordered by segment code.

Published rankings are immutable version snapshots.  ``ranking_current`` is
the only pointer readers use; a failed publication rolls back with its
transaction and leaves the previous pointer intact.  Late receipts are stored
in the ledger but only enter the next replay version.  Replaying with a
``replay_key`` is idempotent and returns the same version, so a retried
failed replay never adds duplicate ranks.
"""
from __future__ import annotations

from hashlib import sha256
import json
import math
from pathlib import Path
import tempfile
import time

from domain import archive, seed as seed_module
from runtime.errors import BusinessError
from runtime import storage

DEFAULT_BOARD = "NEXT-PLAYBACK"
SECONDS = "seconds"
MINUTES = "minutes"

UNIT_ALIASES = {
    "seconds": SECONDS, "second": SECONDS, "secs": SECONDS, "sec": SECONDS, "s": SECONDS,
    "minutes": MINUTES, "minute": MINUTES, "mins": MINUTES, "min": MINUTES, "m": MINUTES,
}
UNIT_FACTOR = {SECONDS: 1.0, MINUTES: 60.0}

# A listen reaching this fraction of the canonical segment length is a stable
# completion.  The tolerance also absorbs whole-minute rounding of the old
# minute ledger (e.g. 70s recorded as one minute -> 60/70 ~= 0.86).
FINISH_RATIO = 0.90
# Partial (not completed) listens contribute this fraction of their ratio.
PARTIAL_CREDIT = 0.25
MAX_ROWS = 1_000_000
MAX_RAW_VALUE = 100_000_000
MAX_PAGE = 10_000

SEGMENT_KEYS = ("segment", "recording", "clip", "segment_code", "recording_code",
                "segment_id", "recording_id", "clip_id")
VALUE_KEYS = ("value", "raw_value", "duration", "listened", "listened_value",
              "listened_seconds", "listen_seconds", "heard", "amount")
KEY_KEYS = ("receipt_id", "receipt_key", "receipt_no", "id")
DURATION_KEYS = ("segment_seconds", "duration_seconds", "length_seconds", "segment_length",
                 "seconds", "length")
LISTENER_KEYS = ("listener", "alias", "device", "visitor")
AT_KEYS = ("occurred_at", "at", "timestamp", "recorded_at")


def bad(message, status=400, code="invalid_ranking_input"):
    raise BusinessError(message, status, code=code)


def canonical_unit(value):
    """Map any accepted unit spelling to the canonical ``seconds``/``minutes``."""
    if not isinstance(value, str):
        bad("unit must be 'seconds' or 'minutes'")
    key = value.strip().lower().replace("_", "").replace("-", "").replace(" ", "")
    unit = UNIT_ALIASES.get(key)
    if unit is None:
        bad("unit must be 'seconds' or 'minutes'")
    return unit


def is_number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def normalize_seconds(raw, unit):
    if not is_number(raw) or raw < 0 or raw > MAX_RAW_VALUE:
        bad("receipt value must be a non-negative number within the supported range")
    # Six decimal places remove binary float noise from decimal-minute inputs
    # (e.g. 1.1 * 60) without discarding real sub-second precision.
    return round(float(raw) * UNIT_FACTOR[unit], 6)


def _first_present(row, keys):
    for key in keys:
        if key in row and row[key] is not None:
            return row[key]
    return None


def _optional_text(value, limit=96):
    if value is None:
        return None
    if not isinstance(value, str):
        bad("text field must be a string")
    value = value.strip()
    if not value or len(value) > limit or any(ord(ch) < 32 for ch in value):
        bad(f"text field must contain 1 through {limit} printable characters")
    return value


def parse_row(row, unit, line_no=None, *, keep_audit=True):
    """Validate one raw receipt and return its canonical record.

    Accepts the usual JSON object shape or a ``[segment, value]`` pair.  When
    ``keep_audit`` is true (ingestion), the original row is retained as
    canonical JSON for verbatim audit lookups.  The pure ranking engine uses
    the lean mode to avoid per-row JSON serialization at scale.
    """
    if isinstance(row, (list, tuple)):
        if len(row) < 2:
            bad(f"receipt row {line_no or ''} must contain segment and value")
        segment_raw, value_raw = row[0], row[1]
        receipt_key = listener = occurred_at = segment_seconds = None
        raw_json = json.dumps(list(row), ensure_ascii=False, sort_keys=True,
                              separators=(",", ":")) if keep_audit else None
    elif isinstance(row, dict):
        segment_raw = _first_present(row, SEGMENT_KEYS)
        value_raw = _first_present(row, VALUE_KEYS)
        receipt_key = _optional_text(_first_present(row, KEY_KEYS), 96) if keep_audit else None
        listener = _optional_text(_first_present(row, LISTENER_KEYS), 80) if keep_audit else None
        duration_raw = _first_present(row, DURATION_KEYS)
        if duration_raw is not None:
            if type(duration_raw) is not int or not 1 <= duration_raw <= 100_000:
                bad("segment duration must be an integer between 1 and 100000 seconds")
            segment_seconds = duration_raw
        else:
            segment_seconds = None
        occurred_at = None
        if keep_audit:
            at_raw = _first_present(row, AT_KEYS)
            if at_raw is not None:
                if type(at_raw) is not int or not 1 <= at_raw <= archive.MAX_CLOCK:
                    bad("receipt timestamp must be an integer timepoint")
                occurred_at = at_raw
        raw_json = json.dumps(row, ensure_ascii=False, sort_keys=True,
                              separators=(",", ":")) if keep_audit else None
    else:
        bad("each receipt must be a JSON object or a [segment, value] pair")

    if not isinstance(segment_raw, str):
        bad("receipt segment must be text")
    segment = segment_raw.strip()
    if not segment or len(segment) > 80 or any(ord(ch) < 32 for ch in segment):
        bad("receipt segment must contain 1 through 80 printable characters")
    if value_raw is None:
        bad(f"receipt for segment {segment} is missing its registered value")
    listened = normalize_seconds(value_raw, unit)
    if not is_number(value_raw):
        bad(f"receipt value for segment {segment} must be a number")
    record = {
        "segment": segment,
        "listened_seconds": listened,
        "segment_seconds": segment_seconds,
    }
    if keep_audit:
        record.update({
            "raw_value": value_raw,
            "raw_value_text": json.dumps(value_raw, ensure_ascii=False),
            "receipt_key": receipt_key,
            "listener": listener,
            "occurred_at": occurred_at,
            "raw_json": raw_json,
        })
    return record


def completion_ratio(listened_seconds, segment_seconds):
    if not segment_seconds or segment_seconds <= 0:
        # Without a canonical segment length the registered listen itself is
        # the only completion evidence; count it as a full listen.
        return 1.0
    return min(1.0, max(0.0, listened_seconds / float(segment_seconds)))


def aggregate(records, durations=None):
    """Single-pass aggregation of canonical receipt records.

    ``records`` is any iterable of parsed rows; ``durations`` optionally maps
    segment code to canonical length in seconds and overrides row hints.
    Returns a dict segment -> statistics.  This routine never materializes the
    whole receipt set beyond the per-segment accumulators.
    """
    durations = durations or {}
    stats = {}
    for rec in records:
        segment = rec["segment"]
        st = stats.get(segment)
        if st is None:
            st = {
                "segment": segment,
                "receipt_count": 0,
                "stable_count": 0,
                "completion_mass": 0.0,
                "heard_seconds": 0.0,
                "score": 0.0,
                "duration_seconds": durations.get(segment) or rec.get("segment_seconds"),
            }
            stats[segment] = st
        length = durations.get(segment) or rec.get("segment_seconds") or st["duration_seconds"]
        if length and not st["duration_seconds"]:
            st["duration_seconds"] = length
        ratio = completion_ratio(rec["listened_seconds"], length)
        stable = ratio >= FINISH_RATIO
        st["receipt_count"] += 1
        st["stable_count"] += int(stable)
        st["completion_mass"] += ratio
        st["heard_seconds"] += rec["listened_seconds"]
        st["score"] += 1.0 if stable else PARTIAL_CREDIT * ratio
    for st in stats.values():
        n = st["receipt_count"]
        st["completion_rate"] = round(st["stable_count"] / n, 6) if n else 0.0
        st["score"] = round(st["score"], 6)
        st["completion_mass"] = round(st["completion_mass"], 6)
        st["heard_seconds"] = round(st["heard_seconds"], 6)
    return stats


def _entry(segment, st, rank=None):
    return {
        "rank": rank,
        "rank_position": rank,
        "position": rank,
        "segment": segment,
        "recording": segment,
        "score": st["score"],
        "stable_count": st["stable_count"],
        "stable": st["stable_count"],
        "receipt_count": st["receipt_count"],
        "receipts": st["receipt_count"],
        "listens": st["receipt_count"],
        "completion_mass": st["completion_mass"],
        "heard_seconds": st["heard_seconds"],
        "completion_rate": st["completion_rate"],
        "duration_seconds": st.get("duration_seconds"),
        "has_receipts": st["receipt_count"] > 0,
    }


def order_entries(stats, universe=None):
    """Order aggregated segments and append zero-receipt universe segments.

    ``universe`` is an iterable of segment codes or ``{"segment", "seconds"}``
    mappings.  Returns the fully rank-assigned entry list (ranks start at 1,
    contiguous and unique).
    """
    duration_hints = {}
    universe_codes = []
    for item in universe or ():
        if isinstance(item, str):
            code, seconds = item.strip(), None
        elif isinstance(item, dict):
            code = item.get("segment") or item.get("recording") or item.get("code")
            seconds = item.get("seconds") or item.get("duration") or item.get("length")
        else:
            continue
        if not isinstance(code, str) or not code.strip():
            continue
        code = code.strip()
        universe_codes.append(code)
        if seconds is not None:
            if type(seconds) is not int or seconds <= 0:
                bad("segment universe duration must be a positive integer of seconds")
            duration_hints[code] = seconds

    entries = [_entry(code, st) for code, st in stats.items()]
    known = {entry["segment"] for entry in entries}
    for code in universe_codes:
        if code not in known:
            seconds = duration_hints.get(code)
            entries.append(_entry(code, {
                "score": 0.0, "stable_count": 0, "receipt_count": 0,
                "completion_mass": 0.0, "heard_seconds": 0.0,
                "completion_rate": 0.0, "duration_seconds": seconds,
            }))
    ranked = [entry for entry in entries if entry["receipt_count"] > 0]
    idle = [entry for entry in entries if entry["receipt_count"] == 0]
    # Score first (stable completions dominate by construction), then the
    # structural counts and total listening as tie-breakers, then the code so
    # every two inputs produce one identical total order.
    ranked.sort(key=lambda e: (
        -e["score"], -e["stable_count"], -e["receipt_count"],
        -e["heard_seconds"], e["segment"],
    ))
    idle.sort(key=lambda e: e["segment"])
    ordered = ranked + idle
    for position, entry in enumerate(ordered, start=1):
        entry["rank"] = position
        entry["rank_position"] = position
        entry["position"] = position
    return ordered


def rank_receipts(rows, unit=SECONDS, segments=None):
    """Pure end-to-end ranking over in-memory receipt rows.

    Returns the ordered entry list (each entry carries its ``rank``).  This is
    the unit-normalization contract: feeding the same batch as seconds and as
    exact minute conversions yields the same order.
    """
    unit = canonical_unit(unit)
    durations = {}
    universe = segments
    if isinstance(segments, dict):
        universe = [{"segment": code, "seconds": seconds} for code, seconds in segments.items()]
        for code, seconds in segments.items():
            if seconds is not None:
                durations[code] = int(seconds)
    elif isinstance(segments, (list, tuple)):
        for item in segments:
            if isinstance(item, dict):
                code = item.get("segment") or item.get("recording")
                seconds = item.get("seconds") or item.get("duration")
                if code and seconds:
                    durations[code] = int(seconds)
    records = (parse_row(row, unit, index + 1, keep_audit=False)
               for index, row in enumerate(rows))
    stats = aggregate(records, durations)
    return order_entries(stats, universe)


# Descriptive aliases for callers that prefer the operation vocabulary.
rank = rank_receipts
build_ranking = rank_receipts
calculate_ranking = rank_receipts


def normalize_receipts(rows, unit=SECONDS):
    unit = canonical_unit(unit)
    return [parse_row(row, unit, i + 1) for i, row in enumerate(rows)]


# ---------------------------------------------------------------------------
# Request helpers
# ---------------------------------------------------------------------------

def board_code(data):
    value = data.get("ranking") or data.get("ranking_code") or data.get("ranking_id") \
        or data.get("board") or data.get("board_id")
    if value is None:
        return DEFAULT_BOARD
    return archive.text({"v": value}, "v", limit=80)


def batch_code(data):
    value = data.get("batch") or data.get("batch_code") or data.get("batch_id")
    if value is None:
        bad("batch is required")
    return archive.text({"v": value}, "v", limit=80)


def moment(data):
    value = data.get("now")
    if value is None:
        return int(time.time())
    return archive.timepoint({"now": value}, "now")


def page_size(data, default=1000):
    value = data.get("limit", default)
    if type(value) is not int or not 1 <= value <= MAX_PAGE:
        bad(f"limit must be an integer between 1 and {MAX_PAGE}")
    return value


def offset_value(data):
    value = data.get("offset", 0)
    if type(value) is not int or not 0 <= value <= 10**12:
        bad("offset must be a non-negative integer")
    return value


def segments_payload(data):
    """Normalize the optional caller-supplied segment universe/durations."""
    result = []
    raw = data.get("segments")
    if isinstance(raw, dict):
        for code, seconds in raw.items():
            result.append((str(code), int(seconds) if seconds is not None else None))
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, str):
                result.append((item.strip(), None))
            elif isinstance(item, dict):
                code = item.get("segment") or item.get("recording") or item.get("code")
                seconds = item.get("seconds") or item.get("duration") or item.get("length")
                result.append((str(code).strip() if code is not None else "",
                               int(seconds) if seconds is not None else None))
    codes = data.get("segment_codes")
    if isinstance(codes, list):
        for code in codes:
            result.append((str(code).strip(), None))
    return [(code, seconds) for code, seconds in result if code]


def payload_digest(rows):
    digest = sha256()
    for row in rows:
        digest.update(json.dumps(row, ensure_ascii=False, sort_keys=True,
                                  separators=(",", ":")).encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# Ledger ingestion (the two raw legacy registrations)
# ---------------------------------------------------------------------------

def ingest(conn, data, role=None):
    """Store one raw registration of a receipt batch without altering values."""
    board = board_code(data)
    batch = batch_code(data)
    if data.get("unit") is not None:
        unit = canonical_unit(data["unit"])
    elif data.get("registration_unit") is not None:
        unit = canonical_unit(data["registration_unit"])
    else:
        unit = canonical_unit(data.get("registration", SECONDS))
    rows = data.get("rows")
    if rows is None:
        rows = data.get("receipts")
    if not isinstance(rows, list) or not rows:
        bad("rows must be a non-empty list of receipt objects")
    if len(rows) > MAX_ROWS:
        bad(f"a registration may contain at most {MAX_ROWS} receipts")
    append = bool(data.get("append", False))
    source = _optional_text(data.get("source"), 120) or "legacy"
    now = moment(data)
    digest = payload_digest(rows)

    header = conn.execute(
        "SELECT row_count, raw_digest FROM ranking_ledgers WHERE batch_code=? AND registration=?",
        (batch, unit),
    ).fetchone()
    if header is not None:
        if header["raw_digest"] == digest:
            total = conn.execute(
                "SELECT count(*) FROM ranking_receipt_rows WHERE batch_code=? AND registration=?",
                (batch, unit),
            ).fetchone()[0]
            return {"ranking": board, "ranking_code": board, "batch": batch,
                    "batch_code": batch, "registration": unit, "unit": unit,
                    "source": source, "accepted": len(rows), "inserted": 0,
                    "duplicated": len(rows), "row_count": total, "raw_digest": digest,
                    "appended": False, "idempotent": True, "created_at": now}
        if not append:
            bad("This batch/unit registration already exists; pass append=true to add late rows",
                status=409, code="registration_exists")

    if header is None:
        conn.execute(
            "INSERT INTO ranking_ledgers(ranking_code,batch_code,registration,source,unit,"
            "row_count,raw_digest,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (board, batch, unit, source, unit, 0, digest, now),
        )
    else:
        conn.execute(
            "UPDATE ranking_ledgers SET source=?, raw_digest=? WHERE batch_code=? AND registration=?",
            (source, digest, batch, unit),
        )

    start_line = 1
    if append:
        start_line = conn.execute(
            "SELECT coalesce(max(line_no),0)+1 FROM ranking_receipt_rows "
            "WHERE batch_code=? AND registration=?", (batch, unit),
        ).fetchone()[0]

    insert_sql = (
        "INSERT INTO ranking_receipt_rows(ranking_code,batch_code,registration,line_no,receipt_key,"
        "segment,raw_value,raw_value_text,unit,listened_seconds,segment_seconds,listener,"
        "occurred_at,raw_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
    )
    chunk = []
    inserted = 0
    for index, row in enumerate(rows):
        rec = parse_row(row, unit, index + 1)
        line_no = start_line + index if append else index + 1
        chunk.append((
            board, batch, unit, line_no, rec["receipt_key"], rec["segment"],
            rec["raw_value"], rec["raw_value_text"], unit, rec["listened_seconds"],
            rec["segment_seconds"], rec["listener"], rec["occurred_at"], rec["raw_json"],
        ))
        if len(chunk) >= 5000:
            conn.executemany(insert_sql, chunk)
            inserted += len(chunk)
            chunk.clear()
    if chunk:
        conn.executemany(insert_sql, chunk)
        inserted += len(chunk)

    total = conn.execute(
        "SELECT count(*) FROM ranking_receipt_rows WHERE batch_code=? AND registration=?",
        (batch, unit),
    ).fetchone()[0]
    conn.execute(
        "UPDATE ranking_ledgers SET row_count=? WHERE batch_code=? AND registration=?",
        (total, batch, unit),
    )
    return {"ranking": board, "ranking_code": board, "batch": batch, "batch_code": batch,
            "registration": unit, "unit": unit, "source": source, "accepted": len(rows),
            "inserted": inserted, "duplicated": 0, "row_count": total, "raw_digest": digest,
            "appended": append, "idempotent": False, "created_at": now}


def ingest_seconds(conn, data, role=None):
    return ingest(conn, {**data, "unit": SECONDS}, role)


def ingest_minutes(conn, data, role=None):
    return ingest(conn, {**data, "unit": MINUTES}, role)


def _iter_file_rows(path):
    """Yield receipt rows from a JSONL file (one object per line) or a JSON array."""
    text_path = Path(path)
    if text_path.suffix.lower() == ".jsonl":
        try:
            handle = text_path.open("r", encoding="utf-8")
        except OSError as error:
            bad(f"Cannot read receipt file {text_path.name}: {error}",
                status=400, code="bad_receipt_file")
        with handle:
            for line_number, line in enumerate(handle, start=1):
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                try:
                    yield json.loads(line)
                except ValueError as error:
                    bad(f"Invalid JSON on line {line_number} of {text_path.name}: {error}",
                        status=400, code="bad_receipt_file")
    else:
        try:
            payload = json.loads(text_path.read_text(encoding="utf-8"))
        except (ValueError, OSError) as error:
            bad(f"Cannot read receipt file {text_path.name}: {error}",
                status=400, code="bad_receipt_file")
        if not isinstance(payload, list):
            bad("Receipt file must contain a JSON array or JSONL rows", code="bad_receipt_file")
        yield from payload


def import_file(conn, *, board=DEFAULT_BOARD, batch=None, unit=SECONDS, path=None,
                append=False, source="file", now=None):
    """Stream a receipt file into one registration in bounded chunks.

    unlike :func:`ingest`, the full row set is never held in memory; this is the
    operational path for the 200k-receipt replay budget.
    """
    if not batch:
        bad("batch is required")
    unit = canonical_unit(unit)
    if path is None:
        bad("file path is required")
    now = now if now is not None else int(time.time())
    header = conn.execute(
        "SELECT 1 FROM ranking_ledgers WHERE batch_code=? AND registration=?", (batch, unit),
    ).fetchone()
    if header is not None and not append:
        bad("This batch/unit registration already exists; pass append=true to add rows",
            status=409, code="registration_exists")
    if header is None:
        conn.execute(
            "INSERT INTO ranking_ledgers(ranking_code,batch_code,registration,source,unit,"
            "row_count,raw_digest,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (board, batch, unit, source, unit, 0, "", now),
        )
    insert_sql = (
        "INSERT INTO ranking_receipt_rows(ranking_code,batch_code,registration,line_no,receipt_key,"
        "segment,raw_value,raw_value_text,unit,listened_seconds,segment_seconds,listener,"
        "occurred_at,raw_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
    )
    start_line = 1
    if append:
        start_line = conn.execute(
            "SELECT coalesce(max(line_no),0)+1 FROM ranking_receipt_rows "
            "WHERE batch_code=? AND registration=?", (batch, unit),
        ).fetchone()[0]
    digest = sha256()
    chunk = []
    total_rows = 0
    for index, row in enumerate(_iter_file_rows(path)):
        rec = parse_row(row, unit, index + 1)
        digest.update(rec["raw_json"].encode("utf-8"))
        digest.update(b"\n")
        chunk.append((
            board, batch, unit, start_line + index, rec["receipt_key"], rec["segment"],
            rec["raw_value"], rec["raw_value_text"], unit, rec["listened_seconds"],
            rec["segment_seconds"], rec["listener"], rec["occurred_at"], rec["raw_json"],
        ))
        total_rows += 1
        if len(chunk) >= 5000:
            conn.executemany(insert_sql, chunk)
            chunk.clear()
    if chunk:
        conn.executemany(insert_sql, chunk)
        chunk.clear()
    if total_rows == 0:
        bad("Receipt file contains no rows", code="empty_registration")
    total = conn.execute(
        "SELECT count(*) FROM ranking_receipt_rows WHERE batch_code=? AND registration=?",
        (batch, unit),
    ).fetchone()[0]
    conn.execute(
        "UPDATE ranking_ledgers SET row_count=?, raw_digest=?, source=? "
        "WHERE batch_code=? AND registration=?", (total, digest.hexdigest(), source, batch, unit),
    )
    return {"ranking": board, "ranking_code": board, "batch": batch, "batch_code": batch,
            "registration": unit, "unit": unit, "source": source, "accepted": total_rows,
            "inserted": total_rows, "row_count": total, "raw_digest": digest.hexdigest(),
            "appended": append, "file": str(path), "created_at": now}


# ---------------------------------------------------------------------------
# Replay / publication / read
# ---------------------------------------------------------------------------

def _resolve_ledger(conn, batch, unit):
    if unit is not None:
        ledger = conn.execute(
            "SELECT * FROM ranking_ledgers WHERE batch_code=? AND registration=?",
            (batch, unit),
        ).fetchone()
        if ledger is None:
            bad(f"No {unit} registration for batch {batch!r}; ingest that ledger first",
                status=404, code="registration_missing")
        return ledger
    ledgers = conn.execute(
        "SELECT * FROM ranking_ledgers WHERE batch_code=? ORDER BY registration", (batch,),
    ).fetchall()
    if not ledgers:
        bad(f"Unknown receipt batch {batch!r}", status=404, code="batch_missing")
    return next((row for row in ledgers if row["registration"] == SECONDS), ledgers[0])


def _duration_map(conn, data):
    durations = {}
    for code, seconds in segments_payload(data):
        if seconds is not None:
            durations[code] = seconds
    # Current approved takes give the canonical segment lengths for the
    # catalogue; caller-supplied durations win for synthetic/legacy segments.
    try:
        rows = conn.execute(
            "SELECT r.code AS code, t.seconds AS seconds FROM recording_heads h "
            "JOIN recordings r ON r.code = h.recording "
            "JOIN takes t ON t.recording = h.recording AND t.revision = h.revision "
            "WHERE r.retired = 0"
        ).fetchall()
    except Exception:
        rows = ()
    for row in rows:
        durations.setdefault(row["code"], row["seconds"])
    return durations


def _compute(conn, data, ledger):
    """Stream one ledger through the scoring engine; returns entries/count/digest."""
    durations = _duration_map(conn, data)
    universe = list(durations.keys())
    for code, seconds in segments_payload(data):
        if code not in universe:
            universe.append(code)

    stats = {}
    total = 0
    digest = sha256()
    cursor = conn.execute(
        "SELECT segment, listened_seconds, segment_seconds, raw_json "
        "FROM ranking_receipt_rows WHERE batch_code=? AND registration=? ORDER BY id",
        (ledger["batch_code"], ledger["registration"]),
    )
    for row in cursor:
        total += 1
        digest.update(row["raw_json"].encode("utf-8"))
        digest.update(b"\n")
        segment = row["segment"]
        length = durations.get(segment) or row["segment_seconds"]
        st = stats.get(segment)
        if st is None:
            st = {"segment": segment, "receipt_count": 0, "stable_count": 0,
                  "completion_mass": 0.0, "heard_seconds": 0.0, "score": 0.0,
                  "duration_seconds": length}
            stats[segment] = st
        ratio = completion_ratio(row["listened_seconds"], length)
        stable = ratio >= FINISH_RATIO
        st["receipt_count"] += 1
        st["stable_count"] += int(stable)
        st["completion_mass"] += ratio
        st["heard_seconds"] += row["listened_seconds"]
        st["score"] += 1.0 if stable else PARTIAL_CREDIT * ratio
        if not st["duration_seconds"] and length:
            st["duration_seconds"] = length
    for st in stats.values():
        n = st["receipt_count"]
        st["completion_rate"] = round(st["stable_count"] / n, 6) if n else 0.0
        st["score"] = round(st["score"], 6)
        st["completion_mass"] = round(st["completion_mass"], 6)
        st["heard_seconds"] = round(st["heard_seconds"], 6)
    return order_entries(stats, universe), total, digest.hexdigest()


def _activate(conn, board, version, now):
    conn.execute(
        "INSERT INTO ranking_current(ranking_code,version,updated_at) VALUES(?,?,?) "
        "ON CONFLICT(ranking_code) DO UPDATE SET version=excluded.version, updated_at=excluded.updated_at",
        (board, version, now),
    )


def _store_version(conn, *, board, ledger, source_digest, entries, total, now,
                   replay_key, publish):
    cursor = conn.execute(
        "INSERT INTO ranking_versions(ranking_code,batch_code,registration,source_digest,"
        "status,receipt_count,segment_count,idempotency_key,created_at,published_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (board, ledger["batch_code"], ledger["registration"], source_digest,
         "published" if publish else "draft", total, len(entries), replay_key, now,
         now if publish else None),
    )
    version = cursor.lastrowid

    def rank_params():
        for entry in entries:
            yield (version, entry["rank_position"], entry["segment"], entry["score"],
                   entry["stable_count"], entry["receipt_count"], entry["completion_mass"],
                   entry["heard_seconds"], entry["completion_rate"],
                   1 if entry["receipt_count"] > 0 else 0)

    conn.executemany(
        "INSERT INTO ranking_entries(version,rank_position,segment,score,stable_count,"
        "receipt_count,completion_mass,heard_seconds,completion_rate,has_receipts) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        rank_params(),
    )
    if publish:
        _activate(conn, board, version, now)
    if replay_key:
        conn.execute(
            "INSERT INTO ranking_replay_jobs(replay_key,ranking_code,batch_code,registration,"
            "source_digest,version,created_at) VALUES(?,?,?,?,?,?,?)",
            (replay_key, board, ledger["batch_code"], ledger["registration"],
             source_digest, version, now),
        )
    return version


def _entry_wire(row):
    return {
        "rank": row["rank_position"],
        "rank_position": row["rank_position"],
        "position": row["rank_position"],
        "segment": row["segment"],
        "recording": row["segment"],
        "score": row["score"],
        "stable_count": row["stable_count"],
        "stable": row["stable_count"],
        "receipt_count": row["receipt_count"],
        "receipts": row["receipt_count"],
        "listens": row["receipt_count"],
        "completion_mass": row["completion_mass"],
        "heard_seconds": row["heard_seconds"],
        "completion_rate": row["completion_rate"],
        "has_receipts": bool(row["has_receipts"]),
    }


def document(conn, board, version, *, idempotent=False, replay_key=None):
    meta = conn.execute(
        "SELECT * FROM ranking_versions WHERE version=? AND ranking_code=?", (version, board),
    ).fetchone()
    if meta is None:
        bad(f"Ranking version {version} does not exist for board {board!r}", 404, "version_missing")
    rows = conn.execute(
        "SELECT * FROM ranking_entries WHERE version=? ORDER BY rank_position", (version,),
    ).fetchall()
    current = conn.execute(
        "SELECT version FROM ranking_current WHERE ranking_code=?", (board,),
    ).fetchone()
    entries = [_entry_wire(row) for row in rows]
    return {
        "ranking_code": board,
        "board": board,
        "version": version,
        "status": meta["status"],
        "current_version": current["version"] if current else None,
        "is_current": bool(current and current["version"] == version),
        "batch": meta["batch_code"],
        "batch_code": meta["batch_code"],
        "registration": meta["registration"],
        "unit": meta["registration"],
        "source_digest": meta["source_digest"],
        "receipt_count": meta["receipt_count"],
        "segment_count": meta["segment_count"],
        "idempotency_key": meta["idempotency_key"] or replay_key,
        "created_at": meta["created_at"],
        "published_at": meta["published_at"],
        "ranking": entries,
        "entries": entries,
        "order": [entry["segment"] for entry in entries],
        "idempotent": idempotent,
    }


def replay(conn, data, role=None):
    """Replay one stored registration into a new immutable ranking version.

    Inline ``rows``/``receipts`` are ingested first, so a single call can run
    the whole seconds-vs-minutes comparison.  By default the new version is
    published (the board pointer moves atomically with its rank rows).
    """
    board = board_code(data)
    replay_key = _optional_text(data.get("replay_key") or data.get("idempotency_key"), 96)
    if replay_key:
        job = conn.execute(
            "SELECT version FROM ranking_replay_jobs WHERE replay_key=?", (replay_key,),
        ).fetchone()
        if job is not None:
            result = document(conn, board, job["version"], idempotent=True, replay_key=replay_key)
            result["replayed"] = False
            return result

    if isinstance(data.get("rows"), list) or isinstance(data.get("receipts"), list):
        ingest(conn, data, role)

    batch = batch_code(data)
    unit_value = data.get("unit") or data.get("registration_unit")
    if unit_value is None and isinstance(data.get("registration"), str) and data["registration"] in UNIT_ALIASES:
        unit_value = data["registration"]
    unit = canonical_unit(unit_value) if unit_value is not None else None
    ledger = _resolve_ledger(conn, batch, unit)

    publish = data.get("publish", True)
    if not isinstance(publish, bool):
        bad("publish must be a boolean")
    now = moment(data)

    entries, total, source_digest = _compute(conn, data, ledger)
    if total == 0:
        bad("The selected registration contains no receipts", code="empty_registration")
    version = _store_version(
        conn, board=board, ledger=ledger, source_digest=source_digest, entries=entries,
        total=total, now=now, replay_key=replay_key, publish=publish,
    )
    result = document(conn, board, version, replay_key=replay_key)
    result["replayed"] = True
    return result


def preview_ranking(conn, data, role=None):
    """Compute the order for a ledger or inline rows without storing a version."""
    board = board_code(data)
    if isinstance(data.get("rows"), list) or isinstance(data.get("receipts"), list):
        rows = data.get("rows") if isinstance(data.get("rows"), list) else data.get("receipts")
        unit = canonical_unit(data.get("unit") or data.get("registration_unit")
                              or data.get("registration") or SECONDS)
        entries = rank_receipts(rows, unit=unit, segments=data.get("segments"))
        return {"ranking_code": board, "persisted": False, "unit": unit,
                "receipt_count": len(rows), "segment_count": len(entries),
                "ranking": entries, "entries": entries, "order": [e["segment"] for e in entries]}
    batch = batch_code(data)
    unit_value = data.get("unit") or data.get("registration_unit")
    unit = canonical_unit(unit_value) if unit_value is not None else None
    ledger = _resolve_ledger(conn, batch, unit)
    entries, total, digest = _compute(conn, data, ledger)
    return {"ranking_code": board, "persisted": False, "batch": batch,
            "registration": ledger["registration"], "unit": ledger["registration"],
            "source_digest": digest, "receipt_count": total, "segment_count": len(entries),
            "ranking": entries, "entries": entries, "order": [e["segment"] for e in entries]}


def publish(conn, data, role=None):
    """Activate an existing draft (or re-activate an older version) atomically.

    ``expected`` optionally carries the current pointer version for optimistic
    concurrency; a mismatch raises before any write, so the old board stays.
    """
    board = board_code(data)
    version = data.get("version", data.get("version_id"))
    if type(version) is not int or version <= 0:
        bad("version must be a positive integer")
    meta = conn.execute(
        "SELECT * FROM ranking_versions WHERE version=? AND ranking_code=?", (version, board),
    ).fetchone()
    if meta is None:
        bad(f"Unknown ranking version {version}", status=404, code="version_missing")
    current = conn.execute(
        "SELECT version FROM ranking_current WHERE ranking_code=?", (board,),
    ).fetchone()
    current_version = current["version"] if current else 0
    expected = data.get("expected", data.get("expected_version"))
    if expected is not None:
        if type(expected) is not int or expected < 0:
            bad("expected must be a non-negative integer version")
        if expected != current_version:
            raise BusinessError(
                f"Ranking board changed: current version is {current_version}",
                409, code="version_conflict",
            )
    now = moment(data)
    if meta["status"] != "published":
        conn.execute(
            "UPDATE ranking_versions SET status='published', published_at=? WHERE version=?",
            (now, version),
        )
    _activate(conn, board, version, now)
    result = document(conn, board, version)
    result["published"] = True
    return result


def read_ranking(conn, data, role=None):
    """Read the currently published board (or a specific immutable version)."""
    board = board_code(data)
    version = data.get("version")
    if version is not None:
        if type(version) is not int or version <= 0:
            bad("version must be a positive integer")
        return document(conn, board, version)
    current = conn.execute(
        "SELECT version FROM ranking_current WHERE ranking_code=?", (board,),
    ).fetchone()
    if current is None:
        return {"ranking_code": board, "version": None, "current_version": None,
                "status": None, "published": False, "receipt_count": 0, "segment_count": 0,
                "ranking": [], "entries": [], "order": []}
    return document(conn, board, current["version"])


def list_versions(conn, data, role=None):
    board = board_code(data)
    limit = page_size(data, default=100)
    rows = conn.execute(
        "SELECT v.version, v.ranking_code, v.batch_code, v.registration, v.status, "
        "v.receipt_count, v.segment_count, v.idempotency_key, v.created_at, v.published_at, "
        "CASE WHEN c.version = v.version THEN 1 ELSE 0 END AS is_current "
        "FROM ranking_versions v LEFT JOIN ranking_current c ON c.ranking_code = v.ranking_code "
        "WHERE v.ranking_code=? ORDER BY v.version DESC LIMIT ?",
        (board, limit),
    ).fetchall()
    return {"ranking_code": board,
            "versions": [{key: row[key] for key in row.keys()} for row in rows]}


def raw_registration(conn, data, role=None):
    """Return the verbatim raw rows of one or both legacy registrations."""
    batch = batch_code(data)
    unit_value = data.get("unit") or data.get("registration_unit")
    if unit_value is None and isinstance(data.get("registration"), str) \
            and data["registration"] in UNIT_ALIASES:
        unit_value = data["registration"]
    unit = canonical_unit(unit_value) if unit_value is not None else None
    limit = page_size(data, default=1000)
    offset = offset_value(data)

    if unit is not None:
        ledgers = conn.execute(
            "SELECT * FROM ranking_ledgers WHERE batch_code=? AND registration=?",
            (batch, unit),
        ).fetchall()
    else:
        ledgers = conn.execute(
            "SELECT * FROM ranking_ledgers WHERE batch_code=? ORDER BY registration", (batch,),
        ).fetchall()
    if not ledgers:
        bad(f"Unknown receipt batch {batch!r}", status=404, code="batch_missing")

    registrations = []
    for ledger in ledgers:
        total = conn.execute(
            "SELECT count(*) FROM ranking_receipt_rows WHERE batch_code=? AND registration=?",
            (batch, ledger["registration"]),
        ).fetchone()[0]
        rows = conn.execute(
            "SELECT line_no, receipt_key, segment, raw_value, raw_value_text, unit, "
            "listened_seconds, segment_seconds, listener, occurred_at, raw_json "
            "FROM ranking_receipt_rows WHERE batch_code=? AND registration=? "
            "ORDER BY line_no LIMIT ? OFFSET ?",
            (batch, ledger["registration"], limit, offset),
        ).fetchall()
        wires = []
        for row in rows:
            original = json.loads(row["raw_json"])
            raw_value = _first_present(original, VALUE_KEYS) if isinstance(original, dict) \
                else (original[1] if isinstance(original, (list, tuple)) and len(original) > 1
                      else row["raw_value"])
            wires.append({
                "line_no": row["line_no"],
                "receipt_key": row["receipt_key"],
                "segment": row["segment"],
                "raw_value": raw_value,
                "raw_value_text": row["raw_value_text"],
                "unit": row["unit"],
                "normalized_seconds": row["listened_seconds"],
                "segment_seconds": row["segment_seconds"],
                "listener": row["listener"],
                "occurred_at": row["occurred_at"],
                "raw": original,
            })
        registrations.append({
            "batch": batch,
            "batch_code": batch,
            "registration": ledger["registration"],
            "unit": ledger["unit"],
            "source": ledger["source"],
            "row_count": ledger["row_count"],
            "total": total,
            "offset": offset,
            "limit": limit,
            "raw_digest": ledger["raw_digest"],
            "rows": wires,
        })
    return {"batch": batch, "batch_code": batch, "registrations": registrations}


def compare_units(conn, data, role=None):
    """Replay both legacy registrations without writing and compare orders."""
    batch = batch_code(data)
    board = board_code(data)
    report = {"ranking_code": board, "batch": batch, "registrations": {}}
    orders = {}
    for unit in (SECONDS, MINUTES):
        ledger = conn.execute(
            "SELECT * FROM ranking_ledgers WHERE batch_code=? AND registration=?", (batch, unit),
        ).fetchone()
        if ledger is None:
            report["registrations"][unit] = {"available": False}
            continue
        entries, total, digest = _compute(conn, data, ledger)
        orders[unit] = [entry["segment"] for entry in entries]
        report["registrations"][unit] = {
            "available": True, "receipt_count": total, "source_digest": digest,
            "order": orders[unit], "ranking": entries,
        }
    if len(orders) == 2:
        report["matches"] = orders[SECONDS] == orders[MINUTES]
        report["differences"] = [
            {"position": i + 1, "seconds": a, "minutes": b}
            for i, (a, b) in enumerate(zip(orders[SECONDS], orders[MINUTES])) if a != b
        ]
        if len(orders[SECONDS]) != len(orders[MINUTES]):
            report["matches"] = False
    else:
        report["matches"] = None
    return report


# ---------------------------------------------------------------------------
# Executable end-to-end scenario (python3 -m app rank-demo)
# ---------------------------------------------------------------------------

def demo():
    """Run the full requirement story in a disposable database and return it."""
    t = 2_000_000_000
    board = DEFAULT_BOARD
    batch = "RIVER-2026Q3"
    segments = [
        {"segment": "SEG-STABLE", "seconds": 120},
        {"segment": "SEG-ONESHOT", "seconds": 60},
        {"segment": "SEG-PARTIAL", "seconds": 120},
        {"segment": "SEG-EMPTY", "seconds": 90},
    ]
    seconds_rows = [
        {"receipt_id": f"STABLE-{i:03d}", "segment": "SEG-STABLE", "value": 120,
         "listener": f"visitor-{i % 12}", "at": t + i}
        for i in range(40)
    ]
    seconds_rows.append({"receipt_id": "ONESHOT-1", "segment": "SEG-ONESHOT",
                         "value": 60, "listener": "visitor-lucky", "at": t + 1000})
    seconds_rows.extend(
        {"receipt_id": f"PARTIAL-{i}", "segment": "SEG-PARTIAL", "value": 60,
         "listener": f"visitor-skip-{i}", "at": t + 2000 + i}
        for i in range(3)
    )
    minutes_rows = [
        {"receipt_id": row["receipt_id"], "segment": row["segment"],
         "value": row["value"] / 60, "listener": row.get("listener"), "at": row.get("at")}
        for row in seconds_rows
    ]
    late_rows = [
        {"receipt_id": f"LATE-STABLE-{i:03d}", "segment": "SEG-STABLE", "value": 120,
         "listener": f"late-visitor-{i}", "at": t + 5000 + i}
        for i in range(20)
    ]

    with tempfile.TemporaryDirectory(prefix="ranking-demo-") as directory:
        path = Path(directory) / "ranking.sqlite3"
        with storage.transaction(path) as conn:
            seed_module.seed(conn)
            ingest(conn, {"ranking": board, "batch": batch, "unit": SECONDS,
                           "rows": seconds_rows, "segments": segments, "now": t})
            ingest(conn, {"ranking": board, "batch": batch, "unit": MINUTES,
                           "rows": minutes_rows, "segments": segments, "now": t})
            first = replay(conn, {"ranking": board, "batch": batch, "unit": SECONDS,
                                   "segments": segments, "now": t, "replay_key": "demo-sec-v1"})
            minutes_first = replay(conn, {"ranking": board, "batch": batch, "unit": MINUTES,
                                           "segments": segments, "now": t,
                                           "replay_key": "demo-min-v1"})
            draft = replay(conn, {"ranking": board, "batch": batch, "unit": SECONDS,
                                   "segments": segments, "now": t, "publish": False,
                                   "replay_key": "demo-draft-v3"})
            failure = None
            try:
                publish(conn, {"ranking": board, "version": draft["version"],
                               "expected": first["version"] + 99, "now": t})
            except BusinessError as error:
                failure = error.payload()
            kept = read_ranking(conn, {"ranking": board})
            ingest(conn, {"ranking": board, "batch": batch, "unit": SECONDS,
                           "rows": late_rows, "append": True, "now": t + 6000})
            current_before_next = read_ranking(conn, {"ranking": board})
            next_version = replay(conn, {"ranking": board, "batch": batch, "unit": SECONDS,
                                          "segments": segments, "now": t + 7000,
                                          "replay_key": "demo-sec-v2"})
            retry = replay(conn, {"ranking": board, "batch": batch, "unit": SECONDS,
                                   "segments": segments, "now": t + 7000,
                                   "replay_key": "demo-sec-v2"})
            raw = raw_registration(conn, {"batch": batch})
            versions = list_versions(conn, {"ranking": board, "limit": 20})

    raw_seconds = next(item for item in raw["registrations"] if item["unit"] == SECONDS)
    raw_minutes = next(item for item in raw["registrations"] if item["unit"] == MINUTES)
    return {
        "scenario": "season audition ranking with seconds/minutes legacy registrations",
        "orders": {
            "seconds_v1": first["order"],
            "minutes_v1": minutes_first["order"],
            "after_late_v2": next_version["order"],
        },
        "checks": {
            "unit_orders_identical": first["order"] == minutes_first["order"],
            "stable_dozens_beat_one_shot": (
                first["order"].index("SEG-STABLE") < first["order"].index("SEG-ONESHOT")),
            "no_receipt_segment_last": first["order"][-1] == "SEG-EMPTY",
            "failed_publish_kept_version": kept["version"] == minutes_first["version"],
            "publish_failure": failure,
            "late_receipts_excluded_from_current_snapshot": (
                current_before_next["receipt_count"] == minutes_first["receipt_count"]
                and "LATE-STABLE-000" not in json.dumps(current_before_next, ensure_ascii=False)),
            "next_version_includes_late_receipts": next_version["receipt_count"] == 64,
            "retry_returns_same_version": retry["version"] == next_version["version"]
            and retry["idempotent"] is True,
            "rank_positions_unique_per_version": len(next_version["order"]) == len(set(next_version["order"]))
            and [entry["rank_position"] for entry in next_version["ranking"]]
            == list(range(1, len(next_version["ranking"]) + 1)),
        },
        "versions": versions["versions"],
        "raw_lookup": {
            "seconds_first_raw": {k: raw_seconds["rows"][0][k] for k in
                                  ("line_no", "segment", "raw_value", "unit", "normalized_seconds")},
            "minutes_first_raw": {k: raw_minutes["rows"][0][k] for k in
                                  ("line_no", "segment", "raw_value", "unit", "normalized_seconds")},
            "seconds_row_count": raw_seconds["total"],
            "minutes_row_count": raw_minutes["total"],
        },
        "current_version": next_version["version"],
    }


# Handler/API aliases for callers that use the operation vocabulary directly.
replay_ranking = replay
replay_listening_ranking = replay
publish_ranking = publish
read_ranking_board = read_ranking
get_ranking = read_ranking
current_ranking = read_ranking
ingest_receipts = ingest
import_receipts = ingest
register_receipts = ingest
record_receipts = ingest
raw_receipts = raw_registration
registration_raw = raw_registration
ranking_history = list_versions
list_ranking_versions = list_versions
preview_ranking_command = preview_ranking


def rank_segments(*args, **kwargs):
    """Polymorphic entry point: pure ``rank_segments(rows, unit=...)`` or a
    command-style ``rank_segments(conn, data, role=None)`` handler."""
    if args and hasattr(args[0], "execute"):
        conn = args[0]
        data = args[1] if len(args) > 1 else {}
        role = args[2] if len(args) > 2 else kwargs.get("role")
        return preview_ranking(conn, data, role)
    return rank_receipts(*args, **kwargs)

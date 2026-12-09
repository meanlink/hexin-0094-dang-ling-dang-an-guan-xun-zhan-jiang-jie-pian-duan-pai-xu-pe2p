"""Tests for the season audition-receipt ranking subsystem.

Covers the task contract: seconds/minutes registration parity, the
one-off-full-listen guard, last-place zero-receipt segments, verbatim raw
lookup of both legacy registrations, version retention on failed publish,
late receipts entering only the next version, idempotent replay retry,
role boundaries and the 200k-row read/memory budget.
"""
import json
import os
import resource
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from app import seed as seed_demo
from domain import ranking, seed
from runtime.dispatch import invoke, list_for
from runtime.errors import BusinessError
from runtime.storage import connect

BOARD = ranking.DEFAULT_BOARD
SEGMENTS = [
    {"segment": "SEG-STABLE", "seconds": 120},
    {"segment": "SEG-ONESHOT", "seconds": 60},
    {"segment": "SEG-PARTIAL", "seconds": 120},
    {"segment": "SEG-EMPTY", "seconds": 90},
]


def stable_rows(count=40, segment="SEG-STABLE", seconds=120):
    return [{"receipt_id": f"{segment}-{i}", "segment": segment, "value": seconds}
            for i in range(count)]


class PureEngineTests(unittest.TestCase):
    def test_seconds_and_minutes_inputs_produce_identical_order(self):
        seconds_rows = stable_rows(40) + [
            {"segment": "SEG-ONESHOT", "value": 60},
            {"segment": "SEG-PARTIAL", "value": 60},
            {"segment": "SEG-PARTIAL", "value": 60},
            {"segment": "SEG-PARTIAL", "value": 60},
        ]
        minutes_rows = [
            {**row, "value": row["value"] / 60} for row in seconds_rows
        ]
        sec = ranking.rank_receipts(seconds_rows, ranking.SECONDS, segments=SEGMENTS)
        minute = ranking.rank_receipts(minutes_rows, ranking.MINUTES, segments=SEGMENTS)
        self.assertEqual([e["segment"] for e in sec], [e["segment"] for e in minute])
        self.assertEqual([e["rank"] for e in sec], list(range(1, len(sec) + 1)))
        for a, b in zip(sec, minute):
            self.assertAlmostEqual(a["score"], b["score"], places=5)
            self.assertEqual(a["stable_count"], b["stable_count"])

    def test_decimal_minute_conversion_is_order_stable(self):
        rows_seconds = [
            {"segment": "A", "value": 70}, {"segment": "B", "value": 85},
            {"segment": "C", "value": 40}, {"segment": "A", "value": 70},
        ]
        segments = [{"segment": "A", "seconds": 70}, {"segment": "B", "seconds": 85},
                    {"segment": "C", "seconds": 40}]
        minutes = [{**row, "value": row["value"] / 60} for row in rows_seconds]
        left = ranking.rank_receipts(rows_seconds, "seconds", segments=segments)
        right = ranking.rank_receipts(minutes, "minutes", segments=segments)
        self.assertEqual([e["segment"] for e in left], [e["segment"] for e in right])

    def test_one_or_two_full_listens_cannot_beat_dozens_of_stable(self):
        rows = (
            [{"segment": "ONE-SHOT", "value": 60}]
            + [{"segment": "TWO-SHOT", "value": 60} for _ in range(2)]
            + stable_rows(48, segment="DOZENS-STABLE", seconds=120)
        )
        segments = [{"segment": "ONE-SHOT", "seconds": 60},
                    {"segment": "TWO-SHOT", "seconds": 60},
                    {"segment": "DOZENS-STABLE", "seconds": 120},
                    {"segment": "NO-RECEIPTS", "seconds": 30}]
        order = ranking.rank_receipts(rows, "seconds", segments=segments)
        names = [e["segment"] for e in order]
        self.assertLess(names.index("DOZENS-STABLE"), names.index("ONE-SHOT"))
        self.assertLess(names.index("DOZENS-STABLE"), names.index("TWO-SHOT"))
        self.assertEqual(names[-1], "NO-RECEIPTS")
        by_name = {e["segment"]: e for e in order}
        self.assertEqual(by_name["DOZENS-STABLE"]["score"], 48)
        self.assertEqual(by_name["ONE-SHOT"]["score"], 1)
        self.assertEqual(by_name["TWO-SHOT"]["score"], 2)

    def test_zero_receipt_segments_are_appended_last_and_code_ordered(self):
        order = ranking.rank_receipts(
            [{"segment": "LIVE", "value": 30}], "seconds",
            segments=[{"segment": "LIVE", "seconds": 30},
                      {"segment": "ZETA", "seconds": 10},
                      {"segment": "ALPHA", "seconds": 10}],
        )
        names = [e["segment"] for e in order]
        self.assertEqual(names, ["LIVE", "ALPHA", "ZETA"])
        self.assertEqual([e["rank_position"] for e in order], [1, 2, 3])

    def test_unknown_unit_rejected(self):
        with self.assertRaises(BusinessError):
            ranking.rank_receipts([{"segment": "A", "value": 1}], "hours")


class HandlerFlowTests(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        self.addCleanup(self.conn.close)
        seed.seed(self.conn)
        self.batch = "RIVER-2026Q3"

    def replay(self, **changes):
        body = {"ranking": BOARD, "batch": self.batch, "unit": "seconds",
                "segments": SEGMENTS, "now": seed.NOW}
        body.update(changes)
        return ranking.replay(self.conn, body)

    def test_two_legacy_registrations_agree_through_command_handlers(self):
        seconds_rows = stable_rows(40) + [
            {"receipt_id": "ONE", "segment": "SEG-ONESHOT", "value": 60},
            {"receipt_id": "P1", "segment": "SEG-PARTIAL", "value": 60},
            {"receipt_id": "P2", "segment": "SEG-PARTIAL", "value": 60},
            {"receipt_id": "P3", "segment": "SEG-PARTIAL", "value": 60},
        ]
        minutes_rows = [{**row, "value": row["value"] / 60} for row in seconds_rows]
        ranking.ingest(self.conn, {"ranking": BOARD, "batch": self.batch, "unit": "seconds",
                                   "rows": seconds_rows, "now": seed.NOW})
        ranking.ingest(self.conn, {"ranking": BOARD, "batch": self.batch, "unit": "minutes",
                                   "rows": minutes_rows, "now": seed.NOW})
        sec = self.replay(unit="seconds")
        minute = self.replay(unit="minutes")
        self.assertEqual(sec["order"], minute["order"])
        self.assertEqual(sec["ranking"][0]["segment"], "SEG-STABLE")
        self.assertLess(sec["order"].index("SEG-STABLE"), sec["order"].index("SEG-ONESHOT"))
        # Every seeded catalogue segment without receipts is present exactly once.
        catalogue = {row["code"] for row in self.conn.execute("SELECT code FROM recordings")}
        self.assertTrue(catalogue.issubset(set(sec["order"])))
        self.assertEqual(len(sec["order"]), len(set(sec["order"])))
        positions = [e["rank_position"] for e in sec["ranking"]]
        self.assertEqual(positions, list(range(1, len(positions) + 1)))

    def test_raw_values_of_both_registrations_remain_queryable(self):
        ranking.ingest_seconds(self.conn, {"batch": "RAW-BATCH", "rows": [
            {"receipt_id": "s1", "segment": "REC-DESK", "value": 85, "listener": "l1"}]})
        ranking.ingest_minutes(self.conn, {"batch": "RAW-BATCH", "rows": [
            {"receipt_id": "m1", "segment": "REC-DESK", "value": 85 / 60, "listener": "l1"}]})
        raw = ranking.raw_registration(self.conn, {"batch": "RAW-BATCH"})
        by_unit = {item["unit"]: item for item in raw["registrations"]}
        self.assertEqual(set(by_unit), {"seconds", "minutes"})
        sec_row = by_unit["seconds"]["rows"][0]
        min_row = by_unit["minutes"]["rows"][0]
        self.assertEqual(sec_row["raw_value"], 85)
        self.assertEqual(sec_row["raw"], {"receipt_id": "s1", "segment": "REC-DESK",
                                          "value": 85, "listener": "l1"})
        self.assertAlmostEqual(min_row["raw_value"], 85 / 60)
        self.assertAlmostEqual(min_row["normalized_seconds"], 85, places=5)
        self.assertEqual(sec_row["normalized_seconds"], 85.0)

    def test_failed_publish_keeps_previous_version(self):
        ranking.ingest(self.conn, {"batch": self.batch, "unit": "seconds",
                                   "rows": stable_rows(10, "SEG-STABLE"), "segments": SEGMENTS})
        first = self.replay()
        draft = self.replay(publish=False, replay_key="draft-1")
        self.assertEqual(draft["status"], "draft")
        with self.assertRaisesRegex(BusinessError, "version is") as denied:
            ranking.publish(self.conn, {"ranking": BOARD, "version": draft["version"],
                                          "expected": first["version"] + 5})
        self.assertEqual(denied.exception.code, "version_conflict")
        # Unknown version is also a failed publication and must not move pointer.
        with self.assertRaises(BusinessError):
            ranking.publish(self.conn, {"ranking": BOARD, "version": 99999})
        current = ranking.read_ranking(self.conn, {"ranking": BOARD})
        self.assertEqual(current["version"], first["version"])
        self.assertEqual([e["segment"] for e in current["ranking"]], first["order"])
        # Correct optimistic expectation publishes the draft and switches board.
        published = ranking.publish(self.conn, {"ranking": BOARD,
                                                "version": draft["version"],
                                                "expected": first["version"]})
        self.assertTrue(published["is_current"])
        self.assertEqual(ranking.read_ranking(self.conn, {"ranking": BOARD})["version"],
                         draft["version"])
        # Old immutable version is still readable.
        old = ranking.read_ranking(self.conn, {"ranking": BOARD, "version": first["version"]})
        self.assertEqual(old["version"], first["version"])

    def test_late_receipts_only_enter_next_replay(self):
        ranking.ingest(self.conn, {"batch": self.batch, "unit": "seconds",
                                   "rows": stable_rows(10, "SEG-STABLE")
                                   + [{"segment": "SEG-ONESHOT", "value": 60}],
                                   "segments": SEGMENTS})
        first = self.replay(replay_key="v1")
        self.assertEqual(first["receipt_count"], 11)
        ranking.ingest(self.conn, {"batch": self.batch, "unit": "seconds",
                                   "rows": [{"receipt_id": f"LATE-STABLE-{i}",
                                             "segment": "SEG-STABLE", "value": 120}
                                            for i in range(50)], "append": True})
        snapshot = ranking.read_ranking(self.conn, {"ranking": BOARD})
        self.assertEqual(snapshot["version"], first["version"])
        self.assertEqual(snapshot["receipt_count"], 11)
        stable_entry = next(e for e in snapshot["ranking"] if e["segment"] == "SEG-STABLE")
        self.assertEqual(stable_entry["stable_count"], 10)
        next_version = self.replay(replay_key="v2")
        self.assertEqual(next_version["receipt_count"], 61)
        stable_entry = next(e for e in next_version["ranking"] if e["segment"] == "SEG-STABLE")
        self.assertEqual(stable_entry["stable_count"], 60)
        # The published v1 snapshot remains frozen at 11 receipts.
        frozen = ranking.read_ranking(self.conn, {"ranking": BOARD, "version": first["version"]})
        self.assertEqual(frozen["receipt_count"], 11)

    def test_replay_key_retry_returns_same_version_without_duplicate_ranks(self):
        ranking.ingest(self.conn, {"batch": self.batch, "unit": "seconds",
                                   "rows": stable_rows(20), "segments": SEGMENTS})
        body = {"ranking": BOARD, "batch": self.batch, "unit": "seconds",
                "segments": SEGMENTS, "replay_key": "same-batch-key"}
        first = ranking.replay(self.conn, body)
        retry = ranking.replay(self.conn, body)
        self.assertEqual(retry["version"], first["version"])
        self.assertTrue(retry["idempotent"])
        jobs = self.conn.execute(
            "SELECT count(*) FROM ranking_replay_jobs WHERE replay_key=?", ("same-batch-key",),
        ).fetchone()[0]
        self.assertEqual(jobs, 1)
        versions = self.conn.execute("SELECT count(*) FROM ranking_versions").fetchone()[0]
        self.assertEqual(versions, 1)
        count = self.conn.execute(
            "SELECT count(*) FROM ranking_entries WHERE version=?", (first["version"],),
        ).fetchone()[0]
        self.assertEqual(count, len(first["ranking"]))
        positions = [r[0] for r in self.conn.execute(
            "SELECT rank_position FROM ranking_entries WHERE version=? ORDER BY rank_position",
            (first["version"],))]
        self.assertEqual(positions, list(range(1, count + 1)))
        segments = [r[0] for r in self.conn.execute(
            "SELECT segment FROM ranking_entries WHERE version=?", (first["version"],))]
        self.assertEqual(len(segments), len(set(segments)))

    def test_compare_units_reports_match(self):
        rows_s = stable_rows(25) + [{"segment": "SEG-ONESHOT", "value": 60}]
        rows_m = [{**r, "value": r["value"] / 60} for r in rows_s]
        ranking.ingest(self.conn, {"batch": self.batch, "unit": "seconds", "rows": rows_s})
        ranking.ingest(self.conn, {"batch": self.batch, "unit": "minutes", "rows": rows_m})
        report = ranking.compare_units(self.conn, {"batch": self.batch, "segments": SEGMENTS})
        self.assertTrue(report["matches"], report.get("differences"))

    def test_empty_board_read_is_empty_not_error(self):
        result = ranking.read_ranking(self.conn, {"ranking": "never-published"})
        self.assertFalse(result["published"])
        self.assertEqual(result["ranking"], [])


class FileImportTests(unittest.TestCase):
    def test_jsonl_file_import_streams_and_replays(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(folder) / "rank.sqlite3"
        rows_file = Path(folder) / "receipts.jsonl"
        with rows_file.open("w", encoding="utf-8") as handle:
            for i in range(5000):
                handle.write(json.dumps({
                    "receipt_id": f"F-{i}", "segment": f"SEG-{i % 5}", "value": 120}) + "\n")
        conn = connect(path)
        self.addCleanup(conn.close)
        summary = ranking.import_file(conn, batch="FILE-BATCH", unit="seconds", path=rows_file)
        conn.commit()
        self.assertEqual(summary["inserted"], 5000)
        self.assertEqual(summary["row_count"], 5000)
        segments = [{"segment": f"SEG-{i}", "seconds": 120} for i in range(5)]
        doc = ranking.replay(conn, {"ranking": BOARD, "batch": "FILE-BATCH",
                                    "unit": "seconds", "segments": segments})
        conn.commit()
        self.assertEqual(doc["receipt_count"], 5000)
        self.assertEqual(len(doc["order"]), 5)
        raw = ranking.raw_registration(conn, {"batch": "FILE-BATCH", "limit": 3})
        self.assertEqual(raw["registrations"][0]["total"], 5000)
        self.assertEqual(len(raw["registrations"][0]["rows"]), 3)


class DispatchAndRecoveryTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "desk.sqlite3"
        seed_demo(self.path)
        self.body = {
            "ranking": BOARD, "batch": "DISPATCH-BATCH", "unit": "seconds",
            "segments": SEGMENTS,
            "rows": stable_rows(30, "SEG-STABLE") + [{"segment": "SEG-ONESHOT", "value": 60}],
        }

    def call(self, name, body=None, role="operator", key=None):
        return invoke(name, body if body is not None else self.body, role,
                      path=self.path, request_key=key)

    def test_viewer_cannot_publish_but_can_read(self):
        with self.assertRaises(BusinessError) as denied:
            self.call("ingest-ranking-receipts", role="viewer")
        self.assertEqual(denied.exception.status, 403)
        empty = self.call("read-ranking", {"ranking": BOARD}, role="viewer")
        self.assertEqual(empty["order"], [])
        self.assertIn("read-ranking", list_for("viewer"))
        self.assertNotIn("replay-ranking", list_for("viewer"))

    def test_failed_replay_transaction_rolls_back_and_retry_has_one_rank_table(self):
        # First attempt fails while activating the new version; the surrounding
        # dispatch transaction must undo version and rank rows.
        with patch("domain.ranking._activate", side_effect=RuntimeError("injected publish failure")):
            with self.assertRaises(RuntimeError):
                self.call("replay-ranking")
        store = connect(self.path)
        self.addCleanup(store.close)
        self.assertEqual(store.execute("SELECT count(*) FROM ranking_versions").fetchone()[0], 0)
        self.assertEqual(store.execute("SELECT count(*) FROM ranking_entries").fetchone()[0], 0)
        self.assertEqual(store.execute("SELECT count(*) FROM ranking_ledgers").fetchone()[0], 0)
        # Retry of the same batch succeeds and creates exactly one table.
        ok = self.call("replay-ranking")
        self.assertEqual(ok["version"], 1)
        self.assertEqual(store.execute("SELECT count(*) FROM ranking_versions").fetchone()[0], 1)
        entry_count = store.execute(
            "SELECT count(*) FROM ranking_entries WHERE version=1").fetchone()[0]
        self.assertEqual(entry_count, len(ok["ranking"]))
        positions = [r[0] for r in store.execute(
            "SELECT rank_position FROM ranking_entries WHERE version=1 ORDER BY rank_position")]
        self.assertEqual(positions, list(range(1, entry_count + 1)))
        # A retry carrying the same domain replay key is deduplicated.
        again = self.call("replay-ranking", {**self.body, "replay_key": "dispatch-key"})
        same = self.call("replay-ranking", {**self.body, "replay_key": "dispatch-key"})
        self.assertEqual(again["version"], same["version"])
        self.assertEqual(store.execute("SELECT count(*) FROM ranking_versions").fetchone()[0], 2)

    def test_http_style_idempotency_key_replays_stored_result(self):
        first = self.call("replay-ranking", key="http-retry-1")
        second = self.call("replay-ranking", key="http-retry-1")
        self.assertEqual(first, second)
        with self.assertRaisesRegex(BusinessError, "different body"):
            self.call("replay-ranking", {**self.body, "batch": "OTHER"}, key="http-retry-1")


@unittest.skipUnless(os.environ.get("RANKING_SCALE_TEST") == "1",
                     "set RANKING_SCALE_TEST=1 to run the 200k receipt budget check")
class ScaleBudgetTests(unittest.TestCase):
    def test_200k_readback_under_two_seconds_and_memory_under_512mib(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(folder) / "scale.sqlite3"
        conn = connect(path)
        self.addCleanup(conn.close)
        segments = [{"segment": f"SEG-{i:02d}", "seconds": 60 + (i % 12) * 30}
                    for i in range(40)]
        rows = []
        for i in range(200_000):
            seg = f"SEG-{i % 40:02d}"
            length = 60 + ((i % 40) % 12) * 30
            rows.append({"receipt_id": f"R-{i}", "segment": seg,
                         "value": length if i % 10 else length // 2})
        ranking.ingest(conn, {"ranking": BOARD, "batch": "SCALE", "unit": "seconds",
                               "rows": rows, "segments": segments})
        ranking.replay(conn, {"ranking": BOARD, "batch": "SCALE", "unit": "seconds",
                               "segments": segments})
        started = time.perf_counter()
        result = ranking.read_ranking(conn, {"ranking": BOARD})
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 2.0, f"readback took {elapsed:.3f}s")
        self.assertEqual(result["receipt_count"], 200_000)
        peak_kib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        self.assertLess(peak_kib, 512 * 1024, f"peak RSS {peak_kib / 1024:.1f} MiB")
        print(f"\n[scale] readback={elapsed*1000:.1f}ms peak_rss={peak_kib/1024:.1f}MiB")


if __name__ == "__main__":
    unittest.main()

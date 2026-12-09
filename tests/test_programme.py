import unittest

from domain import archive, listeners, programme, seed
from runtime.errors import BusinessError
from runtime.storage import connect


class ProgrammeTests(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        self.addCleanup(self.conn.close)
        seed.seed(self.conn)
        self.body = {"tour": seed.TOUR, "alias": seed.ALIAS, "now": seed.NOW}

    def test_required_coverage_and_deadline_order(self):
        report = programme.preview(self.conn, self.body)
        self.assertEqual([item["recording"] for item in report["timeline"]], ["REC-DESK", "REC-MAP"])
        self.assertEqual(report["duration"], 155)
        self.assertEqual(report["gaps"], {})

    def test_dirty_missing_caption_degrades_without_choosing_wrong_language(self):
        report = programme.preview(self.conn, self.body)
        self.assertEqual(report["filtered"]["missing_transcript"], 1)
        self.assertEqual(report["filtered"]["language"], 1)
        self.assertEqual({item["gallery"] for item in report["timeline"]}, {"map", "ledger"})

    def test_take_expiry_requires_room_for_full_playback(self):
        report = programme.preview(self.conn, {**self.body, "now": seed.NOW + 150})
        self.assertEqual(report["gaps"]["ledger"], "no_eligible_recording")
        self.assertEqual(report["filtered"]["duration_window"], 1)

    def test_budget_tracks_explicit_required_coverage_gap(self):
        listeners.set_profile(self.conn, {
            "alias": seed.ALIAS, "expected": 1, "now": seed.NOW, "consent_until": seed.NOW + 100,
            "language": "en", "transcripts": True, "intensity": 3, "budget": 90,
        })
        report = programme.preview(self.conn, self.body)
        self.assertEqual(len(report["timeline"]), 1)
        self.assertEqual(list(report["gaps"].values()), ["duration_or_coverage_tradeoff"])

    def test_same_subject_not_preferred_over_diverse_gallery(self):
        t = seed.NOW
        a = programme.Segment("A", 1, "north", "river", 20, t + 100, 50)
        b = programme.Segment("B", 1, "south", "river", 20, t + 100, 80)
        c = programme.Segment("C", 1, "south", "ledger", 20, t + 100, 1)
        actual = programme.choose({"north": [a], "south": [b, c]}, {"north", "south"}, 60, t)
        self.assertEqual(programme.identity(actual), ("A", "C"))

    def test_empty_queue_cannot_be_issued(self):
        for key, *_ in seed.RECORDINGS:
            archive.retire(self.conn, {"recording": key})
        with self.assertRaisesRegex(BusinessError, "No recordings"):
            programme.build(self.conn, {**self.body, "ticket": "NO-CONTENT"})
        self.assertEqual(self.conn.execute("SELECT count(*) FROM listening_queues").fetchone()[0], 0)

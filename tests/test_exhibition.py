import unittest

from domain import archive, exhibition, seed
from runtime.errors import BusinessError
from runtime.storage import connect


class ExhibitionTests(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        self.addCleanup(self.conn.close)
        seed.seed(self.conn)
        self.key = seed.TOUR
        self.window = {
            "tour": self.key, "gallery": "map", "expected": 4, "starts": seed.NOW - 100,
            "stops": seed.NOW + 100, "required": True, "emphasis": 3,
        }

    def test_published_epoch_covers_current_programme(self):
        tour, _, active = exhibition.active(self.conn, self.key, seed.NOW)
        self.assertEqual(tour["epoch"], 4)
        self.assertEqual(set(active), {"map", "ledger", "instruments"})

    def test_new_schedule_at_stale_epoch_fails_without_overwriting(self):
        updated = exhibition.assign_gallery(self.conn, self.window)
        self.assertEqual(updated["epoch"], 5)
        with self.assertRaisesRegex(BusinessError, "Tour changed"):
            exhibition.assign_gallery(self.conn, {**self.window, "stops": seed.NOW + 500})
        _, _, active = exhibition.active(self.conn, self.key, seed.NOW)
        self.assertEqual(active["map"]["stops"], self.window["stops"])

    def test_gallery_cannot_outlive_exhibition(self):
        with self.assertRaisesRegex(BusinessError, "inside"):
            exhibition.assign_gallery(self.conn, {**self.window, "stops": seed.NOW + 901})

    def test_optional_uncovered_does_not_block_but_required_does(self):
        archive.register(self.conn, {"recording": "DRAFT", "gallery": "upper", "subject": "survey"})
        draft = {**self.window, "gallery": "upper", "required": False}
        exhibition.assign_gallery(self.conn, draft)
        self.assertEqual(exhibition.publish(self.conn, {"tour": self.key, "expected": 5})["epoch"], 6)
        exhibition.assign_gallery(self.conn, {**draft, "required": True, "expected": 6})
        with self.assertRaisesRegex(BusinessError, "upper"):
            exhibition.publish(self.conn, {"tour": self.key, "expected": 7})

    def test_closed_tour_ends_queue_planning_immediately(self):
        exhibition.close(self.conn, {"tour": self.key, "expected": 4})
        with self.assertRaisesRegex(BusinessError, "published run"):
            exhibition.active(self.conn, self.key, seed.NOW)

    def test_gallery_can_be_closed_during_open_tour(self):
        exhibition.assign_gallery(self.conn, self.window)
        _, known, active = exhibition.active(self.conn, self.key, self.window["stops"])
        self.assertIn("map", known)
        self.assertNotIn("map", active)

    def test_future_closure_truncates_available_playback_before_it_begins(self):
        closure = {"tour": self.key, "expected": 4, "gallery": "map", "begins": seed.NOW + 15,
                   "until": seed.NOW + 30, "notice": "SCAN-CART", "reason": "Move scanning equipment"}
        actual = exhibition.interrupt(self.conn, closure)
        self.assertEqual(actual["epoch"], 5)
        status = exhibition.visitor_calendar(self.conn, {"tour": self.key, "now": seed.NOW})
        self.assertEqual(status["galleries"]["map"]["play_until"], closure["begins"])
        self.assertEqual(status["galleries"]["map"]["notice"]["message"], closure["reason"])
        _, _, blocked = exhibition.active(self.conn, self.key, closure["begins"])
        self.assertNotIn("map", blocked)
        _, _, reopened = exhibition.active(self.conn, self.key, closure["until"])
        self.assertIn("map", reopened)

    def test_adjacent_outages_allowed_but_overlaps_rejected(self):
        expected = 4
        base = {"tour": self.key, "gallery": "map", "reason": "Inspection", "expected": expected}
        exhibition.interrupt(self.conn, {**base, "notice": "FIRST", "begins": seed.NOW, "until": seed.NOW+10})
        with self.assertRaisesRegex(BusinessError, "overlapping"):
            exhibition.interrupt(self.conn, {**base, "expected": 5, "notice": "SECOND",
                                             "begins": seed.NOW+9, "until": seed.NOW+20})
        self.assertEqual(exhibition.interrupt(self.conn, {**base, "expected": 5, "notice": "SECOND",
                                                         "begins": seed.NOW+10, "until": seed.NOW+20})["epoch"], 6)

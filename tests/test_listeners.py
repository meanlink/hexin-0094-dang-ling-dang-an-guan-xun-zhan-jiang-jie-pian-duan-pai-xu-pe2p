import unittest

from domain import listeners, seed
from runtime.errors import BusinessError
from runtime.storage import connect


class ListenerTests(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        self.addCleanup(self.conn.close)
        seed.seed(self.conn)
        self.body = {
            "alias": seed.ALIAS, "expected": 1, "now": seed.NOW, "consent_until": seed.NOW + 120,
            "language": "fr", "transcripts": True, "intensity": 1, "budget": 900,
            "interests": [{"subject": "surveys", "weight": 4}],
        }

    def summary(self, at=seed.NOW):
        return listeners.current(self.conn, seed.ALIAS, at)

    def test_renewal_replaces_interest_set(self):
        self.assertEqual(listeners.set_profile(self.conn, self.body)["revision"], 2)
        actual = self.summary()
        self.assertEqual(actual.interests, {"surveys": 4})
        self.assertEqual(actual.language, "fr")

    def test_consent_expiry_preserves_access_requirements(self):
        listeners.set_profile(self.conn, self.body)
        self.assertTrue(self.summary(seed.NOW + 119).personalized)
        fallback = self.summary(seed.NOW + 120)
        self.assertFalse(fallback.personalized)
        self.assertEqual(fallback.interests, {})
        self.assertEqual((fallback.intensity, fallback.transcripts, fallback.language), (1, True, "fr"))
        self.assertEqual(fallback.budget, 180)

    def test_revocation_removes_private_preference_rows(self):
        result = listeners.revoke(self.conn, {"alias": seed.ALIAS, "expected": 1})
        self.assertEqual(result["revision"], 2)
        self.assertFalse(self.summary().personalized)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM listener_interests").fetchone()[0], 0)

    def test_fullwidth_interest_cannot_collide_with_existing_weight(self):
        duplicate = [{"subject": "surveys", "weight": 4}, {"subject": "ＳＵＲＶＥＹＳ", "weight": 1}]
        with self.assertRaisesRegex(BusinessError, "ambiguous"):
            listeners.set_profile(self.conn, {**self.body, "interests": duplicate})
        self.assertEqual(self.summary().revision, 1)

    def test_renewal_after_revocation_requires_new_head(self):
        listeners.revoke(self.conn, {"alias": seed.ALIAS, "expected": 1})
        with self.assertRaisesRegex(BusinessError, "refresh"):
            listeners.set_profile(self.conn, self.body)
        listeners.set_profile(self.conn, {**self.body, "expected": 2})
        self.assertTrue(self.summary().personalized)

    def test_non_boolean_accessibility_flag_rejected(self):
        with self.assertRaisesRegex(BusinessError, "boolean"):
            listeners.set_profile(self.conn, {**self.body, "transcripts": 1})
        self.assertTrue(self.summary().transcripts)

    def test_history_paginates_without_restoring_deleted_interests(self):
        listeners.set_profile(self.conn, self.body)
        listeners.revoke(self.conn, {"alias": seed.ALIAS, "expected": 2})
        page = listeners.consent_history(self.conn, {"alias": seed.ALIAS, "limit": 2})
        self.assertEqual([event["kind"] for event in page["events"]], ["granted", "granted"])
        tail = listeners.consent_history(self.conn, {"alias": seed.ALIAS, "after": page["next_after"]})
        self.assertEqual(tail["events"][0]["kind"], "withdrawn")
        self.assertIsNone(tail["next_after"])
        self.assertNotIn("interests", tail["events"][0])

    def test_renewal_notice_upper_edge_includes_expiry(self):
        self.assertEqual(listeners.upcoming_expirations(self.conn, {"now": seed.NOW, "within": 599})["renewals"], [])
        due = listeners.upcoming_expirations(self.conn, {"now": seed.NOW, "within": 600})
        self.assertEqual(due["renewals"][0]["revision"], 1)
        listeners.revoke(self.conn, {"alias": seed.ALIAS, "expected": 1})
        self.assertFalse(listeners.upcoming_expirations(self.conn, {"now": seed.NOW, "within": 600})["renewals"])

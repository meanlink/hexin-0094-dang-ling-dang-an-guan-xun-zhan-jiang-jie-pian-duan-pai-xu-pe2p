import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app import seed
from domain.seed import ALIAS, NOW, TOUR
from runtime.dispatch import invoke
from runtime.errors import BusinessError
from runtime.storage import connect


class DeskIntegrationTests(unittest.TestCase):
    def setUp(self):
        profile = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(profile) / "desk.sqlite3"
        seed(self.path)
        self.case = {"tour": TOUR, "alias": ALIAS, "now": NOW}
        self.offer = {"ticket": "DESK-IO", "now": NOW, "position": 0, "device": "RECEIVER-17"}

    def call(self, name, data, role="operator", key=None):
        return invoke(name, data, role, path=self.path, request_key=key)

    def test_cold_process_can_resume_previously_issued_queue(self):
        self.call("issue-listening-queue", {**self.case, "ticket": self.offer["ticket"]})
        first = self.call("offer-segment", self.offer)
        store = connect(self.path)
        self.addCleanup(store.close)
        count = store.execute("SELECT count(*) FROM listening_queues").fetchone()[0]
        self.assertEqual(count, 1)
        self.assertEqual(store.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        second = self.call("offer-segment", {**self.offer, "now": NOW + 2})
        self.assertEqual(first, second)

    def test_permission_checks_use_requested_operation(self):
        with self.assertRaises(BusinessError) as denial:
            self.call("issue-listening-queue", {**self.case, "ticket": "NO"}, "viewer")
        self.assertEqual(denial.exception.status, 403)
        self.assertNotIn("ticket", self.call("preview-listening-queue", self.case, "viewer"))
        with self.assertRaises(BusinessError) as denial:
            self.call("consent-history", {"alias": ALIAS})
        self.assertEqual(denial.exception.status, 403)

    def test_duplicate_issue_uses_same_receipt_and_different_request_conflicts(self):
        body = {**self.case, "ticket": "DUP"}
        initial = self.call("issue-listening-queue", body, key="onsite-417")
        self.assertEqual(self.call("issue-listening-queue", body, key="onsite-417"), initial)
        with self.assertRaisesRegex(BusinessError, "different body"):
            self.call("issue-listening-queue", {**body, "ticket": "DUO"}, key="onsite-417")
        self.assertEqual(self.call("playback-history", {"ticket": "DUP"})["planned"], 2)

    def test_new_withdrawal_applies_to_same_optional_http_key(self):
        self.call("issue-listening-queue", {**self.case, "ticket": self.offer["ticket"]})
        online = self.call("offer-segment", self.offer, key="device-conn-4")
        self.call("withdraw-recording", {"recording": online["recording"]}, "admin")
        with self.assertRaisesRegex(BusinessError, "retired"):
            self.call("offer-segment", self.offer, key="device-conn-4")

    def test_first_concurrent_device_wins_and_other_gets_business_error(self):
        self.call("issue-listening-queue", {**self.case, "ticket": self.offer["ticket"]})

        def claim(device):
            try:
                self.call("offer-segment", {**self.offer, "device": device})
            except BusinessError as error:
                return device, error.code
            return device, "offered"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = dict(pool.map(claim, ("RECEIVER-A", "RECEIVER-B")))
        self.assertEqual(sorted(results.values()), ["device_conflict", "offered"])
        winner = next(device for device, status in results.items() if status == "offered")
        actual = self.call("playback-history", {"ticket": self.offer["ticket"]})
        self.assertEqual(len(actual["events"]), 1)
        self.assertEqual(actual["events"][0]["device"], winner)

    def test_seed_preserves_edited_exhibit_policy(self):
        original = seed(self.path)
        self.call("close-tour", {"tour": TOUR, "expected": 4}, "admin")
        self.assertEqual(seed(self.path), original)
        with self.assertRaisesRegex(BusinessError, "published run"):
            self.call("preview-listening-queue", self.case)

    def test_closure_version_changes_pick_even_if_tape_still_approved(self):
        baseline = self.call("preview-listening-queue", self.case)
        self.call("announce-gallery-closure", {
            "tour": TOUR, "gallery": "ledger", "expected": baseline["epoch"], "begins": NOW,
            "until": NOW+180, "notice": "ART-MOVE", "reason": "Loan crates in hallway",
        })
        fallback = self.call("preview-listening-queue", self.case)
        self.assertEqual(fallback["epoch"], baseline["epoch"] + 1)
        self.assertEqual(fallback["gaps"]["ledger"], "gallery_closed")
        self.assertNotEqual(fallback["eligibility"], baseline["eligibility"])

    def test_new_take_revision_breaks_exact_receipt_without_withdrawing_recording(self):
        self.call("issue-listening-queue", {**self.case, "ticket": self.offer["ticket"]})
        stage = self.call("stage-take", {
            "recording": "REC-DESK", "caption": "Corrected ledger reading",
            "seconds": 65, "language": "en", "transcript": "Winter toll entries were recorded separately.",
            "intensity": 2, "observed": NOW-1, "expires": NOW+300,
        })
        self.call("approve-take", {**stage, "expected": 1, "now": NOW}, "admin")
        with self.assertRaisesRegex(BusinessError, "replaced"):
            self.call("offer-segment", self.offer)
        fresh = self.call("issue-listening-queue", {**self.case, "ticket": "REVISED-QUEUE"})
        clip = next(item for item in fresh["timeline"] if item["recording"] == "REC-DESK")
        self.assertEqual((clip["seconds"], clip["revision"]), (65, 2))

import tempfile
import unittest
from pathlib import Path

from domain import archive, seed
from runtime.errors import BusinessError
from runtime.storage import connect


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.conn = connect(Path(folder) / "archive.sqlite3")
        self.addCleanup(self.conn.close)
        seed.seed(self.conn)
        self.now = seed.NOW
        self.take = {
            "recording": "REC-MAP", "caption": "New ferry notes", "seconds": 45, "intensity": 1,
            "language": "en", "transcript": "Visibility shifts with rainfall.", "observed": self.now,
            "expires": self.now + 180,
        }

    def approve(self, receipt, **changes):
        return archive.approve(self.conn, {**receipt, "expected": 1, "now": self.now, **changes})

    def test_unapproved_take_not_visible(self):
        receipt = archive.add_take(self.conn, self.take)
        self.assertEqual(receipt["revision"], 2)
        item = next(item for item in archive.available(self.conn, self.now) if item["recording"] == "REC-MAP")
        self.assertEqual(item["caption"], "River crossing survey")

    def test_same_digest_checked_at_publication(self):
        receipt = archive.add_take(self.conn, self.take)
        with self.assertRaisesRegex(BusinessError, "different take"):
            self.approve(receipt, checksum="a" * 64)
        self.assertEqual(self.approve(receipt)["revision"], 2)

    def test_stale_head_cannot_publish_normal_replacement(self):
        receipt = archive.add_take(self.conn, self.take)
        with self.assertRaisesRegex(BusinessError, "head changed"):
            self.approve(receipt, expected=0)
        self.assertEqual(self.approve(receipt)["revision"], 2)

    def test_retirement_terminal_when_later_take_preexists(self):
        receipt = archive.add_take(self.conn, self.take)
        archive.retire(self.conn, {"recording": "REC-MAP"})
        with self.assertRaisesRegex(BusinessError, "cannot publish"):
            self.approve(receipt)
        self.assertNotIn("REC-MAP", {row["recording"] for row in archive.available(self.conn, self.now)})

    def test_exact_expiry_excludes_replacement_but_does_not_rollback(self):
        receipt = archive.add_take(self.conn, self.take)
        self.approve(receipt)
        for instant, expected in ((self.now + 179, True), (self.now + 180, False)):
            with self.subTest(instant=instant):
                keys = {row["recording"] for row in archive.available(self.conn, instant)}
                self.assertEqual("REC-MAP" in keys, expected)

    def test_approval_observation_start_is_inclusive(self):
        receipt = archive.add_take(self.conn, self.take)
        with self.assertRaisesRegex(BusinessError, "approval window"):
            self.approve(receipt, now=self.now - 1)
        self.approve(receipt)
        self.assertEqual(len(archive.available(self.conn, self.now)), len(seed.RECORDINGS))

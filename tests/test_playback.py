import unittest

from domain import archive, exhibition, listeners, playback, programme, seed
from runtime.errors import BusinessError
from runtime.storage import connect


class PlaybackTests(unittest.TestCase):
    def setUp(self):
        self.conn = connect(":memory:")
        self.addCleanup(self.conn.close)
        seed.seed(self.conn)
        self.now = seed.NOW
        self.queue = programme.build(self.conn, {"tour": seed.TOUR, "alias": seed.ALIAS, "ticket": "Q1", "now": self.now})
        self.body = {"ticket": "Q1", "position": 0, "now": self.now, "device": "handset-2"}

    def test_next_segment_requires_real_prior_playback(self):
        with self.assertRaisesRegex(BusinessError, "prior segment"):
            playback.offer(self.conn, {**self.body, "position": 1})
        clip = playback.offer(self.conn, self.body)
        with self.assertRaisesRegex(BusinessError, "precedes"):
            playback.acknowledge(self.conn, {**self.body, "now": self.now + clip["seconds"] - 1})
        later = self.now + clip["seconds"]
        playback.acknowledge(self.conn, {**self.body, "now": later})
        next_clip = playback.offer(self.conn, {**self.body, "position": 1, "now": later})
        self.assertEqual(next_clip["recording"], "REC-MAP")

    def test_existing_offer_cannot_be_replayed_after_withdrawal(self):
        clip = playback.offer(self.conn, self.body)
        archive.retire(self.conn, {"recording": clip["recording"]})
        with self.assertRaisesRegex(BusinessError, "retired"):
            playback.offer(self.conn, self.body)

    def test_gallery_change_invalidates_whole_queue(self):
        exhibition.assign_gallery(self.conn, {
            "tour": seed.TOUR, "gallery": "map", "expected": 4, "starts": self.now - 100,
            "stops": self.now + 400, "required": True, "emphasis": 5,
        })
        with self.assertRaisesRegex(BusinessError, "plan changed"):
            playback.offer(self.conn, self.body)

    def test_preference_revocation_invalidates_issued_queue(self):
        listeners.revoke(self.conn, {"alias": seed.ALIAS, "expected": 1})
        with self.assertRaisesRegex(BusinessError, "preferences changed"):
            playback.offer(self.conn, self.body)

    def test_same_device_retry_preserves_first_offer(self):
        initial = playback.offer(self.conn, self.body)
        retry = playback.offer(self.conn, {**self.body, "now": self.now + 2})
        self.assertEqual(initial, retry)
        self.assertEqual(playback.history(self.conn, {"ticket": "Q1"})["heard"], 0)

    def test_different_device_cannot_overwrite_receipt(self):
        playback.offer(self.conn, self.body)
        with self.assertRaisesRegex(BusinessError, "another device"):
            playback.offer(self.conn, {**self.body, "device": "lobby-unit"})
        self.assertEqual(playback.history(self.conn, {"ticket": "Q1"})["events"][0]["device"], self.body["device"])

    def test_player_return_only_from_device_with_actual_offer(self):
        playback.offer(self.conn, self.body)
        returned = {**self.body, "reason": "Visitor left exhibit", "now": self.now + 5}
        with self.assertRaisesRegex(BusinessError, "returning player"):
            playback.return_player(self.conn, {**returned, "device": "another player"})
        record = playback.return_player(self.conn, returned)
        self.assertEqual(playback.return_player(self.conn, {**returned, "now": self.now+10}), record)
        with self.assertRaisesRegex(BusinessError, "returned"):
            playback.offer(self.conn, {**self.body, "now": self.now+10})
        with self.assertRaisesRegex(BusinessError, "returned"):
            playback.acknowledge(self.conn, {**self.body, "now": self.now+85})

    def test_device_summary_does_not_count_confirmation_from_future(self):
        clip = playback.offer(self.conn, self.body)
        complete_at = self.now + clip["seconds"]
        playback.acknowledge(self.conn, {**self.body, "now": complete_at})
        base = {"device": self.body["device"], "starts": self.now}
        past = playback.device_summary(self.conn, {**base, "stops": complete_at})
        future = playback.device_summary(self.conn, {**base, "stops": complete_at + 1})
        self.assertEqual(past["queues"][0]["offers"], 1)
        self.assertEqual(past["queues"][0]["played"], 0)
        self.assertEqual(future["queues"][0]["played"], 1)

import sqlite3
import unittest
from assistant_cli import caption_review as captions, knowledge_queue as queue, knowledge_replay


class CaptionReviewTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        knowledge_replay.init(self.db)
        self.doc = dict(topic="fiction", version="v1", bvid="BV1abc234xyz", part=2, published=40, excerpts=[])
        queue.enqueue(self.db, evidence_id="gap", topic="fiction", version="v1", signal="missing_source", observed=45)

    def review(self, excerpts, **fields):
        return captions.review_packet(self.db, self.doc | {"excerpts": excerpts} | fields, clock=lambda: 60)

    def test_missing_or_visual_only_leaves_original_batch_and_returns_timestamp(self):
        self.assertEqual(self.review([])["status"], "no_captions")
        visual = {"second": 17, "needs_visual": True, "reviewed_summary": None}
        result = self.review([visual, visual])
        self.assertEqual(result["status"], "needs_visual")
        self.assertEqual(result["visual_references"], ["https://www.bilibili.com/video/BV1abc234xyz/?p=2&t=17"])
        result = self.review([visual, {"second": 32, "needs_visual": False, "reviewed_summary": "两次"}])
        self.assertEqual((result["status"], result["finding"]), ("community_only", "两次"))
        self.assertTrue(result["citations"][0]["url"].endswith("p=2&t=32"))
        self.assertIsNone(queue.claim(self.db, now=61))

    def test_rejects_playlist_visual_guess_or_whole_transcript(self):
        for items, fields in (([], {"part": [1, 2]}), ([], {"bvid": "https://example.invalid/playlist"}),
                              ([{"second": 0, "needs_visual": True, "reviewed_summary": "猜测"}], {}),
                              ([], {"transcript": "extra"})):
            with self.assertRaises(ValueError):
                self.review(items, **fields)
        self.assertEqual(queue.claim(self.db, now=61)["evidence_ids"], ["gap"])

import sqlite3
import time
import unittest

from assistant_cli import bilibili_caption_review as bridge, knowledge_queue, knowledge_replay

BVID = "BV1y8Eu6EExD"


class VerifiedCaptionTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        knowledge_replay.init(self.db)
        now = int(time.time())
        self.result = {"status": "ok", "published": now - 30,
                       "excerpts": [{"second": 8, "text": "合成标记开关已开启"},
                                    {"second": 12, "text": "看画面，这个位置有变化"}]}
        kwargs = dict(evidence_id="fixture", topic="字幕样例", version="v1",
                      observed=now, signal="first_topic")
        knowledge_queue.enqueue(self.db, **kwargs)
        claim = knowledge_queue.claim(self.db, pair=("字幕样例", "v1"))
        self.ticket = {k: claim[k] for k in ("topic", "version", "token", "evidence_ids")}

    def preview(self, bvid=BVID, part=1):
        return bridge.evidence(bvid, part, collect=lambda *_: self.result)

    def doc(self, offset=0):
        cue = self.preview()["cues"][offset]
        return {"bvid": BVID, "part": 1, "ticket": self.ticket,
                "reviewed": [{"second": cue["second"], "excerpt_sha256": cue["excerpt_sha256"],
                              "reviewed_summary": "作者在合成样例里称开关已经开启"}]}

    def test_citation_and_exact_claim(self):
        doc = self.doc()
        returned = bridge.review(self.db, doc, preview=self.preview)
        self.assertEqual(returned["status"], "community_only")
        self.assertTrue(returned["citations"][0]["url"].endswith("?p=1&t=8"))
        self.assertEqual(bridge.review(self.db, doc, preview=self.preview)["status"], "lost_claim")

    def test_dead_or_unrelated_claim_does_not_fetch(self):
        doc = self.doc()
        def no_fetch(*_):
            self.fail("inactive or unrelated claim performed source I/O")
        for changed in ({"token": "0" * 32}, {"evidence_ids": ["other"]}, {"version": "v2"}):
            with self.subTest(changed=changed):
                wrong = doc | {"ticket": self.ticket | changed}
                self.assertEqual(bridge.review(self.db, wrong, preview=no_fetch)["status"], "lost_claim")
        self.db.execute("UPDATE knowledge_job SET lease_until=?", (int(time.time()),))
        self.db.commit()
        self.assertEqual(bridge.review(self.db, doc, preview=no_fetch)["status"], "lost_claim")

    def test_claim_is_checked_again_after_source_fetch(self):
        doc = self.doc()
        def competing_completion(*args):
            self.assertTrue(knowledge_queue.complete(
                self.db, token=self.ticket["token"], evidence_ids=self.ticket["evidence_ids"]))
            return self.preview(*args)
        self.assertEqual(bridge.review(self.db, doc, preview=competing_completion)["status"], "lost_claim")
        self.assertEqual(self.db.execute("SELECT count(*) FROM knowledge_source").fetchone()[0], 0)

    def test_replay_after_completion_does_not_fetch(self):
        doc = self.doc()
        self.assertEqual(bridge.review(self.db, doc, preview=self.preview)["status"], "community_only")
        def no_fetch(*_):
            self.fail("finished claim performed source I/O")
        self.assertEqual(bridge.review(self.db, doc, preview=no_fetch)["status"], "lost_claim")

    def test_changed_text_or_part_cannot_be_ingested(self):
        doc = self.doc()
        self.result["excerpts"][0]["text"] = "字幕被更改"
        self.assertEqual(bridge.review(self.db, doc, preview=self.preview)["status"], "stale_or_visual_cue")
        self.result["excerpts"][0]["text"] = "合成标记开关已开启"
        self.assertEqual(bridge.review(self.db, doc | {"part": 2}, preview=self.preview)["status"], "stale_or_visual_cue")
        self.assertEqual(bridge.review(self.db, doc, preview=self.preview)["status"], "community_only")

    def test_visual_malformed_or_unavailable_keeps_claim(self):
        self.assertEqual(bridge.review(self.db, self.doc(1), preview=self.preview)["status"], "stale_or_visual_cue")
        doc = self.doc()
        with self.assertRaises(ValueError):
            bridge.review(self.db, doc | {"bvid": "http://invalid"}, preview=self.preview)
        self.result = {"status": "no_subtitle"}
        self.assertEqual(bridge.review(self.db, doc, preview=self.preview)["status"], "source_not_verified")

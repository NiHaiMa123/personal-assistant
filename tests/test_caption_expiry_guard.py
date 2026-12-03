import json
import sqlite3
import unittest
from assistant_cli import bilibili_caption_queue as approvals, bilibili_caption_review as bridge, knowledge_queue as queue

class CaptionExpiryGuardTests(unittest.TestCase):
    def test_expired_during_fetch_leaves_no_result_and_next_can_advance(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        approvals.init(db)
        now = [1000]
        clock = lambda: now[0]
        def approve(key, topic):
            packet = dict(approval_id=key,topic=topic,version="v1",bvid="BV1y8Eu6EExD",part=1,
                          observed=now[0],expires=now[0]+301)
            self.assertEqual(approvals.approve(db,json.dumps(packet).encode(),clock=clock)["status"],"approved")
        approve("fixtureA","Caption A")
        self.assertEqual(approvals.run_once(db,clock=clock)["status"],"enqueued")
        now[0] = 1300
        ticket = queue.claim(db,clock=clock,pair=("Caption A","v1"))
        ticket.pop("lease_until")
        raw = {"status":"ok","published":990,"excerpts":[{"second":8,"text":"Synthetic public test cue."}]}
        preview = lambda bv, part: bridge.evidence(bv,part,collect=lambda *_:raw)
        cue = preview("BV1y8Eu6EExD",1)["cues"][0]
        packet = dict(ticket=ticket,bvid="BV1y8Eu6EExD",part=1,
                      reviewed=[dict(second=8,excerpt_sha256=cue["excerpt_sha256"],reviewed_summary="One revision-tested claim.")])
        def delayed(bv, part):
            now[0] = 1301
            return preview(bv,part)
        self.assertEqual(bridge.review(db,packet,clock=clock,preview=delayed)["status"],"approval_expired")
        self.assertEqual(db.execute("SELECT count(*) FROM knowledge_result").fetchone()[0],0)
        self.assertEqual(bridge.review(db,packet,clock=clock,preview=lambda *_:self.fail("expired approval fetched"))["status"],"approval_expired")
        approve("fixtureB","Caption B")
        result = approvals.run_once(db,clock=clock)
        self.assertEqual((result["status"],result["topic"]),("enqueued","Caption B"))
        self.assertIsNone(queue.active_claim(db,ticket["token"],ticket["evidence_ids"],now[0]))
        self.assertEqual(db.execute("SELECT count(*) FROM bilibili_caption_approval").fetchone()[0],2)

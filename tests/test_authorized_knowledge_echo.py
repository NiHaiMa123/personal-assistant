import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from assistant_cli import caption_review, knowledge_queue, knowledge_replay
from assistant_cli.qq_chat import Conversation

BVID = "BV0000000000"


class AuthorizedKnowledgeEchoTests(unittest.TestCase):
    def test_caption_claim_result_is_echoed_by_unified_qq_tool_after_correction(self):
        with tempfile.TemporaryDirectory() as folder:
            dbpath = Path(folder)/"knowledge.sqlite"
            db = sqlite3.connect(dbpath)
            db.row_factory = sqlite3.Row
            knowledge_replay.init(db)
            pair = ("合成字幕主题", "v1")
            now = 1796100000

            def submit(eid, summary, published=1):
                knowledge_queue.enqueue(db, evidence_id=eid, topic=pair[0], version=pair[1],
                                        signal="correction", observed=now)
                ticket = knowledge_queue.claim(db, pair=pair, clock=lambda: now)
                packet = {"topic": pair[0], "version": pair[1], "bvid": BVID, "part": 2,
                          "published": published, "excerpts": [
                              {"second": 2, "needs_visual": False, "reviewed_summary": summary},
                              {"second": 4, "needs_visual": True, "reviewed_summary": None}]}
                return caption_review.review_packet(db, packet, clock=lambda: now,
                                                    ticket={k: ticket[k] for k in ("topic","version","token","evidence_ids")})

            first = submit("caption-before", "合成开关已打开")
            self.assertEqual(first["status"], "community_only")
            frontdoor = Conversation("/bin/false", dbpath)
            query = json.dumps({"action":"query","topic":pair[0],"version":pair[1]}, ensure_ascii=False)
            echoed = json.loads(frontdoor.tool("owner", "knowledge", query))
            self.assertIn("合成开关已打开", echoed["text"])
            self.assertEqual(echoed["citations"][0]["url"], f"https://www.bilibili.com/video/{BVID}/?p=2&t=2")

            corrected = submit("caption-correction", "合成开关已关闭", published=2)
            self.assertTrue(corrected["change_preview"])
            fresh = Conversation("/bin/false", dbpath).tool("owner-new-session", "knowledge", query)
            fresh = json.loads(fresh)
            self.assertIn("合成开关已关闭", fresh["text"])
            self.assertNotIn("合成开关已打开", fresh["text"])
            self.assertIn("?p=2&t=2", fresh["citations"][0]["url"])
            db.close()


if __name__ == "__main__":
    unittest.main()

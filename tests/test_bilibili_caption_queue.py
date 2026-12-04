import json
import sqlite3
import time
import unittest

from assistant_cli import bilibili_caption_queue as caption_queue
from assistant_cli import bilibili_caption_review as bridge
import tempfile
from pathlib import Path
from assistant_cli import conversation_evidence, history_autoreview, history_review_timer, knowledge_queue, knowledge_replay

BVID = "BV1y8Eu6EExD"
OTHER_BVID = "BV1abc234xyz"


class CaptionQueueTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        caption_queue.init(self.db)
        self.now = 1000

    def entry(self, approval_id="owner-approval-1", topic="合成字幕机制", version="v1",
              bvid=BVID, part=1, observed=900, expires=1600, **extra):
        doc = {"approval_id": approval_id, "topic": topic, "version": version,
               "bvid": bvid, "part": part, "observed": observed, "expires": expires}
        doc.update(extra)
        return json.dumps(doc, ensure_ascii=False).encode()

    def approve(self, raw=None, now=None):
        return caption_queue.approve(self.db, self.entry() if raw is None else raw,
                                     clock=lambda: self.now if now is None else now)

    def run_once(self, now=None):
        return caption_queue.run_once(self.db, clock=lambda: self.now if now is None else now)

    def test_explicit_single_video_approval_is_bounded_and_replays_without_renewal(self):
        first = self.approve()
        self.assertEqual(first["status"], "approved")
        self.assertTrue(first["evidence_id"].startswith("caption-"))
        duplicate = self.approve(now=self.now + 10)
        self.assertEqual((duplicate["status"], duplicate["expires_at"]), ("already_approved", 1600))
        row = self.db.execute("SELECT topic,version,bvid,part,observed,approved_at,expires_at,enqueued_at FROM bilibili_caption_approval").fetchone()
        self.assertEqual(row, ("合成字幕机制", "v1", BVID, 1, 900, 1000, 1600, None))
        self.assertEqual(self.db.execute("SELECT count(*) FROM bilibili_caption_approval").fetchone()[0], 1)
        with self.assertRaises(ValueError):
            self.approve(self.entry(part=2))

    def test_rejects_multiple_sources_findings_expired_or_dedicated_official_topics(self):
        invalid = [
            self.entry(bvid=[BVID]),
            self.entry(part=[1]),
            self.entry(bvid="https://example.invalid/playlist"),
            self.entry(expires=1200),
            self.entry(topic="codex-stable-release"),
            self.entry(approval_id="short"),
            self.entry(reviewed_summary="未经复核的结论"),
        ]
        for raw in invalid:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    self.approve(raw)
        self.assertEqual(self.db.execute("SELECT count(*) FROM bilibili_caption_approval").fetchone()[0], 0)

    def test_worker_queues_one_approved_item_at_a_time_without_fetching(self):
        first = self.approve()
        result = self.run_once(1100)
        self.assertEqual((result["status"], result["enqueued"]), ("enqueued", 1))
        self.assertEqual((result["bvid"], result["part"], result["evidence_id"]),
                         (BVID, 1, first["evidence_id"]))
        pending = self.run_once(1110)
        self.assertEqual((pending["status"], pending["enqueued"]), ("caption_review_pending", 0))
        self.assertEqual(self.db.execute("SELECT count(*) FROM knowledge_evidence").fetchone()[0], 1)

        second_raw = self.entry(approval_id="owner-approval-2", part=2)
        second = self.approve(second_raw, now=1110)
        self.assertEqual(second["status"], "approved")
        self.assertEqual(self.run_once(1120)["evidence_id"], first["evidence_id"])
        ticket = knowledge_queue.claim(self.db, now=1120)
        self.assertEqual(ticket["evidence_ids"], [first["evidence_id"]])
        self.assertTrue(knowledge_queue.complete(self.db, token=ticket["token"],
                                                 evidence_ids=ticket["evidence_ids"], now=1130))
        result = self.run_once(1140)
        self.assertEqual((result["status"], result["evidence_id"], result["part"]),
                         ("enqueued", second["evidence_id"], 2))
        self.assertEqual(self.db.execute("SELECT count(*) FROM knowledge_evidence").fetchone()[0], 2)

    def test_expired_approval_is_skipped_and_recovery_hold_blocks_intake_and_queueing(self):
        expired = self.entry(approval_id="owner-expired-1", expires=1300)
        self.assertEqual(self.approve(expired)["status"], "approved")
        self.assertEqual(self.run_once(1300)["status"], "approval_expired")
        self.assertEqual(self.db.execute("SELECT count(*) FROM knowledge_evidence").fetchone()[0], 0)
        valid = self.entry(approval_id="owner-valid-later", expires=1800)
        self.assertEqual(self.approve(valid)["status"], "approved")
        self.assertEqual(self.run_once(1310)["status"], "enqueued")

        isolated = sqlite3.connect(":memory:")
        self.addCleanup(isolated.close)
        caption_queue.init(isolated)
        isolated.execute("INSERT INTO recovery_guard VALUES (1,?,?,?)", (100, 200, "0" * 40))
        isolated.commit()
        self.assertEqual(caption_queue.approve(isolated, self.entry(), clock=lambda: 1000)["status"], "recovery_hold")
        self.assertEqual(caption_queue.run_once(isolated, clock=lambda: 1000)["status"], "recovery_hold")
        self.assertEqual(isolated.execute("SELECT count(*) FROM bilibili_caption_approval").fetchone()[0], 0)
        self.assertEqual(isolated.execute("SELECT count(*) FROM knowledge_evidence").fetchone()[0], 0)

    def test_manual_caption_evidence_is_not_claimed_or_written_by_catalog_replay(self):
        self.assertEqual(self.approve()["status"], "approved")
        self.assertEqual(self.run_once(1100)["status"], "enqueued")
        def forbidden_lookup(*_):
            self.fail("automatic catalog replay claimed a manual caption review")
        self.assertEqual(knowledge_replay.review_once(
            self.db, forbidden_lookup, clock=lambda: 1100, pair=("合成字幕机制", "v1")), {"status": "idle"})
        row = self.db.execute("SELECT job_id,manual_review FROM knowledge_evidence").fetchone()
        self.assertEqual(row, (None, 1))
        self.assertEqual(self.db.execute("SELECT count(*) FROM knowledge_source").fetchone()[0], 0)
        manual = knowledge_queue.claim(self.db, now=1100)
        self.assertEqual(len(manual["evidence_ids"]), 1)
        deadline = manual["lease_until"]
        self.assertEqual(knowledge_replay.review_once(
            self.db, forbidden_lookup, clock=lambda: deadline, pair=("合成字幕机制", "v1")), {"status": "idle"})
        retry = knowledge_queue.claim(self.db, now=deadline)
        self.assertEqual(retry["evidence_ids"], manual["evidence_ids"])
        self.assertNotEqual(retry["token"], manual["token"])

    def approved_ticket(self):
        now = int(time.time())
        self.assertEqual(self.approve(self.entry(observed=now-100, expires=now+600),now=now)["status"], "approved")
        self.assertEqual(self.run_once(now)["status"], "enqueued")
        ticket = knowledge_queue.claim(self.db)
        return {key: ticket[key] for key in ("topic", "version", "token", "evidence_ids")}

    def caption_doc(self, ticket):
        published = int(time.time()) - 30
        result = {"status": "ok", "published": published,
                  "excerpts": [{"second": 8, "text": "合成标记开关已开启"}]}
        previewed = bridge.evidence(BVID, 1, collect=lambda *_: result)
        cue = previewed["cues"][0]
        doc = {"bvid": BVID, "part": 1, "ticket": ticket,
               "reviewed": [{"second": cue["second"], "excerpt_sha256": cue["excerpt_sha256"],
                             "reviewed_summary": "作者在合成样例里称开关已经开启"}]}
        return doc, (lambda *_: previewed)

    def test_approved_evidence_is_bound_to_exact_bv_and_part_before_any_fetch(self):
        ticket = self.approved_ticket()
        doc, preview = self.caption_doc(ticket)
        def no_fetch(*_):
            self.fail("unapproved or mismatched caption performed source I/O")
        for changed in ({"part": 2}, {"bvid": OTHER_BVID}):
            with self.subTest(changed=changed):
                self.assertEqual(bridge.review(self.db, doc | changed, preview=no_fetch)["status"],
                                 "caption_not_approved")
        self.assertEqual(bridge.review(self.db, doc, preview=preview)["status"], "community_only")
        self.assertEqual(self.db.execute("SELECT kind FROM knowledge_source").fetchone(), ("community",))

    def test_caption_rows_stay_community_and_existing_official_source_wins(self):
        ticket = self.approved_ticket()
        doc, preview = self.caption_doc(ticket)
        now = int(time.time())
        self.db.execute("""INSERT INTO knowledge_source(topic,version,kind,published,url,finding)
            VALUES (?,?,?,?,?,?)""", ("合成字幕机制", "v1", "official", now - 20,
                                      "https://official.example.invalid/note", "官方合成结论"))
        self.db.commit()
        result = bridge.review(self.db, doc, preview=preview)
        self.assertEqual((result["status"], result["assessment"], result["finding"]),
                         ("confirmed", "confirmed_fact", "官方合成结论"))
        rows = self.db.execute("SELECT kind,url,finding FROM knowledge_source ORDER BY kind").fetchall()
        self.assertIn(("community", f"https://www.bilibili.com/video/{BVID}/?p=1&t=8",
                       "作者在合成样例里称开关已经开启"), rows)
        self.assertNotIn("community", {row[0] for row in rows if row[2] == "官方合成结论"})

    def test_history_worker_never_claims_manual_captions_and_expired_never_fetches(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            priv_path = root / "history-conv.sqlite3"
            know_path = root / "knowledge.sqlite"
            cat_path = root / "catalog.json"
            cat_path.write_text(json.dumps([
                {"topic": "合成字幕机制", "version": "v1", "kind": "official",
                 "published": 900, "url": "https://official.example.invalid/spec", "finding": "公开目录结论"}
            ], ensure_ascii=False), encoding="utf-8")
            with sqlite3.connect(know_path) as kdb:
                caption_queue.init(kdb)
                res_app = caption_queue.approve(kdb, self.entry(observed=900, expires=2000), clock=lambda: 1000)
                self.assertEqual(res_app["status"], "approved")
                self.assertEqual(caption_queue.run_once(kdb, clock=lambda: 1100)["status"], "enqueued")
            with sqlite3.connect(priv_path) as pdb:
                conversation_evidence.init(pdb)
                conversation_evidence.grant(
                    pdb, "owner", "single-chat", since=500, until=5000, retention=5000,
                    products=[], now=1000, pairs=[("合成字幕机制", "v1")],
                )
            timer_out = history_review_timer.run(priv_path, know_path, cat_path, clock=lambda: 1200)
            self.assertEqual((timer_out["status"], timer_out["reviewed"]), ("ok", 0))
            auto_calls = []
            with sqlite3.connect(priv_path) as pdb, sqlite3.connect(know_path) as kdb:
                auto_out = history_autoreview.run_once(
                    pdb, kdb, lambda *_: auto_calls.append(1) or [], clock=lambda: 1200, pair=("合成字幕机制", "v1"))
                self.assertEqual(auto_out["review"]["status"], "idle")
                self.assertEqual(auto_calls, [])
                row = kdb.execute("SELECT job_id,manual_review FROM knowledge_evidence").fetchone()
                self.assertEqual(row, (None, 1))

        preview_calls = []
        def forbid_preview(*_a, **_k):
            preview_calls.append(1)
            self.fail("expired approval triggered source fetch")
        now = 1900
        self.assertEqual(self.approve(self.entry(approval_id="owner-exp-check", observed=1500, expires=2300), now=now)["status"], "approved")
        self.assertEqual(caption_queue.run_once(self.db, clock=lambda: 2100)["status"], "enqueued")
        ticket = knowledge_queue.claim(self.db, now=2100)
        doc, _ = self.caption_doc({key: ticket[key] for key in ("topic", "version", "token", "evidence_ids")})
        expired_res = bridge.review(self.db, doc, preview=forbid_preview, clock=lambda: 2350)
        self.assertEqual(expired_res["status"], "approval_expired")
        self.assertEqual(preview_calls, [])
        self.assertEqual(self.db.execute("SELECT count(*) FROM knowledge_result").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()

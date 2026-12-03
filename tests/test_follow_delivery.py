import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from assistant_cli import knowledge_public, knowledge_queue, knowledge_replay
from assistant_cli.follow_tool import execute_paths
from assistant_cli.qq_chat import Conversation
from deploy.qq_follow_send import deliver_once, notification_text


class FollowDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state = self.root/"follows.sqlite"
        self.knowledge = self.root/"knowledge.sqlite"
        self.pair = knowledge_public.RELEASE_PAIRS["gemini-cli"]
        self.base = {"scope":"owner-c2c", "topic":"助理项目", "product":"gemini-cli"}

    def row(self, tag):
        return {"tag_name": tag, "html_url": f"https://github.com/google-gemini/gemini-cli/releases/tag/{tag}",
                "published_at": "1970-01-01T00:01:00Z", "draft": False, "prerelease": False}

    def review(self, evidence, tag):
        db = sqlite3.connect(self.knowledge)
        knowledge_replay.init(db)
        knowledge_queue.enqueue(db, evidence_id=evidence, topic=self.pair[0], version=self.pair[1],
                                signal="official_update", observed=10)
        result = knowledge_public.run_one(db, fetch=lambda: self.row(tag), product="gemini-cli", clock=lambda: 100)
        db.close()
        self.assertEqual(result["status"], "confirmed")

    def prepare_update(self):
        self.review("base", "v1")
        execute_paths(json.dumps({"action":"follow", **self.base}), self.state, self.knowledge, 100)
        self.review("update", "v2")
        chat = Conversation(self.root/"no-cli", self.knowledge)
        chat.follow_db = self.state
        return chat

    def call(self, chat, payload):
        return chat.tool("f"*64, "follow-delivery", json.dumps(payload, separators=(",", ":")))

    def test_mediated_claim_send_accept_does_not_mark_owner_seen_or_retry(self):
        chat = self.prepare_update()
        counts = deliver_once(call=lambda payload: self.call(chat, payload), sender=lambda body: "receipt-1")
        self.assertEqual(counts, {"claimed": 1, "accepted": 1, "unknown": 0})
        with sqlite3.connect(self.state) as db:
            row = db.execute("SELECT state,receipt,check_id FROM release_follow_delivery").fetchone()
        self.assertEqual(row[:2], ("accepted", "receipt-1"))
        self.assertIsInstance(row[2], int)
        again = deliver_once(call=lambda payload: self.call(chat, payload), sender=lambda body: "receipt-2")
        self.assertEqual(again, {"claimed": 0, "accepted": 0, "unknown": 0})

        pending = execute_paths(json.dumps({"action":"pending","scope":"owner-c2c","topic":"助理项目"}),
                                self.state, self.knowledge, 100)
        self.assertEqual(len(pending["items"]), 1)
        token = pending["items"][0]["token"]
        seen = execute_paths(json.dumps({"action":"seen", **self.base, "token":token}), self.state, self.knowledge, 100)
        self.assertEqual(seen["status"], "seen")

    def test_first_verified_baseline_not_sent_before_a_real_change(self):
        watched = execute_paths(json.dumps({"action":"follow", **self.base}), self.state, self.knowledge, 100)
        self.assertIsNone(watched["baseline"])
        chat = Conversation(self.root/"no-cli", self.knowledge)
        chat.follow_db = self.state
        sent = []
        def send(body):
            sent.append(body)
            return "fixture-receipt"
        def cycle():
            return deliver_once(call=lambda payload: self.call(chat, payload), sender=send)
        for evidence in ("initial", "same-tag-check"):
            self.review(evidence, "v1")
            self.assertEqual(cycle()["claimed"], 0)
        self.review("first-change", "v2")
        self.assertEqual(cycle()["accepted"], 1)
        self.review("same-change", "v2")
        self.assertEqual(cycle()["claimed"], 0)
        self.assertEqual(len(sent), 1)
        self.assertIn("v2", sent[0])

    def test_ambiguous_send_is_never_retried_but_chat_context_can_still_show_it(self):
        chat = self.prepare_update()
        def broken(body):
            raise RuntimeError("ambiguous provider result")
        counts = deliver_once(call=lambda payload: self.call(chat, payload), sender=broken)
        self.assertEqual(counts, {"claimed": 1, "accepted": 0, "unknown": 1})
        retry = deliver_once(call=lambda payload: self.call(chat, payload), sender=lambda body: "new-receipt")
        self.assertEqual(retry, {"claimed": 0, "accepted": 0, "unknown": 0})
        pending = execute_paths(json.dumps({"action":"pending","scope":"owner-c2c","topic":"助理项目"}),
                                self.state, self.knowledge, 100)
        self.assertEqual(len(pending["items"]), 1)

    def test_message_is_bounded_and_tool_schema_is_strict(self):
        chat = self.prepare_update()
        claimed = json.loads(self.call(chat, {"action":"claim"}))
        text = notification_text(claimed["items"])
        self.assertIn("关注的公开更新", text)
        self.assertIn("https://github.com/google-gemini/gemini-cli/releases/tag/v2", text)
        self.assertNotIn(claimed["items"][0]["token"], text)
        self.assertLessEqual(len(text.encode()), 1800)
        bad = self.call(chat, {"action":"claim","topic":"助理项目"})
        self.assertIn("未执行", bad)
        bad_accept = self.call(chat, {"action":"accept","token":"0"*64,"receipt":"x","extra":1})
        self.assertIn("未执行", bad_accept)


if __name__ == "__main__":
    unittest.main()

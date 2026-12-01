import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from assistant_cli.knowledge_tool import execute, execute_path
from assistant_cli import knowledge_queue, knowledge_replay


class KnowledgeToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)/"knowledge.sqlite"
        self.now = 1_796_100_000

    def call(self, obj, now=None):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        return execute(db, json.dumps(obj, ensure_ascii=False), self.now if now is None else now)

    def test_record_query_correction_restart_and_same_second_conflict(self):
        first = self.call({"action":"record","topic":"虚构项目","version":"v1","kind":"community",
                           "url":"https://example.com/one","published":"2026-11-30","finding":"旧结论","signal":"first_topic"})
        self.assertEqual(first["status"], "community_only")
        self.assertTrue(first["change_preview"] is False or first["change_preview"] == 0)
        answer = self.call({"action":"query","topic":"虚构项目","version":"v1"})
        self.assertIn("旧结论", answer["text"])
        self.assertEqual(answer["citations"][0]["url"], "https://example.com/one")

        corrected = self.call({"action":"record","topic":"虚构项目","version":"v1","kind":"official",
                               "url":"https://example.com/correction","published":"2026-12-01","finding":"新结论","signal":"correction"})
        self.assertEqual((corrected["status"], corrected["finding"]), ("confirmed", "新结论"))
        self.assertTrue(corrected["change_preview"])
        # A new process reads the corrected result offline.
        offline = execute_path(self.path, json.dumps({"action":"query","topic":"虚构项目","version":"v1"}), self.now)
        self.assertIn("新结论", offline["text"])
        self.assertNotIn("旧结论", offline["text"])

        same_time = self.call({"action":"record","topic":"同秒主题","version":"v1","kind":"official",
                               "url":"https://example.com/a","published":"2026-12-01","finding":"甲"})
        conflict = self.call({"action":"record","topic":"同秒主题","version":"v1","kind":"official",
                              "url":"https://example.com/b","published":"2026-12-01","finding":"乙","signal":"correction"})
        self.assertEqual(conflict["status"], "conflict")
        self.assertIn("两份来源说法有冲突", self.call({"action":"query","topic":"同秒主题","version":"v1"})["text"])

    def test_validation_never_writes_private_or_future_evidence(self):
        before = execute_path(self.path, json.dumps({"action":"query","topic":"无","version":"v1"}), self.now)
        self.assertEqual(before["status"], "missing")
        for bad in (
            {"action":"record","topic":"x","version":"v1","kind":"official","url":"http://example.com","published":"2026-12-01","finding":"x"},
            {"action":"record","topic":"x","version":"v1","kind":"official","url":"https://example.com","published":self.now+10,"finding":"x"},
            {"action":"record","topic":"x","version":"v1","kind":"official","url":"https://example.com","published":"2026-12-01","finding":""},
            {"action":"record","topic":"x","version":"v1","kind":"official","url":"https://example.com","published":"2026-12-01","finding":"x","private":"yes"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.call(bad)

    def test_late_source_survives_active_foreign_review_and_restart(self):
        db = sqlite3.connect(self.path)
        try:
            knowledge_replay.init(db)
            knowledge_queue.enqueue(db, evidence_id="earlier", topic="fixture", version="v1",
                                    signal="first_topic", observed=self.now, clock=lambda: self.now)
            ticket = knowledge_queue.claim(db, pair=("fixture", "v1"), clock=lambda: self.now)
            result = self.call({"action":"record", "topic":"fixture", "version":"v1", "kind":"official",
                                "url":"https://example.com/update", "published":self.now,
                                "finding":"late source", "signal":"correction"})
            self.assertEqual(result["status"], "queued")
            self.assertEqual(ticket["evidence_ids"], ["earlier"])
            knowledge_replay.finish_review(db, ticket, [], clock=lambda: self.now)
        finally:
            db.close()
        reply = execute_path(self.path, '{"action":"query","topic":"fixture","version":"v1"}', self.now)
        self.assertEqual(reply["status"], "confirmed")
        self.assertIn("late source", reply["text"])


if __name__ == "__main__":
    unittest.main()

from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from assistant_cli import conversation_evidence as evidence, knowledge_queue as queue


class ConversationEvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "private.sqlite"
        self.db = self.open()
        self.public = sqlite3.connect(Path(tmp.name) / "public.sqlite")
        self.addCleanup(self.public.close)
        queue.init(self.public)
        self.now = 100005
        self.key = self.grant()

    def open(self):
        db = sqlite3.connect(self.path)
        self.addCleanup(db.close)
        evidence.init(db)
        return db

    def grant(self, channel="channel-one", products=("codex",)):
        return evidence.grant(self.db, "fixture-project", channel, since=100000, until=100030,
                              retention=15, products=products, now=self.now)

    def record(self, ref="private-ref", observed=100004, **fields):
        return {"reference": ref, "summary": "示例中的私有摘要", "observed": observed,
                "product": "codex", "signal": "missing_source"} | fields

    def submit(self, ref="private-ref", **fields):
        return evidence.ingest(self.db, self.key, self.record(ref, **fields), self.now)

    def publish(self):
        return evidence.enqueue_pending(self.db, self.public, self.key, clock=lambda: self.now)

    def test_grant_enforces_channel_scope_historical_window_expiry_and_deletion(self):
        self.assertEqual(self.grant(), self.key)
        with self.assertRaises(ValueError):
            self.grant(products=("gemini-cli",))
        local = self.grant("local", ())
        record = self.record()
        self.assertEqual(evidence.ingest(self.db, local, record, self.now), "outside_scope")
        note = {k: record[k] for k in ("reference", "summary", "observed")}
        self.assertEqual(evidence.ingest(self.db, local, note, self.now), "recorded")
        self.assertIsNone(evidence.show(self.db, self.key, note["reference"], self.now))
        self.assertEqual(self.submit(observed=99999), "outside_window")
        self.assertEqual(self.submit(observed=100006), "outside_window")
        self.assertEqual(self.submit(), "recorded")
        self.assertEqual(self.submit(), "already_recorded")
        with self.assertRaises(ValueError):
            self.submit(summary="更正需要独立引用")
        with self.assertRaises(ValueError):
            self.submit(products=["gemini-cli"])
        self.assertTrue(evidence.forget(self.db, self.key, "private-ref", self.now))
        self.assertEqual(self.submit(), "forgotten")
        self.assertEqual(self.publish(), 0)
        self.assertEqual(evidence.show(self.db, local, note["reference"], self.now)["summary"], note["summary"])
        self.now = 100019
        self.assertIsNone(evidence.show(self.db, local, note["reference"], self.now))
        self.assertEqual(self.submit(), "outside_window")
        self.submit("expiring", observed=self.now)
        self.now = 100030
        self.assertEqual(self.publish(), 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM conversation_item").fetchone()[0], 0)

    def test_revoke_invalidates_queued_for_export_input_and_old_grant_generation(self):
        self.submit()
        old = self.key
        self.assertTrue(evidence.revoke(self.db, old, self.now))
        self.assertEqual(self.publish(), 0)
        self.key = self.grant()
        self.assertNotEqual(old, self.key)
        self.assertEqual(evidence.ingest(self.db, old, self.record(), self.now), "inactive")
        self.assertFalse(evidence.revoke(self.db, old, self.now))
        self.assertEqual(self.submit(), "recorded")

    def test_crash_after_public_commit_replays_one_opaque_id_without_private_fields(self):
        self.submit()
        enqueue = queue.enqueue
        def committed(*args, **fields):
            enqueue(*args, **fields)
            raise RuntimeError("simulated interruption")
        with patch.object(queue, "enqueue", side_effect=committed), self.assertRaises(RuntimeError):
            self.publish()
        self.db.close()
        self.db = self.open()
        self.assertEqual(self.publish(), 1)
        self.assertEqual(self.publish(), 0)
        rows = self.public.execute("SELECT evidence_id, topic, version, signal, observed FROM knowledge_evidence").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertRegex(rows[0][0], r"^[0-9a-f]{32}$")
        self.assertEqual(rows[0][1:], ("codex-stable-release", "latest", "missing_source", 86400))
        public_dump = "\n".join(self.public.iterdump())
        for value in ("private-ref", "私有摘要", "fixture-project", "channel-one", self.key):
            self.assertNotIn(value, public_dump)

    def test_late_same_second_corrections_queue_after_the_original_claim(self):
        self.submit()
        self.publish()
        first = queue.claim(self.public, now=self.now)
        self.submit("correction", signal="correction")
        self.submit("late", observed=100001, signal="source_conflict")
        self.publish()
        self.assertTrue(queue.complete(self.public, token=first["token"], evidence_ids=first["evidence_ids"], now=self.now))
        second = queue.claim(self.public, now=self.now)
        self.assertEqual(len(second["evidence_ids"]), 2)
        self.assertTrue(set(first["evidence_ids"]).isdisjoint(second["evidence_ids"]))
        self.assertFalse(queue.complete(self.public, token=first["token"], evidence_ids=second["evidence_ids"], now=self.now))

    def test_expiry_between_authorization_read_and_public_writer_lock(self):
        self.submit()
        ticks = iter([100005, 100019, 100020])
        self.assertEqual(evidence.enqueue_pending(self.db, self.public, self.key, lambda: next(ticks)), 0)
        self.assertIsNone(queue.claim(self.public, now=100020))
        self.assertEqual(self.db.execute("SELECT count(*) FROM conversation_item").fetchone()[0], 0)

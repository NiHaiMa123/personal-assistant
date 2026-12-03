import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from assistant_cli import knowledge_queue as queue
from assistant_cli import knowledge_replay as replay


class SourceReplayTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = sqlite3.connect(self.root / "fixture.sqlite")
        self.addCleanup(self.db.close)
        replay.init(self.db)
        self.now = 100

    def put(self, key, version="v1"):
        queue.enqueue(self.db, evidence_id=key, topic="fiction", version=version,
                      signal="correction", observed=10)

    def source(self, finding, *, kind="official", published=50, version="v1"):
        return dict(topic="fiction", version=version, kind=kind, published=published,
                    url=f"https://{kind}.invalid/notes/{published}", finding=finding)

    def run_sources(self, *rows):
        return replay.review_once(self.db, lambda *_: rows, clock=lambda: self.now)

    def test_correction_during_lookup_and_old_duplicate_after_restart(self):
        self.put("initial")
        def lookup(topic, version):
            self.assertFalse(self.db.in_transaction)
            self.put("late")
            return [self.source("30", kind="community")]
        first = replay.review_once(self.db, lookup, clock=lambda: self.now)
        self.assertEqual((first["status"], first["change_preview"]), ("community_only", False))
        second = self.run_sources(self.source("20", published=55))
        self.assertEqual((second["finding"], second["status"], second["change_preview"]),
                         ("20", "confirmed", True))
        self.db.close()
        self.db = sqlite3.connect(self.root / "fixture.sqlite")
        self.addCleanup(self.db.close)
        replay.init(self.db)
        self.put("late-again")
        third = self.run_sources(self.source("15", published=45), self.source("20", published=55))
        self.assertEqual((third["finding"], third["change_preview"]), ("20", False))
        self.assertEqual(third["citations"], second["citations"])
        self.assertEqual(self.run_sources(), {"status": "idle"})
        self.assertEqual(self.db.execute("SELECT sum(change_preview) FROM knowledge_result").fetchone()[0], 1)

    def test_same_time_conflict_missing_version_and_future_source(self):
        self.put("one")
        conflict = self.run_sources(self.source("20"), self.source("25"))
        self.assertEqual((conflict["status"], conflict["finding"]), ("conflict", None))
        self.put("two")
        fixed = self.run_sources(self.source("22", published=60))
        self.assertEqual((fixed["status"], fixed["finding"]), ("confirmed", "22"))
        self.put("new-version", "v2")
        gap = self.run_sources(self.source("future", published=101, version="v2"))
        self.assertEqual((gap["status"], gap["citations"], gap["change_preview"]),
                         ("missing_source", [], False))

    def test_failed_write_rolls_back_ack_and_stale_worker_cannot_save(self):
        self.put("one")
        with self.assertRaisesRegex(ValueError, "different topic or version"):
            self.run_sources(self.source("valid"), self.source("wrong", version="v2"))
        self.assertEqual(self.db.execute("SELECT count(*) FROM knowledge_source").fetchone()[0], 0)
        self.now += queue.LEASE_SECONDS
        def slow_lookup(*_):
            self.now += queue.LEASE_SECONDS
            return [self.source("stale")]
        result = replay.review_once(self.db, slow_lookup, clock=lambda: self.now)
        self.assertEqual(result["status"], "lost_claim")
        self.assertEqual(self.db.execute("SELECT count(*) FROM knowledge_result").fetchone()[0], 0)
        self.assertEqual(self.run_sources(self.source("fresh"))["finding"], "fresh")


    def test_legacy_result_rows_gain_review_category_without_leaving_transaction(self):
        legacy = sqlite3.connect(self.root/"legacy.sqlite")
        self.addCleanup(legacy.close)
        queue.init(legacy)
        legacy.execute("""CREATE TABLE knowledge_result(
            job_id INTEGER PRIMARY KEY REFERENCES knowledge_job(id),
            topic TEXT NOT NULL, version TEXT NOT NULL, status TEXT NOT NULL,
            finding TEXT, citations TEXT NOT NULL, change_preview INTEGER NOT NULL)""")
        legacy.execute("INSERT INTO knowledge_job VALUES(1,'fiction','v1','00000000000000000000000000000000',200,100)")
        legacy.execute("INSERT INTO knowledge_result VALUES(1,'fiction','v1','confirmed','yes','[]',0)")
        legacy.commit()
        replay.init(legacy)
        self.assertFalse(legacy.in_transaction)
        row = legacy.execute("SELECT category FROM knowledge_result WHERE job_id=1").fetchone()
        self.assertEqual(row, ("confirmed_fact",))

    def test_catalog_accepts_bounded_metadata_and_rejects_unexpected_fields(self):
        path = self.root / "catalog.json"
        row = self.source("22")
        path.write_text(json.dumps([row]), encoding="utf-8")
        self.assertEqual(replay.read_catalog(path), [row])
        for invalid in (row | {"body": "extra"}, row | {"url": "file:///tmp/note"},
                        row | {"published": True}, row | {"kind": "guess"}):
            path.write_text(json.dumps([invalid]), encoding="utf-8")
            with self.assertRaises(ValueError):
                replay.read_catalog(path)

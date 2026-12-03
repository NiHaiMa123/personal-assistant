from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier, Event
import unittest

from assistant_cli import knowledge_queue as queue


class KnowledgeQueueTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "synthetic.sqlite"
        self.now = 5_000_000
        self.db = self.open_queue()

    def open_queue(self):
        db = sqlite3.connect(self.path)
        self.addCleanup(db.close)
        queue.init(db)
        return db

    def put(self, key, *, topic="fictional-game", version="1", signal="correction", observed=None):
        return queue.enqueue(self.db, evidence_id=key, topic=topic, version=version,
                             signal=signal, observed=self.now if observed is None else observed)

    def take(self, when=None):
        return queue.claim(self.db, now=self.now if when is None else when)

    def finish(self, claim, ids=None, when=None):
        return queue.complete(self.db, token=claim["token"],
                              evidence_ids=claim["evidence_ids"] if ids is None else ids,
                              now=self.now if when is None else when)

    def test_new_correction_late_import_and_same_second_survive_completion(self):
        self.put("initial", signal="missing_source")
        first = self.take()
        self.assertEqual(first["evidence_ids"], ["initial"])
        self.assertFalse(self.db.in_transaction)
        self.put("corrected", observed=self.now + 1)
        self.put("same-second")
        self.put("very-late", observed=1)
        self.assertIsNone(self.take(self.now + 2))
        self.assertTrue(self.finish(first, when=self.now + 2))
        self.put("imported-after-completion", observed=self.now - 10)
        second = self.take(self.now + 3)
        self.assertEqual(second["evidence_ids"],
                         ["corrected", "imported-after-completion", "same-second", "very-late"])
        self.assertFalse(self.finish(first, second["evidence_ids"], self.now + 3))
        self.assertTrue(self.finish(second, when=self.now + 3))
        self.assertIsNone(self.take(self.now + 4))

    def test_restart_reclaims_original_ids_and_fences_previous_worker(self):
        self.put("original")
        old = self.take()
        self.put("arrived-during-review")
        self.db.close()
        self.db = self.open_queue()
        deadline = old["lease_until"]
        self.assertIsNone(self.take(deadline - 1))
        self.assertFalse(self.finish(old, when=deadline))
        retry = self.take(deadline)
        self.assertEqual(retry["evidence_ids"], ["original"])
        self.assertNotEqual(retry["token"], old["token"])
        self.assertFalse(self.finish(old, when=deadline))
        self.assertTrue(self.finish(retry, when=deadline))
        later = self.take(deadline)
        self.assertEqual(later["evidence_ids"], ["arrived-during-review"])
        self.assertFalse(self.finish(retry, later["evidence_ids"], deadline))
        self.assertTrue(self.finish(later, when=deadline))
        self.db.close()
        self.db = self.open_queue()
        self.assertFalse(self.put("original"))
        self.assertFalse(self.put("arrived-during-review"))
        self.assertIsNone(self.take(deadline + queue.LEASE_SECONDS))

    def test_exact_membership_required_and_conflicting_replays_rejected(self):
        self.put("a")
        self.put("b")
        self.assertFalse(self.put("b"))
        first = self.take()
        with self.assertRaises(ValueError):
            self.put("a", version="2")
        for ids in ([], ["a"], ["a", "b", "c"], ["a", "a"], "ab"):
            with self.subTest(ids=ids):
                self.assertFalse(self.finish(first, ids))
        self.assertTrue(self.finish(first, ["b", "a"]))
        self.assertFalse(self.finish(first))

    def test_legacy_queue_schema_gains_manual_review_without_rewriting_rows(self):
        legacy_path = self.path.parent / "legacy.sqlite"
        with closing(sqlite3.connect(legacy_path)) as db:
            db.executescript("""
                CREATE TABLE knowledge_job (
                    id INTEGER PRIMARY KEY,
                    topic TEXT NOT NULL,
                    version TEXT NOT NULL,
                    token TEXT NOT NULL UNIQUE,
                    lease_until INTEGER NOT NULL,
                    completed INTEGER
                );
                CREATE TABLE knowledge_evidence (
                    evidence_id TEXT PRIMARY KEY NOT NULL,
                    topic TEXT NOT NULL,
                    version TEXT NOT NULL,
                    signal TEXT NOT NULL,
                    priority INTEGER NOT NULL,
                    observed INTEGER NOT NULL,
                    job_id INTEGER REFERENCES knowledge_job(id)
                );
            """)
            db.execute("""INSERT INTO knowledge_evidence
                (evidence_id,topic,version,signal,priority,observed)
                VALUES ('legacy','fixture','v1','correction',0,100)""")
            db.commit()
        with closing(sqlite3.connect(legacy_path)) as db:
            queue.init(db)
            columns = {row[1] for row in db.execute("PRAGMA table_info(knowledge_evidence)")}
            self.assertIn("manual_review", columns)
            self.assertEqual(db.execute("""SELECT manual_review,job_id FROM knowledge_evidence
                WHERE evidence_id='legacy'""").fetchone(), (0, None))
            self.assertTrue(queue.enqueue(db, evidence_id="manual", topic="fixture", version="v1",
                                          signal="first_topic", observed=100, manual_review=True))
            self.assertFalse(queue.enqueue(db, evidence_id="manual", topic="fixture", version="v1",
                                           signal="first_topic", observed=100, manual_review=True))
            with self.assertRaises(ValueError):
                queue.enqueue(db, evidence_id="manual", topic="fixture", version="v1",
                              signal="first_topic", observed=100, manual_review=False)
            self.assertEqual(db.execute("""SELECT manual_review FROM knowledge_evidence
                WHERE evidence_id='manual'""").fetchone(), (1,))

    def test_manual_review_items_are_single_item_batches_and_not_automatically_claimed(self):
        for key in ("manual-a", "manual-b"):
            queue.enqueue(self.db, evidence_id=key, topic="fixture", version="v1",
                          signal="first_topic", observed=self.now, manual_review=True)
        self.assertIsNone(queue.claim(self.db, now=self.now, include_manual=False))
        first = self.take()
        self.assertEqual(len(first["evidence_ids"]), 1)
        self.assertTrue(self.finish(first))
        second = self.take()
        self.assertEqual(len(second["evidence_ids"]), 1)
        self.assertNotEqual(first["evidence_ids"], second["evidence_ids"])
        self.assertTrue(self.finish(second))
        self.assertIsNone(self.take())

    def test_bounded_batches_prioritize_corrections_and_isolate_versions(self):
        for number in range(queue.BATCH_SIZE):
            self.put(f"missing-{number:03}", signal="missing_source")
        self.put("urgent", observed=self.now - 10)
        self.put("next-version", version="2", signal="official_update")
        self.put("tomorrow", observed=self.now + 86400)
        first = self.take()
        self.assertEqual(len(first["evidence_ids"]), queue.BATCH_SIZE)
        self.assertIn("urgent", first["evidence_ids"])
        second = self.take()
        self.assertEqual(second["evidence_ids"], ["next-version"])
        self.assertIsNone(self.take())
        self.assertTrue(self.finish(second))
        self.assertTrue(self.finish(first))
        tail = self.take()
        self.assertEqual(tail["evidence_ids"], [f"missing-{queue.BATCH_SIZE - 1:03}"])
        self.assertTrue(self.finish(tail))
        self.assertIsNone(self.take())
        self.assertEqual(self.take(self.now + 86400)["evidence_ids"], ["tomorrow"])

    def test_concurrent_workers_cannot_claim_the_same_pair(self):
        self.put("race")
        barrier = Barrier(2)

        def race():
            with closing(sqlite3.connect(self.path)) as db:
                barrier.wait(timeout=5)
                return queue.claim(db, now=self.now)

        with ThreadPoolExecutor(max_workers=2) as pool:
            workers = [pool.submit(race) for _ in range(2)]
            claims = [worker.result() for worker in workers]
        self.assertEqual(claims.count(None), 1)
        winner = next(claim for claim in claims if claim is not None)
        self.assertEqual(winner["evidence_ids"], ["race"])
        self.assertTrue(self.finish(winner))

    def test_lease_clock_is_sampled_after_waiting_for_the_write_lock(self):
        self.put("held")
        initial = self.take()
        deadline = initial["lease_until"]

        def contend(operation, before, after):
            waiting = Event()
            ticks = [before]
            def worker():
                with closing(sqlite3.connect(self.path)) as other:
                    other.set_trace_callback(lambda sql: waiting.set() if sql == "BEGIN IMMEDIATE" else None)
                    return operation(other, clock=lambda: ticks[0])
            with ThreadPoolExecutor(max_workers=1) as pool:
                self.db.execute("BEGIN IMMEDIATE")
                try:
                    future = pool.submit(worker)
                    self.assertTrue(waiting.wait(3))
                    ticks[0] = after
                finally:
                    self.db.commit()
                return future.result(timeout=3)

        def acknowledge(db, clock):
            return queue.complete(db, token=initial["token"], evidence_ids=["held"], clock=clock)
        self.assertFalse(contend(acknowledge, deadline - 1, deadline))
        retry = contend(queue.claim, deadline - 1, deadline + 2)
        self.assertEqual(retry["lease_until"], deadline + 2 + queue.LEASE_SECONDS)
        self.assertEqual(retry["evidence_ids"], ["held"])
        self.assertNotEqual(retry["token"], initial["token"])
        self.assertFalse(self.finish(initial, when=deadline + 2))
        self.assertTrue(self.finish(retry, when=deadline + 2))

    def test_cli_processes_share_committed_queue_and_reject_stale_ack(self):
        def run(*args, code=0):
            result = subprocess.run(
                [sys.executable, "-m", "assistant_cli.knowledge_queue", "--db", str(self.path), *args],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, code, result.stderr)
            return json.loads(result.stdout)

        self.assertTrue(run("enqueue", "one", "fixture", "v1", "missing_source", "20")["inserted"])
        first = run("claim")
        self.assertEqual(first["evidence_ids"], ["one"])
        self.assertFalse(run("complete", first["token"], "wrong", code=1)["completed"])
        self.assertTrue(run("complete", first["token"], "one")["completed"])
        self.assertFalse(run("enqueue", "one", "fixture", "v1", "missing_source", "20")["inserted"])
        self.assertIsNone(run("claim"))

from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from assistant_cli import knowledge_public as public, knowledge_queue as queue, knowledge_replay
from assistant_cli.__main__ import connect
from assistant_cli.turn_preview import prepare


class PublicReviewTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "queue.sqlite"
        self.db = self.open()
        self.memory = connect(Path(tmp.name) / "memory.sqlite")
        self.addCleanup(self.memory.close)
        self.profiles = connect(Path(tmp.name) / "profiles.sqlite")
        self.addCleanup(self.profiles.close)
        self.now = 100

    def open(self):
        db = sqlite3.connect(self.path)
        self.addCleanup(db.close)
        knowledge_replay.init(db)
        return db

    def put(self, key, pair=public.RELEASE_PAIR, signal="missing_source"):
        queue.enqueue(self.db, evidence_id=key, topic=pair[0], version=pair[1], signal=signal, observed=10)

    def run_worker(self, fetch):
        return public.run_one(self.db, fetch=fetch, clock=lambda: self.now)

    def row(self, tag):
        return {"tag_name": tag, "html_url": f"https://github.com/openai/codex/releases/tag/{tag}",
                "published_at": "1970-01-01T00:01:00Z", "draft": False, "prerelease": False}

    def turn(self, **fields):
        args = dict(scope="fixture", topic="private topic", query="private query", now=self.now,
                    intent="factual", explicit_search=False, asks_no_search=False, needs_current=True,
                    uncertain_fact=False, sensitive=True, release_lookup=Mock(side_effect=TimeoutError),
                    review_db=self.db, review_id="fixture-ref", observed=10)
        return prepare(self.memory, self.profiles, **(args | fields))

    def test_unresolved_turn_to_verified_source_across_processes(self):
        self.assertEqual(self.turn()["review"], "queued")
        self.assertEqual(self.turn()["review"], "already_recorded")
        self.db.close()
        self.db = self.open()
        lookup = Mock(return_value=self.row("v1"))
        self.assertEqual(self.run_worker(lookup)["status"], "confirmed")
        self.assertEqual(public.latest(self.db)["tag"], "v1")
        self.assertEqual(self.run_worker(lookup)["status"], "idle")
        lookup.assert_called_once_with()

    def test_expired_other_job_not_claimed_and_transient_failure_recovers(self):
        self.put("other", ("unrelated", "1"), "correction")
        old = queue.claim(self.db, now=self.now)
        self.now = old["lease_until"]
        self.put("first")
        self.assertEqual(self.run_worker(Mock(side_effect=TimeoutError))["status"], "retry_pending")
        self.put("during")
        self.now += queue.LEASE_SECONDS
        self.assertEqual(self.run_worker(lambda: self.row("v1"))["status"], "confirmed")
        self.assertFalse(self.run_worker(lambda: self.row("v1"))["change_preview"])
        other = queue.claim(self.db, now=self.now)
        self.assertEqual(other["evidence_ids"], ["other"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM knowledge_result").fetchone()[0], 2)

    def test_user_opt_out_and_quarantine_suppress_lookup_or_claim(self):
        fetch = Mock()
        self.turn(asks_no_search=True, release_lookup=fetch)
        self.assertEqual(self.run_worker(fetch)["status"], "idle")
        self.put("held")
        with self.db:
            self.db.execute("INSERT INTO recovery_guard VALUES(1,5,6,?)", ("a" * 40,))
        self.assertEqual(self.run_worker(fetch)["status"], "recovery_hold")
        self.assertIsNone(public.latest(self.db))

        fetch.assert_not_called()

    def test_gemini_source_is_checked_against_its_own_repository(self):
        pair = public.RELEASE_PAIRS["gemini-cli"]
        self.put("gemini", pair)
        self.assertEqual(public.run_one(self.db, fetch=lambda: self.row("v1"), product="gemini-cli",
                                        clock=lambda: self.now)["status"], "retry_pending")
        self.now += queue.LEASE_SECONDS
        url = "https://github.com/google-gemini/gemini-cli/releases/tag/v1"
        result = public.run_one(self.db, fetch=lambda: self.row("v1") | {"html_url": url},
                                product="gemini-cli", clock=lambda: self.now)
        self.assertEqual(result["citations"][0]["url"], url)
        self.assertIsNone(public.latest(self.db))

    def test_next_turn_reads_dated_check_without_network_or_new_job(self):
        self.put("input")
        self.run_worker(lambda: self.row("v1"))
        self.db.close()
        self.db = self.open()
        self.now += 1000000
        fetch = Mock(side_effect=TimeoutError)
        offline = self.turn(asks_no_search=True, release_lookup=fetch, review_id=None, observed=None)
        self.assertNotIn("public_answer", offline)
        self.assertEqual(offline["previous_public_check"]["checked_at"], 100)
        self.assertIn("核验时", offline["previous_public_check"]["text"])
        self.assertEqual(self.turn(asks_no_search=True, release_lookup=fetch,
                                   release_product="gemini-cli").get("previous_public_check"), None)
        fetch.assert_not_called()
        self.assertEqual(self.run_worker(fetch)["status"], "idle")
        retry = self.turn(release_lookup=fetch)
        self.assertEqual(retry["public_answer"]["status"], "unverified")
        self.assertEqual(retry["previous_public_check"]["tag"], "v1")
        self.assertEqual(retry["review"], "queued")
        with self.db:
            self.db.execute("INSERT INTO recovery_guard VALUES(1,5,6,?)", ("a" * 40,))
        self.assertNotIn("previous_public_check", self.turn(asks_no_search=True))

    def test_upstream_rollback_to_older_release_supersedes_previous_check(self):
        self.put("first")
        self.run_worker(lambda: self.row("v2"))
        self.put("second")
        self.now += 10
        result = self.run_worker(lambda: self.row("v1") | {"published_at": "1970-01-01T00:00:05Z"})
        self.assertTrue(result["change_preview"])
        self.assertEqual(public.latest(self.db)["tag"], "v1")
        self.assertEqual(public.latest(self.db)["checked_at"], 110)

    def test_offline_catalog_never_impersonates_a_live_release_check(self):
        topic, version = public.RELEASE_PAIR
        self.put("offline")
        knowledge_replay.review_once(self.db, lambda *_: [
            {"topic": topic, "version": version, "kind": "official", "published": 98,
             "finding": "unchecked", "url": "https://example.invalid/fixture"}], clock=lambda: self.now)
        self.assertIsNone(public.latest(self.db))
        self.put("verified")
        self.run_worker(lambda: self.row("v1"))
        self.assertEqual(public.latest(self.db)["tag"], "v1")

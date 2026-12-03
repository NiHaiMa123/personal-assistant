from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3
from threading import Barrier
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from assistant_cli import knowledge_public as public, knowledge_queue as queue, knowledge_replay
from assistant_cli.__main__ import connect
from assistant_cli.turn_preview import prepare
from assistant_cli.release_followup import manage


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

    def test_periodic_recheck_of_verified_product_respects_deadline(self):
        lookup = Mock(return_value=self.row("v2"))
        def periodic(product="codex"):
            return public.run_one(self.db, fetch=lookup, product=product, clock=lambda: self.now, max_age=20)
        self.check("original", "v1")
        self.now += 19
        self.assertEqual(periodic()["status"], "idle")
        self.now += 1
        self.assertIsNone(public.latest(self.db, "gemini-cli"))
        self.assertEqual(self.run_worker(lookup)["status"], "idle")
        lookup.assert_not_called()
        self.assertTrue(periodic()["change_preview"])
        self.assertEqual(public.latest(self.db)["checked_at"], self.now)
        self.assertEqual(periodic()["status"], "idle")
        self.db.close()
        self.db = self.open()
        self.now += 2000
        self.assertFalse(periodic()["change_preview"])
        self.assertEqual(periodic()["status"], "idle")
        self.assertEqual(lookup.call_count, 2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM knowledge_evidence WHERE signal='verification_due'")
                         .fetchone()[0], 2)

    def test_due_refresh_shares_real_work_and_failed_lease_without_extending_freshness(self):
        self.check("baseline", "v1")
        self.now += 40
        self.put("correction", signal="correction")
        def periodic(fetch):
            return public.run_one(self.db, fetch=fetch, clock=lambda: self.now, max_age=10)
        self.assertEqual(periodic(Mock(side_effect=TimeoutError))["status"], "retry_pending")
        self.assertEqual(public.latest(self.db)["checked_at"], 100)
        self.assertEqual(periodic(Mock(side_effect=AssertionError))["status"], "idle")
        self.assertEqual(self.db.execute("SELECT count(*) FROM knowledge_evidence").fetchone()[0], 2)
        self.now += queue.LEASE_SECONDS
        self.assertTrue(periodic(lambda: self.row("v2"))["change_preview"])
        with self.db:
            self.db.execute("INSERT INTO recovery_guard VALUES(1,5,6,?)", ("a"*40,))
        self.now += 40
        self.assertEqual(periodic(Mock(side_effect=AssertionError))["status"], "recovery_hold")
        self.assertEqual(self.db.execute("SELECT count(*) FROM knowledge_evidence").fetchone()[0], 2)

    def test_concurrent_wakes_seed_one_persistent_refresh_before_claim(self):
        self.check("baseline", "v1")
        self.now += 30
        barrier = Barrier(2)
        def seed():
            with closing(sqlite3.connect(self.path, timeout=5)) as db:
                barrier.wait(timeout=5)
                return public.enqueue_due(db, "codex", self.now, 30)
        with ThreadPoolExecutor(max_workers=2) as workers:
            jobs = [workers.submit(seed) for _ in range(2)]
            self.assertEqual(sorted(job.result(timeout=10) for job in jobs), [False, True])
        self.db.close()
        self.db = self.open()
        self.assertFalse(public.enqueue_due(self.db, "codex", self.now, 30))
        result = self.run_worker(lambda: self.row("v1"))
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(self.run_worker(Mock(side_effect=AssertionError))["status"], "idle")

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

    def follow(self, command="follow", **fields):
        return manage(self.memory, self.db, "fixture", "private topic", "codex", command, self.now, **fields)

    def changes(self, **fields):
        return self.turn(release_lookup=None, asks_no_search=True, **fields).get("release_followups", [])

    def check(self, evidence, tag):
        self.put(evidence)
        self.assertEqual(self.run_worker(lambda: self.row(tag))["status"], "confirmed")

    def test_scoped_offline_followup_survives_restart_until_exact_ack(self):
        self.check("baseline", "v1")
        self.assertEqual(self.follow()["baseline"], "v1")
        self.assertEqual(self.changes(), [])
        self.check("new", "v2")
        self.assertEqual(self.changes(scope="elsewhere"), [])
        self.assertEqual(self.changes(topic="elsewhere"), [])
        update, = self.changes()
        self.assertEqual((update["previous_tag"], update["tag"]), ("v1", "v2"))
        self.assertEqual(update["citations"][0]["url"], self.row("v2")["html_url"])
        self.db.close()
        self.db = self.open()
        self.assertEqual(self.changes(), [update])
        self.check("same-second-fix", "v3")
        self.assertEqual(self.follow("seen", token=update["token"])["status"], "stale")
        new, = self.changes()
        self.assertEqual(self.follow("seen", token=new["token"])["status"], "seen")
        self.assertEqual(self.follow("seen", token=new["token"])["status"], "stale")
        self.check("echo", "v3")
        self.assertEqual(self.changes(), [])

    def test_followup_rollback_expiry_and_cancel_do_not_revive_an_old_token(self):
        self.check("baseline", "v1")
        self.follow(expires=120)
        self.check("change", "v2")
        previous, = self.changes()
        self.check("withdrawn-change", "v1")
        self.assertFalse(self.changes())
        self.check("reinstated", "v2")
        self.assertEqual(self.follow("seen", token=previous["token"])["status"], "stale")
        self.now = 120
        self.assertFalse(self.changes())
        self.assertEqual(self.follow(expires=200)["baseline"], "v2")
        self.check("further", "v3")
        self.follow("unfollow")
        self.assertFalse(self.changes())
        self.assertEqual(self.follow("seen", token=previous["token"])["status"], "stale")

    def test_periodic_review_seeds_unobserved_release_and_then_respects_age(self):
        def run():
            return public.run_one(self.db, fetch=lambda: self.row("v1"), clock=lambda: self.now, max_age=10)
        self.assertEqual(run()["status"], "confirmed")
        self.assertEqual(run()["status"], "idle")
        self.assertEqual(public.latest(self.db)["tag"], "v1")
        self.now += 10
        self.assertEqual(run()["status"], "confirmed")

    def test_pending_first_check_and_direct_answer_never_duplicate_or_show_older_tag(self):
        self.assertIsNone(self.follow()["baseline"])
        self.check("first", "v1")
        matching = self.turn(release_lookup=lambda: self.row("v1"))
        self.assertNotIn("release_followups", matching)
        self.assertEqual(matching["public_answer"]["followup_token"], self.changes()[0]["token"])
        newer = self.turn(release_lookup=lambda: self.row("v2"))
        self.assertNotIn("release_followups", newer)
        self.assertNotIn("followup_token", newer["public_answer"])
        self.assertFalse(self.changes())
        self.check("next", "v2")
        self.assertEqual(self.changes()[0]["tag"], "v2")
        with self.db:
            self.db.execute("INSERT INTO recovery_guard VALUES(1,5,6,?)", ("a" * 40,))
        self.assertFalse(self.changes())
        self.assertEqual(self.follow()["status"], "recovery_hold")

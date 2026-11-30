from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from assistant_cli.reset_replay import replay


class ResetReplayTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "fixture.sqlite"
        self.db = self.open()
        roles = {"fixtureofficial": "publisher", "fixturereporter": "reporter"}
        self.registry = {"codex": roles, "gemini": roles}

    def open(self):
        db = sqlite3.connect(self.path)
        self.addCleanup(db.close)
        return db

    def post(self, number, statement, *, author="fixtureofficial", **fields):
        return dict(url=f"https://x.com/{author}/status/{number}", product="codex", cycle="example-1",
                    parent=None, observed=10, expires=90, summary=statement, statement=statement) | fields

    def run_posts(self, *posts, now=50):
        return replay(self.db, list(posts), self.registry, now)

    def test_late_parent_then_same_second_correction_and_replay_after_restart(self):
        root = self.post(1, "context", author="fixturequestion")
        reply = self.post(2, "announcement", parent=root["url"])
        self.assertEqual(self.run_posts(reply), {"changes": [], "context_gaps": 1})
        self.assertEqual(self.run_posts(root)["changes"][0]["phase"], "confirmed")
        correction = self.post(3, "correction", parent=reply["url"])
        self.assertEqual(self.run_posts(correction)["changes"][0]["phase"], "corrected")
        self.db.close()
        self.db = self.open()
        self.assertEqual(self.run_posts(reply)["changes"], [])
        withdrawn = self.post(4, "withdrawal", parent=correction["url"], observed=20)
        self.assertEqual(self.run_posts(withdrawn)["changes"][0]["phase"], "withdrawn")

    def test_reporter_is_hint_and_reply_cannot_cross_products_or_cycles(self):
        hint = self.post(1, "announcement", author="fixturereporter")
        self.assertEqual(self.run_posts(hint)["changes"][0]["phase"], "hint")
        self.assertEqual(self.run_posts(self.post(2, "indirect", observed=12))["changes"][0]["phase"], "hint")
        for override in ({"product": "gemini"}, {"cycle": "example-2"}):
            reply = self.post(3 if "product" in override else 4, "announcement", parent=hint["url"], **override)
            self.assertEqual(self.run_posts(reply), {"changes": [], "context_gaps": 1})
        self.assertEqual(self.run_posts(self.post(5, "announcement", author="stranger"))["changes"], [])

    def test_conflict_does_not_disappear_on_partial_replay(self):
        first = self.post(1, "announcement", summary="限额 A")
        second = self.post(2, "announcement", summary="限额 B")
        report = self.run_posts(first, second)["changes"][0]
        self.assertEqual((report["phase"], report["summary"]), ("conflict", None))
        self.assertEqual(len(report["sources"]), 2)
        self.assertEqual(self.run_posts(first)["changes"], [])
        with self.assertRaises(ValueError):
            self.run_posts(first | {"summary": "改写同一 ID"})
        self.assertEqual(self.run_posts(second)["changes"], [])

    def test_expired_newest_does_not_revive_old_claim_and_future_is_held(self):
        older = self.post(1, "announcement", observed=9)
        newest = self.post(2, "announcement", observed=11, expires=40)
        future = self.post(3, "announcement", observed=55)
        self.assertEqual(self.run_posts(older, newest, future)["changes"], [])
        self.assertEqual(self.run_posts(future, now=55)["changes"][0]["sources"], [future["url"]])

    def test_banked_grant_is_separate_from_global_reset_and_legacy_state(self):
        legacy = self.post(1, "announcement")
        self.run_posts(legacy)
        self.assertFalse(self.run_posts(legacy | {"event_type": "unspecified"})["changes"])
        banked = self.post(2, "announcement", event_type="banked_credit")
        global_reset = self.post(3, "announcement", event_type="global_reset")
        result = self.run_posts(banked, global_reset)
        self.assertEqual({r["event_type"] for r in result["changes"]}, {"banked_credit", "global_reset"})
        self.assertTrue(all(r["cycle"] == "example-1" for r in result["changes"]))
        crossed = self.post(4, "correction", parent=banked["url"], event_type="global_reset")
        self.assertEqual(self.run_posts(crossed), {"changes": [], "context_gaps": 1})

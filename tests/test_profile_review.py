from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from assistant_cli.__main__ import connect, forget
from assistant_cli.profile import decide, examine, packet, record


class ProfileReviewTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = connect(Path(folder.name) / "profile.sqlite3")
        self.addCleanup(self.db.close)
        self.key = {"scope": "demo", "topic": "星图", "attribute": "interest"}

    def put(self, value, now=5, status="candidate", expires=None):
        return record(self.db, **self.key, status=status, value=value, now=now, expires=expires, source="fixture")

    def review(self, now=10):
        return examine(self.db, **self.key, now=now)

    def act(self, token, now=12, decision="accept", **key):
        return decide(self.db, **(self.key | key), token=token, now=now, decision=decision)["status"]

    def test_owner_confirms_only_reviewed_current_value_and_preserves_source(self):
        self.put("旧值", status="confirmed")
        self.put("新值", expires=50)
        shown = self.review()
        self.assertEqual((shown["candidate"]["value"], shown["current"]["value"]), ("新值", "旧值"))
        self.assertEqual(self.act(shown["token"], scope="else"), "stale")
        self.assertEqual(self.act(shown["token"]), "accepted")
        self.assertEqual(self.act(shown["token"]), "stale")
        row, = packet(self.db, scope="demo", topic="星图", now=20)["entries"]
        self.assertEqual((row["source"], row["value"], row["expires"]), ("本人确认 · fixture", "新值", 50))

    def test_intervening_correction_expiry_and_rejection(self):
        self.put("candidate", expires=20)
        token = self.review()["token"]
        self.put("owner update", status="confirmed", now=11)
        self.assertEqual(self.act(token), "stale")
        token = self.review(13)["token"]
        self.assertEqual(self.act(token, now=20), "stale")
        self.put("different", now=21)
        token = self.review(22)["token"]
        self.assertEqual(self.act(token, now=23, decision="reject"), "rejected")
        self.assertEqual(self.review(24)["status"], "no_candidate")
        self.assertEqual(packet(self.db, scope="demo", topic="星图", now=25)["entries"][0]["value"], "owner update")

    def test_forgotten_candidate_token_cannot_confirm_a_reused_row_id(self):
        first = self.put("first")
        token = self.review()["token"]
        forget(self.db, scope="demo", key="星图", kind="candidate.interest")
        self.assertEqual(self.put("second"), first)
        self.assertEqual(self.act(token), "stale")

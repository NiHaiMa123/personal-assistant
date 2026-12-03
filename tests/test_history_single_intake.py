import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from assistant_cli import conversation_evidence, knowledge_queue, knowledge_replay
from assistant_cli.history_review_timer import run as timer_run
from assistant_cli.history_single_intake import intake, revoke_slot
from assistant_cli.qq_chat import Conversation

PRIVATE_REF = "PRIVATE_REFERENCE_DO_NOT_LEAK"
PRIVATE_SUMMARY = "PRIVATE_QUOTE_OR_IDENTIFIER_DO_NOT_LEAK"


def record(observed=900):
    return json.dumps({"reference": PRIVATE_REF, "summary": PRIVATE_SUMMARY,
                       "observed": observed, "signal": "first_topic"}).encode()


class SingleIntakeTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.private = self.root/"history-input"/"conversation.sqlite3"
        self.knowledge = self.root/"knowledge.sqlite"
        with sqlite3.connect(self.knowledge) as db:
            knowledge_replay.init(db)
        self.now = 1000
        self.topic = "合成授权旧事项"
        self.version = "v1"

    def intake(self, **kwargs):
        args = dict(topic_or_none=None)
        return intake(self.private, kwargs.pop("topic", self.topic), kwargs.pop("version", self.version),
                      since=kwargs.pop("since", 800), retention=kwargs.pop("retention", 300),
                      grant_seconds=kwargs.pop("grant_seconds", 600),
                      document=kwargs.pop("document", record()), now=kwargs.pop("now", self.now))

    def catalog(self, rows):
        path = self.root/"catalog.json"
        path.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        return path

    def row(self, kind="community", finding="社区线索结论", topic=None, published=950):
        return {"topic": topic or self.topic, "version": self.version, "kind": kind,
                "published": published, "url": f"https://{kind}.example.invalid/public-source",
                "finding": finding}

    def fresh_query(self, topic=None):
        frontdoor = Conversation("/bin/false", self.knowledge)
        query = json.dumps({"action": "query", "topic": topic or self.topic, "version": self.version},
                           ensure_ascii=False)
        return json.loads(frontdoor.tool("fresh-qq-style-session", "knowledge", query))

    def test_single_owner_selected_item_reviews_and_fresh_readback_without_private_leak(self):
        result = self.intake()
        self.assertEqual((result["status"], result["slot_records"]), ("recorded", 1))
        self.assertNotIn(PRIVATE_REF, json.dumps(result))
        self.assertNotIn(PRIVATE_SUMMARY, json.dumps(result))

        pending = timer_run(self.private, self.knowledge, clock=lambda: self.now)
        self.assertEqual((pending["transferred"], pending["reviewed"]), (1, 0))
        fresh_pending = self.fresh_query()
        self.assertEqual(fresh_pending["status"], "pending")
        self.assertIn("待核对", fresh_pending["text"])

        cat = self.catalog([self.row("community", "公开社区结论")])
        reviewed = timer_run(self.private, self.knowledge, cat, clock=lambda: self.now)
        self.assertEqual((reviewed["status"], reviewed["result"]), ("ok", "community_only"))
        fresh = self.fresh_query()
        self.assertEqual((fresh["status"], fresh["assessment"]), ("community_only", "community_clue"))
        self.assertIn("公开社区结论", fresh["text"])
        self.assertRegex(fresh["text"], r"北京时间 \d{4}-\d{2}-\d{2} \d{2}:\d{2} 核对")
        self.assertEqual(fresh["citations"][0]["url"], "https://community.example.invalid/public-source")

        again = self.intake(now=self.now + 5)
        self.assertEqual((again["status"], again["slot_records"]), ("already_recorded", 1))
        idle = timer_run(self.private, self.knowledge, cat, clock=lambda: self.now)
        self.assertEqual(idle["transferred"], 0)
        with sqlite3.connect(self.knowledge) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM knowledge_evidence").fetchone()[0], 1)
            public_dump = "\n".join(db.iterdump())
        for secret in (PRIVATE_REF, PRIVATE_SUMMARY, str(self.private), "history-input"):
            self.assertNotIn(secret, public_dump)

        import os, stat
        self.assertEqual(stat.S_IMODE(os.stat(self.private).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.private.parent).st_mode), 0o700)

    def test_official_review_is_confirmed_fact_in_fresh_conversation(self):
        self.assertEqual(self.intake()["status"], "recorded")
        cat = self.catalog([self.row("official", "官方核定结论")])
        reviewed = timer_run(self.private, self.knowledge, cat, clock=lambda: self.now)
        self.assertEqual(reviewed["result"], "confirmed")
        fresh = self.fresh_query()
        self.assertEqual((fresh["status"], fresh["assessment"]), ("confirmed", "confirmed_fact"))
        self.assertIn("官方核定结论", fresh["text"])

    def test_expired_wrong_scope_and_revoked_authorization_are_rejected(self):
        old = intake(self.private, self.topic, self.version, since=100, retention=50,
                     grant_seconds=600, document=record(observed=120), now=self.now)
        self.assertEqual(old["status"], "outside_window")
        self.assertEqual(self.intake()["status"], "recorded")
        second = json.dumps({"reference": "distinct-ref", "summary": "distinct summary", "observed": 900}).encode()
        occupied = self.intake(document=second)
        self.assertEqual((occupied["status"], occupied["slot_records"]), ("slot_occupied", 1))
        with self.assertRaisesRegex(ValueError, "revoke the existing"):
            self.intake(topic="别的主题")
        with sqlite3.connect(self.private) as db:
            conversation_evidence.init(db)
            row = db.execute("SELECT id FROM evidence_grant").fetchone()
            wrong = {"reference": "other-ref", "summary": "other summary", "observed": 900,
                     "topic": "别的主题", "version": self.version, "signal": "first_topic"}
            self.assertEqual(conversation_evidence.ingest(db, row[0], wrong, now=self.now), "outside_scope")
        self.assertEqual(revoke_slot(self.private, now=self.now), {"status": "ok", "revoked": 1})
        revoked = timer_run(self.private, self.knowledge, clock=lambda: self.now)
        self.assertEqual((revoked["status"], revoked["transferred"]), ("no_active_grants", 0))
        with sqlite3.connect(self.private) as db:
            self.assertIsNone(db.execute("SELECT id FROM evidence_grant").fetchone())


    def test_database_limit_and_existing_parent_mode(self):
        self.assertEqual(self.intake()["status"], "recorded")
        with sqlite3.connect(self.private) as db:
            conversation_evidence.init(db)
            grant_id = db.execute("SELECT id FROM evidence_grant").fetchone()[0]
            another = {"reference": "second-racing-record", "summary": "public fixture",
                       "topic": self.topic, "version": self.version, "observed": 900,
                       "signal": "first_topic"}
            with self.assertRaisesRegex(sqlite3.IntegrityError, "single_history_slot_occupied"):
                conversation_evidence.ingest(db, grant_id, another, now=self.now)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM conversation_item").fetchone()[0], 1)
        other = self.root/"nonprivate"
        other.mkdir(mode=0o755)
        if sys.platform != "win32":
            # Honor a restrictive runner umask without weakening the test case.
            other.chmod(0o755)
            with self.assertRaisesRegex(ValueError, "private directory"):
                intake(other/"evidence.sqlite", self.topic, self.version, since=800, retention=300,
                       grant_seconds=600, document=record(), now=self.now)
            self.assertEqual(other.stat().st_mode & 0o777, 0o755)

    def test_expired_grant_never_reaches_public_queue(self):
        self.assertEqual(self.intake()["status"], "recorded")
        later = self.now + 601
        expired = timer_run(self.private, self.knowledge, clock=lambda: later)
        self.assertEqual((expired["status"], expired["transferred"]), ("no_active_grants", 0))
        with sqlite3.connect(self.knowledge) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM knowledge_evidence").fetchone()[0], 0)

    def test_cli_reads_one_bounded_record_and_does_not_print_private_fields(self):
        command = [sys.executable, "-m", "assistant_cli.history_single_intake",
                   "--input", str(self.private), "--topic", self.topic, "--version", self.version,
                   "--since", "800", "--retention-seconds", "300"]
        # The live authorization window is evaluated with real time in the CLI; use a current fixture.
        import time
        now = int(time.time())
        current = json.dumps({"reference": PRIVATE_REF, "summary": PRIVATE_SUMMARY, "observed": now - 1}).encode()
        command[-4:] = ["--since", str(now - 10), "--retention-seconds", "300"]
        run = subprocess.run(command, input=current, capture_output=True)
        self.assertEqual(run.returncode, 0, run.stderr.decode())
        self.assertEqual(json.loads(run.stdout)["status"], "recorded")
        self.assertNotIn(PRIVATE_REF.encode(), run.stdout + run.stderr)
        self.assertNotIn(PRIVATE_SUMMARY.encode(), run.stdout + run.stderr)
        too_large = subprocess.run(command, input=b"x" * 4097, capture_output=True)
        self.assertNotEqual(too_large.returncode, 0)
        duplicate_key = subprocess.run(command, input=(b'{"reference":"a","reference":"b","summary":"s","observed":' + str(now - 1).encode() + b'}'), capture_output=True)
        self.assertNotEqual(duplicate_key.returncode, 0)


if __name__ == "__main__":
    unittest.main()

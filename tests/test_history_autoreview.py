import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
import unittest

from assistant_cli import conversation_evidence as evidence
from assistant_cli import history_autoreview as auto
from assistant_cli import knowledge_answer, knowledge_queue as queue, knowledge_replay as replay


class HistoryAutoreviewTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.private = sqlite3.connect(self.root/"private.sqlite")
        self.public = sqlite3.connect(self.root/"public.sqlite")
        self.addCleanup(self.private.close)
        self.addCleanup(self.public.close)
        evidence.init(self.private)
        replay.init(self.public)
        self.now = 100000
        self.topic = "虚构护盾机制"
        self.version = "v2"
        self.grant = evidence.grant(self.private, "private-project", "private-channel",
            since=self.now-100, until=self.now+1000, retention=900, products=(),
            pairs=((self.topic, self.version), ("空缺机制", "v1")), now=self.now)

    def record(self, reference="private-ref", signal="first_topic", observed=None):
        return {"reference": reference, "summary": "私有原文摘要不得外流", "observed": self.now-1 if observed is None else observed,
                "topic": self.topic, "version": self.version, "signal": signal}

    def submit(self, reference="private-ref", **fields):
        return evidence.ingest(self.private, self.grant, self.record(reference, **fields), self.now)

    def source(self, kind, finding, published=None, url=None):
        return {"topic": self.topic, "version": self.version, "kind": kind,
                "published": self.now-20 if published is None else published,
                "url": url or f"https://{kind}.example.invalid/{finding}", "finding": finding}

    def run_auto(self, rows=(), clock=None, **kwargs):
        def lookup(topic, version):
            return (row for row in rows if (row["topic"], row["version"]) == (topic, version))
        return auto.run_once(self.private, self.public, lookup, clock=clock or (lambda: self.now), **kwargs)

    def test_single_authorized_item_autotransfers_and_is_categorized_without_private_leak(self):
        self.assertEqual(self.submit(), "recorded")
        self.assertEqual(self.submit(), "already_recorded")
        result = self.run_auto([self.source("community", "吸收一次", url="https://www.bilibili.com/video/BV0000000000/?p=1&t=2")])
        self.assertEqual((result["grants"], result["transferred"]), (1, 1))
        self.assertEqual((result["review"]["status"], result["review"]["assessment"]),
                         ("community_only", "community_clue"))
        self.assertEqual(len(self.public.execute("SELECT * FROM knowledge_evidence").fetchall()), 1)
        answer = knowledge_answer.answer(self.public, (self.topic, self.version), self.now)
        self.assertEqual(answer["assessment"], "community_clue")
        self.assertIn("吸收一次", answer["text"])
        public_dump = "\n".join(self.public.iterdump())
        output = json.dumps(result, ensure_ascii=False)
        for private in ("private-ref", "私有原文摘要", "private-project", "private-channel", self.grant):
            self.assertNotIn(private, public_dump)
            self.assertNotIn(private, output)
        idle = self.run_auto([self.source("community", "吸收一次")])
        self.assertEqual((idle["transferred"], idle["review"]["status"]), (0, "idle"))

    def test_official_correction_conflict_and_missing_source_have_distinct_assessments(self):
        self.submit()
        first = self.run_auto([self.source("official", "吸收一次", published=self.now-30)])
        self.assertEqual((first["review"]["status"], first["review"]["assessment"]), ("confirmed", "confirmed_fact"))
        self.submit("correction", signal="correction")
        conflict_rows = [
            self.source("official", "吸收两次", published=self.now-10, url="https://official.example.invalid/a"),
            self.source("official", "吸收三次", published=self.now-10, url="https://official.example.invalid/b"),
        ]
        conflict = self.run_auto(conflict_rows)
        self.assertEqual((conflict["review"]["status"], conflict["review"]["assessment"]),
                         ("conflict", "unverified_mechanism"))
        self.topic = "空缺机制"
        self.version = "v1"
        self.submit("missing", signal="missing_source")
        missing = self.run_auto([])
        self.assertEqual((missing["review"]["status"], missing["review"]["assessment"]),
                         ("missing_source", "unverified_mechanism"))
        answer = knowledge_answer.answer(self.public, (self.topic, self.version), self.now)
        self.assertEqual(answer["assessment"], "unverified_mechanism")

    def test_expired_or_revoked_private_items_never_enter_public_queue(self):
        self.submit("expiring", observed=self.now-850)
        self.assertTrue(evidence.revoke(self.private, self.grant, self.now))
        result = self.run_auto([self.source("official", "不应出现")])
        self.assertEqual((result["transferred"], result["review"]["status"]), (0, "idle"))
        self.assertEqual(self.public.execute("SELECT count(*) FROM knowledge_evidence").fetchone()[0], 0)

        self.grant = evidence.grant(self.private, "private-project", "private-channel",
            since=self.now-100, until=self.now+1000, retention=900, products=(),
            pairs=((self.topic, self.version),), now=self.now)
        self.submit("short-lived", observed=self.now-850)
        self.now += 51
        expired = self.run_auto([])
        self.assertEqual((expired["transferred"], expired["review"]["status"]), (0, "idle"))
        self.assertEqual(self.public.execute("SELECT count(*) FROM knowledge_evidence").fetchone()[0], 0)

    def test_lookup_failure_keeps_exact_batch_recoverable_after_lease(self):
        self.submit()
        ticks = [self.now]
        clock = lambda: ticks[0]
        calls = []
        def failing(topic, version):
            calls.append((topic, version))
            raise OSError("synthetic public source timeout")
        first = auto.run_once(self.private, self.public, failing, clock=clock)
        self.assertEqual((first["transferred"], first["review"]["status"]), (1, "retry_pending"))
        evidence_id, job_id = self.public.execute("SELECT evidence_id,job_id FROM knowledge_evidence").fetchone()
        self.assertIsNotNone(job_id)
        self.assertEqual(self.public.execute("SELECT count(*) FROM knowledge_result").fetchone()[0], 0)
        ticks[0] += queue.LEASE_SECONDS
        fixed = auto.run_once(self.private, self.public,
                              lambda *_: [self.source("official", "已核实")], clock=clock)
        self.assertEqual((fixed["review"]["status"], fixed["review"]["assessment"]), ("confirmed", "confirmed_fact"))
        row = self.public.execute("SELECT evidence_id,job_id FROM knowledge_evidence").fetchone()
        self.assertEqual(row, (evidence_id, job_id))
        self.assertEqual(len(calls), 1)

    def test_cli_processes_all_active_grants_and_prints_no_private_fields(self):
        real_now = int(time.time())
        self.now = real_now
        self.topic = "虚构护盾机制"
        self.version = "v2"
        self.grant = evidence.grant(self.private, "private-project", "private-channel",
            since=real_now-10, until=real_now+600, retention=600, products=(),
            pairs=((self.topic, self.version),), now=real_now)
        self.submit(observed=real_now-1)
        catalog = self.root/"catalog.json"
        rows = [self.source("community", "社区线索", published=real_now-2,
                            url="https://www.bilibili.com/video/BV0000000000/?p=1&t=2")]
        catalog.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        result = subprocess.run([sys.executable, "-m", "assistant_cli.history_autoreview",
            "--private-db", str(self.root/"private.sqlite"), "--knowledge-db", str(self.root/"public.sqlite"),
            "--catalog", str(catalog)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads(result.stdout)
        self.assertEqual((output["transferred"], output["review"]["assessment"]), (1, "community_clue"))
        self.assertNotIn("私有原文摘要", result.stdout)
        self.assertNotIn(self.grant, result.stdout)


if __name__ == "__main__":
    unittest.main()

import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from assistant_cli import conversation_evidence as e, knowledge_replay as k
from assistant_cli.history_review_timer import run


class TimerTest(unittest.TestCase):
    def test_single_scope_catalog_and_absent_guard(self):
        with TemporaryDirectory() as d:
            root = Path(d)
            inp, out, cat = (root / n for n in ("private", "knowledge", "catalog"))
            clock = lambda: 100
            self.assertEqual(run(inp,out,clock=clock)["status"], "no_authorized_input")
            self.assertFalse(out.exists())
            with sqlite3.connect(out) as db:
                k.init(db)
            with sqlite3.connect(inp) as db:
                e.init(db)
                self.assertEqual(run(inp,out,clock=clock)["status"], "no_active_grants")
                gid = e.grant(db, "owner", "single-chat", since=40, until=200, retention=150,
                              products=[], now=100, pairs=[("approved", "v1")])
                e.ingest(db, gid, {"reference":"PRIVATE_TEST_REFERENCE","summary":"PRIVATE_TEST_SUMMARY",
                         "observed":99,"topic":"approved","version":"v1","signal":"first_topic"}, now=100)
            self.assertEqual(run(inp,out,clock=clock)["transferred"], 1)
            self.assertEqual(run(inp,out,clock=clock)["reviewed"], 0)
            cat.write_text(json.dumps([{"topic":"approved","version":"v1","kind":"community",
                         "published":96,"url":"https://www.bilibili.com/video/BV0000000000/?p=1&t=2",
                         "finding":"public excerpt"}]))
            result = run(inp,out,cat,clock=clock)
            self.assertEqual(result["result"], "community_only")
            with sqlite3.connect(out) as db:
                self.assertNotIn("PRIVATE_TEST", "\n".join(db.iterdump()))

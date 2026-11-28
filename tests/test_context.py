from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from assistant_cli.__main__ import connect, remember
from assistant_cli.context import build_context, encode

class MandarinContextTests(unittest.TestCase):
    def setUp(self):
        d = TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.db = connect(Path(d.name)/"synthetic.sqlite")
        self.addCleanup(self.db.close)
        self.old = self.put("产出时间", "工作日九点生成", 10)
        self.new = self.put("产出时间", "工作日八点生成", 20)
        self.put("产出时间", "五点生成", 30, scope="unrelated")
        self.put("产出时间", "早报|日报", 4, kind="alias")
        self.put("提醒线索", "疑似变动，没有确认", 25)
        self.put("提醒线索", "预告|暗示", 4, kind="alias")

    def put(self, key, value, now, *, scope="fiction", kind="fact"):
        return remember(self.db, scope=scope, kind=kind, key=key,
                        value=value, source="synthetic transcript", now=now)

    def packet(self, query, **kwargs):
        return build_context(self.db, scope="fiction", query=query, now=40, **kwargs)

    def ids(self, query, **kwargs):
        return [x["id"] for x in self.packet(query, **kwargs)["evidence"]]

    def test_natural_and_short_queries_only_use_current_project(self):
        self.assertEqual(self.ids("现在几点能看到早报？"), [self.new])
        self.assertEqual(self.ids("日报"), [self.new])

    def test_explicit_time_and_prior_version(self):
        self.assertEqual(self.ids("日报", as_of=15), [self.old])
        self.assertEqual(self.ids("改之前几点？", focus="产出时间", prior=True), [self.old])
        self.assertEqual(self.ids("改之前几点？"), [])
        self.assertEqual(self.ids("之前日报几点？"), [])

    def test_uncorrelated_hint_never_counts_as_receipt(self):
        self.assertEqual(self.packet("这次到账了吗？")["status"], "no_evidence")
        record, = self.packet("有暗示吗？")["evidence"]
        self.assertIn("没有确认", record["value"])
        self.assertEqual(record["source"], "synthetic transcript")
        self.assertEqual(record["since"], 25)

    def test_budget_never_sends_partial_records(self):
        self.put("长事实", "字" * 1000, 30)
        packet = self.packet("长事实", max_bytes=512)
        self.assertEqual(packet["status"], "budget_exceeded")
        self.assertLessEqual(len(encode(packet).encode("utf-8")), 512)
        self.assertEqual(packet["evidence"], [])

    def test_invalid_prior_dates_are_rejected(self):
        with self.assertRaises(ValueError):
            self.packet("日报", as_of=41)
        with self.assertRaises(ValueError):
            self.packet("改之前几点？", prior=True)

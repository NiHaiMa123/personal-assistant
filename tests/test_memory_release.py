"""Independent release cases: ambiguous topic names are not personal lookup."""
import unittest
import tempfile
from pathlib import Path

from assistant_cli.__main__ import connect
from assistant_cli import memory_ops


class MemoryReleaseTests(unittest.TestCase):
    def test_retrieval_rejects_topic_collisions_but_remembers_report(self):
        with tempfile.TemporaryDirectory() as folder:
            db = connect(Path(folder) / "memory.sqlite")
            self.addCleanup(db.close)
            records = (
                ("owner_fact", "仓库货架号", "FJ5840"),
                ("owner_fact", "日报时间", "每天北京时间08:30"),
                ("habit", "阳台整理", "周二下午整理阳台"),
                ("preference", "阅读时间", "周日早上看书"),
                ("preference", "写作时间", "周五晚上写作"),
                ("owner_fact", "周二", "历史事件星期二"),
                ("owner_fact", "服务器", "主机情况记录"),
                ("owner_fact", "扑克牌", "娱乐用品"),
                ("owner_fact", "停车场", "车辆存放记录"),
            )
            for i, (kind, key, value) in enumerate(records, 1):
                memory_ops.write_fact(db, scope="demo", kind=kind, key=key, value=value,
                                      source="fixture", now=i)
            def keys(q):
                return [r["key"] for r in memory_ops.search(db, scope="demo", query=q, now=100)]
            for q, expected in (
                ("我之前的仓库货架号是什么", "仓库货架号"),
                ("我几点能收到那份晨报", "日报时间"),
                ("哪天适合大扫除", "阳台整理"),
            ):
                with self.subTest(q=q):
                    self.assertEqual(keys(q)[:1], [expected])
            for q in ("周二会下雨吗", "服务器怎么重装", "扑克牌怎么洗", "停车场收费标准怎么定",
                      "机场几点开门", "服务器什么时候重启"):
                with self.subTest(q=q):
                    self.assertEqual(keys(q), [])

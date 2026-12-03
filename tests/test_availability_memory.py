from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from assistant_cli.__main__ import connect
from assistant_cli.memory_ops import write_fact
from assistant_cli.memory_tool import context_path


class AvailabilityMemory(unittest.TestCase):
    def test_schedule_clues_do_not_include_other_days_or_automated_digest(self):
        with TemporaryDirectory() as td:
            path=Path(td)/"memory.sqlite"
            examples=[
                ("owner","写作时间","通常星期三上午写文稿"),
                ("owner","读书时间","通常周四上午阅读小说"),
                ("owner","锻炼时间","通常周三晚上打羽毛球"),
                ("owner","早报时间","早报每天上午八点半"),
                ("owner","整理阳台时间","通常周二下午打扫阳台"),
                ("other","写字时间","通常周三上午写字"),
            ]
            with closing(connect(path)) as db:
                for i,(scope,key,value) in enumerate(examples):
                    write_fact(db,scope=scope,kind="preference",key=key,value=value,source="synthetic",now=90+i)
            def get(question):
                packet=context_path(path,"owner",question,200)
                return [result["key"] for result in packet["records"]]
            packet = context_path(path,"owner","周三早上适合约讨论吗？",200)
            self.assertEqual(packet["record_subject"], "owner")
            self.assertIn("不属于助理", packet["attribution"])
            self.assertNotIn("record_subject",context_path(path,"owner","周五上午适合约讨论吗？",200))
            self.assertEqual(get("周三早上适合约讨论吗？"), ["写作时间"])
            self.assertEqual(get("礼拜四上午适合约讨论吗？"), ["读书时间"])
            self.assertEqual(get("周三晚间适合约讨论吗？"), ["锻炼时间"])
            self.assertEqual(get("周五上午适合约讨论吗？"), [])
            self.assertEqual(get("我设置的早报几点发？"), ["早报时间"])
            self.assertEqual(get("帮我查一下我的早报几点发，再告诉我通常哪天锻炼。"), ["早报时间","锻炼时间"])
            self.assertEqual(get("怎么设置每周三上午的日程提醒？"), [])

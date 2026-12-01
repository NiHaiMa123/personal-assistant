import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from assistant_cli.__main__ import connect
from assistant_cli import memory_ops
from assistant_cli.memory_tool import execute
from assistant_cli.qq_chat import Conversation


class MemoryOpsTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"memory.sqlite"
        self.db=connect(self.path); self.addCleanup(self.db.close)

    def test_baseline_exception_replay_and_markdown_rebuild(self):
        base=memory_ops.write_fact(self.db,scope="demo",kind="preference",key="写作时间",value="通常周三上午写东西",
            source="本人陈述",now=100,source_message_id="m1",operation="write")
        again=memory_ops.write_fact(self.db,scope="demo",kind="preference",key="写作时间",value="通常周三上午写东西",
            source="本人陈述",now=100,source_message_id="m1",operation="write")
        self.assertEqual(base,again)
        memory_ops.write_fact(self.db,scope="demo",kind="preference",key="写作时间",value="本周破例，周五上午写",
            source="本人陈述",now=200,valid_from=1000,valid_to=2000,role="exception",source_message_id="m2",operation="write")
        weekday=memory_ops.search(self.db,scope="demo",query="哪天适合约讨论",now=1500)
        self.assertEqual(weekday[0]["value"],"本周破例，周五上午写")
        later=memory_ops.search(self.db,scope="demo",query="哪天适合约讨论",now=3000)
        self.assertEqual(later[0]["value"],"通常周三上午写东西")
        rows=self.db.execute("SELECT count(*) FROM memory WHERE kind='preference' AND forgotten IS NULL").fetchone()[0]
        self.assertEqual(rows,2)
        md=self.path.with_suffix(".sqlite.memory.md")
        self.assertTrue(md.exists())
        self.assertIn("写作时间",md.read_text())

    def test_extraction_claim_forget_stale_completion_and_rebuild(self):
        memory_ops.record_event(self.db,scope="demo",message_id="m-write",session="s"*64,
                                content="我通常周三上午写东西",now=100,attachments=[])
        claim=memory_ops.claim_event(self.db,scope="demo",worker="test",now=110)[0]
        result=memory_ops.forget(self.db,scope="demo",now=120,fragment="周三上午写东西")
        self.assertEqual(result["forget_version"],1)
        writes=memory_ops.infer("我通常周三上午写东西","demo","m-write","s"*64,130)
        stale=memory_ops.complete_event(self.db,scope="demo",event_id=claim["id"],token=claim["claim_token"],
                                        expected_forget_version=claim["forget_version"],writes=writes,now=130)
        self.assertEqual(stale,"forgotten_before_write")
        self.assertEqual(memory_ops.search(self.db,scope="demo",query="写作",now=200),[])
        state=self.db.execute("SELECT state FROM memory_event WHERE message_id='m-write'").fetchone()[0]
        self.assertEqual(state,"suppressed")
        self.assertNotIn("周三上午",self.path.with_suffix(".sqlite.memory.md").read_text())

    def test_normal_extraction_is_idempotent_per_source(self):
        for _ in range(2):
            memory_ops.record_event(self.db,scope="demo",message_id="m-write",session="s"*64,
                                    content="我通常周三上午写东西",now=100,attachments=[])
        first=memory_ops.extract_one(self.db,scope="demo",worker="test",now=110)
        self.assertEqual(first["status"],"done")
        second=memory_ops.extract_one(self.db,scope="demo",worker="test",now=111)
        self.assertEqual(second["status"],"idle")
        rows=self.db.execute("SELECT count(*) FROM memory WHERE key='写作时间'").fetchone()[0]
        self.assertEqual(rows,1)

    def test_memory_tool_forget_reports_success_and_resets_future_history(self):
        memory_ops.write_fact(self.db,scope="personal-assistant",kind="preference",key="写作时间",value="周三上午",
                              source="本人陈述",now=1,source_message_id="m1")
        chat=Conversation(Path(self.tmp.name)/"missing",Path(self.tmp.name)/"public.sqlite")
        chat.memory_db=self.path; chat.owner_scope="personal-assistant"; chat.agent_socket="/native"
        calls=[]
        def fake_exchange(endpoint,data,timeout=55):
            calls.append(data); return {"status":"reset"}
        with patch("assistant_cli.qq_chat.exchange",fake_exchange):
            answer=json.loads(chat.tool("a"*64,"memory",json.dumps({"action":"forget","key":"写作时间"})))
        self.assertEqual(answer["status"],"forgotten")
        self.assertTrue(answer["conversation_reset"])
        self.assertEqual(calls,[{"session":"a"*64,"reset_history":True}])


if __name__ == "__main__":
    unittest.main()

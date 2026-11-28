import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from assistant_cli.__main__ import connect, forget, recall, remember, review, signal

class CoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"unit.sqlite3"
        self.db=connect(self.path)
        self.addCleanup(lambda:self.db.close())

    def put(self, value, now, scope="project", key="计划", kind="decision", expires=None):
        return remember(self.db,scope=scope,kind=kind,key=key,value=value,
                        source="synthetic owner message",now=now,expires=expires)

    def watch(self, value="on", now=1):
        return self.put(value,now,scope="watch",key="release",kind="subscription")

    def get(self, query, now, scope="project"):
        return recall(self.db,scope=scope,query=query,now=now)

    def add(self, stage, summary, now, expires=200, source="synthetic evidence"):
        return signal(self.db,topic="release",stage=stage,summary=summary,
                      source=source,observed=now,expires=expires)

    def decide(self,now):
        return review(self.db,topic="release",now=now,min_age=10)[0]

    def test_version_scope_and_abstention(self):
        self.put("原定周二",1)
        self.put("改到周四",12)
        self.put("其他项目周六",13,scope="other")
        self.assertEqual(self.get("计划",5)[0]["value"],"原定周二")
        self.assertEqual(self.get("计划",12)[0]["value"],"改到周四")
        self.assertEqual(self.get("周六",20),[])
        self.assertEqual(self.get("无依据",20),[])

    def test_expiry_and_forget(self):
        self.put("Example first",1)
        self.put("Example latest",2,expires=4)
        self.assertEqual(len(self.get("example",3)),1)
        self.assertEqual(self.get("example",4),[])
        self.assertEqual(forget(self.db,scope="project",kind="decision",key="计划"),2)
        self.assertEqual(self.get("example",1),[])

    def test_out_of_order_write_rejected(self):
        self.put("新内容",10)
        with self.assertRaises(ValueError):
            self.put("旧内容",5)
        self.assertEqual(self.get("计划",11)[0]["value"],"新内容")

    def test_review_requires_opt_in_and_rechecks_it(self):
        self.add("hint","interesting",5)
        self.assertEqual(self.decide(20),"quiet")
        self.watch(now=21)
        self.assertEqual(self.decide(22),"preview")
        self.add("confirmed","verified",23)
        self.watch("off",24)
        self.assertEqual(self.decide(25),"quiet")

    def test_review_respects_owner_completion(self):
        self.watch()
        self.add("confirmed","deal",5)
        self.put("done",8,scope="watch",key="release",kind="feedback")
        self.assertEqual(review(self.db,topic="release",now=10),
                         ("quiet","already-handled"))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0],0)

    def test_stage_progression_and_restart(self):
        self.watch()
        key=self.add("hint","Something may happen",10)
        self.assertEqual(self.decide(11),"defer")
        same=self.add("hint","SOMETHING may happen",12,source="mirror")
        self.assertEqual(key,same)
        self.assertEqual(self.decide(20),"preview")
        self.db.close()
        self.db=connect(self.path)
        self.assertEqual(self.decide(22),"quiet")
        self.add("hint","Same stage amplified",23)
        self.assertEqual(self.decide(34),"quiet")
        self.add("confirmed","Verified",35)
        self.assertEqual(self.decide(35),"preview")
        self.add("withdrawn","Corrected",36)
        self.assertEqual(self.decide(36),"preview")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0],3)

    def test_newer_expired_signal_does_not_resurface_old_one(self):
        self.watch()
        self.add("hint","possible",5)
        self.add("confirmed","done",15,expires=18)
        self.assertEqual(self.decide(20),"quiet")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0],0)

    def test_backup_restores_memory_and_outbox_together(self):
        self.watch()
        self.put("已完成备份演练",2)
        self.add("confirmed","done",5)
        self.assertEqual(self.decide(5),"preview")
        backup=sqlite3.connect(Path(self.tmp.name)/"restore.sqlite3")
        self.addCleanup(backup.close)
        self.db.backup(backup)
        self.assertEqual(backup.execute("PRAGMA quick_check").fetchone()[0],"ok")
        self.assertEqual(backup.execute("SELECT COUNT(*) FROM memory").fetchone()[0],2)
        self.assertEqual(backup.execute("SELECT COUNT(*) FROM outbox").fetchone()[0],1)

if __name__=="__main__":
    unittest.main()

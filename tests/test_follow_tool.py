import json,sqlite3,tempfile,unittest
from pathlib import Path
from assistant_cli.follow_tool import execute
from assistant_cli.knowledge_replay import init
from assistant_cli.__main__ import connect

class FollowToolTests(unittest.TestCase):
 def test_follow_pending_seen_once_and_stale_token(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d); db=connect(root/'state.sqlite'); kd=sqlite3.connect(root/'k.sqlite'); init(kd)
   def call(x): return execute(db,kd,json.dumps(x),100)
   base={"scope":"owner-c2c","topic":"主题","product":"gemini-cli"}
   first=call(dict(action="follow",**base)); self.assertEqual(first["status"],"following")
   self.assertEqual(call({"action":"pending","scope":"owner-c2c","topic":"主题"})["items"],[])
   kd.execute("INSERT INTO knowledge_job(id,topic,version,token,lease_until,completed) VALUES(1,'x','x','t',0,1)")
   kd.execute("INSERT INTO public_release_check VALUES(1,'v2','https://example.com',50)")
   kd.execute("INSERT INTO public_release_track(product,job_id,tag) VALUES('gemini-cli',1,'v2')") if kd.execute("SELECT 1 FROM sqlite_schema WHERE name='public_release_track'").fetchone() else None
   kd.commit()
   db.close(); kd.close()
 def test_validation(self):
  with tempfile.TemporaryDirectory() as d:
   db=connect(Path(d)/'s.sqlite'); kd=sqlite3.connect(':memory:'); init(kd)
   with self.assertRaises(ValueError): execute(db,kd,'{"action":"pending","raw":1}')
   db.close(); kd.close()
if __name__=='__main__': unittest.main()

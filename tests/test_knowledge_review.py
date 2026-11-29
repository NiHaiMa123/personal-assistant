import unittest
from assistant_cli.knowledge_review import plan_reviews

class ReviewPlannerTests(unittest.TestCase):
    now=4_000_000

    def ev(self, topic="fictional-game", version="1.0", signal="first_topic", age=1, **fields):
        return dict(topic=topic,version=version,signal=signal,observed=self.now-age,**fields)

    def test_priority_dedup_and_version(self):
        items=[self.ev(signal="missing_source"), self.ev(signal="source_conflict",age=10),
               self.ev(version="2.0",signal="official_update",age=9),
               self.ev(topic="fixture-another",signal="correction",age=40,raw="never output")]
        results=plan_reviews(reversed(items),{},now=self.now)
        self.assertEqual([r["signal"] for r in results],["correction","source_conflict","official_update"])
        self.assertEqual(results[-1]["version"],"2.0")
        self.assertNotIn("raw",results[0])
        self.assertEqual(results[0]["source_plan"],["official_first","community_evidence_if_needed"])

    def test_age_and_completed_check_boundaries(self):
        items=[self.ev(topic="old",age=30*86400+1),self.ev(topic="future",age=-1),
               self.ev(topic="checked",age=10),self.ev(topic="edge",age=30*86400)]
        self.assertEqual([x["topic"] for x in plan_reviews(items,
                         {("checked","1.0"):self.now-10},now=self.now)],["edge"])

    def test_bounded_batch_and_evicted_topic_can_return(self):
        items=(self.ev(topic=f"game-{i:03}",age=i) for i in range(100))
        from itertools import chain
        final=self.ev(topic="game-090",signal="correction",age=90)
        results=plan_reviews(chain(items,[final]),{},now=self.now,limit=2)
        self.assertEqual([r["topic"] for r in results],["game-090","game-000"])

    def test_reject_invalid(self):
        events=[None,{"topic":"fake"},self.ev(topic="   "),self.ev(version="1\t2"),
                self.ev(signal="draft")]
        self.assertEqual(plan_reviews(events,{},now=self.now),[])
        for n in (0,11,True,2.5):
            with self.assertRaises(ValueError):
                plan_reviews([],{},now=self.now,limit=n)

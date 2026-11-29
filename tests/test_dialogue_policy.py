import unittest
from assistant_cli.dialogue_policy import plan_turn

class DialoguePolicyTests(unittest.TestCase):
    def plan(self, **kwargs):
        return plan_turn(**({"intent":"unknown","explicit_search":False,
            "asks_no_search":False,"needs_current":False,"uncertain_fact":False,
            "sensitive":False} | kwargs))

    def test_explicit_no_search_and_conflict_win(self):
        self.assertFalse(self.plan(intent="research",asks_no_search=True,
                                   needs_current=True)["search"])
        result=self.plan(asks_no_search=True,explicit_search=True)
        self.assertEqual((result["search"],result["reason"]),(False,"conflicting_request"))

    def test_greetings_edits_creative_and_reflection_do_not_search(self):
        for intent in ("greeting","rewrite","creative","reflect","unknown"):
            self.assertFalse(self.plan(intent=intent)["search"])

    def test_explicit_research_and_uncertain_or_current_facts_search(self):
        for intent in ("factual","research","compare","troubleshoot"):
            self.assertTrue(self.plan(intent=intent)["search"])
        for flag in ("explicit_search","needs_current","uncertain_fact"):
            self.assertTrue(self.plan(**{flag: True})["search"])

    def test_only_public_keywords_even_for_ambiguous_sensitivity(self):
        for sensitive in (True,False):
            self.assertEqual(self.plan(intent="factual",sensitive=sensitive),
                             {"search":True,"reason":"factual_intent",
                              "query_mode":"public_keywords_only",
                              "memory_budget_bytes":1200,"style":"plain"})

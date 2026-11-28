from dataclasses import replace
import unittest

from assistant_cli.swe_gate import (
    Catalog, ModelEntry, MODEL_ID, FREE_UNTIL, CUTOFF_MARGIN, TURN_TIMEOUT,
    choose, may_infer,
)


class SWEGateTests(unittest.TestCase):
    def setUp(self):
        self.now = FREE_UNTIL - 3600
        self.entry = ModelEntry(MODEL_ID, "swe-2", "Free", False, None)
        self.catalog = Catalog(self.now, (self.entry,))
        self.records = ({"id": 2, "value": "synthetic new"}, {"id": 1, "value": "synthetic old"})
        self.calls = []

    def invoke(self, catalog, answer='{"evidence_id":2}'):
        def infer(**kwargs):
            self.calls.append(kwargs)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return choose(self.records, get_catalog=lambda: catalog, infer=infer,
                      now=lambda: self.now)

    def test_pinned_fresh_free_and_explicit_no_fast(self):
        self.assertEqual(self.invoke(self.catalog), {"route": MODEL_ID, "evidence_id": 2})
        call, = self.calls
        self.assertEqual((call["model_id"], call["fast"], call["timeout"]),
                         (MODEL_ID, False, TURN_TIMEOUT))

    def test_unavailable_ambiguous_paid_or_unrecognized_metadata_never_infers(self):
        for bad in (
            None, {}, Catalog(self.now, ()), Catalog(self.now, (self.entry, self.entry)),
            Catalog(self.now, ({"unrecognized": "schema"},)),
            Catalog(self.now, (replace(self.entry, model_id="swe"),)),
            Catalog(self.now, (replace(self.entry, model_id=MODEL_ID+"-lightning"),)),
            Catalog(self.now, (replace(self.entry, fast=True),)),
            Catalog(self.now, (replace(self.entry, fast=None),)),
            Catalog(self.now, (replace(self.entry, family="swe-2.1"),)),
            Catalog(self.now, (replace(self.entry, tier="High"),)),
            Catalog(self.now, (replace(self.entry, cost_text="$0.50 per 1M"),)),
        ):
            with self.subTest(bad=bad):
                self.assertEqual(self.invoke(bad)["route"], "local_rules")
        self.assertFalse(self.calls)

    def test_stale_future_and_non_finite_timestamp(self):
        for stamp in (self.now-31, self.now+1, float("nan"), float("inf"), None, True):
            with self.subTest(stamp=stamp):
                self.assertFalse(may_infer(Catalog(stamp, (self.entry,)), self.now))

    def test_boundary_disables_even_if_inventory_still_says_free(self):
        for at in (FREE_UNTIL-CUTOFF_MARGIN, FREE_UNTIL, FREE_UNTIL+1800):
            self.now = at
            self.assertEqual(self.invoke(Catalog(at, (self.entry,)))["route"], "local_rules")
        self.assertFalse(self.calls)

    def test_catalog_refresh_cannot_race_through_cutoff(self):
        timestamps = iter([FREE_UNTIL-CUTOFF_MARGIN-1, FREE_UNTIL-CUTOFF_MARGIN])
        result = choose(self.records, get_catalog=lambda: Catalog(
            FREE_UNTIL-CUTOFF_MARGIN-1, (self.entry,)), infer=lambda **_: self.fail(),
            now=lambda: next(timestamps))
        self.assertEqual(result["route"], "local_rules")

    def test_output_constraints_and_transport_failure(self):
        for answer in (
            "not json", '{"evidence_id":1,"evidence_id":2}', '{"evidence_id":7}',
            '{"evidence_id":2,"extra":"words"}', '{"evidence_id":true}', "{}",
            TimeoutError(), OSError(),
        ):
            self.assertEqual(self.invoke(self.catalog,answer), {"route": "local_rules", "evidence_id":2})
        self.assertEqual(len(self.calls), 8)

    def test_no_evidence_skips_inventory_and_inference(self):
        result = choose([], get_catalog=self.fail, infer=lambda **_: self.fail())
        self.assertEqual(result, {"route": "no_evidence", "evidence_id": None})

from contextlib import contextmanager
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from assistant_cli.devin_canary import SyntheticCLI, catalog_json
from assistant_cli.swe_gate import FREE_UNTIL, MODEL_ID, may_infer


@unittest.skipUnless(os.name == 'posix', 'CLI service runs on POSIX')
class DevinCanaryTests(unittest.TestCase):
    def setUp(self):
        self.now = FREE_UNTIL-3600
        self.commands=[]
        self.version="devin 3000.15.14"
        self.stdout='{"evidence_id":17}'
        self.row={"model_uid":MODEL_ID,"cost_tier":"Free","cost_summary":None}

    def evaluate(self):
        @contextmanager
        def launch():
            def invoke(argv, timeout):
                self.commands.append((argv,timeout))
                if argv==["--version"]:
                    return self.version
                if argv[:2]==["models","list"]:
                    return json.dumps({"families":[{"family_uid":"swe-2","variants":[self.row]}]})
                return self.stdout
            yield invoke, Path("/tmp/synthetic-config.json")
        probe=SyntheticCLI("/tmp/fake-devin",clock=lambda:self.now)
        with patch("os.geteuid",return_value=999), patch.object(probe,"launch",launch):
            return probe.evaluate()

    def test_signed_in_route_is_exact_and_uses_one_synthetic_turn(self):
        self.assertEqual(self.evaluate()["status"],"passed")
        self.assertEqual(len(self.commands),3)
        args,timeout = self.commands[-1]
        self.assertEqual(args[:2],["--model",MODEL_ID])
        self.assertNotIn("--cloud",args)
        self.assertIn("--print",args)
        self.assertLess(timeout,60)
        self.assertNotIn('{"evidence_id":17}',args[-1])

    def test_declines_paid_or_no_longer_free_and_never_calls_other_variant(self):
        self.row.update(cost_tier="High",cost_summary="$1")
        self.assertEqual(self.evaluate()["status"],"local_only")
        self.assertEqual(len(self.commands),2)

    def test_cutoff_has_no_account_or_inference_calls(self):
        self.now=FREE_UNTIL
        self.assertEqual(self.evaluate()["status"],"local_only")
        self.assertEqual(self.commands,[])

    def test_wrong_answer_is_not_called_a_pass_even_if_valid_id(self):
        self.stdout='{"evidence_id":29}'
        self.assertEqual(self.evaluate()["status"],"failed")

    def test_changed_model_schema_and_version_stop_before_inference(self):
        self.version="devin 3000.15.15"
        self.assertEqual(self.evaluate()["status"],"local_only")
        self.assertEqual(len(self.commands),1)
        with self.assertRaises(ValueError):
            catalog_json('{"models":[],"models":[]}', self.now)
        self.assertFalse(may_infer(catalog_json('{"families":[{"family_uid":"swe-2","variants":[{"model_uid":"swe-2-high","cost_tier":"Free","fast_mode":true}]}]}',
                                             self.now),self.now))

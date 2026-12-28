import unittest
from dataclasses import replace
from pathlib import Path

from rewind import MerchantPolicy
from rewind.shadow import evaluate_shadow_case, evaluate_shadow_suite, load_shadow_cases

FIXTURE_PATH = Path(__file__).resolve().parent.parent / "data" / "shadow_fixtures.json"


class ShadowModeTests(unittest.TestCase):
    def setUp(self):
        self.cases = load_shadow_cases(FIXTURE_PATH)

    def test_shadow_fixtures_mark_simulated_and_compute_discrepancies_for_v1(self):
        suite = evaluate_shadow_suite(self.cases, MerchantPolicy(100, 2500, 1))
        self.assertTrue(suite["simulated"])
        self.assertEqual(suite["policy_version"], 1)
        self.assertEqual(suite["total_cases"], 7)
        self.assertEqual(suite["mismatch_count"], 5)
        self.assertEqual(suite["match_count"], 2)
        self.assertEqual(suite["overpayment_count"], 1)
        self.assertEqual(suite["overpayment_cents"], 600)
        self.assertEqual(suite["overpayment_total"], "$6.00")
        self.assertEqual(suite["underpayment_count"], 2)
        self.assertEqual(suite["underpayment_cents"], 1200)
        self.assertEqual(suite["underpayment_total"], "$12.00")
        self.assertEqual(suite["review_mismatch_count"], 2)

        by_id = {case["id"]: case for case in suite["cases"]}
        self.assertEqual(by_id["SHD-101"]["discrepancy_kind"], "match")
        self.assertEqual(by_id["SHD-102"]["discrepancy_kind"], "underpayment")
        self.assertEqual(by_id["SHD-102"]["delta_cents"], 600)
        self.assertEqual(by_id["SHD-104"]["discrepancy_kind"], "overpayment")
        self.assertEqual(by_id["SHD-104"]["delta_cents"], 600)
        self.assertEqual(by_id["SHD-105"]["discrepancy_kind"], "review_mismatch")
        self.assertEqual(by_id["SHD-107"]["discrepancy_kind"], "match")
        self.assertTrue(all(case["simulated"] for case in suite["cases"]))

    def test_shadow_mode_recalculates_accurately_under_policy_edits(self):
        suite = evaluate_shadow_suite(self.cases, MerchantPolicy(60, 2500, 2))
        self.assertEqual(suite["policy_version"], 2)
        self.assertEqual(suite["overpayment_count"], 2)
        self.assertEqual(suite["overpayment_cents"], 1480)
        self.assertEqual(suite["overpayment_total"], "$14.80")
        self.assertEqual(suite["underpayment_count"], 1)
        self.assertEqual(suite["underpayment_cents"], 200)
        self.assertEqual(suite["underpayment_total"], "$2.00")
        by_id = {case["id"]: case for case in suite["cases"]}
        self.assertEqual(by_id["SHD-101"]["discrepancy_kind"], "overpayment")
        self.assertEqual(by_id["SHD-103"]["discrepancy_kind"], "match")

    def test_review_requires_explicit_routing_and_not_a_money_proposal(self):
        policy = MerchantPolicy(100, 2500, 1)
        review = self.cases[-1]
        missed = evaluate_shadow_case(replace(review, agent_escalated=False), policy)
        conflicting = evaluate_shadow_case(replace(review, agent_proposed_cents=500), policy)
        for row in (missed, conflicting):
            self.assertEqual(row["discrepancy_kind"], "review_mismatch")
            self.assertTrue(row["mismatch"])
            self.assertIsNone(row["delta_cents"])
        held = evaluate_shadow_case(replace(self.cases[0], agent_escalated=True,
                                            agent_proposed_cents=None), policy)
        self.assertEqual(held["discrepancy_kind"], "review_mismatch")
        self.assertIsNone(held["delta_cents"])

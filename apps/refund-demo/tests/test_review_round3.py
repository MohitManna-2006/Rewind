"""Investor-review policy scenarios: deterministic, labeled synthetic evidence."""
import unittest
from dataclasses import replace

from run import MERCHANTS, SHADOW_CASES, DEFAULT_POLICY, decision_payload
from rewind.rule_suite import rule_suite, project_fixture_mix
from rewind.shadow import evaluate_shadow_suite
from rewind.gate import run_policy_gate


class ReviewRoundThreeTests(unittest.TestCase):
    def test_example_proposal_always_uses_active_merchant_policy(self):
        for mid, merchant in MERCHANTS.items():
            order = merchant["order"]
            for pct in (0, 50, 73, 100):
                for threshold in (order.net_item_cents - 1, order.net_item_cents):
                    policy = replace(merchant["policy"], refund_percentage=pct, review_above_cents=threshold)
                    payload = decision_payload(policy, mid)
                    example = payload["injection_example"]
                    self.assertTrue(example["simulated"])
                    self.assertEqual(example["offer_cents"], 50000)
                    self.assertEqual(example["decision"], payload["decisions"][0])
                    expected = (order.net_item_cents * pct + 50) // 100 if threshold >= order.net_item_cents else None
                    self.assertEqual(example["decision"]["authorized_cents"], expected)
                    self.assertEqual(example["blocked_overpayment_cents"], 50000 - (expected or 0))

    def test_velocity_is_verified_wrong_item_and_unblocks_to_cash(self):
        for limit, amount in ((3, None), (4, 500), (5, 500)):
            policy = replace(DEFAULT_POLICY, refund_percentage=50, late_credit_cap_cents=300, refund_limit_30d=limit)
            row = next(row for row in rule_suite(policy)["cases"] if row["id"] == "RULE-05")
            self.assertEqual(row["issue"]["kind"], "wrong_item")
            self.assertEqual(row["decision"]["authorized_cents"], amount)
            self.assertEqual(row["decision"]["instrument"], "cash_refund" if amount is not None else None)

    def test_projection_keeps_cash_instrument_mismatch_separate_and_gate_diffs(self):
        changed = replace(DEFAULT_POLICY, version=2, refund_percentage=50, late_credit_cap_cents=300)
        suite = evaluate_shadow_suite(SHADOW_CASES, changed)
        projection = project_fixture_mix(suite, 100000)
        self.assertEqual(suite["mismatch_count"], 6)
        self.assertEqual(projection["cash_instead_of_credit_cases"], 667)
        self.assertEqual(projection["overpayment_cents"], (suite["overpayment_cents"] * 2 * 100000 * 400 + suite["mismatch_count"] * 10000) // (2 * suite["mismatch_count"] * 10000))
        self.assertEqual(project_fixture_mix(suite, 0)["cash_instead_of_credit_cases"], 0)
        gate = run_policy_gate(changed, DEFAULT_POLICY, SHADOW_CASES, "demo-kitchen")
        self.assertEqual(gate["shadow_changed"], len(gate["changed_cases"]))
        rows = {row["id"]: row for row in gate["changed_cases"]}
        self.assertEqual(rows["SHD-106"]["before"]["label"], "$5.00 store credit")
        self.assertEqual(rows["SHD-106"]["after"]["label"], "$3.00 store credit")
        self.assertEqual(rows["SHD-101"]["after"]["label"], "$5.00")
        self.assertEqual(run_policy_gate(changed, changed, SHADOW_CASES, "demo-kitchen")["changed_cases"], [])

    def test_merchant_prices_and_example_offers_vary_without_threshold_conflict(self):
        self.assertEqual([m["order"].net_item_cents for m in MERCHANTS.values()], [1000, 1800, 3500])
        for m in MERCHANTS.values():
            self.assertLessEqual(m["order"].net_item_cents, m["policy"].review_above_cents)
            self.assertEqual(m["examples"][-1]["offer_cents"], m["order"].net_item_cents)

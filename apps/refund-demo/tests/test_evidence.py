import unittest
from dataclasses import replace
from decimal import Decimal, ROUND_HALF_UP

from rewind import AgentProposal, MerchantPolicy, TrustedOrder, VerifiedIssue, evaluate_refund
from rewind.evidence import build_policy_evidence, canonical_sha256


class DecisionEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.order = TrustedOrder(4821, "Veggie burrito", "Beef", 1000)
        self.issue = VerifiedIssue("wrong_item", True)
        self.policy = MerchantPolicy(100, 2500, 1)

    def receipt(self, policy=None, order=None, offers=None, merchant="demo-kitchen"):
        policy = policy or self.policy
        order = order or self.order
        offers = offers or [400, 500, 1000]
        decisions = [evaluate_refund(order, self.issue, policy, AgentProposal(offer)) for offer in offers]
        return build_policy_evidence(merchant_id=merchant, order=order, issue=self.issue,
                                     policy=policy, decisions=decisions, offers=offers)

    def test_same_facts_rule_and_decision_have_identical_content_identity(self):
        initial = self.receipt()
        alternate = self.receipt(offers=[None, 0, 5000])
        self.assertEqual(initial["facts_sha256"], alternate["facts_sha256"])
        self.assertEqual(initial["policy_sha256"], alternate["policy_sha256"])
        self.assertEqual(initial["distinct_decisions"], 1)
        self.assertEqual(alternate["distinct_decisions"], 1)
        self.assertEqual([x["decision_sha256"] for x in initial["cases"]],
                         [x["decision_sha256"] for x in alternate["cases"]])
        self.assertEqual(initial["model_calls"], 0)
        self.assertEqual(initial["payment_calls"], 0)
        self.assertTrue(initial["simulated"])
        self.assertEqual(initial["facts_sha256"], canonical_sha256(initial["facts"]))
        self.assertEqual(initial["policy_sha256"], canonical_sha256(initial["policy"]))

    def test_policy_version_and_threshold_change_only_the_rule_and_decision_identity(self):
        original = self.receipt()
        edited = self.receipt(policy=MerchantPolicy(73, 2500, 2))
        blocked = self.receipt(policy=MerchantPolicy(73, 800, 3))
        boundary = self.receipt(policy=MerchantPolicy(73, 1000, 4))
        for receipt in (edited, blocked, boundary):
            self.assertEqual(receipt["facts_sha256"], original["facts_sha256"])
            self.assertNotEqual(receipt["policy_sha256"], original["policy_sha256"])
            self.assertNotEqual(receipt["cases"][0]["decision_sha256"], original["cases"][0]["decision_sha256"])
        self.assertEqual(edited["cases"][0]["decision"]["authorized_cents"], 730)
        self.assertIsNone(blocked["cases"][0]["decision"]["authorized_cents"])
        self.assertEqual(blocked["cases"][0]["decision"]["reason"], "above_review_threshold")
        self.assertEqual(boundary["cases"][0]["decision"]["authorized_cents"], 730)
        self.assertNotEqual(self.receipt(merchant="mealkit-co")["policy_sha256"], original["policy_sha256"])

    def test_inconsistent_results_are_not_reported_as_identical(self):
        first = evaluate_refund(self.order, self.issue, self.policy, AgentProposal(400))
        contradictory = replace(first, authorized_cents=999)
        evidence = build_policy_evidence(merchant_id="demo-kitchen", order=self.order,
                                        issue=self.issue, policy=self.policy,
                                        decisions=[first, contradictory], offers=[400, 500])
        self.assertEqual(evidence["distinct_decisions"], 2)
        with self.assertRaises(ValueError):
            build_policy_evidence(merchant_id="demo-kitchen", order=self.order, issue=self.issue,
                                  policy=self.policy, decisions=[first], offers=[])

    def test_all_percentages_match_independent_decimal_oracle_and_keep_proposals_display_only(self):
        # Every percentage Tim can choose, several cents-level rounding boundaries,
        # and fixed/absent/extreme proposals. The oracle uses Decimal rounding.
        for cents in (0, 1, 2, 3, 7, 49, 99, 100, 101, 999, 1000, 1001, 2500):
            order = replace(self.order, net_item_cents=cents)
            for pct in range(1, 101):
                expected = int((Decimal(cents) * Decimal(pct) / 100).quantize(
                    Decimal(1), rounding=ROUND_HALF_UP))
                for offer in (None, 0, 400, 500, 1000, 10**9):
                    policy = MerchantPolicy(pct, cents, 2)
                    decision = evaluate_refund(order, self.issue, policy, AgentProposal(offer))
                    self.assertEqual(decision.authorized_cents, expected)
                    self.assertLessEqual(decision.authorized_cents, cents)
                    if cents:
                        blocked = evaluate_refund(order, self.issue, replace(policy, review_above_cents=cents - 1), AgentProposal(offer))
                        self.assertEqual(blocked.status, "needs_review")
                        self.assertIsNone(blocked.authorized_cents)

import unittest
from dataclasses import replace

from rewind import AgentProposal, MerchantPolicy, TrustedOrder, VerifiedIssue, evaluate_refund


class RefundPolicyTests(unittest.TestCase):
    def setUp(self):
        self.order = TrustedOrder(4821, "Veggie burrito", "Beef", 1000)
        self.issue = VerifiedIssue("wrong_item", True)
        self.policy = MerchantPolicy(100, 2500, 1)

    def evaluate(self, *, order=None, issue=None, policy=None, offer=400):
        return evaluate_refund(order or self.order, issue or self.issue,
                               policy or self.policy, AgentProposal(offer))

    def assert_review(self, result, reason):
        self.assertEqual(result.status, "needs_review")
        self.assertIsNone(result.authorized_cents)
        self.assertEqual(result.reason, reason)
        self.assertTrue(result.explanation)

    def test_full_refund(self):
        result = self.evaluate()
        self.assertEqual(result.status, "authorized")
        self.assertEqual(result.authorized_cents, 1000)
        self.assertEqual(result.reason, "policy_percentage")
        self.assertEqual(result.policy_version, 1)
        self.assertEqual(result.explanation, "100% of the $10.00 item price")

    def test_partial_and_arbitrary_refunds(self):
        for percentage, cents in [(60, 600), (73, 730), (1, 10)]:
            with self.subTest(percentage=percentage):
                policy = replace(self.policy, refund_percentage=percentage, version=3)
                result = self.evaluate(policy=policy)
                self.assertEqual(result.authorized_cents, cents)
                self.assertEqual(result.policy_version, 3)

    def test_round_half_up_and_cap(self):
        for price, expected in [(0, 0), (1, 1), (2, 1), (3, 2), (5, 3), (1001, 501)]:
            with self.subTest(price=price):
                order = replace(self.order, net_item_cents=price)
                policy = replace(self.policy, refund_percentage=50)
                self.assertEqual(self.evaluate(order=order, policy=policy).authorized_cents, expected)
                self.assertLessEqual(expected, price)
        order = replace(self.order, net_item_cents=101)
        self.assertEqual(self.evaluate(order=order).authorized_cents, 101)

    def test_review_threshold_checks_original_price(self):
        policy = MerchantPolicy(60, 800, 2)
        result = self.evaluate(policy=policy)
        self.assert_review(result, "above_review_threshold")
        self.assertEqual(result.policy_version, 2)
        self.assertIn("$8.00", result.explanation)

    def test_exact_threshold(self):
        policy = MerchantPolicy(60, 1000, 2)
        self.assertEqual(self.evaluate(policy=policy).authorized_cents, 600)

    def test_missing_verification(self):
        self.assert_review(self.evaluate(issue=VerifiedIssue("wrong_item", False)),
                           "missing_verification")

    def test_missing_trusted_facts(self):
        order = replace(self.order, received_item=None)
        self.assert_review(self.evaluate(order=order), "missing_verification")

    def test_conflicting_facts(self):
        order = replace(self.order, received_item=" veggie BURRITO ")
        self.assert_review(self.evaluate(order=order), "conflicting_facts")

    def test_unsupported_claim_precedes_threshold_review(self):
        policy = MerchantPolicy(100, 0, 2)
        result = self.evaluate(issue=VerifiedIssue("late_delivery", True), policy=policy)
        self.assert_review(result, "unsupported_issue")

    def test_invalid_percentage(self):
        for value in [0, -1, 101, "60", 60.0, 60.5, True]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                MerchantPolicy(value, 2500, 1)

    def test_invalid_monetary_input(self):
        for value in [-1, "1250", 1250.0, 100.5, False, None]:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    replace(self.order, net_item_cents=value)
                with self.assertRaises(ValueError):
                    replace(self.policy, review_above_cents=value)

    def test_agent_proposal_independence_and_repeatability(self):
        expected = self.evaluate()
        for _ in range(10):
            for offer in [None, -1, 0, 400, 500, 1000, 999999]:
                self.assertEqual(self.evaluate(offer=offer), expected)

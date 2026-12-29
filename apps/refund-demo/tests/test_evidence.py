import unittest
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal, ROUND_HALF_UP

from rewind import AgentProposal, MerchantPolicy, TrustedOrder, VerifiedIssue, evaluate_refund
from rewind.evidence import (LEGACY_SCHEMA, build_policy_evidence, build_policy_transition, canonical_sha256,
                             replay_policy_evidence, verify_policy_evidence, verify_policy_transition)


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

    def test_legacy_receipt_replays_without_changing_current_entitlement(self):
        order = replace(self.order, prior_refunds_cents=400)
        policy = MerchantPolicy(60, 2500, 1)
        proposal = AgentProposal(1000)
        current = evaluate_refund(order, self.issue, policy, proposal)
        self.assertEqual(current.authorized_cents, 200)
        old = replace(current, authorized_cents=600, explanation="60% of the $10.00 item price")
        args = dict(merchant_id="demo-kitchen", order=order, issue=self.issue, policy=policy, offers=[1000])
        self.assertTrue(verify_policy_evidence(build_policy_evidence(**args, decisions=[old], schema=LEGACY_SCHEMA)))
        self.assertFalse(verify_policy_evidence(build_policy_evidence(**args, decisions=[old])))
        self.assertTrue(verify_policy_evidence(build_policy_evidence(**args, decisions=[current])))

    def test_transition_is_exact_replay_of_both_policy_versions(self):
        old = self.receipt()
        new = self.receipt(policy=MerchantPolicy(73, 2500, 2))
        transition = build_policy_transition(old, new)
        self.assertEqual(transition["before"], old)
        self.assertEqual(transition["after"], new)
        self.assertEqual(transition["changed_outcomes"], 3)
        self.assertTrue(transition["facts_unchanged"])
        self.assertTrue(transition["offers_unchanged"])
        self.assertEqual(transition["model_calls"], 0)
        self.assertEqual(transition["payment_calls"], 0)
        for row in transition["cases"]:
            self.assertEqual(row["before"]["authorized_cents"], 1000)
            self.assertEqual(row["after"]["authorized_cents"], 730)
        checksum = transition.pop("transition_sha256")
        self.assertEqual(checksum, canonical_sha256(transition))

    def test_transition_distinguishes_rule_edits_from_financial_changes(self):
        original = self.receipt(policy=MerchantPolicy(73, 2500, 2))
        equivalent = self.receipt(policy=MerchantPolicy(73, 1000, 3))
        held = self.receipt(policy=MerchantPolicy(73, 999, 4))
        self.assertEqual(build_policy_transition(original, equivalent)["changed_outcomes"], 0)
        blocked = build_policy_transition(equivalent, held)
        self.assertEqual(blocked["changed_outcomes"], 3)
        self.assertTrue(all(row["after"] == {"status": "needs_review", "authorized_cents": None}
                            for row in blocked["cases"]))

    def test_transition_rejects_cross_merchant_and_nonmatching_case_inputs(self):
        old = self.receipt()
        for incompatible in (
            self.receipt(policy=MerchantPolicy(73, 2500, 2), merchant="mealkit-co"),
            self.receipt(policy=MerchantPolicy(73, 2500, 3)),
            self.receipt(policy=MerchantPolicy(73, 2500, 2), order=replace(self.order, net_item_cents=1001)),
            self.receipt(policy=MerchantPolicy(73, 2500, 2), offers=[400, 500, 999]),
            self.receipt(policy=MerchantPolicy(73, 2500, 2), offers=[400, 500]),
        ):
            with self.assertRaises(ValueError):
                build_policy_transition(old, incompatible)

    def test_detached_receipt_replays_and_altered_money_is_rejected_even_if_rehashed(self):
        old = self.receipt()
        new = self.receipt(policy=MerchantPolicy(73, 2500, 2))
        transition = build_policy_transition(old, new)
        self.assertEqual(replay_policy_evidence(new), new)
        self.assertTrue(verify_policy_evidence(new))
        self.assertTrue(verify_policy_transition(transition))
        changed = deepcopy(new)
        for case in changed["cases"]:
            case["decision"]["authorized_cents"] = 731
            case["decision_sha256"] = canonical_sha256({
                "schema": changed["schema"], "facts_sha256": changed["facts_sha256"],
                "policy_sha256": changed["policy_sha256"], "decision": case["decision"],
            })
        self.assertFalse(verify_policy_evidence(changed))
        altered = build_policy_transition(old, changed)
        self.assertFalse(verify_policy_transition(altered))
        altered_summary = deepcopy(transition)
        altered_summary["changed_outcomes"] = 0
        altered_summary["transition_sha256"] = canonical_sha256({
            key: value for key, value in altered_summary.items() if key != "transition_sha256"
        })
        self.assertFalse(verify_policy_transition(altered_summary))
        self.assertFalse(verify_policy_evidence({"schema": "wrong"}))
        self.assertFalse(verify_policy_transition(None))

    def test_all_merchant_percentages_and_threshold_boundaries_replay(self):
        from run import MERCHANTS, decision_payload, evaluate_request
        for merchant, meta in MERCHANTS.items():
            before = decision_payload(meta["policy"], merchant)
            price = meta["order"].net_item_cents
            for percentage in range(1, 101):
                for threshold in ("0", "8", str(Decimal(price-1)/100), str(Decimal(price)/100), str(Decimal(price+1)/100), "25", "50"):
                    status, result = evaluate_request({
                        "merchant_id": merchant,
                        "active": before["policy"],
                        "draft": {"refund_percentage": str(percentage), "review_above": threshold},
                    }, None)
                    self.assertEqual(status, 200)
                    expected = int((Decimal(price) * Decimal(percentage) / 100).quantize(
                        Decimal("1"), rounding=ROUND_HALF_UP)) if Decimal(threshold) * 100 >= price else None
                    self.assertEqual([row["authorized_cents"] for row in result["decisions"]], [expected] * 3)
                    self.assertTrue(verify_policy_evidence(result["evidence"]))
                    self.assertEqual(result["evidence"]["policy"]["merchant_id"], merchant)
                    if result["changed"]:
                        self.assertTrue(verify_policy_transition(result["transition"]))
                        self.assertEqual(result["transition"]["before"], before["evidence"])
                        self.assertEqual(result["transition"]["after"], result["evidence"])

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

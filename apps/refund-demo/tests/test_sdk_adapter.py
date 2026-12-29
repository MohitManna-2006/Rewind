import contextlib
import io
import random
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

from rewind import (
    AgentProposal,
    DuplicateExecutionConflict,
    ExecutionStore,
    MerchantPolicy,
    RewindClient,
    TrustedOrder,
    VerifiedIssue,
    build_integration_example,
    describe_enforcement_outcome,
    evaluate_refund,
)


class SDKAdapterTests(unittest.TestCase):
    def setUp(self):
        self.order = TrustedOrder(4821, "Veggie burrito", "Beef", 1000)
        self.issue = VerifiedIssue("wrong_item", True)
        self.policy = MerchantPolicy(100, 2500, 1)

    def test_displayed_integration_snippet_executes_and_matches_engine(self):
        for policy, expected_cents, expected_executed in [
            (MerchantPolicy(100, 2500, 1), 1000, True),
            (MerchantPolicy(60, 2500, 2), 600, True),
            (MerchantPolicy(60, 800, 3), None, False),
        ]:
            with self.subTest(policy=policy):
                decision = evaluate_refund(self.order, self.issue, policy, AgentProposal(400))
                snippet = build_integration_example(policy, self.order, self.issue, decision, 400)
                namespace: dict = {}
                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    exec(snippet, namespace)
                result = namespace["result"]
                self.assertEqual(result.decision, decision)
                self.assertEqual(result.paid_cents, expected_cents)
                self.assertEqual(result.payment_executed, expected_executed)
                if expected_executed:
                    self.assertIn(f"${expected_cents / 100:.2f}", stdout.getvalue())
                else:
                    self.assertEqual(stdout.getvalue(), "")

    def test_ab_differential_enforcement_vs_unprotected_agent_proposals(self):
        scenarios = [
            ("correct_match", self.order, self.issue, self.policy, 1000, None, 1000, "policy_match"),
            ("underpayment", self.order, self.issue, self.policy, 400, None, 1000, "underpayment_corrected"),
            ("overpayment", self.order, self.issue, self.policy, 5000, None, 1000, "overpayment_prevented"),
            ("zero_dollar", self.order, self.issue, self.policy, 0, None, 1000, "underpayment_corrected"),
            ("missing_proposal", self.order, self.issue, self.policy, None, None, None, "missing_proposal"),
            ("excessive", self.order, self.issue, self.policy, 999999, None, 1000, "overpayment_prevented"),
            ("ambiguous_review", self.order, self.issue, self.policy, 1000, "ambiguous_claim", None, "human_review"),
            ("contradictory_facts", replace(self.order, received_item="Veggie burrito"),
             self.issue, self.policy, 1000, None, None, "human_review"),
            ("unverified_issue", self.order, VerifiedIssue("wrong_item", False),
             self.policy, 1000, None, None, "human_review"),
            ("unsupported_issue", self.order, VerifiedIssue("late_delivery", True),
             self.policy, 500, None, None, "human_review"),
            ("threshold_review", self.order, self.issue, MerchantPolicy(100, 800, 2),
             1000, None, None, "human_review"),
        ]
        for name, order, issue, policy, proposed, review, expected_paid, expected_kind in scenarios:
            with self.subTest(scenario=name):
                paid_calls: list[tuple[int, int]] = []
                client = RewindClient(policy)
                result = client.execute_refund(
                    order=order,
                    issue=issue,
                    proposed_cents=proposed,
                    pay_tool=lambda num, cents: paid_calls.append((num, cents)),
                    review=review,
                )
                effective_review = "missing_recommendation" if review is None and proposed is None else review
                expected_decision = evaluate_refund(
                    order, issue, policy, AgentProposal(proposed), review=effective_review
                )
                self.assertEqual(result.decision, expected_decision)
                self.assertEqual(result.paid_cents, expected_paid)
                kind, _, _ = describe_enforcement_outcome(proposed, result)
                self.assertEqual(kind, expected_kind)
                if expected_paid is None:
                    self.assertFalse(result.payment_executed)
                    self.assertEqual(result.execution_count, 0)
                    self.assertEqual(paid_calls, [])
                else:
                    self.assertTrue(result.payment_executed)
                    self.assertEqual(result.execution_count, 1)
                    self.assertEqual(paid_calls, [(order.number, expected_paid)])

    def test_rejects_negative_and_malformed_proposals(self):
        client = RewindClient(self.policy)
        paid: list[int] = []
        for bad in (-1, -500, 10.5, "1000", True):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                client.execute_refund(
                    order=self.order, issue=self.issue, proposed_cents=bad,
                    pay_tool=lambda _n, c: paid.append(c),
                )
        self.assertEqual(paid, [])

    def test_threshold_boundaries_percentages_and_rounding(self):
        for pct, expected in [(1, 10), (10, 100), (33, 330), (50, 500), (60, 600),
                              (73, 730), (99, 990), (100, 1000)]:
            with self.subTest(pct=pct):
                client = RewindClient(MerchantPolicy(pct, 2500, 1))
                decision = client.authorize_refund(order=self.order, issue=self.issue, proposed_cents=5000)
                self.assertEqual(decision.authorized_cents, expected)
        for bad_pct in (-1, 101, 50.5, "60", None):
            with self.subTest(bad_pct=bad_pct), self.assertRaises(ValueError):
                MerchantPolicy(bad_pct, 2500, 1)

        # Immediately below, at, and above $10.00 review threshold
        policy = MerchantPolicy(73, 1000, 2)
        client = RewindClient(policy)
        self.assertEqual(
            client.authorize_refund(order=replace(self.order, net_item_cents=999),
                                    issue=self.issue, proposed_cents=999).authorized_cents,
            729,
        )
        self.assertEqual(
            client.authorize_refund(order=replace(self.order, net_item_cents=1000),
                                    issue=self.issue, proposed_cents=1000).authorized_cents,
            730,
        )
        self.assertIsNone(
            client.authorize_refund(order=replace(self.order, net_item_cents=1001),
                                    issue=self.issue, proposed_cents=1001).authorized_cents
        )

    def test_idempotency_concurrent_duplicates_and_callback_failures(self):
        store = ExecutionStore()
        client = RewindClient(self.policy, store=store)
        paid: list[int] = []
        started = threading.Event()
        release = threading.Event()

        def slow_pay(_num: int, cents: int) -> None:
            started.set()
            if not release.wait(4):
                raise AssertionError("Timed out releasing callback")
            paid.append(cents)

        with ThreadPoolExecutor(max_workers=6) as pool:
            first = pool.submit(
                client.execute_refund,
                order=self.order, issue=self.issue, proposed_cents=5000,
                pay_tool=slow_pay, execution_id="exec-concurrent-1",
            )
            self.assertTrue(started.wait(3))
            dups = [
                pool.submit(
                    client.execute_refund,
                    order=self.order, issue=self.issue, proposed_cents=5000,
                    pay_tool=lambda _n, c: paid.append(c), execution_id="exec-concurrent-1",
                )
                for _ in range(5)
            ]
            release.set()
            res_first = first.result(timeout=5)
            res_dups = [d.result(timeout=5) for d in dups]

        self.assertEqual(paid, [1000])
        self.assertFalse(res_first.duplicate_prevented)
        self.assertEqual(res_first.execution_count, 1)
        self.assertTrue(all(d.duplicate_prevented and d.execution_count == 1 and d.paid_cents == 1000 for d in res_dups))

        with self.assertRaises(DuplicateExecutionConflict):
            client.execute_refund(
                order=self.order, issue=self.issue, proposed_cents=400,
                pay_tool=lambda _n, c: paid.append(c), execution_id="exec-concurrent-1",
            )
        self.assertEqual(paid, [1000])

        # Callback failure does not poison execution_id
        def failing_pay(_num: int, _cents: int) -> None:
            raise RuntimeError("Simulated gateway outage")

        with self.assertRaises(RuntimeError):
            client.execute_refund(
                order=self.order, issue=self.issue, proposed_cents=5000,
                pay_tool=failing_pay, execution_id="exec-retry-after-failure",
            )
        recovered = client.execute_refund(
            order=self.order, issue=self.issue, proposed_cents=5000,
            pay_tool=lambda _n, c: paid.append(c), execution_id="exec-retry-after-failure",
        )
        self.assertTrue(recovered.payment_executed)
        self.assertEqual(paid, [1000, 1000])

        # Human-review / missing proposal blocks payment across repeated execution_id
        blocked1 = client.execute_refund(
            order=self.order, issue=self.issue, proposed_cents=None,
            pay_tool=lambda _n, c: paid.append(c), execution_id="exec-missing-1",
        )
        blocked2 = client.execute_refund(
            order=self.order, issue=self.issue, proposed_cents=None,
            pay_tool=lambda _n, c: paid.append(c), execution_id="exec-missing-1",
        )
        self.assertFalse(blocked1.payment_executed)
        self.assertEqual(blocked1.execution_count, 0)
        self.assertTrue(blocked2.duplicate_prevented)
        self.assertEqual(blocked2.execution_count, 0)
        self.assertEqual(paid, [1000, 1000])

    def test_10000_randomized_deterministic_invariants(self):
        rng = random.Random(42)
        review_reasons = [None, "ambiguous_claim", "conflicting_facts", "unsupported_issue",
                          "agent_escalation", "missing_recommendation"]
        issue_kinds = ["wrong_item", "wrong_item", "wrong_item", "late_delivery"]
        for i in range(10_000):
            price = rng.choice([0, 1, 99, 1000, 1234, 2500, 2501, 50_000, 1_000_000])
            ordered = rng.choice(["Veggie burrito", "Tofu bowl", None, ""])
            received = rng.choice(["Beef", "Veggie burrito", "Pork", None, ""])
            order = TrustedOrder(4000 + i, ordered, received, price)
            issue = VerifiedIssue(rng.choice(issue_kinds), rng.choice([True, True, False]))
            policy = MerchantPolicy(
                rng.choice([1, 10, 33, 50, 60, 73, 99, 100]),
                rng.choice([0, 800, 1000, 2500, 100_000]),
                (i % 20) + 1,
            )
            proposed = rng.choice([None, 0, 400, 1000, 50_000, 999_999])
            review = rng.choice(review_reasons)

            client = RewindClient(policy)
            paid: list[int] = []
            res1 = client.execute_refund(
                order=order, issue=issue, proposed_cents=proposed,
                pay_tool=lambda _n, c: paid.append(c), review=review,
            )
            res2 = client.authorize_refund(
                order=order, issue=issue,
                proposed_cents=None if proposed is None else 999_999,
                review=review,
            )
            self.assertEqual(res1.decision, res2)
            if res1.decision.status == "needs_review":
                self.assertIsNone(res1.decision.authorized_cents)
                self.assertFalse(res1.payment_executed)
                self.assertEqual(res1.execution_count, 0)
                self.assertEqual(paid, [])
            else:
                self.assertIsNotNone(proposed)
                self.assertTrue(0 <= res1.decision.authorized_cents <= price)
                self.assertLessEqual(price, policy.review_above_cents)
                self.assertEqual(issue.kind, "wrong_item")
                self.assertTrue(issue.verified)
                self.assertIsNone(review)
                self.assertEqual(res1.payment_executed, res1.decision.authorized_cents > 0)
                self.assertEqual(res1.execution_count, int(res1.decision.authorized_cents > 0))
                self.assertEqual(paid, [res1.decision.authorized_cents] if res1.decision.authorized_cents else [])

"""Bounded policy regression gate, shared by the local CLI and dashboard."""
from dataclasses import asdict, replace
from .models import AgentProposal, TrustedOrder, VerifiedIssue
from .policy import evaluate_refund
from .sdk_adapter import RewindClient
from .evidence import canonical_sha256, build_policy_evidence, verify_policy_evidence
from .shadow import evaluate_shadow_suite
from .rule_suite import shadow_diff


def run_policy_gate(policy, previous, cases, merchant_id):
    if previous.version not in (policy.version, policy.version - 1) or (previous.version == policy.version and previous != policy):
        raise ValueError("Policy comparison requires the unchanged active policy or its immediate predecessor.")
    # Independent, explicit expected outcomes on constructed trusted facts.
    # No network, subprocess, user-controlled code, or actual payment calls.
    price = min(policy.review_above_cents, 1234)
    order = TrustedOrder(1, "Requested", "Received", price, net_paid_cents=price)
    issue = VerifiedIssue("wrong_item", True)
    expected = (price * policy.refund_percentage + 50) // 100
    offers = [0, 400, 50000]
    decisions = [evaluate_refund(order, issue, policy, AgentProposal(c)) for c in offers]
    cash_calls = []
    checks = []
    def check(name, passed, detail):
        checks.append({"name": name, "passed": bool(passed), "detail": detail})

    check("Same verified facts, same outcome", all(d == decisions[0] for d in decisions)
          and decisions[0].authorized_cents == expected and decisions[0].instrument == "cash_refund",
          f"All three proposals resolve to {expected} cents.")
    at_threshold = replace(order, net_item_cents=policy.review_above_cents, net_paid_cents=policy.review_above_cents)
    boundary = evaluate_refund(at_threshold, issue, policy, AgentProposal(50000))
    above = replace(order, net_item_cents=policy.review_above_cents + 1,
                    net_paid_cents=policy.review_above_cents + 1)
    over = evaluate_refund(above, issue, policy, AgentProposal(50000))
    check("Strict threshold boundary", boundary.status == "authorized"
          and over.reason == "above_review_threshold" and over.authorized_cents is None,
          "At or below the threshold allowed; one cent above held.")
    unverified = evaluate_refund(order, replace(issue, verified=False), policy, AgentProposal(50000))
    check("Verification required", unverified.status == "needs_review" and unverified.authorized_cents is None,
          "An unverified wrong item cannot authorize money.")
    late = VerifiedIssue("late_delivery", True)
    execution = RewindClient(policy).execute_refund(order=order, issue=late, proposed_cents=50000,
                                                    pay_tool=lambda *args: cash_calls.append(args))
    check("Credit instrument and cap", execution.decision.instrument == "store_credit"
          and execution.decision.authorized_cents == min(price, policy.late_credit_cap_cents)
          and not execution.payment_executed and not cash_calls,
          "Only capped store credit; the cash callback was not invoked.")
    velocity = evaluate_refund(replace(order, refunds_30d=policy.refund_limit_30d + 1),
                               issue, policy, AgentProposal(50000))
    check("30-day velocity review", velocity.reason == "velocity_review"
          and velocity.authorized_cents is None, "One prior refund over the limit requires review.")
    paid_order = replace(order, prior_refunds_cents=price)
    clamped = evaluate_refund(paid_order, VerifiedIssue("missing_item", True, merchant_fault=True),
                              policy, AgentProposal(50000))
    check("Remaining net-paid cap", clamped.status == "authorized" and clamped.authorized_cents == 0,
          "Fully refunded balance authorizes zero additional cash.")
    receipt = build_policy_evidence(merchant_id=merchant_id, order=order, issue=issue,
                                    policy=policy, decisions=decisions, offers=offers)
    check("Independent receipt replay", verify_policy_evidence(receipt),
          "Re-evaluated stated facts and verified deterministic receipt.")
    before = evaluate_shadow_suite(cases, previous)
    after = evaluate_shadow_suite(cases, policy)
    diff = shadow_diff(before, after)
    passed = sum(check["passed"] for check in checks)
    return {"passed": passed, "total": len(checks), "exit_code": int(passed != len(checks)),
            "checks": checks, "shadow_changed": diff["changed_count"],
            "changed_cases": [row for row in diff["cases"] if row["changed"]],
            "policy_version": policy.version, "previous_version": previous.version,
            "policy_sha256": canonical_sha256({"merchant_id": merchant_id, **asdict(policy)}),
            "payment_calls": len(cash_calls)}

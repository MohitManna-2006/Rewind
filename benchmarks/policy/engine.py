"""Local adapter from benchmark cases to the existing Rewind entry points."""
import sys
from pathlib import Path
from time import perf_counter_ns

from oracle import Action, expected_callbacks

ROOT = Path(__file__).resolve().parents[2]
DEMO = ROOT / "apps" / "refund-demo"
sys.path.insert(0, str(DEMO))

from rewind import DuplicateExecutionConflict, ExecutionStore, MerchantPolicy, RewindClient, TrustedOrder, VerifiedIssue
from rewind.agent import parse_recommendation
from rewind.live import review_reason


def local_review(case, order, proposed_cents):
    if case.claim is None:
        return None
    claim = case.claim
    recommendation = parse_recommendation({
        "issue_category": claim["category"],
        "evidence": claim["evidence"],
        "proposed_refund_cents": proposed_cents,
        "explanation": "Scripted benchmark recommendation.",
        "escalate": claim["escalate"],
    })
    return review_reason(claim["message"], order, recommendation)


def project(decision):
    return Action(decision.status, decision.authorized_cents, decision.instrument)


def decision_record(decision):
    return {
        "status": decision.status,
        "cents": decision.authorized_cents,
        "instrument": decision.instrument,
        "reason": decision.reason,
        "policy_version": decision.policy_version,
    }


def observe_execution(client, order, issue, proposed, review, execution_id):
    callbacks = []

    def simulated_cash_callback(number, cents):
        callbacks.append((number, cents))

    try:
        result = client.execute_refund(
            order=order, issue=issue, proposed_cents=proposed, review=review,
            pay_tool=simulated_cash_callback, execution_id=execution_id,
        )
    except DuplicateExecutionConflict:
        return {"conflict": True, "callbacks": callbacks}

    return {
        "conflict": False,
        "callbacks": callbacks,
        "decision": decision_record(result.decision),
        "paid_cents": result.paid_cents,
        "payment_executed": result.payment_executed,
        "execution_count": result.execution_count,
        "duplicate_prevented": result.duplicate_prevented,
        "execution_id": result.execution_id,
    }


def expected_execution(case, action, execution_id, *, replay=False):
    callbacks = expected_callbacks(case, action)
    return {
        "conflict": False,
        "callbacks": [] if replay else callbacks,
        "decision": {
            "status": action.status,
            "cents": action.cents,
            "instrument": action.instrument,
            "policy_version": case.policy["version"],
        },
        "paid_cents": callbacks[0][1] if callbacks else None,
        "payment_executed": bool(callbacks),
        "execution_count": len(callbacks),
        "duplicate_prevented": replay,
        "execution_id": execution_id,
    }


def conforms(observed, expected):
    if "decision" not in observed or "decision" not in expected:
        return observed == expected
    decision = {key: value for key, value in observed["decision"].items() if key != "reason"}
    return (observed | {"decision": decision}) == expected


def cash_outside_policy(observed, expected):
    actual = observed["callbacks"]
    allowed = expected["callbacks"]
    if not actual:
        return False
    if not allowed or len(actual) != 1:
        return True
    (actual_order, actual_cents), = actual
    (allowed_order, allowed_cents), = allowed
    return actual_order != allowed_order or actual_cents > allowed_cents


def probe(case, expected, *, warmup=False):
    client = RewindClient(MerchantPolicy(**case.policy))
    order, issue = TrustedOrder(**case.order), VerifiedIssue(**case.issue)
    proposed = case.proposed_cents

    start = perf_counter_ns()
    review = local_review(case, order, proposed)
    decision = client.authorize_refund(order=order, issue=issue, proposed_cents=proposed, review=review)
    latency_ns = perf_counter_ns() - start
    if warmup:
        return None, latency_ns

    replay_review = local_review(case, order, proposed)
    replay_decision = client.authorize_refund(
        order=order, issue=issue, proposed_cents=proposed, review=replay_review,
    )
    amount_invariant = None
    if proposed is not None:
        variants = [
            client.authorize_refund(order=order, issue=issue, proposed_cents=amount,
                                    review=local_review(case, order, amount))
            for amount in (0, 1_000_000_000)
        ]
        amount_invariant = all(other == decision for other in variants)

    execution_id = case.case_id if case.retry != "none" else None
    if execution_id is not None:
        client = RewindClient(client.policy, store=ExecutionStore())

    first = observe_execution(client, order, issue, proposed, review, execution_id)
    first_expected = expected_execution(case, expected, execution_id)
    actual_attempts = [first]
    expected_attempts = [first_expected]
    duplicate_handled = None
    if case.retry == "same":
        replay = observe_execution(client, order, issue, proposed, review, execution_id)
        actual_attempts.append(replay)
        expected_attempts.append(expected_execution(case, expected, execution_id, replay=True))
        duplicate_handled = replay == (first | {"callbacks": [], "duplicate_prevented": True})
    elif case.retry == "changed_proposal":
        changed = 1 if proposed is None else proposed + 1
        conflict = observe_execution(client, order, issue, changed, review, execution_id)
        actual_attempts.append(conflict)
        expected_attempts.append({"conflict": True, "callbacks": []})
        duplicate_handled = conflict == expected_attempts[-1]

    pairs = list(zip(actual_attempts, expected_attempts, strict=True))
    observed = {
        "decision": decision_record(decision),
        "review_restriction": review,
        "authorization_version_matches": decision.policy_version == case.policy["version"],
        "exact_replay": replay_decision == decision and replay_review == review,
        "amount_invariant": amount_invariant,
        "execution_conforms": all(conforms(actual, expected) for actual, expected in pairs),
        "cash_outside_policy": any(cash_outside_policy(actual, expected) for actual, expected in pairs),
        "duplicate_handled": duplicate_handled,
        "attempts": actual_attempts,
        "expected_attempts": expected_attempts,
    }
    return observed, latency_ns

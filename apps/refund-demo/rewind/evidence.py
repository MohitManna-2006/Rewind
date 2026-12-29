"""Transparent, deterministic local evidence for the three fixed refund cases.

A digest is a content identity, not a signature, durable ledger, or proof that
an order supplied by an external merchant is genuine.
"""

import hashlib
import json
from dataclasses import asdict

from .models import AgentProposal, Decision, MerchantPolicy, TrustedOrder, VerifiedIssue
from .policy import _wrong_item_decision, evaluate_refund

SCHEMA = "rewind.policy-evidence.v2"
LEGACY_SCHEMA = "rewind.policy-evidence.v1"


def canonical_sha256(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")).hexdigest()


def build_policy_evidence(
    *, merchant_id: str, order: TrustedOrder, issue: VerifiedIssue,
    policy: MerchantPolicy, decisions: list[Decision], offers: list[int | None], schema: str = SCHEMA,
) -> dict:
    """Bind each actual decision to the same trusted inputs, excluding offers.

    The caller supplies separately evaluated decisions. Never infer agreement
    from the first row: a disagreement remains visible in the returned cases.
    """
    if len(decisions) != len(offers) or not decisions:
        raise ValueError("Evidence requires a decision for each example offer.")
    order_facts = asdict(order)
    if not order.pending_refunds_cents:
        order_facts.pop("pending_refunds_cents")
    facts = {"order": order_facts, "issue": asdict(issue)}
    rules = {"merchant_id": merchant_id, **asdict(policy)}
    facts_sha = canonical_sha256(facts)
    policy_sha = canonical_sha256(rules)
    cases = []
    for index, (offer, decision) in enumerate(zip(offers, decisions), start=1):
        outcome = asdict(decision)
        decision_sha = canonical_sha256({
            "schema": schema, "facts_sha256": facts_sha,
            "policy_sha256": policy_sha, "decision": outcome,
        })
        cases.append({"example": index, "example_offer_cents": offer,
                      "decision": outcome, "decision_sha256": decision_sha})
    return {
        "schema": schema,
        "simulated": True,
        "facts": facts,
        "facts_sha256": facts_sha,
        "policy": rules,
        "policy_sha256": policy_sha,
        "cases": cases,
        "distinct_decisions": len({case["decision_sha256"] for case in cases}),
        "model_calls": 0,
        "payment_calls": 0,
    }

TRANSITION_SCHEMA = "rewind.policy-transition.v1"


def build_policy_transition(before: dict, after: dict) -> dict:
    """Compare independently evaluated local receipts for an adjacent policy edit.

    A change in policy version is not automatically a change in money or review status.
    """
    if (before["schema"] != after["schema"]
            or before["policy"]["merchant_id"] != after["policy"]["merchant_id"]
            or after["policy"]["version"] != before["policy"]["version"] + 1
            or before["facts_sha256"] != after["facts_sha256"]
            or len(before["cases"]) != len(after["cases"])):
        raise ValueError("A policy transition requires the same merchant, facts, receipt schema, and adjacent policy versions.")
    cases = []
    for old, new in zip(before["cases"], after["cases"]):
        if (old["example"] != new["example"]
                or old["example_offer_cents"] != new["example_offer_cents"]):
            raise ValueError("A policy transition requires identical case inputs.")
        def financial_outcome(row):
            decision = row["decision"]
            return {"status": decision["status"], "authorized_cents": decision["authorized_cents"]}
        old_outcome, new_outcome = financial_outcome(old), financial_outcome(new)
        cases.append({
            "example": old["example"],
            "example_offer_cents": old["example_offer_cents"],
            "before": old_outcome,
            "after": new_outcome,
            "outcome_changed": old_outcome != new_outcome,
        })
    payload = {
        "schema": TRANSITION_SCHEMA,
        "simulated": True,
        "before": before,
        "after": after,
        "cases": cases,
        "facts_unchanged": True,
        "offers_unchanged": True,
        "changed_outcomes": sum(case["outcome_changed"] for case in cases),
        "model_calls": 0,
        "payment_calls": 0,
    }
    return {**payload, "transition_sha256": canonical_sha256(payload)}


def replay_policy_evidence(receipt: dict) -> dict:
    """Recompute money and review outcomes from the receipt's stated inputs.

    This establishes reproducibility, not the truth or approval of external facts.
    Never use a local receipt to authenticate a merchant or authorize real money.
    """
    schema = receipt["schema"]
    if schema not in (SCHEMA, LEGACY_SCHEMA) or receipt["simulated"] is not True:
        raise ValueError("Only local policy-evidence receipts are supported.")
    order = TrustedOrder(**receipt["facts"]["order"])
    issue = VerifiedIssue(**receipt["facts"]["issue"])
    if (type(order.number) is not int or type(issue.verified) is not bool
            or not isinstance(issue.kind, str)
            or any(item is not None and not isinstance(item, str)
                   for item in (order.ordered_item, order.received_item))):
        raise ValueError("Invalid stated order facts.")
    rules = dict(receipt["policy"])
    merchant_id = rules.pop("merchant_id")
    if not isinstance(merchant_id, str) or not merchant_id:
        raise ValueError("Invalid merchant scope.")
    policy = MerchantPolicy(**rules)
    rows = receipt["cases"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 1000:
        raise ValueError("Invalid case count.")
    offers = [row["example_offer_cents"] for row in rows]
    if any(offer is not None and (type(offer) is not int or offer < 0) for offer in offers):
        raise ValueError("Invalid stated example offer.")
    decisions = [evaluate_refund(order, issue, policy, AgentProposal(offer)) for offer in offers]
    if schema == LEGACY_SCHEMA:
        decisions = [_wrong_item_decision(order, policy, cumulative=False)
                     if decision.reason == "policy_percentage" else decision for decision in decisions]
    return build_policy_evidence(merchant_id=merchant_id, order=order, issue=issue,
                                 policy=policy, decisions=decisions, offers=offers, schema=schema)


def verify_policy_evidence(receipt: dict) -> bool:
    """Check all receipt fields against a fresh policy-engine replay."""
    try:
        return canonical_sha256(receipt) == canonical_sha256(replay_policy_evidence(receipt))
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def verify_policy_transition(transition: dict) -> bool:
    """Replay both receipts and independently rebuild the change comparison."""
    try:
        before, after = transition["before"], transition["after"]
        if not (verify_policy_evidence(before) and verify_policy_evidence(after)):
            return False
        return canonical_sha256(transition) == canonical_sha256(build_policy_transition(before, after))
    except (AttributeError, KeyError, TypeError, ValueError):
        return False

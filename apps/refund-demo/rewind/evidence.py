"""Transparent, deterministic local evidence for the three fixed refund cases.

A digest is a content identity, not a signature, durable ledger, or proof that
an order supplied by an external merchant is genuine.
"""

import hashlib
import json
from dataclasses import asdict

from .models import Decision, MerchantPolicy, TrustedOrder, VerifiedIssue

SCHEMA = "rewind.policy-evidence.v1"


def canonical_sha256(value: object) -> str:
    return hashlib.sha256(json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")).hexdigest()


def build_policy_evidence(
    *, merchant_id: str, order: TrustedOrder, issue: VerifiedIssue,
    policy: MerchantPolicy, decisions: list[Decision], offers: list[int | None],
) -> dict:
    """Bind each actual decision to the same trusted inputs, excluding offers.

    The caller supplies separately evaluated decisions. Never infer agreement
    from the first row: a disagreement remains visible in the returned cases.
    """
    if len(decisions) != len(offers) or not decisions:
        raise ValueError("Evidence requires a decision for each example offer.")
    facts = {"order": asdict(order), "issue": asdict(issue)}
    rules = {"merchant_id": merchant_id, **asdict(policy)}
    facts_sha = canonical_sha256(facts)
    policy_sha = canonical_sha256(rules)
    cases = []
    for index, (offer, decision) in enumerate(zip(offers, decisions), start=1):
        outcome = asdict(decision)
        decision_sha = canonical_sha256({
            "schema": SCHEMA, "facts_sha256": facts_sha,
            "policy_sha256": policy_sha, "decision": outcome,
        })
        cases.append({"example": index, "example_offer_cents": offer,
                      "decision": outcome, "decision_sha256": decision_sha})
    return {
        "schema": SCHEMA,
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

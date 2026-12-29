"""Read-only Shadow Mode evaluation using local synthetic fixtures."""

import json
from dataclasses import asdict, dataclass
from pathlib import Path

from .models import AgentProposal, LiveReviewReason, MerchantPolicy, TrustedOrder, VerifiedIssue
from .policy import evaluate_refund, format_usd
from .evidence import canonical_sha256


@dataclass(frozen=True)
class ShadowCase:
    id: str
    title: str
    customer_message: str
    order: TrustedOrder
    issue: VerifiedIssue
    agent_proposed_cents: int | None
    agent_escalated: bool
    review: LiveReviewReason | None
    note: str


def load_shadow_cases(path: Path) -> list[ShadowCase]:
    raw_cases = json.loads(path.read_text(encoding="utf-8"))
    return [
        ShadowCase(
            id=item["id"],
            title=item["title"],
            customer_message=item["customer_message"],
            order=TrustedOrder(**item["order"]),
            issue=VerifiedIssue(**item["issue"]),
            agent_proposed_cents=item["agent_proposed_cents"],
            agent_escalated=item["agent_escalated"],
            review=item["review"],
            note=item["note"],
        )
        for item in raw_cases
    ]


def evaluate_shadow_case(case: ShadowCase, policy: MerchantPolicy) -> dict:
    """Compare a synthetic agent proposal against Rewind's policy engine."""
    decision = evaluate_refund(
        case.order,
        case.issue,
        policy,
        AgentProposal(case.agent_proposed_cents),
        review=case.review,
    )
    proposed = case.agent_proposed_cents
    proposed_label = format_usd(proposed) if proposed is not None else "No refund proposed"
    authorized = decision.authorized_cents
    authorized_label = (format_usd(authorized) + (" store credit" if decision.instrument == "store_credit" else "")) if authorized is not None else "Needs review"

    delta_cents: int | None = None
    if decision.status == "needs_review":
        if proposed is None and case.agent_escalated:
            kind = "match"
            mismatch = False
            status_label = "Match · Needs review"
            discrepancy_summary = "Simulated agent and policy both explicitly routed this case to human review."
        else:
            kind = "review_mismatch"
            mismatch = True
            status_label = "Policy mismatch · Review"
            if proposed is None:
                discrepancy_summary = (
                    f"Policy v{policy.version} requires human review, but the simulated agent did not explicitly escalate."
                )
            else:
                discrepancy_summary = (
                    f"Simulated agent proposed {proposed_label}, but policy v{policy.version} requires human review."
                )
    elif decision.instrument == "store_credit" and proposed is not None:
        kind = "instrument_mismatch"
        mismatch = True
        status_label = "Wrong instrument · credit only"
        discrepancy_summary = f"Simulated cash proposal {proposed_label}; policy allows {authorized_label} instead. No cash amount authorized."
    elif case.agent_escalated:
        kind = "review_mismatch"
        mismatch = True
        status_label = "Policy mismatch · Review"
        discrepancy_summary = (
            f"Simulated agent escalated, while policy v{policy.version} authorizes {authorized_label}. "
            "This is a routing discrepancy, not a measured monetary loss."
        )
    elif proposed is None:
        kind = "missing_proposal"
        mismatch = True
        status_label = "Policy mismatch · Unproposed"
        discrepancy_summary = (
            f"Simulated agent proposed no refund, while policy v{policy.version} authorizes {authorized_label}."
        )
    elif proposed > authorized:
        kind = "overpayment"
        mismatch = True
        delta_cents = proposed - authorized
        status_label = f"Overpayment +{format_usd(delta_cents)}"
        discrepancy_summary = (
            f"Simulated agent proposed {proposed_label}, exceeding policy v{policy.version} "
            f"({authorized_label}) by {format_usd(delta_cents)}."
        )
    elif proposed < authorized:
        kind = "underpayment"
        mismatch = True
        delta_cents = authorized - proposed
        status_label = f"Underpayment -{format_usd(delta_cents)}"
        discrepancy_summary = (
            f"Simulated agent proposed {proposed_label}, below policy v{policy.version} "
            f"({authorized_label}) by {format_usd(delta_cents)}."
        )
    else:
        kind = "match"
        mismatch = False
        delta_cents = 0
        status_label = "Match"
        discrepancy_summary = (
            f"Simulated agent proposal ({proposed_label}) matches policy v{policy.version} ({authorized_label})."
        )

    return {
        "id": case.id,
        "title": case.title,
        "customer_message": case.customer_message,
        "note": (f"Simulated agent proposed {proposed_label} on an item priced {format_usd(case.order.net_item_cents)}; active review threshold is {format_usd(policy.review_above_cents)}." if case.id == "SHD-105" else case.note),
        "simulated": True,
        "order": {**asdict(case.order), "price": format_usd(case.order.net_item_cents)},
        "issue": asdict(case.issue),
        "agent_proposed_cents": proposed,
        "agent_proposed_label": proposed_label,
        "agent_escalated": case.agent_escalated,
        "decision": {**asdict(decision), "label": authorized_label},
        "trace": {
            "proposal": {"tool": "issue_refund", "arguments": {"amount_cents": proposed}},
            "verified_context": asdict(case.order),
            "rule_id": decision.reason,
            "policy_version": policy.version,
            "decision_sha256": canonical_sha256({
                "order": asdict(case.order), "issue": asdict(case.issue),
                "policy": asdict(policy), "decision": asdict(decision),
            }),
        },
        "discrepancy_kind": kind,
        "mismatch": mismatch,
        "delta_cents": delta_cents,
        "status_label": status_label,
        "discrepancy_summary": discrepancy_summary,
    }


def evaluate_shadow_suite(cases: list[ShadowCase], policy: MerchantPolicy) -> dict:
    """Evaluate all synthetic shadow cases and aggregate discrepancy counts and totals."""
    evaluated = [evaluate_shadow_case(case, policy) for case in cases]
    overpayments = [item for item in evaluated if item["discrepancy_kind"] == "overpayment"]
    underpayments = [item for item in evaluated if item["discrepancy_kind"] == "underpayment"]
    review_mismatches = [item for item in evaluated if item["discrepancy_kind"] == "review_mismatch"]
    mismatches = [item for item in evaluated if item["mismatch"]]
    overpayment_cents = sum(item["delta_cents"] for item in overpayments)
    underpayment_cents = sum(item["delta_cents"] for item in underpayments)
    return {
        "simulated": True,
        "policy_version": policy.version,
        "total_cases": len(evaluated),
        "mismatch_count": len(mismatches),
        "match_count": len(evaluated) - len(mismatches),
        "overpayment_count": len(overpayments),
        "overpayment_cents": overpayment_cents,
        "overpayment_total": format_usd(overpayment_cents),
        "underpayment_count": len(underpayments),
        "underpayment_cents": underpayment_cents,
        "underpayment_total": format_usd(underpayment_cents),
        "review_mismatch_count": len(review_mismatches),
        "instrument_mismatch_count": sum(row["discrepancy_kind"] == "instrument_mismatch" for row in evaluated),
        "cases": evaluated,
    }

from .models import AgentProposal, Decision, LiveReviewReason, MerchantPolicy, TrustedOrder, VerifiedIssue

LIVE_REVIEW_EXPLANATIONS = {
    "ambiguous_claim": "The message does not establish the verified wrong-item claim.",
    "conflicting_facts": "The claim conflicts with the verified order details.",
    "unsupported_issue": "This policy covers verified wrong items.",
    "agent_escalation": "The live agent recommended human review.",
    "missing_recommendation": "The live agent did not propose a refund amount.",
}


def format_usd(cents: int) -> str:
    dollars, remainder = divmod(cents, 100)
    return f"${dollars:,}.{remainder:02d}"


def evaluate_refund(
    order: TrustedOrder,
    issue: VerifiedIssue,
    policy: MerchantPolicy,
    proposal: AgentProposal,
    *,
    review: LiveReviewReason | None = None,
) -> Decision:
    """Evaluate trusted facts and any additional review restriction."""
    version = policy.version
    if review is not None:
        return Decision("needs_review", None, LIVE_REVIEW_EXPLANATIONS[review], version, review)
    if issue.kind != "wrong_item":
        return Decision("needs_review", None, "This policy covers verified wrong items.",
                        version, "unsupported_issue")
    ordered = (order.ordered_item or "").strip().casefold()
    received = (order.received_item or "").strip().casefold()
    if issue.verified is not True or not ordered or not received:
        return Decision("needs_review", None, "The wrong item could not be verified.",
                        version, "missing_verification")
    if ordered == received:
        return Decision("needs_review", None, "The recorded items conflict with the wrong-item claim.",
                        version, "conflicting_facts")

    price = order.net_item_cents
    item_price = format_usd(price)
    if price > policy.review_above_cents:
        threshold = format_usd(policy.review_above_cents)
        return Decision("needs_review", None, f"The {item_price} item is over the {threshold} review threshold.",
                        version, "above_review_threshold")

    # Adding half a cent before integer division gives round-half-up for nonnegative amounts.
    amount = (price * policy.refund_percentage + 50) // 100
    return Decision("authorized", amount, f"{policy.refund_percentage}% of the {item_price} item price",
                    version, "policy_percentage")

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


def refundable_balance(order: TrustedOrder) -> int:
    paid = order.net_paid_cents if order.net_paid_cents is not None else (
        order.net_item_cents + order.item_tax_cents + order.merchant_fault_fee_cents)
    return max(0, paid - order.prior_refunds_cents - order.pending_refunds_cents)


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
    if policy.advanced_rules:
        if order.refunds_30d > policy.refund_limit_30d:
            return Decision("needs_review", None, f"{order.refunds_30d} refunds in 30 days exceed the {policy.refund_limit_30d} review limit.", version, "velocity_review")
        if issue.kind in {"late_delivery", "missing_item", "damaged_item"}:
            if issue.verified is not True:
                return Decision("needs_review", None, "The reported incident is not verified.", version, "missing_verification")
            if order.net_item_cents > policy.review_above_cents:
                return Decision("needs_review", None, "Item exceeds the human review threshold.", version, "above_review_threshold")
            if issue.kind == "late_delivery":
                amount = min(policy.late_credit_cap_cents, order.net_item_cents, refundable_balance(order))
                return Decision("authorized", amount, f"Verified late delivery: store credit capped at {format_usd(policy.late_credit_cap_cents)}.", version, "late_delivery_credit", "store_credit")
            if issue.kind == "damaged_item" and issue.photo_verified is not True:
                return Decision("needs_review", None, "Verified photo evidence is required for damaged goods.", version, "photo_required")
            if issue.kind == "missing_item" and issue.merchant_fault is not True:
                return Decision("needs_review", None, "Merchant responsibility for the missing item must be verified.", version, "merchant_fault_required")
            amount = order.net_item_cents
            if issue.merchant_fault is True:
                amount += order.item_tax_cents + order.merchant_fault_fee_cents
            amount = min(amount, refundable_balance(order))
            rule = "missing_item_refund" if issue.kind == "missing_item" else "damaged_item_refund"
            return Decision("authorized", amount, "Verified item refund, including eligible allocated tax/fees only for merchant fault; capped at remaining net paid.", version, rule, "cash_refund")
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
    policy_amount = (price * policy.refund_percentage + 50) // 100
    balance = refundable_balance(order)
    amount = min(policy_amount, balance)
    explanation = f"{policy.refund_percentage}% of the {item_price} item price"
    if balance == 0 and order.pending_refunds_cents:
        explanation = "Pending refunds have reserved the remaining refundable balance."
    elif balance == 0 and order.prior_refunds_cents:
        explanation = "This order has already been fully refunded."
    elif amount < policy_amount:
        explanation += f", capped at the {format_usd(balance)} remaining refundable balance"
    return Decision("authorized", amount, explanation,
                    version, "policy_percentage", "cash_refund")

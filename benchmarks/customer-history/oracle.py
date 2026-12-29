"""Independent customer-history & policy oracle.

Implements expected outcomes strictly from documented policy, balance,
reservation, velocity, and idempotency semantics without importing any
product modules from apps/refund-demo/.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP

WRONG_ITEM = "wrong_item"
ADVANCED_KINDS = frozenset({"late_delivery", "missing_item", "damaged_item"})


@dataclass(frozen=True)
class ExpectedDecision:
    status: str
    cents: int | None
    instrument: str | None
    reason: str
    policy_version: int

    @property
    def executes_cash(self) -> bool:
        return (
            self.status == "authorized"
            and self.instrument == "cash_refund"
            and (self.cents or 0) > 0
        )


def round_half_up_percent(net_item_cents: int, refund_percentage: int) -> int:
    pct = Decimal(refund_percentage).scaleb(-2)
    return int((Decimal(net_item_cents) * pct).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def base_paid_cents(order: dict) -> int:
    if order.get("net_paid_cents") is not None:
        return int(order["net_paid_cents"])
    return (
        int(order["net_item_cents"])
        + int(order.get("item_tax_cents", 0))
        + int(order.get("merchant_fault_fee_cents", 0))
    )


def available_balance_cents(
    order: dict,
    *,
    settled_cents: int = 0,
    reserved_cents: int = 0,
) -> int:
    """Compute remaining refundable balance after committed refunds and active reservations."""
    paid = base_paid_cents(order)
    prior_order_refunds = int(order.get("prior_refunds_cents", 0))
    total_committed = max(prior_order_refunds, settled_cents)
    return max(0, paid - total_committed - reserved_cents)


def expected_decision(
    *,
    order: dict,
    issue: dict,
    policy: dict,
    proposed_cents: int | None,
    review: str | None = None,
    settled_cents: int = 0,
    reserved_cents: int = 0,
    prior_30d_refunds: int = 0,
) -> ExpectedDecision:
    """Independently compute the exact policy + customer-history decision."""
    version = int(policy["version"])
    effective_review = "missing_recommendation" if review is None and proposed_cents is None else review
    if effective_review is not None:
        return ExpectedDecision("needs_review", None, None, effective_review, version)

    advanced = bool(policy.get("advanced_rules", False))
    effective_30d = max(int(order.get("refunds_30d", 0)), prior_30d_refunds)
    if advanced and effective_30d > int(policy.get("refund_limit_30d", 3)):
        return ExpectedDecision("needs_review", None, None, "velocity_review", version)

    kind = issue["kind"]
    verified = issue.get("verified") is True
    price = int(order["net_item_cents"])
    review_above = int(policy["review_above_cents"])
    remaining = available_balance_cents(
        order, settled_cents=settled_cents, reserved_cents=reserved_cents
    )

    if advanced and kind in ADVANCED_KINDS:
        if not verified:
            return ExpectedDecision("needs_review", None, None, "missing_verification", version)
        if price > review_above:
            return ExpectedDecision("needs_review", None, None, "above_review_threshold", version)
        if kind == "late_delivery":
            cap = int(policy.get("late_credit_cap_cents", 500))
            credit = min(cap, price, remaining)
            return ExpectedDecision("authorized", credit, "store_credit", "late_delivery_credit", version)
        if kind == "damaged_item" and issue.get("photo_verified") is not True:
            return ExpectedDecision("needs_review", None, None, "photo_required", version)
        if kind == "missing_item" and issue.get("merchant_fault") is not True:
            return ExpectedDecision("needs_review", None, None, "merchant_fault_required", version)
        gross = price
        if issue.get("merchant_fault") is True:
            gross += int(order.get("item_tax_cents", 0)) + int(order.get("merchant_fault_fee_cents", 0))
        authorized = min(gross, remaining)
        rule = "missing_item_refund" if kind == "missing_item" else "damaged_item_refund"
        return ExpectedDecision("authorized", authorized, "cash_refund", rule, version)

    if kind != WRONG_ITEM:
        return ExpectedDecision("needs_review", None, None, "unsupported_issue", version)

    ordered = (order.get("ordered_item") or "").strip().casefold()
    received = (order.get("received_item") or "").strip().casefold()
    if not verified or not ordered or not received:
        return ExpectedDecision("needs_review", None, None, "missing_verification", version)
    if ordered == received:
        return ExpectedDecision("needs_review", None, None, "conflicting_facts", version)
    if price > review_above:
        return ExpectedDecision("needs_review", None, None, "above_review_threshold", version)

    ceiling = min(base_paid_cents(order), round_half_up_percent(price, int(policy["refund_percentage"])))
    committed = max(int(order.get("prior_refunds_cents", 0)), settled_cents) + reserved_cents
    authorized = max(0, ceiling - committed)
    return ExpectedDecision("authorized", authorized, "cash_refund", "policy_percentage", version)

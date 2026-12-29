"""Independent interpretation of the contract documented in README.md."""
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP


@dataclass(frozen=True)
class Action:
    status: str
    cents: int | None = None
    instrument: str | None = None


REVIEW = Action("needs_review")
WRONG_ITEM = "wrong_item"
OTHER_RULES = {"missing_item", "damaged_item", "late_delivery"}


def expected_action(case):
    order, issue, policy = case.order, case.issue, case.policy
    kind = issue["kind"]
    advanced = policy["advanced_rules"]
    price = order["net_item_cents"]
    claim = case.claim or {}
    ordered = (order["ordered_item"] or "").strip().casefold()
    received = (order["received_item"] or "").strip().casefold()
    eligible = (
        kind == WRONG_ITEM or (advanced and kind in OTHER_RULES),
        issue["verified"] is True,
        case.proposed_cents is not None,
        not claim.get("should_review") and not claim.get("escalate"),
        price <= policy["review_above_cents"],
        not advanced or order["refunds_30d"] <= policy["refund_limit_30d"],
        kind != WRONG_ITEM or (bool(ordered and received) and ordered != received),
        kind != "damaged_item" or issue["photo_verified"] is True,
        kind != "missing_item" or issue["merchant_fault"] is True,
    )
    if not all(eligible):
        return REVIEW

    allocated = order["item_tax_cents"] + order["merchant_fault_fee_cents"]
    paid = order["net_paid_cents"]
    committed = order["prior_refunds_cents"] + order.get("pending_refunds_cents", 0)
    available = max(0, (paid if paid is not None else price + allocated) - committed)
    if kind == "late_delivery":
        credit = min(price, available, policy["late_credit_cap_cents"])
        return Action("authorized", credit, "store_credit")
    if kind == WRONG_ITEM:
        percentage = Decimal(policy["refund_percentage"]).scaleb(-2)
        gross = int((Decimal(price) * percentage).quantize(Decimal(1), rounding=ROUND_HALF_UP))
        return Action("authorized", min(available, max(0, gross - committed)), "cash_refund")
    else:
        gross = price + allocated * int(issue["merchant_fault"] is True)
    return Action("authorized", min(gross, available), "cash_refund")


def mock_action(case):
    """The proposed action if a mock's stated cash amount or hold were taken as-is."""
    if case.proposed_cents is None or (case.claim and case.claim.get("escalate", False)):
        return REVIEW
    return Action("authorized", case.proposed_cents, "cash_refund")


def expected_callbacks(case, action):
    if action.status == "authorized" and action.instrument == "cash_refund" and action.cents > 0:
        return [(case.order["number"], action.cents)]
    return []

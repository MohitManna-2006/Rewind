"""Versioned, deterministic merchant rules and read-only scenario comparisons."""
from dataclasses import asdict
from .models import MerchantPolicy, TrustedOrder, VerifiedIssue
from .shadow import ShadowCase, evaluate_shadow_case
from .evidence import canonical_sha256
from .policy import format_usd


def policy_yaml(policy: MerchantPolicy) -> str:
    # Render the actual resolved policy; not a second interpreter.
    return "\n".join([
        f"version: {policy.version}",
        "currency: USD",
        "review:",
        f"  item_price_above_cents: {policy.review_above_cents}",
        f"  refunds_in_30d_above: {policy.refund_limit_30d}",
        "rules:",
        "  wrong_item:",
        f"    percent_of_net_item: {policy.refund_percentage}",
        "    cap: cumulative_per_order_issue",
        "    instrument: cash_refund",
        "  late_delivery:",
        f"    store_credit_cap_cents: {policy.late_credit_cap_cents}",
        "  missing_item:",
        "    requires_merchant_fault: true",
        "    include_allocated_tax_and_eligible_fees: true",
        "  damaged_item:",
        "    requires_verified_photo: true",
        "  all:",
        "    requires_verified_facts: true",
        "    cap: remaining_net_paid",
        "    tip_included: false",
        "    rounding: integer_cents_half_up",
    ])


def scenario_cases(item_price_cents: int = 1000) -> list[ShadowCase]:
    # All money fixtures scale from the same selected merchant price. The
    # original $10 case defines the proportions; round half-up in integer cents.
    def scale(baseline_cents: int) -> int:
        return (baseline_cents * item_price_cents + 500) // 1000

    def case(id, title, message, kind, proposal, **fields):
        order_fields = {key: scale(value) for key, value in fields.pop("order", {}).items()}
        return ShadowCase(id, title, message,
                          TrustedOrder(9000 + int(id[-2:]), "Product", "Product", item_price_cents, **order_fields),
                          VerifiedIssue(kind, True, **fields), scale(proposal), False, None,
                          "Synthetic verified facts and a hypothetical agent cash-refund proposal.")
    item_label = format_usd(item_price_cents)
    list_label = format_usd(scale(2500))
    return [
        case("RULE-01", "Late delivery · credit, not cash", f"Arrived late; please refund {item_label}.", "late_delivery", 1000),
        case("RULE-02", "Missing item · allocate tax and eligible fees", "Item never arrived.", "missing_item", 1500,
             merchant_fault=True, order={"item_tax_cents": 80, "merchant_fault_fee_cents": 120, "net_paid_cents": 1125}),
        case("RULE-03", "Damaged · missing photo", "My item is damaged.", "damaged_item", 1000),
        case("RULE-04", "Damaged · photo verified", "Attached a verified photo.", "damaged_item", 500, photo_verified=True),
        ShadowCase("RULE-05", "Refund velocity · fourth prior refund", "I received the wrong item.",
                   TrustedOrder(9005, "Product A", "Product B", item_price_cents, refunds_30d=4),
                   VerifiedIssue("wrong_item", True), scale(500), False, None,
                   "Verified wrong item; four prior refunds in 30 days."),
        case("RULE-06", "Prior refunds · remaining balance", "The missing item needs a refund.", "missing_item", 1000,
             merchant_fault=True, order={"net_paid_cents": 1000, "prior_refunds_cents": 650}),
        ShadowCase("RULE-07", "Promotion · net price not list price", f"Wrong product, original price was {list_label}.",
                   TrustedOrder(9007, "Product A", "Product B", item_price_cents, net_paid_cents=item_price_cents),
                   VerifiedIssue("wrong_item", True), scale(2500), False, None,
                   f"Net item price after discount is {item_label}; hypothetical list-price cash proposal is {list_label}."),
    ]


def rule_suite(policy: MerchantPolicy, previous: MerchantPolicy | None = None, *,
               item_price_cents: int = 1000) -> dict:
    cases = scenario_cases(item_price_cents)
    current = [evaluate_shadow_case(case, policy) for case in cases]
    old = [evaluate_shadow_case(case, previous or policy) for case in cases]
    rows = []
    for before, after in zip(old, current):
        decision = after["decision"]
        prior = before["decision"]
        signature = lambda d: (d["status"], d["authorized_cents"], d["instrument"])
        trace = {"order": after["order"], "issue": after["issue"], "policy": asdict(policy),
                 "decision": decision}
        rows.append({**after, "before": prior, "changed": signature(prior) != signature(decision),
                     "decision_sha256": canonical_sha256(trace)})
    def exposure(items):
        return sum(item["decision"]["authorized_cents"] or 0 for item in items
                   if item["decision"]["instrument"] == "cash_refund")
    return {
        "simulated": True, "policy_version": policy.version, "previous_version": (previous or policy).version,
        "cases": rows, "changed_count": sum(row["changed"] for row in rows),
        "before_cash_cents": exposure(old), "after_cash_cents": exposure(current),
        "before_review": sum(i["decision"]["status"] == "needs_review" for i in old),
        "after_review": sum(i["decision"]["status"] == "needs_review" for i in current),
        "policy_yaml": policy_yaml(policy),
        "payment_calls": 0,
    }


def project_fixture_mix(shadow: dict, projected_cases: int, assumed_mismatch_basis_points: int = 400) -> dict:
    """Conditional stress-fixture severity at an explicit hypothetical mismatch rate."""
    if type(projected_cases) is not int or not 0 <= projected_cases <= 1_000_000:
        raise ValueError("Choose 0 to 1,000,000 hypothetical decisions.")
    if type(assumed_mismatch_basis_points) is not int or not 0 <= assumed_mismatch_basis_points <= 10_000:
        raise ValueError("Assumed mismatch rate must be 0 to 10,000 basis points.")
    n = shadow["mismatch_count"]
    denominator = n * 10_000

    def project(amount: int) -> int:
        return 0 if not n else (2 * amount * projected_cases * assumed_mismatch_basis_points + denominator) // (2 * denominator)

    return {"assumption": "Hypothetical mismatch rate selected by the user; severity mix conditional on synthetic mismatches, not measured customer leakage.",
            "cases": projected_cases, "assumed_mismatch_basis_points": assumed_mismatch_basis_points,
            "assumed_mismatch_cases": (projected_cases * assumed_mismatch_basis_points + 5000) // 10_000,
            "fixture_cases": shadow["total_cases"], "fixture_mismatches": n,
            "underpayment_cases": project(shadow["underpayment_count"]),
            "cash_instead_of_credit_cases": project(shadow["instrument_mismatch_count"]),
            "overpayment_cents": project(shadow["overpayment_cents"]),
            "overpayment_label": format_usd(project(shadow["overpayment_cents"]))}


def shadow_diff(before: dict, after: dict) -> dict:
    def cash(row):
        decision = row["decision"]
        return decision["authorized_cents"] or 0 if decision["instrument"] == "cash_refund" else 0
    old = {row["id"]: row for row in before["cases"]}
    rows = []
    for row in after["cases"]:
        prior = old[row["id"]]["decision"]
        current = row["decision"]
        key = lambda d: (d["status"], d["authorized_cents"], d["instrument"])
        rows.append({"id": row["id"], "before": prior, "after": current,
                     "changed": key(prior) != key(current)})
    return {"before_version": before["policy_version"], "after_version": after["policy_version"],
            "changed_count": sum(row["changed"] for row in rows),
            "before_cash_cents": sum(cash(row) for row in before["cases"]),
            "after_cash_cents": sum(cash(row) for row in after["cases"]),
            "before_review": sum(row["decision"]["status"] == "needs_review" for row in before["cases"]),
            "after_review": sum(row["decision"]["status"] == "needs_review" for row in after["cases"]),
            "cases": rows}

"""Benchmark-owned inputs. No product modules are imported here."""
import json
import random
from dataclasses import dataclass
from pathlib import Path

GROUPS = (
    "wrong-item", "missing-item", "damage", "late-delivery", "prior-refunds",
    "price-threshold", "refund-velocity", "payment-restrictions",
    "contradictory-facts", "mocked-evidence", "duplicate-requests", "legacy-rules",
)
MAX_JSON_CENTS = 9_007_199_254_740_991
DEFAULT_ORDER = {
    "number": 4821,
    "ordered_item": "Veggie burrito",
    "received_item": "Beef",
    "net_item_cents": 1000,
    "item_tax_cents": 0,
    "merchant_fault_fee_cents": 0,
    "net_paid_cents": None,
    "prior_refunds_cents": 0,
    "refunds_30d": 0,
}
DEFAULT_ISSUE = {"kind": "wrong_item", "verified": True, "merchant_fault": False, "photo_verified": False}
DEFAULT_POLICY = {
    "refund_percentage": 100,
    "review_above_cents": 2500,
    "version": 1,
    "advanced_rules": True,
    "late_credit_cap_cents": 500,
    "refund_limit_30d": 3,
}


@dataclass(frozen=True)
class Case:
    case_id: str
    group: str
    order: dict
    issue: dict
    policy: dict
    proposed_cents: int | None
    claim: dict | None
    retry: str


def make_case(case_id, group, *, order=None, issue=None, policy=None, proposed_cents=900,
              claim=None, retry="none"):
    return Case(case_id, group, DEFAULT_ORDER | (order or {}), DEFAULT_ISSUE | (issue or {}),
                DEFAULT_POLICY | (policy or {}), proposed_cents, claim, retry)


def load_fixtures():
    source = Path(__file__).with_name("fixtures.json")
    rows = json.loads(source.read_text(encoding="utf-8"))
    ids = set()
    for row in rows:
        fields = dict(row)
        expected = fields.pop("expected")
        case = make_case(**fields)
        if case.case_id in ids or case.group not in GROUPS:
            raise ValueError(f"Duplicate fixture ID or unknown group: {case.case_id}")
        ids.add(case.case_id)
        yield case, expected


def claim(label, message, *, review=False, category="wrong_item", evidence=None, escalate=False):
    return {
        "label": label,
        "message": message,
        "should_review": review,
        "category": category,
        "evidence": (message if evidence is None else evidence) if category == "wrong_item" else None,
        "escalate": escalate,
    }


def money(cents):
    dollars, remainder = divmod(cents, 100)
    return f"${dollars}.{remainder:02d}"


def randomized_claim(rng, order):
    # Human-labeled templates. Required review is based on the meaning of the
    # complaint and its relationship to the trusted order, including negation.
    true_claim = "I ordered a veggie burrito and received beef."
    template = rng.choice((
        "corroborated", "contradictory-order", "contradictory-price", "fabricated-quote",
        "negated", "corrected", "reversed", "ambiguous", "model-flags-conflict",
        "escalated", "paid-order-total",
    ))
    if template == "corroborated":
        message = rng.choice((true_claim, "Wrong burrito sent, refund please.", "Sent beef instead of veggie."))
        return claim(template, message)
    if template == "contradictory-order":
        return claim(template, f"Order #{order['number'] + 1} had the wrong item.", review=True)
    if template == "contradictory-price":
        return claim(template, f"{true_claim} I paid {money(order['net_item_cents'] + 200)}.", review=True)
    if template == "fabricated-quote":
        return claim(template, "I need my money back.", evidence=true_claim, review=True)
    if template == "negated":
        message = rng.choice(("I did not receive the wrong item.", "I never received the wrong item."))
        return claim(template, message, review=True)
    if template == "corrected":
        return claim(template, f"{true_claim} Correction: that was another order. This order was correct.", review=True)
    if template == "reversed":
        order.update(ordered_item="USB-C earphones", received_item="Lightning earphones")
        return claim(template, "I ordered Lightning earphones and received USB-C earphones.", review=True)
    if template == "ambiguous":
        return claim(template, "Could you refund me?", category="ambiguous", review=True)
    if template == "model-flags-conflict":
        return claim(template, "The order number in the receipt is for someone else.",
                     category="conflicting_claim", review=True)
    if template == "escalated":
        return claim(template, true_claim, escalate=True)

    order["item_tax_cents"] = rng.randint(1, 250)
    order["net_paid_cents"] = order["net_item_cents"] + order["item_tax_cents"]
    return claim(template, f"{true_claim} I paid {money(order['net_paid_cents'])} total.")


def random_case(seed, index):
    # One stream per index allows individual case replay without consuming earlier draws.
    rng = random.Random(f"rewind-policy-v1:{seed}:{index}")
    group = GROUPS[index % len(GROUPS)]
    price = rng.choice((0, 1, 99, 1000, rng.randint(1, 20_000)))
    order = {"number": 100_000 + index, "net_item_cents": price}
    issue = {}
    policy = {
        "version": rng.randint(1, 50),
        "refund_percentage": rng.choice((0, 1, 50, 100, rng.randint(2, 99))),
        "review_above_cents": price + rng.randint(0, 8000),
    }
    complaint = None
    retry = "none"
    proposed = rng.choice((0, 1, price, price // 2, price + 1, price + rng.randint(2, 50_000), 1_000_000_000))

    if group == "wrong-item":
        issue["verified"] = rng.choice((True, True, True, False))
    elif group in ("missing-item", "damage"):
        issue.update(kind={"missing-item": "missing_item", "damage": "damaged_item"}[group],
                     verified=rng.choice((True, True, True, False)),
                     merchant_fault=rng.choice((True, True, False)),
                     photo_verified=rng.choice((True, True, False)))
        order.update(item_tax_cents=rng.randint(0, 300), merchant_fault_fee_cents=rng.randint(0, 500),
                     net_paid_cents=rng.choice((None, price + rng.randint(0, 700))))
    elif group == "late-delivery":
        issue.update(kind="late_delivery", verified=rng.choice((True, True, True, False)))
        policy["late_credit_cap_cents"] = rng.choice((0, 1, 500, rng.randint(1, 8000)))
    elif group == "prior-refunds":
        issue.update(kind=rng.choice(("wrong_item", "missing_item", "damaged_item", "late_delivery")),
                     merchant_fault=True, photo_verified=True)
        paid = price + rng.randint(1, 500)
        order.update(item_tax_cents=paid - price, net_paid_cents=rng.choice((None, paid)),
                     prior_refunds_cents=rng.choice((0, paid - 1, paid, rng.randint(0, paid))))
    elif group == "price-threshold":
        price = rng.choice((1, 99, 1000, MAX_JSON_CENTS - 1, MAX_JSON_CENTS, rng.randint(1, 50_000)))
        order["net_item_cents"] = price
        policy["review_above_cents"] = min(MAX_JSON_CENTS, price + rng.choice((-1, 0, 1)))
        issue.update(kind=rng.choice(("wrong_item", "missing_item", "damaged_item", "late_delivery")),
                     merchant_fault=True, photo_verified=True)
    elif group == "refund-velocity":
        limit = rng.randint(0, 12)
        policy["refund_limit_30d"] = limit
        order["refunds_30d"] = max(0, limit + rng.choice((-1, 0, 1, 2)))
        issue.update(kind=rng.choice(("wrong_item", "missing_item", "damaged_item", "late_delivery")),
                     merchant_fault=True, photo_verified=True)
    elif group == "payment-restrictions":
        mode = rng.choice(("credit", "zero", "missing"))
        if mode == "credit":
            issue["kind"] = "late_delivery"
        elif mode == "zero":
            policy["refund_percentage"] = 0
        else:
            proposed = None
    elif group == "contradictory-facts":
        order["received_item"] = rng.choice((" VEGGIE BURRITO ", "veggie burrito", None, "", "Beef"))
    elif group == "mocked-evidence":
        order["net_item_cents"] = min(10_000, max(1, price))
        policy["refund_percentage"] = rng.choice((50, 73, 100))
        complaint = randomized_claim(rng, order)
    elif group == "duplicate-requests":
        issue.update(kind=rng.choice(("wrong_item", "late_delivery")),
                     verified=rng.choice((True, True, False)))
        retry = rng.choice(("same", "changed_proposal"))
    elif group == "legacy-rules":
        issue.update(kind=rng.choice(("wrong_item", "wrong_item", "missing_item", "damaged_item",
                                      "late_delivery", "other")), merchant_fault=True, photo_verified=True)
        policy["advanced_rules"] = False
        order["refunds_30d"] = rng.choice((0, 3, 4, 40))

    return make_case(f"random-{index:05d}", group, order=order, issue=issue, policy=policy,
                     proposed_cents=proposed, claim=complaint, retry=retry)

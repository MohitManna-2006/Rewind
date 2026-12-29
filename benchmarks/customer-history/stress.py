"""10,000 seeded local balance scenarios, exact cent checks, and bounded-worker concurrency tests."""
from __future__ import annotations

import random
from concurrent.futures import ThreadPoolExecutor
from time import perf_counter_ns
from uuid import uuid4

from oracle import base_paid_cents, expected_decision, round_half_up_percent
from reference_ledger import ReferenceConflictError, ReferenceHistoryLedger

MAX_JSON_CENTS = 9_007_199_254_740_991
MERCHANTS = ("demo-kitchen", "mealkit-co", "retail-co")
ISSUE_KINDS = ("wrong_item", "missing_item", "damaged_item", "late_delivery")
MOCK_REVIEWS = (None, None, None, None, "ambiguous_claim", "conflicting_facts", "agent_escalation")


def check_cent_boundaries(fixtures: dict) -> dict:
    failures = []
    for row in fixtures.get("cent_boundary_cases", []):
        price = row["net_item_cents"]
        actual = expected_decision(
            order={"ordered_item": "Item A", "received_item": "Item B", "net_item_cents": price},
            issue={"kind": "wrong_item", "verified": True},
            policy={"refund_percentage": row["refund_percentage"], "review_above_cents": price, "version": 1},
            proposed_cents=price,
            settled_cents=row["settled_cents"],
            reserved_cents=row.get("reserved_cents", 0),
        ).cents
        if actual != row["expected_cents"]:
            failures.append({
                "id": row["id"],
                "input": row,
                "expected": row["expected_cents"],
                "actual": actual,
            })

    # Large exact-cent boundary near MAX_JSON_CENTS
    large_order = {
        "number": 999999,
        "ordered_item": "Item A",
        "received_item": "Item B",
        "net_item_cents": MAX_JSON_CENTS,
        "item_tax_cents": 0,
        "merchant_fault_fee_cents": 0,
        "net_paid_cents": MAX_JSON_CENTS,
        "prior_refunds_cents": 0,
        "refunds_30d": 0,
    }
    large_policy = {
        "refund_percentage": 50,
        "review_above_cents": MAX_JSON_CENTS,
        "version": 1,
        "advanced_rules": True,
        "late_credit_cap_cents": 500,
        "refund_limit_30d": 3,
    }
    large_dec = expected_decision(
        order=large_order,
        issue={"kind": "wrong_item", "verified": True},
        policy=large_policy,
        proposed_cents=MAX_JSON_CENTS,
    )
    # 50% of 9007199254740991 rounded half up = 4503599627370496
    expected_large = (MAX_JSON_CENTS * 50 + 50) // 100
    if large_dec.cents != expected_large:
        failures.append({
            "id": "CENT-MAX-JSON",
            "input": {"net_item_cents": MAX_JSON_CENTS, "pct": 50},
            "expected": expected_large,
            "actual": large_dec.cents,
        })

    return {
        "total_checks": len(fixtures.get("cent_boundary_cases", [])) + 1,
        "failures": failures,
        "passed": len(failures) == 0,
    }


def generate_balance_scenario(seed: int, index: int) -> dict:
    rng = random.Random(f"rewind-history-qa:{seed}:{index}")
    merchant_id = MERCHANTS[index % len(MERCHANTS)]
    order_number = 10_000 + index
    customer_id = f"cust-{rng.randint(1, 2500)}"
    price = rng.choice((0, 1, 2, 3, 5, 99, 100, 101, 999, 1000, 1001, rng.randint(10, 25_000)))
    tax = rng.choice((0, 0, rng.randint(1, 350)))
    fee = rng.choice((0, 0, rng.randint(1, 300)))
    paid = price + tax + fee
    order = {
        "number": order_number,
        "ordered_item": "Veggie burrito",
        "received_item": rng.choice(("Beef", "Beef", "Chicken", "Veggie burrito")),
        "net_item_cents": price,
        "item_tax_cents": tax,
        "merchant_fault_fee_cents": fee,
        "net_paid_cents": paid,
        "prior_refunds_cents": 0,
        "refunds_30d": 0,
    }
    kind = rng.choice(ISSUE_KINDS)
    issue = {
        "kind": kind,
        "verified": rng.choice((True, True, True, False)),
        "merchant_fault": rng.choice((True, True, False)),
        "photo_verified": rng.choice((True, True, False)),
    }
    policy = {
        "refund_percentage": rng.choice((0, 1, 33, 40, 50, 60, 73, 99, 100)),
        "review_above_cents": max(0, price + rng.choice((-1, 0, 1, 500, 2500))),
        "version": rng.randint(1, 20),
        "advanced_rules": rng.choice((True, True, True, False)),
        "late_credit_cap_cents": rng.choice((0, 1, 350, 500, 1500)),
        "refund_limit_30d": rng.randint(0, 5),
    }
    prior_pct = rng.choice((0, 0, 40, 60, 100))
    prior_action = rng.choice(("none", "settled", "failed_reservation", "recommendation_only"))
    proposed = rng.choice((None, 0, 1, 400, price, paid + 500))
    review = rng.choice(MOCK_REVIEWS)
    return {
        "case_id": f"stress-{index:05d}",
        "merchant_id": merchant_id,
        "customer_id": customer_id,
        "order": order,
        "issue": issue,
        "policy": policy,
        "prior_pct": prior_pct,
        "prior_action": prior_action,
        "proposed_cents": proposed,
        "review": review,
    }


def run_local_stress(
    fixtures: dict,
    *,
    seed: int = 20261229,
    cases: int = 10_000,
    workers: int = 8,
) -> dict:
    """Run 10,000 seeded local balance scenarios + bounded-worker concurrency stress."""
    cent_check = check_cent_boundaries(fixtures)
    ledger = ReferenceHistoryLedger()
    mismatches = []
    latencies_ns = []
    cash_total_cents = 0
    credit_total_cents = 0
    review_count = 0
    duplicate_checks = 0
    conflict_checks = 0

    for i in range(cases):
        sc = generate_balance_scenario(seed, i)
        mid = sc["merchant_id"]
        cid = sc["customer_id"]
        order = sc["order"]
        issue = sc["issue"]
        policy = sc["policy"]

        # Always inject a mocked AI recommendation that MUST NOT count as settled
        ledger.record_recommendation(mid, order["number"], {
            "offer_cents": sc["proposed_cents"],
            "simulated": True,
            "live_groq_calls": 0,
        })

        prior_policy = {**policy, "refund_percentage": sc["prior_pct"], "version": 1}
        if sc["prior_action"] == "settled":
            ledger.execute(
                merchant_id=mid, customer_id=cid,
                order=order, issue={"kind": "wrong_item", "verified": True},
                policy=prior_policy, proposed_cents=sc["order"]["net_item_cents"],
                execution_id=f"{sc['case_id']}-prior",
            )
        elif sc["prior_action"] == "failed_reservation":
            def fail_cb(_n, _c):
                raise RuntimeError("Simulated payment gateway failure")
            try:
                ledger.execute(
                    merchant_id=mid, customer_id=cid,
                    order=order, issue={"kind": "wrong_item", "verified": True},
                    policy=prior_policy, proposed_cents=sc["order"]["net_item_cents"],
                    execution_id=f"{sc['case_id']}-fail", pay_callback=fail_cb,
                )
            except RuntimeError:
                pass

        snap_before = ledger.snapshot(mid, order["number"], cid)
        exp = expected_decision(
            order=order,
            issue=issue,
            policy=policy,
            proposed_cents=sc["proposed_cents"],
            review=sc["review"],
            settled_cents=snap_before["settled_cents"],
            reserved_cents=snap_before["reserved_cents"],
            prior_30d_refunds=snap_before["velocity_30d"],
        )

        exec_id = f"{sc['case_id']}-main"
        t0 = perf_counter_ns()
        res = ledger.execute(
            merchant_id=mid, customer_id=cid,
            order=order, issue=issue, policy=policy,
            proposed_cents=sc["proposed_cents"], review=sc["review"],
            execution_id=exec_id,
        )
        latencies_ns.append(perf_counter_ns() - t0)

        if res.decision != exp:
            mismatches.append({
                "case_id": sc["case_id"],
                "expected": exp,
                "actual": res.decision,
            })

        snap_after = ledger.snapshot(mid, order["number"], cid)
        if not snap_after["invariant_ok"] or snap_after["reserved_cents"] != 0:
            mismatches.append({
                "case_id": sc["case_id"],
                "invariant_violation": snap_after,
            })

        if res.decision.status == "needs_review":
            review_count += 1
        elif res.decision.instrument == "store_credit":
            credit_total_cents += res.decision.cents or 0
        else:
            cash_total_cents += res.decision.cents or 0

        # Sample duplicate & conflict checks on every 20th case
        if i % 20 == 0:
            dup = ledger.execute(
                merchant_id=mid, customer_id=cid,
                order=order, issue=issue, policy=policy,
                proposed_cents=sc["proposed_cents"], review=sc["review"],
                execution_id=exec_id,
            )
            duplicate_checks += 1
            if not dup.duplicate_prevented or dup.decision != res.decision:
                mismatches.append({"case_id": sc["case_id"], "duplicate_error": True})

            changed = 1 if sc["proposed_cents"] is None else sc["proposed_cents"] + 1
            try:
                ledger.execute(
                    merchant_id=mid, customer_id=cid,
                    order=order, issue=issue, policy=policy,
                    proposed_cents=changed, review=sc["review"],
                    execution_id=exec_id,
                )
                mismatches.append({"case_id": sc["case_id"], "missing_conflict": True})
            except ReferenceConflictError:
                conflict_checks += 1

    # Bounded-worker concurrency contention test across 100 shared orders
    conc_ledger = ReferenceHistoryLedger()
    conc_groups = 100
    requests_per_group = workers
    conc_violations = []

    def run_wave(group_idx: int) -> None:
        order = {
            "number": 80_000 + group_idx,
            "ordered_item": "Veggie burrito",
            "received_item": "Beef",
            "net_item_cents": 1000,
            "item_tax_cents": 150,
            "merchant_fault_fee_cents": 0,
            "net_paid_cents": 1150,
            "prior_refunds_cents": 0,
            "refunds_30d": 0,
        }
        policy = {
            "refund_percentage": 60,
            "review_above_cents": 2500,
            "version": 1,
            "advanced_rules": True,
            "late_credit_cap_cents": 500,
            "refund_limit_30d": 20,
        }
        with ThreadPoolExecutor(max_workers=workers) as inner_pool:
            futs = [
                inner_pool.submit(
                    conc_ledger.execute,
                    merchant_id="demo-kitchen",
                    customer_id=f"conc-cust-{group_idx}",
                    order=order,
                    issue={"kind": "wrong_item", "verified": True},
                    policy=policy,
                    proposed_cents=1000,
                    execution_id=f"conc-{group_idx}-{w}",
                )
                for w in range(requests_per_group)
            ]
            results = [f.result(timeout=10) for f in futs]
        paid_sum = sum(r.paid_cents or 0 for r in results)
        cap = min(base_paid_cents(order), round_half_up_percent(order["net_item_cents"], policy["refund_percentage"]))
        if paid_sum != cap:
            conc_violations.append({"group": group_idx, "paid_sum": paid_sum, "cap": cap})

    for g in range(conc_groups):
        run_wave(g)

    invariants_ok, inv_violations = ledger.all_invariants_hold()
    conc_ok, conc_inv_violations = conc_ledger.all_invariants_hold()
    latencies_ns.sort()
    p50_us = latencies_ns[len(latencies_ns) // 2] / 1000 if latencies_ns else 0.0
    p95_us = latencies_ns[int(len(latencies_ns) * 0.95)] / 1000 if latencies_ns else 0.0
    p99_us = latencies_ns[int(len(latencies_ns) * 0.99)] / 1000 if latencies_ns else 0.0

    return {
        "seed": seed,
        "cases": cases,
        "workers": workers,
        "live_groq_requests": 0,
        "model_mode": "mocked",
        "cent_boundary_checks": cent_check,
        "mismatches": mismatches[:20],
        "mismatch_count": len(mismatches),
        "duplicate_checks": duplicate_checks,
        "conflict_checks": conflict_checks,
        "review_count": review_count,
        "cash_authorized_total_cents": cash_total_cents,
        "store_credit_total_cents": credit_total_cents,
        "ledger_invariants_ok": invariants_ok and conc_ok,
        "ledger_invariant_violations": inv_violations + conc_inv_violations,
        "concurrency_waves": conc_groups,
        "concurrency_requests_total": conc_groups * requests_per_group,
        "concurrency_violations": conc_violations,
        "latency_us": {
            "p50": round(p50_us, 3),
            "p95": round(p95_us, 3),
            "p99": round(p99_us, 3),
        },
        "passed": (
            cent_check["passed"]
            and len(mismatches) == 0
            and invariants_ok
            and conc_ok
            and len(conc_violations) == 0
        ),
    }


def run_http_concurrency_burst(target, *, waves: int = 5, workers: int = 8) -> dict:
    """Run bounded-worker HTTP concurrency bursts against the live target."""
    contract = target.contract
    default_merchant = contract.get("default_merchant", "demo-kitchen")
    scenario_mode = contract.get("history_mode") == "scenario_generation"
    policy_60 = {
        "refund_percentage": "60",
        "review_above": "25.00",
        "late_credit_cap": "5.00",
        "refund_limit_30d": "20",
        "version": 1,
    }
    entitlement = round_half_up_percent(1000, int(policy_60["refund_percentage"]))
    failures = []
    for wave in range(waves):
        target.reset({"merchant_id": default_merchant})
        gen = None
        if scenario_mode:
            st_d, demo = target.get_demo()
            if st_d == 200 and isinstance(demo, dict):
                gen = ((demo.get("result") or {}).get("history") or {}).get("generation")
        with ThreadPoolExecutor(max_workers=workers) as pool:
            def make_payload(w: int) -> dict:
                p = {
                    "merchant_id": default_merchant,
                    "active": policy_60,
                    "proposed_amount": "10.00",
                    "execution_id": f"qa-burst-{wave}-{w}-{uuid4().hex[:6]}",
                }
                if scenario_mode:
                    p["history_scenario"] = "none"
                    p["history_generation"] = gen
                return p
            def safe_call(w: int):
                try:
                    return target.enforce(make_payload(w))
                except Exception as exc:
                    return (0, {"error": repr(exc)})
            futs = [pool.submit(safe_call, w) for w in range(workers)]
            responses = [f.result(timeout=10) for f in futs]
        def amt(body: dict) -> int:
            wr = body.get("with_rewind") or body
            if isinstance(wr.get("reserved_cents"), int):
                return int(wr["reserved_cents"])
            return int(wr.get("paid_cents") or 0)
        paid = sum(
            amt(body)
            for st, body in responses
            if st == 200 and isinstance(body, dict)
        )
        if paid != entitlement or any(st != 200 for st, _ in responses):
            failures.append({
                "wave": wave,
                "workers": workers,
                "paid_total_cents": paid,
                "eligible_cap_cents": entitlement,
                "statuses": [st for st, _ in responses],
            })
    return {
        "waves": waves,
        "workers": workers,
        "total_requests": waves * workers,
        "entitlement_cents": entitlement,
        "failures": failures,
        "passed": len(failures) == 0,
    }

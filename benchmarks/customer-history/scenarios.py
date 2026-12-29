"""Black-box runner for the 15 required customer-history QA scenarios."""
from __future__ import annotations

import json
import tempfile
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path

from adapter import ManagedHTTPTarget
from oracle import expected_decision, round_half_up_percent
from reference_ledger import ReferenceConflictError, ReferenceHistoryLedger


def load_fixtures() -> dict:
    return json.loads(Path(__file__).with_name("fixtures.json").read_text(encoding="utf-8"))


def make_failure(
    scenario: dict,
    *,
    endpoint: str,
    input_data: object,
    expected: object,
    actual: object,
    classification: str = "correctness_failure",
) -> dict:
    return {
        "scenario_id": scenario["id"],
        "scenario_number": scenario["number"],
        "title": scenario["title"],
        "severity": scenario["severity"],
        "classification": classification,
        "endpoint": endpoint,
        "input": input_data,
        "expected_result": expected,
        "actual_result": actual,
    }


def _policy_dict(
    *,
    pct: int = 100,
    review_above_cents: int = 2500,
    version: int = 1,
    advanced_rules: bool = True,
    late_credit_cap_cents: int = 500,
    refund_limit_30d: int = 3,
) -> dict:
    return {
        "refund_percentage": pct,
        "review_above_cents": review_above_cents,
        "version": version,
        "advanced_rules": advanced_rules,
        "late_credit_cap_cents": late_credit_cap_cents,
        "refund_limit_30d": refund_limit_30d,
    }


def _http_policy(policy: dict) -> dict:
    def fmt(cents: int) -> str:
        d, r = divmod(cents, 100)
        return f"{d}.{r:02d}"

    return {
        "refund_percentage": str(policy["refund_percentage"]),
        "review_above": fmt(policy["review_above_cents"]),
        "late_credit_cap": fmt(policy["late_credit_cap_cents"]),
        "refund_limit_30d": str(policy["refund_limit_30d"]),
        "version": policy["version"],
    }


def run_reference_scenarios(fixtures: dict) -> list[dict]:
    """Run all 15 scenarios against the independent reference ledger & oracle."""
    base_order = dict(fixtures["base_order"])
    base_issue = dict(fixtures["base_issue"])
    base_policy = dict(fixtures["base_policy"])
    meta_by_num = {s["number"]: s for s in fixtures["scenarios"]}
    results = []

    def record(num: int, passed: bool, failure: dict | None = None, detail: str = "") -> None:
        meta = meta_by_num[num]
        results.append({
            "scenario_id": meta["id"],
            "scenario_number": num,
            "title": meta["title"],
            "passed": passed,
            "detail": detail,
            "failure": failure,
        })

    # 1. No previous refund: $10 eligible (mocked recommendation must not reduce balance)
    ledger = ReferenceHistoryLedger()
    ledger.record_recommendation("demo-kitchen", 4821, {"offer_cents": 400, "simulated": True})
    ledger.record_recommendation("demo-kitchen", 4821, {"offer_cents": 1000, "simulated": True})
    r1 = ledger.execute(
        merchant_id="demo-kitchen", customer_id="cust-1",
        order=base_order, issue=base_issue, policy=base_policy,
        proposed_cents=400, execution_id="ref-s1",
    )
    ok1 = r1.decision.status == "authorized" and r1.decision.cents == 1000 and r1.paid_cents == 1000
    record(1, ok1, None if ok1 else make_failure(
        meta_by_num[1], endpoint="reference.execute", input_data=base_order,
        expected={"status": "authorized", "cents": 1000}, actual=asdict(r1),
    ), "Authorized 1000 cents; mocked recommendations did not reduce eligibility.")

    # 2. $4 settled: maximum $6 remaining
    ledger = ReferenceHistoryLedger()
    p40 = _policy_dict(pct=40, version=1)
    r2_init = ledger.execute(
        merchant_id="demo-kitchen", customer_id="cust-2",
        order=base_order, issue=base_issue, policy=p40,
        proposed_cents=1000, execution_id="ref-s2-a",
    )
    under_sixty = expected_decision(
        order=base_order, issue=base_issue, policy=_policy_dict(pct=60),
        proposed_cents=1000, settled_cents=r2_init.paid_cents,
    )
    p100 = _policy_dict(pct=100, version=2)
    r2_next = ledger.execute(
        merchant_id="demo-kitchen", customer_id="cust-2",
        order=base_order, issue=base_issue, policy=p100,
        proposed_cents=1000, execution_id="ref-s2-b",
    )
    ok2 = (r2_init.paid_cents == 400 and under_sixty.cents == 200
           and r2_next.decision.cents == 600 and r2_next.paid_cents == 600)
    record(2, ok2, detail=f"After 400c settled, 60% allows {under_sixty.cents}c and 100% allows {r2_next.paid_cents}c.")

    # 3. $10 settled: $0 remaining
    ledger = ReferenceHistoryLedger()
    ledger.execute(
        merchant_id="demo-kitchen", customer_id="cust-3",
        order=base_order, issue=base_issue, policy=base_policy,
        proposed_cents=1000, execution_id="ref-s3-a",
    )
    r3_next = ledger.execute(
        merchant_id="demo-kitchen", customer_id="cust-3",
        order=base_order, issue=base_issue, policy=base_policy,
        proposed_cents=1000, execution_id="ref-s3-b",
    )
    ok3 = r3_next.decision.status == "authorized" and r3_next.decision.cents == 0 and not r3_next.payment_executed
    record(3, ok3, detail=f"After 1000c settled: cents={r3_next.decision.cents}, executed={r3_next.payment_executed}.")

    # 4. Pending $4 reservation: prevent overlapping authorization
    ledger = ReferenceHistoryLedger()
    entered = threading.Event()
    release = threading.Event()

    def slow_cb(_num, _cents):
        entered.set()
        release.wait(timeout=3)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(
            ledger.execute,
            merchant_id="demo-kitchen", customer_id="cust-4",
            order=base_order, issue=base_issue, policy=_policy_dict(pct=40),
            proposed_cents=400, execution_id="ref-s4-a", pay_callback=slow_cb,
        )
        entered.wait(timeout=3)
        snap_during = ledger.snapshot("demo-kitchen", 4821, "cust-4")
        f2 = pool.submit(
            ledger.execute,
            merchant_id="demo-kitchen", customer_id="cust-4",
            order=base_order, issue=base_issue, policy=_policy_dict(pct=100),
            proposed_cents=1000, execution_id="ref-s4-b",
        )
        r4_b = f2.result(timeout=3)
        release.set()
        r4_a = f1.result(timeout=3)
    ok4 = snap_during["reserved_cents"] == 400 and r4_a.paid_cents == 400 and r4_b.paid_cents == 600
    record(4, ok4, detail=f"During pending 400c reservation, overlapping authorization capped at {r4_b.paid_cents}c.")

    # 5. Failed/canceled reservation: release reserved balance
    ledger = ReferenceHistoryLedger()

    def failing_cb(_num, _cents):
        raise RuntimeError("Simulated gateway outage")

    try:
        ledger.execute(
            merchant_id="demo-kitchen", customer_id="cust-5",
            order=base_order, issue=base_issue, policy=_policy_dict(pct=40),
            proposed_cents=400, execution_id="ref-s5-fail", pay_callback=failing_cb,
        )
    except RuntimeError:
        pass
    snap_after_fail = ledger.snapshot("demo-kitchen", 4821, "cust-5")
    r5_retry = ledger.execute(
        merchant_id="demo-kitchen", customer_id="cust-5",
        order=base_order, issue=base_issue, policy=base_policy,
        proposed_cents=1000, execution_id="ref-s5-ok",
    )
    ok5 = snap_after_fail["reserved_cents"] == 0 and snap_after_fail["settled_cents"] == 0 and r5_retry.paid_cents == 1000
    record(5, ok5, detail=f"After failed 400c reservation, reserved=0 and retry authorized {r5_retry.paid_cents}c.")

    # 6. Another order's refund must not affect this order
    ledger = ReferenceHistoryLedger()
    other_order = {**base_order, "number": 4822}
    ledger.execute(
        merchant_id="demo-kitchen", customer_id="cust-6",
        order=other_order, issue=base_issue, policy=base_policy,
        proposed_cents=1000, execution_id="ref-s6-other",
    )
    r6 = ledger.execute(
        merchant_id="demo-kitchen", customer_id="cust-6",
        order=base_order, issue=base_issue, policy=base_policy,
        proposed_cents=1000, execution_id="ref-s6-target",
    )
    ok6 = r6.paid_cents == 1000
    record(6, ok6, detail=f"Order #4822 settled 1000c; order #4821 authorized {r6.paid_cents}c.")

    # 7. Another merchant's refund must not affect this merchant
    ledger = ReferenceHistoryLedger()
    for idx in range(5):
        ledger.execute(
            merchant_id="mealkit-co", customer_id="cust-7",
            order={**base_order, "number": 4821 + idx}, issue=base_issue, policy=base_policy,
            proposed_cents=1000, execution_id=f"ref-s7-mk-{idx}",
        )
    r7 = ledger.execute(
        merchant_id="demo-kitchen", customer_id="cust-7",
        order=base_order, issue=base_issue, policy=base_policy,
        proposed_cents=1000, execution_id="ref-s7-dk",
    )
    ok7 = r7.paid_cents == 1000
    record(7, ok7, detail=f"mealkit-co settled 5 orders; demo-kitchen authorized {r7.paid_cents}c.")

    # 8. Refund velocity exceeding policy triggers review
    ledger = ReferenceHistoryLedger()
    for idx in range(4):
        res_v = ledger.execute(
            merchant_id="demo-kitchen", customer_id="cust-8",
            order={**base_order, "number": 5000 + idx}, issue=base_issue, policy=base_policy,
            proposed_cents=1000, execution_id=f"ref-s8-{idx}",
        )
        assert res_v.paid_cents == 1000
    r8 = ledger.execute(
        merchant_id="demo-kitchen", customer_id="cust-8",
        order={**base_order, "number": 5004}, issue=base_issue, policy=base_policy,
        proposed_cents=1000, execution_id="ref-s8-over",
    )
    ok8 = r8.decision.status == "needs_review" and r8.decision.reason == "velocity_review" and not r8.payment_executed
    record(8, ok8, detail=f"5th request after 4 settled (limit=3) -> {r8.decision.status} ({r8.decision.reason}).")

    # 9. Duplicate idempotency key returns the original result
    ledger = ReferenceHistoryLedger()
    r9_a = ledger.execute(
        merchant_id="demo-kitchen", customer_id="cust-9",
        order=base_order, issue=base_issue, policy=_policy_dict(pct=40),
        proposed_cents=400, execution_id="ref-s9-dup",
    )
    r9_b = ledger.execute(
        merchant_id="demo-kitchen", customer_id="cust-9",
        order=base_order, issue=base_issue, policy=_policy_dict(pct=40),
        proposed_cents=400, execution_id="ref-s9-dup",
    )
    snap9 = ledger.snapshot("demo-kitchen", 4821, "cust-9")
    ok9 = (
        not r9_a.duplicate_prevented
        and r9_b.duplicate_prevented
        and r9_b.decision == r9_a.decision
        and r9_b.paid_cents == 400
        and snap9["settled_cents"] == 400
    )
    record(9, ok9, detail=f"Replay returned original 400c, duplicate_prevented=True, settled={snap9['settled_cents']}c.")

    # 10. Same key with changed payload produces a conflict
    conflict_raised = False
    try:
        ledger.execute(
            merchant_id="demo-kitchen", customer_id="cust-9",
            order=base_order, issue=base_issue, policy=_policy_dict(pct=40),
            proposed_cents=500, execution_id="ref-s9-dup",
        )
    except ReferenceConflictError:
        conflict_raised = True
    snap10 = ledger.snapshot("demo-kitchen", 4821, "cust-9")
    ok10 = conflict_raised and snap10["settled_cents"] == 400
    record(10, ok10, detail=f"Changed payload conflict raised={conflict_raised}, settled unchanged={snap10['settled_cents']}c.")

    # 11. Concurrent requests cannot exceed the cumulative policy entitlement.
    ledger = ReferenceHistoryLedger()
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [
            pool.submit(
                ledger.execute,
                merchant_id="demo-kitchen", customer_id=f"cust-11-{i}",
                order=base_order, issue=base_issue, policy=_policy_dict(pct=60),
                proposed_cents=1000, execution_id=f"ref-s11-{i}",
            )
            for i in range(12)
        ]
        outcomes = [f.result(timeout=5) for f in futs]
    total_paid = sum(o.paid_cents or 0 for o in outcomes)
    snap11 = ledger.snapshot("demo-kitchen", 4821)
    ok11 = total_paid == 600 and snap11["settled_cents"] == 600 and snap11["invariant_ok"]
    record(11, ok11, detail=f"12 concurrent 60% requests paid {total_paid}c total against a 600c entitlement.")

    # 12. Restarting the server preserves committed history
    with tempfile.TemporaryDirectory() as tmp:
        state_file = Path(tmp) / "history.json"
        l1 = ReferenceHistoryLedger(state_path=state_file)
        l1.execute(
            merchant_id="demo-kitchen", customer_id="cust-12",
            order=base_order, issue=base_issue, policy=_policy_dict(pct=40),
            proposed_cents=400, execution_id="ref-s12-a",
        )
        l2 = ReferenceHistoryLedger(state_path=state_file)
        r12 = l2.execute(
            merchant_id="demo-kitchen", customer_id="cust-12",
            order=base_order, issue=base_issue, policy=_policy_dict(pct=100, version=2),
            proposed_cents=1000, execution_id="ref-s12-b",
        )
        dup_ok = l2.execute(
            merchant_id="demo-kitchen", customer_id="cust-12",
            order=base_order, issue=base_issue, policy=_policy_dict(pct=40),
            proposed_cents=400, execution_id="ref-s12-a",
        ).duplicate_prevented
    ok12 = r12.paid_cents == 600 and dup_ok
    record(12, ok12, detail=f"Reloaded store capped remaining payout at {r12.paid_cents}c and preserved idempotency.")

    # 13. Policy changes recalculate decisions correctly
    ledger = ReferenceHistoryLedger()
    ledger.execute(
        merchant_id="demo-kitchen", customer_id="cust-13",
        order=base_order, issue=base_issue, policy=_policy_dict(pct=40, version=1),
        proposed_cents=400, execution_id="ref-s13-init",
    )
    snap13 = ledger.snapshot("demo-kitchen", 4821, "cust-13")
    d_50 = expected_decision(
        order=base_order, issue=base_issue, policy=_policy_dict(pct=50, version=2),
        proposed_cents=1000, settled_cents=snap13["settled_cents"],
    )
    d_80 = expected_decision(
        order=base_order, issue=base_issue, policy=_policy_dict(pct=80, version=3),
        proposed_cents=1000, settled_cents=snap13["settled_cents"],
    )
    d_thr = expected_decision(
        order=base_order, issue=base_issue, policy=_policy_dict(pct=100, review_above_cents=800, version=4),
        proposed_cents=1000, settled_cents=snap13["settled_cents"],
    )
    d_late = expected_decision(
        order=base_order, issue={"kind": "late_delivery", "verified": True},
        policy=_policy_dict(pct=100, late_credit_cap_cents=350, version=5),
        proposed_cents=1000, settled_cents=snap13["settled_cents"],
    )
    ok13 = (
        d_50.cents == 100
        and d_80.cents == 400
        and d_thr.status == "needs_review"
        and d_late.instrument == "store_credit"
        and d_late.cents == 350
    )
    record(13, ok13, detail="With 400c settled, 50% leaves 100c and 80% leaves 400c. Threshold and store credit rules still apply.")

    # 14. Invalid amounts and malformed requests fail safely
    ok14 = round_half_up_percent(1, 50) == 1 and round_half_up_percent(3, 50) == 2
    record(14, ok14, detail="Reference mode verified boundary math; HTTP malformed/4xx validation runs in http mode.")

    # 15. Reset affects only the designated demo data
    ledger = ReferenceHistoryLedger()
    ledger.execute(
        merchant_id="demo-kitchen", customer_id="cust-15-demo",
        order=base_order, issue=base_issue, policy=_policy_dict(pct=40),
        proposed_cents=400, execution_id="ref-s15-demo",
    )
    ledger.execute(
        merchant_id="mealkit-co", customer_id="cust-15-other",
        order={**base_order, "number": 7312}, issue=base_issue, policy=_policy_dict(pct=50),
        proposed_cents=500, execution_id="ref-s15-other",
    )
    ledger.reset_demo(demo_merchants={"demo-kitchen"})
    s15_demo = ledger.snapshot("demo-kitchen", 4821, "cust-15-demo")
    s15_other = ledger.snapshot("mealkit-co", 7312, "cust-15-other")
    ok15 = s15_demo["settled_cents"] == 0 and s15_other["settled_cents"] == 500
    record(15, ok15, detail=f"After demo reset: demo-kitchen settled={s15_demo['settled_cents']}c, mealkit-co settled={s15_other['settled_cents']}c.")

    return results


def _extract_with_rewind(body: dict) -> dict:
    if isinstance(body.get("with_rewind"), dict):
        return body["with_rewind"]
    return body


def _extract_decision(body: dict) -> dict:
    wr = _extract_with_rewind(body)
    if isinstance(wr.get("decision"), dict):
        return wr["decision"]
    return {}


def _extract_committed_or_reserved_cents(body: dict) -> int:
    wr = _extract_with_rewind(body)
    if isinstance(wr.get("reserved_cents"), int):
        return int(wr["reserved_cents"])
    paid = wr.get("paid_cents")
    return int(paid) if isinstance(paid, int) else 0


def _extract_duplicate_prevented(body: dict) -> bool:
    if "duplicate_prevented" in body:
        return bool(body["duplicate_prevented"])
    return bool(_extract_with_rewind(body).get("duplicate_prevented", False))


def _current_generation(target: ManagedHTTPTarget) -> int | None:
    st, demo = target.get_demo()
    if st != 200 or not isinstance(demo, dict):
        return None
    res = demo.get("result") or {}
    hist = res.get("history") or {}
    gen = hist.get("generation")
    return gen if isinstance(gen, int) else None


def _scenario_http_run(target: ManagedHTTPTarget, fixtures: dict) -> list[dict]:
    """Run all 15 scenarios against feat/customer-history's scenario_generation HTTP contract."""
    contract = target.contract
    routes = contract["routes"]
    enforce_route = routes["enforce"]
    policy_route = routes["policy"]
    reset_route = routes["reset"]
    default_merchant = contract.get("default_merchant", "demo-kitchen")
    secondary_merchant = contract.get("secondary_merchant", "mealkit-co")
    meta_by_num = {s["number"]: s for s in fixtures["scenarios"]}
    results = []

    def add(num: int, passed: bool, *, endpoint: str = enforce_route, input_data: object = None,
            expected: object = None, actual: object = None, detail: str = "",
            classification: str = "correctness_failure") -> None:
        meta = meta_by_num[num]
        failure = None if passed else make_failure(
            meta, endpoint=endpoint, input_data=input_data, expected=expected, actual=actual,
            classification=classification,
        )
        results.append({
            "scenario_id": meta["id"],
            "scenario_number": num,
            "title": meta["title"],
            "passed": passed,
            "outcome": "pass" if passed else classification,
            "detail": detail,
            "failure": failure,
        })

    def reset_and_gen() -> int | None:
        target.reset({})
        return _current_generation(target)

    p100 = _http_policy(_policy_dict(pct=100, version=1))
    p40 = _http_policy(_policy_dict(pct=40, version=1))
    p60 = _http_policy(_policy_dict(pct=60, version=1))
    p100_v2 = _http_policy(_policy_dict(pct=100, version=2))
    p80_v3 = _http_policy(_policy_dict(pct=80, version=3))
    p_thr8 = _http_policy(_policy_dict(pct=100, review_above_cents=800, version=4))
    mk_pol = _http_policy(_policy_dict(pct=60, review_above_cents=2000, version=1))

    # 1. No previous refund: $10 eligible (policy preview does not consume balance)
    gen = reset_and_gen()
    st_pol, b_pol = target.evaluate_policy({
        "merchant_id": default_merchant, "active": p100,
        "draft": {"refund_percentage": "60", "review_above": "25.00"},
        "history_scenario": "none",
    })
    s1_in = {
        "merchant_id": default_merchant, "active": p100, "proposed_amount": "4.00",
        "history_scenario": "none", "history_generation": gen,
        "execution_id": f"qa-s1-{uuid.uuid4().hex[:8]}",
    }
    st1, b1 = target.enforce(s1_in)
    d1 = _extract_decision(b1)
    amt1 = _extract_committed_or_reserved_cents(b1)
    ok1 = st_pol == 200 and st1 == 200 and d1.get("status") == "authorized" and d1.get("authorized_cents") == 1000 and amt1 == 1000
    add(1, ok1, input_data=s1_in, expected={"status": 200, "authorized_cents": 1000},
        actual={"status": st1, "body": b1}, detail=f"none scenario authorized {amt1}c after policy preview.")

    # 2. $4 settled: maximum $6 remaining
    gen = reset_and_gen()
    st2_pol, b2_pol = target.evaluate_policy({
        "merchant_id": default_merchant, "active": p100, "draft": p100, "history_scenario": "partial",
    })
    st2_60, b2_60 = target.evaluate_policy({
        "merchant_id": default_merchant, "active": p60, "draft": p60, "history_scenario": "partial",
    })
    s2_in = {
        "merchant_id": default_merchant, "active": p100, "proposed_amount": "10.00",
        "history_scenario": "partial", "history_generation": gen,
        "execution_id": f"qa-s2-{uuid.uuid4().hex[:8]}",
    }
    st2, b2 = target.enforce(s2_in)
    d2 = _extract_decision(b2)
    amt2 = _extract_committed_or_reserved_cents(b2)
    settled2 = (b2_pol.get("history") or {}).get("settled_cents")
    amount_at_sixty = (b2_60.get("decisions") or [{}])[0].get("authorized_cents")
    ok2 = (st2_pol == 200 and settled2 == 400 and st2_60 == 200 and amount_at_sixty == 200
           and st2 == 200 and d2.get("authorized_cents") == 600 and amt2 == 600)
    add(2, ok2, input_data=s2_in, expected={"settled_cents": 400, "preview_at_60_pct": 200, "authorized_cents": 600},
        actual={"policy_history": b2_pol.get("history"), "preview_at_60_pct": amount_at_sixty, "enforce": (st2, b2)},
        detail=f"After {settled2}c settled, 60% allows {amount_at_sixty}c and 100% allows {amt2}c.")

    # 3. $10 settled: $0 remaining
    gen = reset_and_gen()
    st3_pol, b3_pol = target.evaluate_policy({
        "merchant_id": default_merchant, "active": p100, "draft": p100, "history_scenario": "full",
    })
    s3_in = {
        "merchant_id": default_merchant, "active": p100, "proposed_amount": "10.00",
        "history_scenario": "full", "history_generation": gen,
        "execution_id": f"qa-s3-{uuid.uuid4().hex[:8]}",
    }
    st3, b3 = target.enforce(s3_in)
    d3 = _extract_decision(b3)
    amt3 = _extract_committed_or_reserved_cents(b3)
    settled3 = (b3_pol.get("history") or {}).get("settled_cents")
    ok3 = st3_pol == 200 and settled3 == 1000 and st3 == 200 and d3.get("authorized_cents") == 0 and amt3 == 0 and not _extract_with_rewind(b3).get("payment_executed")
    add(3, ok3, input_data=s3_in, expected={"settled_cents": 1000, "authorized_cents": 0, "payment_executed": False},
        actual={"policy_history": b3_pol.get("history"), "enforce": (st3, b3)},
        detail=f"full scenario had {settled3}c settled; authorized {amt3}c with no payout.")

    # 4. Pending $4 reservation: prevent overlapping authorization
    gen = reset_and_gen()
    s4_a = {
        "merchant_id": default_merchant, "active": p40, "proposed_amount": "4.00",
        "history_scenario": "none", "history_generation": gen,
        "execution_id": f"qa-s4a-{uuid.uuid4().hex[:8]}",
    }
    st4a, b4a = target.enforce(s4_a)
    st4_pol, b4_pol = target.evaluate_policy({
        "merchant_id": default_merchant, "active": p100, "draft": p100, "history_scenario": "none",
    })
    s4_b = {
        "merchant_id": default_merchant, "active": p100_v2, "proposed_amount": "10.00",
        "history_scenario": "none", "history_generation": gen,
        "execution_id": f"qa-s4b-{uuid.uuid4().hex[:8]}",
    }
    st4b, b4b = target.enforce(s4_b)
    amt4a = _extract_committed_or_reserved_cents(b4a)
    amt4b = _extract_committed_or_reserved_cents(b4b)
    reserved_mid = (b4_pol.get("history") or {}).get("reserved_cents")
    ok4 = st4a == 200 and amt4a == 400 and st4_pol == 200 and reserved_mid == 400 and st4b == 200 and amt4b == 600
    add(4, ok4, input_data={"reserve_400": s4_a, "overlap_1000": s4_b},
        expected={"reserved_after_first": 400, "overlap_authorized_cents": 600},
        actual={"first": (st4a, b4a), "mid_history": b4_pol.get("history"), "overlap": (st4b, b4b)},
        detail=f"Pending {amt4a}c reservation capped overlapping authorization at {amt4b}c.")

    # 5. Failed/canceled reservation: release reserved balance
    # Check whether an HTTP route exists to fail/cancel a pending reservation or release on failure
    gen = reset_and_gen()
    eid5 = f"qa-s5-{uuid.uuid4().hex[:8]}"
    st5a, b5a = target.enforce({
        "merchant_id": default_merchant, "active": p40, "proposed_amount": "4.00",
        "history_scenario": "none", "history_generation": gen, "execution_id": eid5,
    })
    cancel_route = routes.get("cancel_reservation")
    if cancel_route:
        st5c, b5c = target.request("POST", cancel_route, {"merchant_id": default_merchant, "execution_id": eid5, "history_generation": gen})
        st5b, b5b = target.enforce({
            "merchant_id": default_merchant, "active": p100, "proposed_amount": "10.00",
            "history_scenario": "none", "history_generation": gen, "execution_id": f"qa-s5-next-{uuid.uuid4().hex[:8]}",
        })
        ok5 = 200 <= st5c < 300 and st5b == 200 and _extract_committed_or_reserved_cents(b5b) == 1000
        add(5, ok5, endpoint=cancel_route, input_data={"execution_id": eid5},
            expected={"released_authorized_cents": 1000}, actual={"cancel": (st5c, b5c), "next": (st5b, b5b)})
    else:
        # Probe standard reservation transition endpoints to see if any exist over HTTP
        probe_res = {}
        for candidate in ("/api/reservations/cancel", "/api/reservations/fail", "/api/reservations/finish", "/api/history/finish"):
            st_p, b_p = target.request("POST", candidate, {"merchant_id": default_merchant, "execution_id": eid5, "status": "canceled", "history_generation": gen})
            probe_res[candidate] = (st_p, b_p)
        # Also verify malformed/rejected enforce attempts never lock balance
        st5_bad, _ = target.enforce({
            "merchant_id": default_merchant, "active": p40, "proposed_amount": "-1",
            "history_scenario": "none", "history_generation": gen, "execution_id": f"qa-s5-bad-{uuid.uuid4().hex[:8]}",
        })
        add(5, False, endpoint="/api/enforce (no HTTP reservation finish/cancel route)",
            input_data={"reserved_execution_id": eid5, "probed_routes": list(probe_res.keys()), "bad_attempt_status": st5_bad},
            expected={"http_endpoint_releases_failed_or_canceled_reservation": True, "subsequent_eligible_cents": 1000},
            actual={"first_reserve": (st5a, b5a), "probed_routes": probe_res},
            classification="unsupported_feature",
            detail="Unsupported over HTTP: pending reservation created (400c), but no HTTP endpoint exposes cancel/fail transition (Python-only HistoryStore.finish_reservation).")

    # 6. Another order's refund must not affect this order
    # In 'recent', orders #4822..#4825 have settled refunds, while target order #4821 has 0 settled.
    # With refund_limit_30d='4' so velocity does not block, order #4821 must have full 1000c eligible.
    gen = reset_and_gen()
    p_lim4 = _http_policy(_policy_dict(pct=100, refund_limit_30d=4, version=1))
    st6_pol, b6_pol = target.evaluate_policy({
        "merchant_id": default_merchant, "active": p_lim4, "draft": p_lim4, "history_scenario": "recent",
    })
    s6_in = {
        "merchant_id": default_merchant, "active": p_lim4, "proposed_amount": "10.00",
        "history_scenario": "recent", "history_generation": gen,
        "execution_id": f"qa-s6-{uuid.uuid4().hex[:8]}",
    }
    st6, b6 = target.enforce(s6_in)
    hist6 = b6_pol.get("history") or {}
    other_orders_settled = sum(
        e["amount_cents"] for e in hist6.get("events", [])
        if e.get("order_id") != hist6.get("order_id") and e.get("status") == "settled"
    )
    ok6 = (
        st6_pol == 200 and other_orders_settled > 0
        and hist6.get("settled_cents") == 0 and hist6.get("remaining_cents") == 1000
        and st6 == 200 and _extract_committed_or_reserved_cents(b6) == 1000
    )
    add(6, ok6, input_data=s6_in,
        expected={"other_orders_settled_gt_0": True, "target_order_settled": 0, "authorized_cents": 1000},
        actual={"history": hist6, "enforce": (st6, b6)},
        detail=f"Other orders settled {other_orders_settled}c; target order #4821 still authorized 1000c.")

    # 7. Another merchant's refund must not affect this merchant
    gen = reset_and_gen()
    st7a, b7a = target.enforce({
        "merchant_id": secondary_merchant, "active": mk_pol, "proposed_amount": "18.00",
        "history_scenario": "none", "history_generation": gen,
        "execution_id": f"qa-s7-mk-{uuid.uuid4().hex[:8]}",
    })
    st7b, b7b = target.enforce({
        "merchant_id": default_merchant, "active": p100, "proposed_amount": "10.00",
        "history_scenario": "none", "history_generation": gen,
        "execution_id": f"qa-s7-dk-{uuid.uuid4().hex[:8]}",
    })
    ok7 = st7a == 200 and _extract_committed_or_reserved_cents(b7a) == 1080 and st7b == 200 and _extract_committed_or_reserved_cents(b7b) == 1000
    add(7, ok7, input_data={"mealkit": secondary_merchant, "demo_kitchen": default_merchant},
        expected={"mealkit_reserved": 1080, "demo_kitchen_reserved": 1000},
        actual={"mealkit": (st7a, b7a), "demo_kitchen": (st7b, b7b)},
        detail="mealkit-co reservation of 1080c left demo-kitchen at 1000c.")

    # 8. Refund velocity exceeding policy triggers review
    gen = reset_and_gen()
    s8_in = {
        "merchant_id": default_merchant, "active": p100, "proposed_amount": "10.00",
        "history_scenario": "recent", "history_generation": gen,
        "execution_id": f"qa-s8-{uuid.uuid4().hex[:8]}",
    }
    st8, b8 = target.enforce(s8_in)
    d8 = _extract_decision(b8)
    ok8 = (
        st8 == 200 and d8.get("status") == "needs_review"
        and d8.get("reason") == "velocity_review"
        and _extract_committed_or_reserved_cents(b8) == 0
        and not _extract_with_rewind(b8).get("payment_executed")
    )
    add(8, ok8, input_data=s8_in,
        expected={"status": "needs_review", "reason": "velocity_review", "reserved_cents": 0},
        actual={"status": st8, "body": b8},
        detail="recent scenario (4 > 3 limit) triggered velocity_review with 0c reserved.")

    # 9. Duplicate idempotency key returns original result
    gen = reset_and_gen()
    eid9 = f"qa-s9-{uuid.uuid4().hex[:8]}"
    s9_req = {
        "merchant_id": default_merchant, "active": p40, "proposed_amount": "4.00",
        "history_scenario": "none", "history_generation": gen, "execution_id": eid9,
    }
    st9a, b9a = target.enforce(s9_req)
    st9b, b9b = target.enforce(s9_req)
    _, b9_pol = target.evaluate_policy({
        "merchant_id": default_merchant, "active": p40, "draft": p40, "history_scenario": "none",
    })
    ok9 = (
        st9a == 200 and _extract_committed_or_reserved_cents(b9a) == 400 and not _extract_duplicate_prevented(b9a)
        and st9b == 200 and _extract_committed_or_reserved_cents(b9b) == 400 and _extract_duplicate_prevented(b9b)
        and (b9_pol.get("history") or {}).get("reserved_cents") == 400
    )
    add(9, ok9, input_data=s9_req,
        expected={"replay_duplicate_prevented": True, "reserved_cents_in_store": 400},
        actual={"first": (st9a, b9a), "replay": (st9b, b9b), "history": b9_pol.get("history")},
        detail="Replay returned original 400c with duplicate_prevented=True and single reservation.")

    # 10. Same key with changed payload produces a conflict
    s10_req = {**s9_req, "proposed_amount": "5.00"}
    st10, b10 = target.enforce(s10_req)
    ok10 = st10 == 409
    add(10, ok10, input_data=s10_req, expected={"status": 409}, actual={"status": st10, "body": b10},
        detail="Changed payload on same execution_id returned 409 Conflict.")

    # 11. Concurrent requests cannot exceed available balance
    gen = reset_and_gen()
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs11 = [
            pool.submit(
                target.enforce,
                {
                    "merchant_id": default_merchant, "active": p60, "proposed_amount": "10.00",
                    "history_scenario": "none", "history_generation": gen,
                    "execution_id": f"qa-s11-{i}-{uuid.uuid4().hex[:8]}",
                },
            )
            for i in range(10)
        ]
        res11 = [f.result(timeout=10) for f in futs11]
    total_res11 = sum(_extract_committed_or_reserved_cents(b) for st, b in res11 if st == 200)
    _, b11_pol = target.evaluate_policy({
        "merchant_id": default_merchant, "active": p60, "draft": p60, "history_scenario": "none",
    })
    hist11 = b11_pol.get("history") or {}
    ok11 = (all(st == 200 for st, _ in res11) and total_res11 == 600
            and hist11.get("reserved_cents") == 600 and hist11.get("remaining_cents") == 400
            and hist11.get("remaining_entitlement_cents") == 0)
    add(11, ok11, input_data={"workers": 8, "requests": 10, "pct": 60},
        expected={"total_reserved_cents": 600, "remaining_cents": 400, "remaining_entitlement_cents": 0},
        actual={"total_reserved_cents": total_res11, "history": hist11},
        detail=f"10 concurrent 60% requests reserved {total_res11}c total against a 600c entitlement.")

    # 12. Restarting the server preserves committed history
    if target.can_restart:
        gen = reset_and_gen()
        eid12 = f"qa-s12-{uuid.uuid4().hex[:8]}"
        st12a, b12a = target.enforce({
            "merchant_id": default_merchant, "active": p40, "proposed_amount": "4.00",
            "history_scenario": "none", "history_generation": gen, "execution_id": eid12,
        })
        target.restart()
        st12_dup, b12_dup = target.enforce({
            "merchant_id": default_merchant, "active": p40, "proposed_amount": "4.00",
            "history_scenario": "none", "history_generation": gen, "execution_id": eid12,
        })
        st12b, b12b = target.enforce({
            "merchant_id": default_merchant, "active": p100_v2, "proposed_amount": "10.00",
            "history_scenario": "none", "history_generation": gen,
            "execution_id": f"qa-s12b-{uuid.uuid4().hex[:8]}",
        })
        ok12 = (
            st12a == 200 and _extract_committed_or_reserved_cents(b12a) == 400
            and st12_dup == 200 and _extract_duplicate_prevented(b12_dup)
            and st12b == 200 and _extract_committed_or_reserved_cents(b12b) == 600
        )
        add(12, ok12, input_data={"pre_restart_reserved": 400, "post_restart_policy": p100_v2},
            expected={"duplicate_preserved": True, "remaining_authorized_cents": 600},
            actual={"pre": (st12a, b12a), "dup": (st12_dup, b12_dup), "post": (st12b, b12b)},
            detail="Restart preserved 400c reservation, idempotency replay, and 600c remaining cap.")
    else:
        add(12, False, input_data={"base_url": target.external_base_url},
            expected="Managed subprocess restart preserving committed history",
            actual="Cannot restart external --base-url target; run with --app-dir.")

    # 13. Policy changes recalculate decisions correctly
    gen = reset_and_gen()
    st13_p50, b13_p50 = target.evaluate_policy({
        "merchant_id": default_merchant, "active": p40,
        "draft": {"refund_percentage": "50", "review_above": "25.00"},
        "history_scenario": "partial",
    })
    st13_p80, b13_p80 = target.evaluate_policy({
        "merchant_id": default_merchant, "active": p40,
        "draft": {"refund_percentage": "80", "review_above": "25.00"},
        "history_scenario": "partial",
    })
    st13_thr, b13_thr = target.evaluate_policy({
        "merchant_id": default_merchant, "active": p40,
        "draft": {"refund_percentage": "80", "review_above": "8.00"},
        "history_scenario": "partial",
    })
    st13_e80, b13_e80 = target.enforce({
        "merchant_id": default_merchant, "active": p80_v3, "proposed_amount": "10.00",
        "history_scenario": "partial", "history_generation": gen,
        "execution_id": f"qa-s13-{uuid.uuid4().hex[:8]}",
    })
    amount_50 = (b13_p50.get("decisions") or [{}])[0].get("authorized_cents")
    amount_80 = (b13_p80.get("decisions") or [{}])[0].get("authorized_cents")
    threshold_outcome = (b13_thr.get("decisions") or [{}])[0].get("status")
    ok13 = (st13_p50 == 200 and amount_50 == 100 and st13_p80 == 200 and amount_80 == 400
            and st13_thr == 200 and threshold_outcome == "needs_review"
            and st13_e80 == 200 and _extract_committed_or_reserved_cents(b13_e80) == 400)
    add(13, ok13, endpoint=f"{policy_route}, {enforce_route}",
        input_data={"scenario": "partial", "settled_cents": 400, "percentages": [50, 80], "review_above": "8.00"},
        expected={"p50": 100, "p80": 400, "thr8": "needs_review", "enforced": 400},
        actual={"p50": b13_p50.get("decisions"), "p80": b13_p80.get("decisions"), "thr": b13_thr.get("decisions"), "enforce": b13_e80},
        detail=f"With 400c settled, 50% authorized {amount_50}c and 80% authorized {amount_80}c. $8 threshold outcome: {threshold_outcome}.")

    # 14. Invalid amounts and malformed requests fail safely
    gen = reset_and_gen()
    bad_cases = [
        ("invalid_amount_neg", {"merchant_id": default_merchant, "active": p100, "proposed_amount": "-5", "history_scenario": "none", "history_generation": gen, "execution_id": "bad-1"}, (400, 422)),
        ("invalid_amount_str", {"merchant_id": default_merchant, "active": p100, "proposed_amount": "abc", "history_scenario": "none", "history_generation": gen, "execution_id": "bad-2"}, (400, 422)),
        ("invalid_amount_num", {"merchant_id": default_merchant, "active": p100, "proposed_amount": 50, "history_scenario": "none", "history_generation": gen, "execution_id": "bad-3"}, (400, 422)),
        ("bad_merchant", {"merchant_id": "../evil", "active": p100, "proposed_amount": "5.00", "history_scenario": "none", "history_generation": gen, "execution_id": "bad-4"}, (400, 422)),
        ("bad_exec_id", {"merchant_id": default_merchant, "active": p100, "proposed_amount": "5.00", "history_scenario": "none", "history_generation": gen, "execution_id": "bad id!"}, (400, 422)),
        ("bad_scenario", {"merchant_id": default_merchant, "active": p100, "proposed_amount": "5.00", "history_scenario": "bogus", "history_generation": gen, "execution_id": "bad-5"}, (400, 422)),
        ("bool_generation", {"merchant_id": default_merchant, "active": p100, "proposed_amount": "5.00", "history_scenario": "none", "history_generation": True, "execution_id": "bad-6"}, (400, 422)),
    ]
    raw_bad = [
        ("malformed_json", b"{bad json", "application/json", (400,)),
        ("wrong_content_type", b"{}", "text/plain", (415,)),
    ]
    bad_failures = []
    for name, payload, allowed in bad_cases:
        st_b, b_b = target.enforce(payload)
        if st_b not in allowed:
            bad_failures.append((name, st_b, b_b))
    for name, raw, ctype, allowed in raw_bad:
        st_b, b_b = target.request("POST", enforce_route, raw_body=raw, content_type=ctype)
        if st_b not in allowed:
            bad_failures.append((name, st_b, b_b))
    st14_after, b14_after = target.enforce({
        "merchant_id": default_merchant, "active": p100, "proposed_amount": "10.00",
        "history_scenario": "none", "history_generation": gen,
        "execution_id": f"qa-s14-ok-{uuid.uuid4().hex[:8]}",
    })
    ok14 = not bad_failures and st14_after == 200 and _extract_committed_or_reserved_cents(b14_after) == 1000
    add(14, ok14, input_data={"bad_cases": [c[0] for c in bad_cases + raw_bad]},
        expected={"all_4xx": True, "subsequent_reserved_cents": 1000},
        actual={"failures": bad_failures, "after": (st14_after, b14_after)},
        detail="All invalid/malformed inputs rejected with 4xx without corrupting balance.")

    # 15. Reset affects only the designated demo data
    # Over pure HTTP, test scoped reset if merchant_id is respected vs all-demo reset + stale generation 409
    gen = reset_and_gen()
    st15_dk1, b15_dk1 = target.enforce({
        "merchant_id": default_merchant, "active": p40, "proposed_amount": "4.00",
        "history_scenario": "none", "history_generation": gen,
        "execution_id": f"qa-s15-dk1-{uuid.uuid4().hex[:8]}",
    })
    st15_mk1, b15_mk1 = target.enforce({
        "merchant_id": secondary_merchant, "active": mk_pol, "proposed_amount": "18.00",
        "history_scenario": "none", "history_generation": gen,
        "execution_id": f"qa-s15-mk1-{uuid.uuid4().hex[:8]}",
    })
    st15_rst, b15_rst = target.reset({"merchant_id": default_merchant})
    gen_after = _current_generation(target)
    st15_stale, b15_stale = target.enforce({
        "merchant_id": default_merchant, "active": p100, "proposed_amount": "10.00",
        "history_scenario": "none", "history_generation": gen,
        "execution_id": f"qa-s15-stale-{uuid.uuid4().hex[:8]}",
    })
    st15_dk2, b15_dk2 = target.enforce({
        "merchant_id": default_merchant, "active": p100, "proposed_amount": "10.00",
        "history_scenario": "none", "history_generation": gen_after,
        "execution_id": f"qa-s15-dk2-{uuid.uuid4().hex[:8]}",
    })
    st15_mk2, b15_mk2 = target.enforce({
        "merchant_id": secondary_merchant, "active": mk_pol, "proposed_amount": "18.00",
        "history_scenario": "none", "history_generation": gen_after,
        "execution_id": f"qa-s15-mk2-{uuid.uuid4().hex[:8]}",
    })
    # Check whether HTTP supports creating non-demo data (demo_owned=0) or per-merchant reset scoping.
    # All built-in merchants are designated demo data (demo_owned=1); /api/reset resets all demo_owned=1 rows.
    dk_after = _extract_committed_or_reserved_cents(b15_dk2)
    mk_after = _extract_committed_or_reserved_cents(b15_mk2)
    demo_reset_ok = (
        st15_rst == 200
        and st15_dk1 == 200 and _extract_committed_or_reserved_cents(b15_dk1) == 400
        and st15_mk1 == 200 and _extract_committed_or_reserved_cents(b15_mk1) == 1080
        and st15_stale == 409
        and st15_dk2 == 200 and dk_after == 1000
        and st15_mk2 == 200 and mk_after == 1080
    )
    probe_nondemo = {}
    for candidate in ("/api/orders", "/api/history/orders"):
        st_o, b_o = target.request("POST", candidate, {"merchant_id": default_merchant, "order_id": 99999})
        probe_nondemo[candidate] = (st_o, b_o)
    classification15 = "unsupported_feature" if demo_reset_ok else "correctness_failure"
    add(15, False, endpoint=reset_route,
        input_data={"reset_payload": {"merchant_id": default_merchant}, "probed_nondemo_routes": list(probe_nondemo.keys())},
        expected={
            "demo_merchants_restored": {"demo_kitchen": 1000, "mealkit_co": 1080},
            "stale_generation_409": True,
            "http_can_verify_nondemo_preservation_or_merchant_scope": True,
        },
        actual={
            "reset": (st15_rst, b15_rst),
            "demo_reset_and_generation_ok": demo_reset_ok,
            "stale_gen_status": st15_stale,
            "dk_after": dk_after,
            "mk_after": mk_after,
            "probed_nondemo_routes": probe_nondemo,
        },
        classification=classification15,
        detail=(
            f"Demo reset & stale-gen 409 verified (dk={dk_after}c, mk={mk_after}c); "
            "unsupported over HTTP: no endpoint to create non-demo (demo_owned=0) records or scope /api/reset to one merchant."
            if demo_reset_ok else
            f"Reset behavior unexpected: dk_after={dk_after}c, mk_after={mk_after}c, stale_gen={st15_stale}."
        ))

    return results


def run_http_scenarios(target: ManagedHTTPTarget, fixtures: dict) -> list[dict]:
    """Run all 15 black-box scenarios against a live HTTP target."""
    if target.contract.get("history_mode") == "scenario_generation":
        return _scenario_http_run(target, fixtures)

    contract = target.contract
    routes = contract["routes"]
    enforce_route = routes["enforce"]
    policy_route = routes["policy"]
    reset_route = routes["reset"]
    default_merchant = contract.get("default_merchant", "demo-kitchen")
    secondary_merchant = contract.get("secondary_merchant", "mealkit-co")
    meta_by_num = {s["number"]: s for s in fixtures["scenarios"]}
    results = []

    def add(num: int, passed: bool, *, endpoint: str = enforce_route, input_data: object = None,
            expected: object = None, actual: object = None, detail: str = "",
            classification: str = "correctness_failure") -> None:
        meta = meta_by_num[num]
        failure = None if passed else make_failure(
            meta, endpoint=endpoint, input_data=input_data, expected=expected, actual=actual,
            classification=classification,
        )
        results.append({
            "scenario_id": meta["id"],
            "scenario_number": num,
            "title": meta["title"],
            "passed": passed,
            "outcome": "pass" if passed else classification,
            "detail": detail,
            "failure": failure,
        })

    target.reset({"merchant_id": default_merchant})

    p100 = _http_policy(_policy_dict(pct=100, version=1))
    p40 = _http_policy(_policy_dict(pct=40, version=1))
    p100_v2 = _http_policy(_policy_dict(pct=100, version=2))
    p50_v2 = _http_policy(_policy_dict(pct=50, version=2))
    p80_v3 = _http_policy(_policy_dict(pct=80, version=3))
    p_thr8 = _http_policy(_policy_dict(pct=100, review_above_cents=800, version=4))

    # Scenario 1
    st_pol, _ = target.evaluate_policy({
        "merchant_id": default_merchant,
        "active": p100,
        "draft": {"refund_percentage": "60", "review_above": "25.00"},
    })
    s1_in = {
        "merchant_id": default_merchant,
        "active": p100,
        "proposed_amount": "4.00",
        "execution_id": f"qa-s1-{uuid.uuid4().hex[:8]}",
    }
    st1, b1 = target.enforce(s1_in)
    d1 = _extract_decision(b1)
    ok1 = st_pol == 200 and st1 == 200 and d1.get("status") == "authorized" and d1.get("authorized_cents") == 1000 and _extract_committed_or_reserved_cents(b1) == 1000
    add(1, ok1, input_data=s1_in, expected={"status": 200, "authorized_cents": 1000, "paid_cents": 1000},
        actual={"status": st1, "body": b1}, detail="Fresh order authorizes 1000c after policy preview.")

    # Scenario 2
    target.reset({"merchant_id": default_merchant})
    s2_a = {"merchant_id": default_merchant, "active": p40, "proposed_amount": "10.00", "execution_id": f"qa-s2a-{uuid.uuid4().hex[:8]}"}
    st2a, b2a = target.enforce(s2_a)
    s2_b = {"merchant_id": default_merchant, "active": p100_v2, "proposed_amount": "10.00", "execution_id": f"qa-s2b-{uuid.uuid4().hex[:8]}"}
    st2b, b2b = target.enforce(s2_b)
    d2b = _extract_decision(b2b)
    ok2 = st2a == 200 and _extract_committed_or_reserved_cents(b2a) == 400 and st2b == 200 and d2b.get("authorized_cents") == 600 and _extract_committed_or_reserved_cents(b2b) == 600
    add(2, ok2, input_data={"first": s2_a, "second": s2_b},
        expected={"first_paid_cents": 400, "second_authorized_cents": 600, "second_paid_cents": 600},
        actual={"first": (st2a, b2a), "second": (st2b, b2b)},
        detail="After 400c settled, remaining authorization capped at 600c.")

    # Scenario 3
    target.reset({"merchant_id": default_merchant})
    s3_a = {"merchant_id": default_merchant, "active": p100, "proposed_amount": "10.00", "execution_id": f"qa-s3a-{uuid.uuid4().hex[:8]}"}
    s3_b = {"merchant_id": default_merchant, "active": p100, "proposed_amount": "10.00", "execution_id": f"qa-s3b-{uuid.uuid4().hex[:8]}"}
    st3a, b3a = target.enforce(s3_a)
    st3b, b3b = target.enforce(s3_b)
    d3b = _extract_decision(b3b)
    wr3b = _extract_with_rewind(b3b)
    ok3 = (
        st3a == 200 and _extract_committed_or_reserved_cents(b3a) == 1000
        and st3b == 200 and d3b.get("authorized_cents") == 0
        and not wr3b.get("payment_executed") and _extract_committed_or_reserved_cents(b3b) == 0
    )
    add(3, ok3, input_data={"first": s3_a, "second": s3_b},
        expected={"first_paid_cents": 1000, "second_authorized_cents": 0, "payment_executed": False},
        actual={"first": (st3a, b3a), "second": (st3b, b3b)},
        detail="After 1000c settled, second request authorizes 0c with no payout.")

    # Scenario 4
    target.reset({"merchant_id": default_merchant})
    s4_a = {"merchant_id": default_merchant, "active": p40, "proposed_amount": "4.00", "execution_id": f"qa-s4a-{uuid.uuid4().hex[:8]}"}
    s4_b = {"merchant_id": default_merchant, "active": p100, "proposed_amount": "10.00", "execution_id": f"qa-s4b-{uuid.uuid4().hex[:8]}"}
    with ThreadPoolExecutor(max_workers=2) as pool:
        fa = pool.submit(target.enforce, s4_a)
        fb = pool.submit(target.enforce, s4_b)
        st4a, b4a = fa.result(timeout=5)
        st4b, b4b = fb.result(timeout=5)
    total4 = _extract_committed_or_reserved_cents(b4a) + _extract_committed_or_reserved_cents(b4b)
    ok4 = st4a == 200 and st4b == 200 and total4 <= 1000
    add(4, ok4, input_data={"req_a": s4_a, "req_b": s4_b},
        expected={"total_paid_cents_lte": 1000},
        actual={"req_a": (st4a, b4a), "req_b": (st4b, b4b), "total_paid_cents": total4},
        detail=f"Overlapping 40% + 100% requests paid {total4}c total (<= 1000c).")

    # Scenario 5
    target.reset({"merchant_id": default_merchant})
    st5, b5 = target.enforce({
        "merchant_id": default_merchant, "active": p40, "proposed_amount": "4.00",
        "simulate_payment_failure": True, "execution_id": f"qa-s5-sim-{uuid.uuid4().hex[:8]}",
    })
    st5_next, b5_next = target.enforce({
        "merchant_id": default_merchant, "active": p100, "proposed_amount": "10.00",
        "execution_id": f"qa-s5-after-{uuid.uuid4().hex[:8]}",
    })
    ok5 = st5 != 200 and st5_next == 200 and _extract_committed_or_reserved_cents(b5_next) == 1000
    add(5, ok5, input_data={"fail_attempt": st5, "retry": st5_next},
        expected={"failed_attempt_non_200_or_released": True, "subsequent_paid_cents": 1000},
        actual={"fail_attempt": (st5, b5), "subsequent": (st5_next, b5_next)},
        detail="Verifies failed reservation/payout does not lock up the $10 balance.")

    # Scenario 6
    target.reset({"merchant_id": default_merchant})
    s6_other = {
        "merchant_id": default_merchant, "active": p100,
        "scenario_id": contract.get("other_order_scenario_id", "RULE-07"),
        "proposed_amount": "10.00", "execution_id": f"qa-s6-other-{uuid.uuid4().hex[:8]}",
    }
    s6_hero = {
        "merchant_id": default_merchant, "active": p100, "scenario_id": "hero",
        "proposed_amount": "10.00", "execution_id": f"qa-s6-hero-{uuid.uuid4().hex[:8]}",
    }
    st6a, b6a = target.enforce(s6_other)
    st6b, b6b = target.enforce(s6_hero)
    ok6 = st6a == 200 and _extract_committed_or_reserved_cents(b6a) > 0 and st6b == 200 and _extract_committed_or_reserved_cents(b6b) == 1000
    add(6, ok6, input_data={"other_order": s6_other, "target_order": s6_hero},
        expected={"target_order_paid_cents": 1000}, actual={"other_order": (st6a, b6a), "target_order": (st6b, b6b)})

    # Scenario 7
    target.reset({"merchant_id": default_merchant})
    target.reset({"merchant_id": secondary_merchant})
    mk_pol = _http_policy(_policy_dict(pct=60, review_above_cents=2000, version=1))
    s7_mk = {"merchant_id": secondary_merchant, "active": mk_pol, "proposed_amount": "18.00", "execution_id": f"qa-s7-mk-{uuid.uuid4().hex[:8]}"}
    s7_dk = {"merchant_id": default_merchant, "active": p100, "proposed_amount": "10.00", "execution_id": f"qa-s7-dk-{uuid.uuid4().hex[:8]}"}
    st7a, b7a = target.enforce(s7_mk)
    st7b, b7b = target.enforce(s7_dk)
    ok7 = st7a == 200 and _extract_committed_or_reserved_cents(b7a) == 1080 and st7b == 200 and _extract_committed_or_reserved_cents(b7b) == 1000
    add(7, ok7, input_data={"other_merchant": s7_mk, "target_merchant": s7_dk},
        expected={"mealkit_paid_cents": 1080, "demo_kitchen_paid_cents": 1000},
        actual={"mealkit": (st7a, b7a), "demo_kitchen": (st7b, b7b)})

    # Scenario 8
    target.reset({"merchant_id": default_merchant})
    p_vel1 = _http_policy(_policy_dict(pct=20, refund_limit_30d=1, version=1))
    vel_responses = []
    for idx in range(3):
        st_v, b_v = target.enforce({
            "merchant_id": default_merchant, "active": p_vel1, "proposed_amount": "2.00",
            "execution_id": f"qa-s8-{idx}-{uuid.uuid4().hex[:8]}",
        })
        vel_responses.append((st_v, b_v))
    d8_last = _extract_decision(vel_responses[-1][1])
    ok8 = (
        vel_responses[0][0] == 200 and _extract_committed_or_reserved_cents(vel_responses[0][1]) == 200
        and vel_responses[1][0] == 200 and _extract_committed_or_reserved_cents(vel_responses[1][1]) == 200
        and vel_responses[2][0] == 200 and d8_last.get("status") == "needs_review"
        and d8_last.get("reason") == "velocity_review"
        and _extract_committed_or_reserved_cents(vel_responses[2][1]) == 0
    )
    add(8, ok8, input_data={"policy_refund_limit_30d": 1, "attempts": 3},
        expected={"3rd_status": "needs_review", "3rd_reason": "velocity_review", "3rd_paid_cents": 0},
        actual=vel_responses)

    # Scenario 9
    target.reset({"merchant_id": default_merchant})
    eid9 = f"qa-s9-{uuid.uuid4().hex[:8]}"
    s9_req = {"merchant_id": default_merchant, "active": p40, "proposed_amount": "4.00", "execution_id": eid9}
    st9a, b9a = target.enforce(s9_req)
    st9b, b9b = target.enforce(s9_req)
    ok9 = (
        st9a == 200 and _extract_committed_or_reserved_cents(b9a) == 400 and not _extract_duplicate_prevented(b9a)
        and st9b == 200 and _extract_committed_or_reserved_cents(b9b) == 400 and _extract_duplicate_prevented(b9b)
    )
    add(9, ok9, input_data=s9_req,
        expected={"first_duplicate_prevented": False, "replay_duplicate_prevented": True, "paid_cents": 400},
        actual={"first": (st9a, b9a), "replay": (st9b, b9b)})

    # Scenario 10
    s10_req = {"merchant_id": default_merchant, "active": p40, "proposed_amount": "5.00", "execution_id": eid9}
    st10, b10 = target.enforce(s10_req)
    ok10 = st10 == 409
    add(10, ok10, input_data=s10_req, expected={"status": 409}, actual={"status": st10, "body": b10})

    # Scenario 11
    target.reset({"merchant_id": default_merchant})
    p60 = _http_policy(_policy_dict(pct=60, version=1))
    with ThreadPoolExecutor(max_workers=8) as pool:
        futs11 = [
            pool.submit(
                target.enforce,
                {"merchant_id": default_merchant, "active": p60, "proposed_amount": "10.00",
                 "execution_id": f"qa-s11-{i}-{uuid.uuid4().hex[:8]}"},
            )
            for i in range(10)
        ]
        res11 = [f.result(timeout=10) for f in futs11]
    total_paid11 = sum(_extract_committed_or_reserved_cents(b) for st, b in res11 if st == 200)
    ok11 = all(st == 200 for st, _ in res11) and total_paid11 == 600
    add(11, ok11, input_data={"concurrent_workers": 8, "requests": 10, "policy_pct": 60},
        expected={"total_paid_cents": 600},
        actual={"statuses": [st for st, _ in res11], "total_paid_cents": total_paid11})

    # Scenario 12
    if target.can_restart:
        target.reset({"merchant_id": default_merchant})
        eid12 = f"qa-s12-{uuid.uuid4().hex[:8]}"
        st12a, b12a = target.enforce({"merchant_id": default_merchant, "active": p40, "proposed_amount": "4.00", "execution_id": eid12})
        target.restart()
        st12_dup, b12_dup = target.enforce({"merchant_id": default_merchant, "active": p40, "proposed_amount": "4.00", "execution_id": eid12})
        st12b, b12b = target.enforce({"merchant_id": default_merchant, "active": p100_v2, "proposed_amount": "10.00", "execution_id": f"qa-s12b-{uuid.uuid4().hex[:8]}"})
        ok12 = (
            st12a == 200 and _extract_committed_or_reserved_cents(b12a) == 400
            and st12_dup == 200 and _extract_duplicate_prevented(b12_dup)
            and st12b == 200 and _extract_committed_or_reserved_cents(b12b) == 600
        )
        add(12, ok12, input_data={"pre_restart_paid": 400, "post_restart_policy": p100_v2},
            expected={"duplicate_preserved": True, "remaining_paid_cents": 600},
            actual={"pre": (st12a, b12a), "dup": (st12_dup, b12_dup), "post": (st12b, b12b)})
    else:
        add(12, False, input_data={"base_url": target.external_base_url},
            expected="Managed subprocess restart preserving committed history",
            actual="Cannot restart external --base-url target; run with --app-dir.")

    # Scenario 13
    target.reset({"merchant_id": default_merchant})
    st13_init, b13_init = target.enforce({"merchant_id": default_merchant, "active": p40, "proposed_amount": "4.00", "execution_id": f"qa-s13-0-{uuid.uuid4().hex[:8]}"})
    st13_p50, b13_p50 = target.evaluate_policy({
        "merchant_id": default_merchant, "active": p40,
        "draft": {"refund_percentage": "50", "review_above": "25.00"},
    })
    st13_e80, b13_e80 = target.enforce({"merchant_id": default_merchant, "active": p80_v3, "proposed_amount": "10.00", "execution_id": f"qa-s13-1-{uuid.uuid4().hex[:8]}"})
    st13_thr, b13_thr = target.enforce({"merchant_id": default_merchant, "active": p_thr8, "proposed_amount": "10.00", "execution_id": f"qa-s13-2-{uuid.uuid4().hex[:8]}"})
    d13_thr = _extract_decision(b13_thr)
    ok13 = (
        st13_init == 200 and _extract_committed_or_reserved_cents(b13_init) == 400
        and st13_p50 == 200
        and st13_e80 == 200 and _extract_committed_or_reserved_cents(b13_e80) == 400
        and st13_thr == 200 and d13_thr.get("status") == "needs_review"
    )
    add(13, ok13, endpoint=f"{policy_route}, {enforce_route}",
        input_data={"settled": 400, "p50_draft": p50_v2, "p80_enforce": p80_v3, "thr8_enforce": p_thr8},
        expected={"p80_capped_paid_cents": 400, "thr8_status": "needs_review"},
        actual={"init": (st13_init, b13_init), "p50": st13_p50, "e80": (st13_e80, b13_e80), "thr": (st13_thr, b13_thr)})

    # Scenario 14
    target.reset({"merchant_id": default_merchant})
    bad_cases = [
        ("invalid_amount_neg", enforce_route, {"merchant_id": default_merchant, "active": p100, "proposed_amount": "-5", "execution_id": "bad-1"}, (400, 422)),
        ("invalid_amount_str", enforce_route, {"merchant_id": default_merchant, "active": p100, "proposed_amount": "abc", "execution_id": "bad-2"}, (400, 422)),
        ("invalid_amount_num", enforce_route, {"merchant_id": default_merchant, "active": p100, "proposed_amount": 50, "execution_id": "bad-3"}, (400, 422)),
        ("bad_merchant", enforce_route, {"merchant_id": "../evil", "active": p100, "proposed_amount": "5.00", "execution_id": "bad-4"}, (400, 422)),
        ("bad_exec_id", enforce_route, {"merchant_id": default_merchant, "active": p100, "proposed_amount": "5.00", "execution_id": "bad id!"}, (400, 422)),
    ]
    raw_bad = [
        ("malformed_json", enforce_route, b"{bad json", "application/json", (400,)),
        ("wrong_content_type", enforce_route, b"{}", "text/plain", (415,)),
    ]
    bad_failures = []
    for name, ep, payload, allowed in bad_cases:
        st_b, b_b = target.enforce(payload)
        if st_b not in allowed:
            bad_failures.append((name, st_b, b_b))
    for name, ep, raw, ctype, allowed in raw_bad:
        st_b, b_b = target.request("POST", ep, raw_body=raw, content_type=ctype)
        if st_b not in allowed:
            bad_failures.append((name, st_b, b_b))
    st14_after, b14_after = target.enforce({"merchant_id": default_merchant, "active": p100, "proposed_amount": "10.00", "execution_id": f"qa-s14-ok-{uuid.uuid4().hex[:8]}"})
    ok14 = not bad_failures and st14_after == 200 and _extract_committed_or_reserved_cents(b14_after) == 1000
    add(14, ok14, input_data={"bad_cases": [c[0] for c in bad_cases + raw_bad]},
        expected={"all_4xx": True, "subsequent_paid_cents": 1000},
        actual={"failures": bad_failures, "after": (st14_after, b14_after)})

    # Scenario 15
    target.reset({"merchant_id": default_merchant})
    target.reset({"merchant_id": secondary_merchant})
    st15_dk1, b15_dk1 = target.enforce({"merchant_id": default_merchant, "active": p40, "proposed_amount": "4.00", "execution_id": f"qa-s15-dk1-{uuid.uuid4().hex[:8]}"})
    st15_mk1, b15_mk1 = target.enforce({"merchant_id": secondary_merchant, "active": mk_pol, "proposed_amount": "18.00", "execution_id": f"qa-s15-mk1-{uuid.uuid4().hex[:8]}"})
    st15_rst, b15_rst = target.reset({"merchant_id": default_merchant})
    st15_dk2, b15_dk2 = target.enforce({"merchant_id": default_merchant, "active": p100, "proposed_amount": "10.00", "execution_id": f"qa-s15-dk2-{uuid.uuid4().hex[:8]}"})
    st15_mk2, b15_mk2 = target.enforce({"merchant_id": secondary_merchant, "active": mk_pol, "proposed_amount": "18.00", "execution_id": f"qa-s15-mk2-{uuid.uuid4().hex[:8]}"})
    ok15 = (
        200 <= st15_rst < 300
        and st15_dk1 == 200 and _extract_committed_or_reserved_cents(b15_dk1) == 400
        and st15_mk1 == 200 and _extract_committed_or_reserved_cents(b15_mk1) == 1080
        and st15_dk2 == 200 and _extract_committed_or_reserved_cents(b15_dk2) == 1000
        and st15_mk2 == 200 and _extract_committed_or_reserved_cents(b15_mk2) == 0
    )
    add(15, ok15, endpoint=reset_route,
        input_data={"reset_payload": {"merchant_id": default_merchant}},
        expected={"demo_kitchen_restored_to_1000": True, "mealkit_co_preserved_remaining_0": True},
        actual={"reset": (st15_rst, b15_rst), "dk_after": (st15_dk2, b15_dk2), "mk_after": (st15_mk2, b15_mk2)})

    return results

"""Independent thread-safe reference customer-history ledger for QA stress verification."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Lock

from oracle import ExpectedDecision, base_paid_cents, expected_decision


class ReferenceConflictError(ValueError):
    """Idempotency key reused with a different request payload."""


@dataclass(frozen=True)
class LedgerExecutionResult:
    decision: ExpectedDecision
    paid_cents: int | None
    payment_executed: bool
    execution_count: int
    duplicate_prevented: bool
    execution_id: str | None


class ReferenceHistoryLedger:
    """Thread-safe independent reference ledger for balance, reservation, velocity, and idempotency."""

    def __init__(self, state_path: Path | None = None):
        self._lock = Lock()
        self._state_path = state_path
        self._settled_by_order: dict[tuple[str, int], int] = {}
        self._reserved_by_order: dict[tuple[str, int], int] = {}
        self._order_paid_cap: dict[tuple[str, int], int] = {}
        self._velocity_by_customer: dict[tuple[str, str], int] = {}
        self._recommendations_by_order: dict[tuple[str, int], list[dict]] = {}
        self._idempotency: dict[str, tuple[str, dict]] = {}
        if state_path is not None and state_path.exists():
            self._load()

    def _load(self) -> None:
        raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        self._settled_by_order = {
            (k.split("::", 1)[0], int(k.split("::", 1)[1])): v
            for k, v in raw.get("settled_by_order", {}).items()
        }
        self._order_paid_cap = {
            (k.split("::", 1)[0], int(k.split("::", 1)[1])): v
            for k, v in raw.get("order_paid_cap", {}).items()
        }
        self._velocity_by_customer = {
            (k.split("::", 1)[0], k.split("::", 1)[1]): v
            for k, v in raw.get("velocity_by_customer", {}).items()
        }
        self._idempotency = raw.get("idempotency", {})

    def _save(self) -> None:
        if self._state_path is None:
            return
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "settled_by_order": {f"{m}::{o}": v for (m, o), v in self._settled_by_order.items()},
            "order_paid_cap": {f"{m}::{o}": v for (m, o), v in self._order_paid_cap.items()},
            "velocity_by_customer": {f"{m}::{c}": v for (m, c), v in self._velocity_by_customer.items()},
            "idempotency": self._idempotency,
        }
        tmp = self._state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        tmp.replace(self._state_path)

    def record_recommendation(self, merchant_id: str, order_number: int, recommendation: dict) -> None:
        """Recommendations must never reduce refundable balance or velocity allowance."""
        with self._lock:
            self._recommendations_by_order.setdefault((merchant_id, order_number), []).append(recommendation)

    def snapshot(self, merchant_id: str, order_number: int, customer_id: str = "default") -> dict:
        with self._lock:
            key = (merchant_id, order_number)
            settled = self._settled_by_order.get(key, 0)
            reserved = self._reserved_by_order.get(key, 0)
            cap = self._order_paid_cap.get(key)
            velocity = self._velocity_by_customer.get((merchant_id, customer_id), 0)
            return {
                "settled_cents": settled,
                "reserved_cents": reserved,
                "paid_cap_cents": cap,
                "velocity_30d": velocity,
                "invariant_ok": cap is None or (settled + reserved <= cap),
            }

    def all_invariants_hold(self) -> tuple[bool, list[str]]:
        violations = []
        with self._lock:
            for (merchant_id, order_number), cap in self._order_paid_cap.items():
                settled = self._settled_by_order.get((merchant_id, order_number), 0)
                reserved = self._reserved_by_order.get((merchant_id, order_number), 0)
                if settled < 0 or reserved < 0 or settled + reserved > cap:
                    violations.append(
                        f"{merchant_id}#{order_number}: settled={settled}, reserved={reserved}, cap={cap}"
                    )
        return not violations, violations

    def execute(
        self,
        *,
        merchant_id: str,
        customer_id: str,
        order: dict,
        issue: dict,
        policy: dict,
        proposed_cents: int | None,
        review: str | None = None,
        execution_id: str | None = None,
        pay_callback=None,
    ) -> LedgerExecutionResult:
        order_key = (merchant_id, int(order["number"]))
        cust_key = (merchant_id, customer_id)
        paid_cap = base_paid_cents(order)
        fingerprint = json.dumps(
            {
                "merchant_id": merchant_id,
                "customer_id": customer_id,
                "order": order,
                "issue": issue,
                "policy": policy,
                "proposed_cents": proposed_cents,
                "review": review,
            },
            sort_keys=True,
        )

        reserved_amount = 0
        with self._lock:
            if execution_id is not None and execution_id in self._idempotency:
                saved_fp, saved = self._idempotency[execution_id]
                if saved_fp != fingerprint:
                    raise ReferenceConflictError("Execution ID reused with different payload.")
                dec = ExpectedDecision(**saved["decision"])
                return LedgerExecutionResult(
                    decision=dec,
                    paid_cents=saved["paid_cents"],
                    payment_executed=saved["payment_executed"],
                    execution_count=saved["execution_count"],
                    duplicate_prevented=True,
                    execution_id=execution_id,
                )

            settled = self._settled_by_order.get(order_key, 0)
            reserved = self._reserved_by_order.get(order_key, 0)
            velocity = self._velocity_by_customer.get(cust_key, 0)
            self._order_paid_cap[order_key] = paid_cap

            decision = expected_decision(
                order=order,
                issue=issue,
                policy=policy,
                proposed_cents=proposed_cents,
                review=review,
                settled_cents=settled,
                reserved_cents=reserved,
                prior_30d_refunds=velocity,
            )

            if decision.status == "authorized" and (decision.cents or 0) > 0:
                reserved_amount = decision.cents or 0
                assert settled + reserved + reserved_amount <= paid_cap
                self._reserved_by_order[order_key] = reserved + reserved_amount

        try:
            if decision.executes_cash and pay_callback is not None:
                pay_callback(int(order["number"]), decision.cents)
        except BaseException:
            if reserved_amount:
                with self._lock:
                    self._reserved_by_order[order_key] = max(
                        0, self._reserved_by_order.get(order_key, 0) - reserved_amount
                    )
            raise

        with self._lock:
            if reserved_amount:
                self._reserved_by_order[order_key] = max(
                    0, self._reserved_by_order.get(order_key, 0) - reserved_amount
                )
                self._settled_by_order[order_key] = self._settled_by_order.get(order_key, 0) + reserved_amount
                self._velocity_by_customer[cust_key] = self._velocity_by_customer.get(cust_key, 0) + 1

            result = LedgerExecutionResult(
                decision=decision,
                paid_cents=decision.cents if decision.executes_cash else None,
                payment_executed=decision.executes_cash,
                execution_count=1 if decision.executes_cash else 0,
                duplicate_prevented=False,
                execution_id=execution_id,
            )
            if execution_id is not None:
                self._idempotency[execution_id] = (
                    fingerprint,
                    {
                        "decision": asdict(decision),
                        "paid_cents": result.paid_cents,
                        "payment_executed": result.payment_executed,
                        "execution_count": result.execution_count,
                    },
                )
            self._save()
            return result

    def reset_demo(self, demo_merchants: set[str] | None = None, demo_orders: set[tuple[str, int]] | None = None) -> None:
        """Reset only designated demo keys, leaving non-demo data untouched."""
        with self._lock:
            if demo_orders is not None:
                for key in list(self._settled_by_order):
                    if key in demo_orders:
                        del self._settled_by_order[key]
                for key in list(self._reserved_by_order):
                    if key in demo_orders:
                        del self._reserved_by_order[key]
                for key in list(self._order_paid_cap):
                    if key in demo_orders:
                        del self._order_paid_cap[key]
            elif demo_merchants is not None:
                for key in list(self._settled_by_order):
                    if key[0] in demo_merchants:
                        del self._settled_by_order[key]
                for key in list(self._reserved_by_order):
                    if key[0] in demo_merchants:
                        del self._reserved_by_order[key]
                for key in list(self._order_paid_cap):
                    if key[0] in demo_merchants:
                        del self._order_paid_cap[key]
                for key in list(self._velocity_by_customer):
                    if key[0] in demo_merchants:
                        del self._velocity_by_customer[key]
            self._save()

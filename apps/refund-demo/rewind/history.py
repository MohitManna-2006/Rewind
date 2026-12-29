"""Merchant-scoped SQLite history for the fictional refund sandbox."""

import json
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from uuid import uuid4

from .models import Decision, MerchantPolicy, TrustedOrder, VerifiedIssue
from .policy import refundable_balance, remaining_wrong_item_entitlement, wrong_item_entitlement
from .sdk_adapter import EXECUTION_ID_RE, DuplicateExecutionConflict, ExecutionResult, RewindClient

SCENARIOS = ("none", "partial", "full", "recent")
DAY = 86400
SCHEMA = """
CREATE TABLE IF NOT EXISTS demo_history_state (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    generation INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
    merchant_id TEXT NOT NULL,
    scenario TEXT NOT NULL,
    order_id INTEGER NOT NULL,
    customer_id TEXT NOT NULL,
    facts TEXT NOT NULL,
    issue TEXT NOT NULL,
    demo_owned INTEGER NOT NULL DEFAULT 0 CHECK (demo_owned IN (0, 1)),
    PRIMARY KEY (merchant_id, scenario, order_id)
);
CREATE INDEX IF NOT EXISTS orders_by_customer
    ON orders (merchant_id, scenario, customer_id);
CREATE TABLE IF NOT EXISTS refund_events (
    merchant_id TEXT NOT NULL,
    scenario TEXT NOT NULL,
    order_id INTEGER NOT NULL,
    event_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK (typeof(amount_cents) = 'integer' AND amount_cents > 0),
    instrument TEXT NOT NULL CHECK (instrument IN ('cash_refund', 'store_credit')),
    channel TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'settled', 'failed', 'canceled')),
    event_at INTEGER NOT NULL,
    idempotency_key TEXT,
    policy_version INTEGER,
    decision_reason TEXT,
    PRIMARY KEY (merchant_id, event_id),
    UNIQUE (merchant_id, idempotency_key),
    FOREIGN KEY (merchant_id, scenario, order_id)
        REFERENCES orders (merchant_id, scenario, order_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS events_by_order
    ON refund_events (merchant_id, scenario, order_id, status, event_at);
CREATE TABLE IF NOT EXISTS refund_executions (
    merchant_id TEXT NOT NULL,
    scenario TEXT NOT NULL,
    order_id INTEGER NOT NULL,
    idempotency_key TEXT NOT NULL,
    request TEXT NOT NULL,
    result TEXT NOT NULL,
    PRIMARY KEY (merchant_id, idempotency_key),
    FOREIGN KEY (merchant_id, scenario, order_id)
        REFERENCES orders (merchant_id, scenario, order_id) ON DELETE CASCADE
);
"""

SCHEMA_V2 = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS provider_executions (
    merchant_id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    scenario TEXT NOT NULL,
    order_id INTEGER NOT NULL,
    issue_kind TEXT NOT NULL,
    currency TEXT NOT NULL,
    generation INTEGER NOT NULL,
    request_fingerprint TEXT NOT NULL,
    provider_mode TEXT NOT NULL CHECK (provider_mode IN ('simulated', 'stripe_test')),
    idempotency_key TEXT NOT NULL,
    provider_target_ref TEXT,
    policy_snapshot TEXT NOT NULL,
    order_snapshot TEXT NOT NULL,
    issue_snapshot TEXT NOT NULL,
    decision_json TEXT NOT NULL,
    proposed_cents INTEGER,
    authorized_cents INTEGER,
    local_state TEXT NOT NULL CHECK (local_state IN (
        'blocked_review', 'authorized_zero', 'authorized_credit',
        'authorized', 'submitting', 'pending', 'succeeded',
        'failed', 'canceled', 'unknown', 'manual_review_required'
    )),
    provider_refund_id TEXT,
    provider_status TEXT,
    reservation_event_id TEXT,
    error_code TEXT,
    error_message TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    idempotency_expires_at INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    submitted_at INTEGER,
    settled_at INTEGER,
    PRIMARY KEY (merchant_id, execution_id),
    UNIQUE (merchant_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS provider_executions_by_refund_id
    ON provider_executions (provider_refund_id);
CREATE TABLE IF NOT EXISTS provider_execution_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    merchant_id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    state TEXT NOT NULL,
    source TEXT NOT NULL,
    detail TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS provider_events_by_execution
    ON provider_execution_events (merchant_id, execution_id, id);
CREATE TABLE IF NOT EXISTS provider_webhook_events (
    provider TEXT NOT NULL,
    event_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    provider_refund_id TEXT,
    received_at INTEGER NOT NULL,
    PRIMARY KEY (provider, event_id)
);
"""


class HistoryResetConflict(ValueError):
    """An execution refers to a demo dataset replaced by Reset."""


class UnresolvedProviderExecutionError(RuntimeError):
    """Reset cannot discard or mask an unresolved Stripe test execution."""


class ReservationNotFound(LookupError):
    """The merchant has no reservation with this identifier."""


class ReservationTransitionConflict(ValueError):
    """A terminal outcome conflicts with the outcome already recorded."""


@dataclass(frozen=True)
class HistorySnapshot:
    generation: int
    scenario: str
    customer_id: str
    order: TrustedOrder
    issue: VerifiedIssue
    events: list[dict]

    @property
    def revision(self) -> str:
        order = self.order
        return (f"{self.generation}:{self.scenario}:{order.number}:{order.prior_refunds_cents}:"
                f"{order.pending_refunds_cents}:{order.refunds_30d}")

    def payload(self, policy: MerchantPolicy) -> dict:
        result = {
            "generation": self.generation, "scenario": self.scenario, "revision": self.revision,
            "customer_id": self.customer_id, "order_id": self.order.number,
            "paid_cents": self.order.net_paid_cents,
            "settled_cents": self.order.prior_refunds_cents,
            "reserved_cents": self.order.pending_refunds_cents,
            "remaining_cents": refundable_balance(self.order),
            "refunds_30d": self.order.refunds_30d, "events": self.events,
        }
        if self.issue.kind == "wrong_item":
            result["policy_entitlement_cents"] = wrong_item_entitlement(self.order, policy)
            result["remaining_entitlement_cents"] = remaining_wrong_item_entitlement(self.order, policy)
        return result


class HistoryStore:
    def __init__(self, path: Path, demo_orders: dict[str, TrustedOrder], issue: VerifiedIssue):
        self.path = path
        self.demo_orders = demo_orders
        self.issue = issue
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=10)) as db:
            db.executescript(SCHEMA)
            db.executescript(SCHEMA_V2)
        with self._transaction(write=True) as db:
            now = int(time.time())
            db.execute("INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (1, ?)", (now,))
            db.execute("INSERT OR IGNORE INTO schema_migrations (version, applied_at) VALUES (2, ?)", (now,))
            if not db.execute("SELECT 1 FROM demo_history_state WHERE singleton = 1").fetchone():
                self._seed(db)
                db.execute("INSERT INTO demo_history_state VALUES (1, 1)")

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def reset_demo(self) -> None:
        with self._transaction(write=True) as db:
            unresolved = db.execute("""
                SELECT COUNT(*) FROM provider_executions
                WHERE provider_mode = 'stripe_test'
                  AND local_state IN ('authorized', 'submitting', 'pending', 'unknown', 'manual_review_required')
            """).fetchone()[0]
            if unresolved:
                raise UnresolvedProviderExecutionError(
                    "Cannot reset demo state while a Stripe test execution is pending or unknown. Reconcile it first."
                )
            db.execute("DELETE FROM orders WHERE demo_owned = 1")
            self._seed(db)
            db.execute("UPDATE demo_history_state SET generation = generation + 1 WHERE singleton = 1")

    def _seed(self, db: sqlite3.Connection) -> None:
        now = int(time.time())
        for index, (merchant, fixture) in enumerate(self.demo_orders.items(), start=1042):
            customer = f"C-{index}"
            paid = refundable_balance(replace(fixture, prior_refunds_cents=0, pending_refunds_cents=0))
            order = replace(fixture, net_paid_cents=paid, prior_refunds_cents=0,
                            pending_refunds_cents=0, refunds_30d=0)
            for scenario in SCENARIOS:
                self._seed_order(db, merchant, scenario, customer, order)
            prior = min(400, paid)
            if prior:
                for scenario in ("partial", "full"):
                    self._seed_refund(db, merchant, scenario, order.number, "email", prior, now - 2 * DAY)
            if paid > prior:
                self._seed_refund(db, merchant, "full", order.number, "chat", paid - prior, now - DAY)
            for offset in range(1, 5):
                other = replace(order, number=order.number + offset)
                self._seed_order(db, merchant, "recent", customer, other)
                if paid:
                    self._seed_refund(db, merchant, "recent", other.number, "email", min(200, paid), now - offset * DAY)

    def _seed_order(self, db, merchant, scenario, customer, order):
        db.execute("""INSERT INTO orders
                      (merchant_id, scenario, order_id, customer_id, facts, issue, demo_owned)
                      VALUES (?, ?, ?, ?, ?, ?, 1)""",
                   (merchant, scenario, order.number, customer, json.dumps(asdict(order)), json.dumps(asdict(self.issue))))

    @staticmethod
    def _seed_refund(db, merchant, scenario, order_id, channel, amount, event_at):
        db.execute("""INSERT INTO refund_events
                      (merchant_id, scenario, order_id, event_id, amount_cents, instrument, channel, status, event_at)
                      VALUES (?, ?, ?, ?, ?, 'cash_refund', ?, 'settled', ?)""",
                   (merchant, scenario, order_id, f"seed-{scenario}-{order_id}-{channel}", amount, channel, event_at))

    @staticmethod
    def _generation(db: sqlite3.Connection) -> int:
        return db.execute("SELECT generation FROM demo_history_state WHERE singleton = 1").fetchone()[0]

    def snapshot(self, merchant: str, scenario: str, order_id: int) -> HistorySnapshot:
        with self._transaction() as db:
            return self._snapshot(db, merchant, scenario, order_id)

    def _snapshot(self, db, merchant, scenario, order_id):
        scope = (merchant, scenario, order_id)
        row = db.execute("""SELECT customer_id, facts, issue FROM orders
                            WHERE merchant_id = ? AND scenario = ? AND order_id = ?""", scope).fetchone()
        if row is None:
            raise ValueError("Unknown order for this merchant and scenario.")
        now = int(time.time())
        events = [dict(event) for event in db.execute("""
            SELECT e.order_id, e.event_id, e.amount_cents, e.instrument, e.channel, e.status,
                   e.event_at, e.policy_version, e.decision_reason
            FROM orders AS o JOIN refund_events AS e USING (merchant_id, scenario, order_id)
            WHERE o.merchant_id = ? AND o.scenario = ? AND o.customer_id = ?
              AND (e.order_id = ? OR (e.status = 'settled' AND e.event_at BETWEEN ? AND ?))
            ORDER BY (e.order_id = ?) DESC, e.event_at, e.event_id
        """, (merchant, scenario, row["customer_id"], order_id, now - 30 * DAY, now, order_id))]
        settled = sum(event["amount_cents"] for event in events
                      if event["order_id"] == order_id and event["status"] == "settled")
        pending = sum(event["amount_cents"] for event in events
                      if event["order_id"] == order_id and event["status"] == "pending")
        recent = sum(event["status"] == "settled" and now - 30 * DAY <= event["event_at"] <= now
                     for event in events)
        order = replace(TrustedOrder(**json.loads(row["facts"])), prior_refunds_cents=settled,
                        pending_refunds_cents=pending, refunds_30d=recent)
        return HistorySnapshot(self._generation(db), scenario, row["customer_id"], order,
                               VerifiedIssue(**json.loads(row["issue"])), events)

    def reserve(self, merchant: str, scenario: str, order_id: int, policy: MerchantPolicy,
                proposed_cents: int | None, key: str, generation: int) -> tuple[TrustedOrder, VerifiedIssue, ExecutionResult]:
        self._validate_mutation(key, generation)
        request = json.dumps([scenario, order_id, asdict(policy), proposed_cents], sort_keys=True)
        with self._transaction(write=True) as db:
            if self._generation(db) != generation:
                raise HistoryResetConflict("The demo history was reset. Refresh and try again.")
            saved = db.execute("""SELECT request, result FROM refund_executions
                                  WHERE merchant_id = ? AND idempotency_key = ?""", (merchant, key)).fetchone()
            if saved is not None:
                if saved["request"] != request:
                    raise DuplicateExecutionConflict("This execution ID was already used for a different refund request.")
                order, issue, result = json.loads(saved["result"])
                result["decision"] = Decision(**result["decision"])
                return (TrustedOrder(**order), VerifiedIssue(**issue),
                        replace(ExecutionResult(**result), duplicate_prevented=True))

            snapshot = self._snapshot(db, merchant, scenario, order_id)
            event = None

            def reserve_cash(number: int, cents: int) -> None:
                nonlocal event
                event = (number, cents)

            result = RewindClient(policy, merchant_id=merchant).execute_refund(
                order=snapshot.order, issue=snapshot.issue, proposed_cents=proposed_cents,
                execution_id=key, pay_tool=reserve_cash,
            )
            if event is not None:
                db.execute("""INSERT INTO refund_events
                              (merchant_id, scenario, order_id, event_id, amount_cents, instrument,
                               channel, status, event_at, idempotency_key, policy_version, decision_reason)
                              VALUES (?, ?, ?, ?, ?, 'cash_refund', 'chat', 'pending', ?, ?, ?, ?)""",
                           (merchant, scenario, event[0], uuid4().hex, event[1], int(time.time()), key,
                            result.decision.policy_version, result.decision.reason))
            payload = json.dumps([asdict(snapshot.order), asdict(snapshot.issue), asdict(result)])
            db.execute("""INSERT INTO refund_executions
                          (merchant_id, scenario, order_id, idempotency_key, request, result)
                          VALUES (?, ?, ?, ?, ?, ?)""", (merchant, scenario, order_id, key, request, payload))
            return snapshot.order, snapshot.issue, result

    @staticmethod
    def _validate_mutation(identifier: str, generation: int) -> None:
        if not isinstance(identifier, str) or not EXECUTION_ID_RE.fullmatch(identifier):
            raise ValueError("Reservation or execution ID must be 1 to 128 ASCII identifier characters.")
        if type(generation) is not int or generation < 1:
            raise ValueError("Send the current demo history generation.")

    def finish_reservation(self, merchant: str, key: str, status: str, generation: int) -> bool:
        """Finish a pending event once. Return False for a replay of the same outcome."""
        self._validate_mutation(key, generation)
        if status not in ("settled", "failed", "canceled"):
            raise ValueError("Choose a terminal refund status.")
        with self._transaction(write=True) as db:
            if self._generation(db) != generation:
                raise HistoryResetConflict("The demo history was reset. Refresh and try again.")
            event = db.execute("""
                SELECT event_id, status FROM refund_events
                WHERE merchant_id = ? AND idempotency_key = ?
            """, (merchant, key)).fetchone()
            if event is None:
                raise ReservationNotFound("No simulated reservation with that ID for this merchant.")
            if event["status"] == status:
                return False
            if event["status"] != "pending":
                raise ReservationTransitionConflict("This simulated reservation already has a different final status.")
            db.execute("UPDATE refund_events SET status = ?, event_at = ? WHERE merchant_id = ? AND event_id = ?",
                       (status, int(time.time()), merchant, event["event_id"]))
            return True

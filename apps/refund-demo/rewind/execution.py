"""Durable, SQLite-backed refund execution and reconciliation service.

SQLite coordinates single-host atomic reservation and idempotent replay; it is not
claimed to be a distributed exactly-once payment engine across multiple hosts.
"""

import json
import sqlite3
import time
from dataclasses import asdict
from threading import Event, Lock
from typing import Any, Callable
from uuid import uuid4

from .evidence import canonical_sha256
from .history import HistoryResetConflict, HistoryStore, UnresolvedProviderExecutionError
from .models import Decision, MerchantPolicy, TrustedOrder, VerifiedIssue
from .policy import format_usd
from .providers.base import (
    ProviderAuthError,
    ProviderNotFoundError,
    ProviderPaymentRef,
    ProviderRateLimitError,
    ProviderRefundRequest,
    ProviderRefundResponse,
    ProviderTransientError,
    ProviderUnknownError,
    ProviderValidationError,
    RefundProvider,
)
from .providers.stripe_test import map_stripe_refund_status, redact_secrets, resolve_fixture_ref
from .sdk_adapter import EXECUTION_ID_RE, DuplicateExecutionConflict, RewindClient

TERMINAL_STATES = frozenset({
    "blocked_review",
    "authorized_zero",
    "authorized_credit",
    "succeeded",
    "failed",
    "canceled",
})
HOLD_STATES = frozenset({
    "authorized",
    "submitting",
    "pending",
    "unknown",
    "manual_review_required",
})
RECONCILABLE_STATES = HOLD_STATES


class ProviderExecutionNotFound(LookupError):
    """No provider execution exists for this merchant and execution ID."""


def _stable_idempotency_key(merchant_id: str, execution_id: str) -> str:
    return f"rewind:{merchant_id}:{execution_id}"


def _build_fingerprint(
    *,
    merchant_id: str,
    scenario: str,
    order_id: int,
    issue_kind: str,
    currency: str,
    policy: MerchantPolicy,
    proposed_cents: int | None,
    provider_mode: str,
) -> str:
    return canonical_sha256({
        "merchant_id": merchant_id,
        "scenario": scenario,
        "order_id": order_id,
        "issue_kind": issue_kind,
        "currency": currency,
        "policy": asdict(policy),
        "proposed_cents": proposed_cents,
        "provider_mode": provider_mode,
    })


class ProviderExecutionService:
    """Coordinate policy evaluation, SQLite reservation, provider calls, and reconciliation."""

    def __init__(
        self,
        history: HistoryStore,
        provider: RefundProvider,
        *,
        fixture_loader: Callable[[], dict[str, ProviderPaymentRef]] | None = None,
        idempotency_retention_seconds: int = 86400,
        after_intent_commit_hook: Callable[[str], None] | None = None,
        after_provider_call_hook: Callable[[str, ProviderRefundResponse], None] | None = None,
    ):
        self.history = history
        self.provider = provider
        self._fixture_loader = fixture_loader or (lambda: {})
        self.idempotency_retention_seconds = idempotency_retention_seconds
        self._after_intent_commit_hook = after_intent_commit_hook
        self._after_provider_call_hook = after_provider_call_hook
        self._inflight_lock = Lock()
        self._inflight: dict[tuple[str, str], Event] = {}

    @staticmethod
    def _validate_inputs(execution_id: object, generation: object, proposed_cents: int | None) -> str:
        if not isinstance(execution_id, str) or not EXECUTION_ID_RE.fullmatch(execution_id):
            raise ValueError("Execution ID must be 1 to 128 ASCII identifier characters.")
        if type(generation) is not int or generation < 1:
            raise ValueError("Send the current demo history generation.")
        if proposed_cents is not None and (type(proposed_cents) is not int or proposed_cents < 0):
            raise ValueError("Proposed amount must be None or a nonnegative integer number of cents.")
        return execution_id

    @staticmethod
    def _append_event(
        db: sqlite3.Connection,
        merchant_id: str,
        execution_id: str,
        state: str,
        source: str,
        detail: str,
        now: int,
    ) -> None:
        db.execute(
            """INSERT INTO provider_execution_events
               (merchant_id, execution_id, state, source, detail, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (merchant_id, execution_id, state, source, detail, now),
        )

    def _resolve_target(self, merchant_id: str, scenario: str, order_id: int) -> ProviderPaymentRef | None:
        if self.provider.mode != "stripe_test":
            return None
        fixtures = self._fixture_loader()
        ref = resolve_fixture_ref(fixtures, merchant_id, scenario, order_id)
        if ref is None:
            raise ProviderValidationError(
                "No Stripe test payment mapping is configured for this order. Run stripe_setup.py first.",
                code="missing_payment_mapping",
            )
        return ref

    def _load_record(self, db: sqlite3.Connection, merchant_id: str, execution_id: str) -> dict[str, Any] | None:
        row = db.execute(
            "SELECT * FROM provider_executions WHERE merchant_id = ? AND execution_id = ?",
            (merchant_id, execution_id),
        ).fetchone()
        if row is None:
            return None
        events = [
            dict(event)
            for event in db.execute(
                """SELECT state, source, detail, created_at
                   FROM provider_execution_events
                   WHERE merchant_id = ? AND execution_id = ?
                   ORDER BY id ASC""",
                (merchant_id, execution_id),
            )
        ]
        return self._format_record(dict(row), events)

    @staticmethod
    def _format_record(row: dict[str, Any], events: list[dict[str, Any]]) -> dict[str, Any]:
        policy = MerchantPolicy(**json.loads(row["policy_snapshot"]))
        order = TrustedOrder(**json.loads(row["order_snapshot"]))
        issue = VerifiedIssue(**json.loads(row["issue_snapshot"]))
        decision_raw = json.loads(row["decision_json"])
        decision = Decision(**decision_raw)
        cents = decision.authorized_cents
        label = (
            format_usd(cents) + (" credit" if decision.instrument == "store_credit" else "")
            if cents is not None
            else "Needs review"
        )
        local_state = row["local_state"]
        provider_mode = row["provider_mode"]
        target_ref = json.loads(row["provider_target_ref"]) if row["provider_target_ref"] else None
        provider_refund_id = row["provider_refund_id"] if provider_mode == "stripe_test" else None
        return {
            "simulated": provider_mode == "simulated",
            "provider_mode": provider_mode,
            "merchant_id": row["merchant_id"],
            "execution_id": row["execution_id"],
            "idempotency_key": row["idempotency_key"],
            "scenario": row["scenario"],
            "order_id": row["order_id"],
            "currency": row["currency"],
            "generation": row["generation"],
            "policy": asdict(policy),
            "policy_version": policy.version,
            "policy_sha256": canonical_sha256({"merchant_id": row["merchant_id"], **asdict(policy)}),
            "order": asdict(order),
            "issue": asdict(issue),
            "proposed_cents": row["proposed_cents"],
            "authorized_cents": row["authorized_cents"],
            "decision": {**asdict(decision), "label": label},
            "local_state": local_state,
            "provider_called": row["attempt_count"] > 0 or provider_refund_id is not None,
            "provider_refund_id": provider_refund_id,
            "provider_status": row["provider_status"],
            "provider_target_ref": target_ref,
            "hold_active": local_state in HOLD_STATES and (row["authorized_cents"] or 0) > 0,
            "reconciliation_needed": local_state in HOLD_STATES,
            "error_code": row["error_code"],
            "error": row["error_message"],
            "attempt_count": row["attempt_count"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "submitted_at": row["submitted_at"],
            "settled_at": row["settled_at"],
            "timeline": events,
            "duplicate_prevented": False,
        }

    def get_execution(self, merchant_id: str, execution_id: str) -> dict[str, Any]:
        if not isinstance(execution_id, str) or not EXECUTION_ID_RE.fullmatch(execution_id):
            raise ValueError("Execution ID must be 1 to 128 ASCII identifier characters.")
        with self.history._transaction() as db:
            record = self._load_record(db, merchant_id, execution_id)
        if record is None:
            raise ProviderExecutionNotFound("No execution found with this ID for the selected merchant.")
        return record

    def _acquire_inflight(self, key: tuple[str, str]) -> tuple[Event | None, Event | None]:
        """Return (wait_event, own_event). Only one caller gets own_event."""
        with self._inflight_lock:
            existing = self._inflight.get(key)
            if existing is not None:
                return existing, None
            own = Event()
            self._inflight[key] = own
            return None, own

    def _release_inflight(self, key: tuple[str, str], own: Event) -> None:
        with self._inflight_lock:
            if self._inflight.get(key) is own:
                self._inflight.pop(key, None)
            own.set()

    def execute(
        self,
        *,
        merchant_id: str,
        scenario: str,
        order_id: int,
        policy: MerchantPolicy,
        proposed_cents: int | None,
        execution_id: str,
        generation: int,
    ) -> dict[str, Any]:
        self._validate_inputs(execution_id, generation, proposed_cents)
        currency = "usd"
        inflight_key = (merchant_id, execution_id)

        while True:
            wait_event, own_event = self._acquire_inflight(inflight_key)
            if wait_event is None:
                break
            wait_event.wait(timeout=30)

        try:
            now = int(time.time())
            claim_submission = False
            request_obj: ProviderRefundRequest | None = None
            target_ref: ProviderPaymentRef | None = None

            with self.history._transaction(write=True) as db:
                current_gen = self.history._generation(db)
                existing = db.execute(
                    "SELECT * FROM provider_executions WHERE merchant_id = ? AND execution_id = ?",
                    (merchant_id, execution_id),
                ).fetchone()

                if existing is not None:
                    if existing["generation"] != generation and existing["provider_mode"] == "simulated":
                        raise HistoryResetConflict("The demo history was reset. Refresh and try again.")
                    expected_fp = _build_fingerprint(
                        merchant_id=merchant_id,
                        scenario=scenario,
                        order_id=order_id,
                        issue_kind=existing["issue_kind"],
                        currency=currency,
                        policy=policy,
                        proposed_cents=proposed_cents,
                        provider_mode=existing["provider_mode"],
                    )
                    if existing["request_fingerprint"] != expected_fp:
                        raise DuplicateExecutionConflict(
                            "This execution ID was already used for a different refund request."
                        )
                    state = existing["local_state"]
                    if state in TERMINAL_STATES or state in ("pending", "submitting", "manual_review_required"):
                        record = self._load_record(db, merchant_id, execution_id)
                        assert record is not None
                        record["duplicate_prevented"] = True
                        return record

                    # Crash recovery path for 'authorized' (crashed before submit) or 'unknown' (timeout/ambiguity).
                    if existing["provider_mode"] != self.provider.mode:
                        raise ProviderValidationError(
                            f"Execution was created in {existing['provider_mode']} mode; switch modes to reconcile.",
                            code="provider_mode_mismatch",
                        )
                    if existing["idempotency_expires_at"] and now > existing["idempotency_expires_at"]:
                        db.execute(
                            """UPDATE provider_executions
                               SET local_state = 'manual_review_required',
                                   error_code = 'idempotency_window_expired',
                                   error_message = 'Idempotency window expired; reconcile before taking action.',
                                   updated_at = ?
                               WHERE merchant_id = ? AND execution_id = ? AND local_state IN ('authorized', 'unknown')""",
                            (now, merchant_id, execution_id),
                        )
                        self._append_event(
                            db,
                            merchant_id,
                            execution_id,
                            "manual_review_required",
                            "recovery",
                            "Idempotency retention window expired; hold retained for manual review.",
                            now,
                        )
                        record = self._load_record(db, merchant_id, execution_id)
                        assert record is not None
                        record["duplicate_prevented"] = True
                        return record

                    cursor = db.execute(
                        """UPDATE provider_executions
                           SET local_state = 'submitting', attempt_count = attempt_count + 1,
                               submitted_at = COALESCE(submitted_at, ?), updated_at = ?
                           WHERE merchant_id = ? AND execution_id = ? AND local_state IN ('authorized', 'unknown')""",
                        (now, now, merchant_id, execution_id),
                    )
                    if cursor.rowcount == 1:
                        claim_submission = True
                        target_dict = json.loads(existing["provider_target_ref"]) if existing["provider_target_ref"] else None
                        target_ref = ProviderPaymentRef(**target_dict) if target_dict else None
                        request_obj = ProviderRefundRequest(
                            merchant_id=merchant_id,
                            execution_id=execution_id,
                            scenario=existing["scenario"],
                            order_id=existing["order_id"],
                            amount_cents=existing["authorized_cents"],
                            currency=existing["currency"],
                            idempotency_key=existing["idempotency_key"],
                            policy_version=json.loads(existing["policy_snapshot"])["version"],
                            target=target_ref,
                        )
                        self._append_event(
                            db,
                            merchant_id,
                            execution_id,
                            "submitting",
                            "recovery",
                            f"Recovering {state} execution using original idempotency key.",
                            now,
                        )
                    else:
                        record = self._load_record(db, merchant_id, execution_id)
                        assert record is not None
                        record["duplicate_prevented"] = True
                        return record
                else:
                    if current_gen != generation:
                        raise HistoryResetConflict("The demo history was reset. Refresh and try again.")
                    snapshot = self.history._snapshot(db, merchant_id, scenario, order_id)
                    fingerprint = _build_fingerprint(
                        merchant_id=merchant_id,
                        scenario=scenario,
                        order_id=order_id,
                        issue_kind=snapshot.issue.kind,
                        currency=currency,
                        policy=policy,
                        proposed_cents=proposed_cents,
                        provider_mode=self.provider.mode,
                    )
                    decision = RewindClient(policy, merchant_id=merchant_id).authorize_refund(
                        order=snapshot.order,
                        issue=snapshot.issue,
                        proposed_cents=proposed_cents,
                    )
                    idempotency_key = _stable_idempotency_key(merchant_id, execution_id)
                    reservation_event_id: str | None = None
                    if decision.status != "authorized" or decision.authorized_cents is None:
                        initial_state = "blocked_review"
                        detail = f"No provider call: {decision.explanation}"
                    elif decision.instrument == "store_credit":
                        initial_state = "authorized_credit"
                        detail = "No provider call: store credit authorized."
                    elif decision.authorized_cents == 0:
                        initial_state = "authorized_zero"
                        detail = "No provider call: zero remaining entitlement."
                    else:
                        target_ref = self._resolve_target(merchant_id, scenario, order_id)
                        reservation_event_id = uuid4().hex
                        db.execute(
                            """INSERT INTO refund_events
                               (merchant_id, scenario, order_id, event_id, amount_cents, instrument,
                                channel, status, event_at, idempotency_key, policy_version, decision_reason)
                               VALUES (?, ?, ?, ?, ?, 'cash_refund', 'provider', 'pending', ?, ?, ?, ?)""",
                            (
                                merchant_id,
                                scenario,
                                order_id,
                                reservation_event_id,
                                decision.authorized_cents,
                                now,
                                idempotency_key,
                                decision.policy_version,
                                decision.reason,
                            ),
                        )
                        initial_state = "authorized"
                        detail = f"Authorized {format_usd(decision.authorized_cents)} under policy v{decision.policy_version}; reservation committed."
                        claim_submission = True
                        request_obj = ProviderRefundRequest(
                            merchant_id=merchant_id,
                            execution_id=execution_id,
                            scenario=scenario,
                            order_id=order_id,
                            amount_cents=decision.authorized_cents,
                            currency=currency,
                            idempotency_key=idempotency_key,
                            policy_version=decision.policy_version,
                            target=target_ref,
                        )

                    expires_at = (
                        now + self.idempotency_retention_seconds
                        if self.provider.mode == "stripe_test" and claim_submission
                        else None
                    )
                    db.execute(
                        """INSERT INTO provider_executions
                           (merchant_id, execution_id, scenario, order_id, issue_kind, currency,
                            generation, request_fingerprint, provider_mode, idempotency_key,
                            provider_target_ref, policy_snapshot, order_snapshot, issue_snapshot,
                            decision_json, proposed_cents, authorized_cents, local_state,
                            reservation_event_id, attempt_count, idempotency_expires_at,
                            created_at, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            merchant_id,
                            execution_id,
                            scenario,
                            order_id,
                            snapshot.issue.kind,
                            currency,
                            generation,
                            fingerprint,
                            self.provider.mode,
                            idempotency_key,
                            json.dumps(asdict(target_ref)) if target_ref else None,
                            json.dumps(asdict(policy), sort_keys=True),
                            json.dumps(asdict(snapshot.order), sort_keys=True),
                            json.dumps(asdict(snapshot.issue), sort_keys=True),
                            json.dumps(asdict(decision), sort_keys=True),
                            proposed_cents,
                            decision.authorized_cents,
                            initial_state,
                            reservation_event_id,
                            0,
                            expires_at,
                            now,
                            now,
                        ),
                    )
                    self._append_event(db, merchant_id, execution_id, initial_state, "policy", detail, now)
                    if not claim_submission:
                        record = self._load_record(db, merchant_id, execution_id)
                        assert record is not None
                        return record

            # Intent and reservation are now committed on disk BEFORE any provider network call.
            if self._after_intent_commit_hook is not None:
                self._after_intent_commit_hook(execution_id)

            assert request_obj is not None
            return self._submit_to_provider(request_obj, is_recovery=(existing is not None))
        finally:
            if own_event is not None:
                self._release_inflight(inflight_key, own_event)

    def _submit_to_provider(self, request_obj: ProviderRefundRequest, *, is_recovery: bool) -> dict[str, Any]:
        now = int(time.time())
        if not is_recovery:
            # Transition authorized -> submitting atomically before calling provider.
            with self.history._transaction(write=True) as db:
                cursor = db.execute(
                    """UPDATE provider_executions
                       SET local_state = 'submitting', attempt_count = attempt_count + 1,
                           submitted_at = COALESCE(submitted_at, ?), updated_at = ?
                       WHERE merchant_id = ? AND execution_id = ? AND local_state = 'authorized'""",
                    (now, now, request_obj.merchant_id, request_obj.execution_id),
                )
                if cursor.rowcount != 1:
                    record = self._load_record(db, request_obj.merchant_id, request_obj.execution_id)
                    assert record is not None
                    record["duplicate_prevented"] = True
                    return record
                self._append_event(
                    db,
                    request_obj.merchant_id,
                    request_obj.execution_id,
                    "submitting",
                    "provider_submit",
                    f"Submitting {format_usd(request_obj.amount_cents)} refund to {self.provider.mode}.",
                    now,
                )

        # Perform provider network calls outside SQLite write transactions.
        response: ProviderRefundResponse | None = None
        if is_recovery:
            try:
                response = self.provider.find_refund_by_execution(request_obj)
            except (ProviderRateLimitError, ProviderTransientError, ProviderUnknownError,
                    ProviderValidationError, ProviderAuthError) as exc:
                return self._record_unknown(
                    request_obj.merchant_id,
                    request_obj.execution_id,
                    error_code=exc.code,
                    error_message=redact_secrets(str(exc)),
                    source="recovery",
                )
            except Exception as exc:
                return self._record_unknown(
                    request_obj.merchant_id,
                    request_obj.execution_id,
                    error_code="unexpected_provider_error",
                    error_message=redact_secrets(
                        f"Unexpected error checking provider during recovery ({type(exc).__name__}); hold retained."
                    ),
                    source="recovery",
                )

        if response is None and request_obj.target is not None:
            try:
                self.provider.verify_payment_target(
                    request_obj.target,
                    expected_merchant_id=request_obj.merchant_id,
                    expected_currency=request_obj.currency,
                    min_paid_cents=request_obj.amount_cents,
                )
            except Exception as exc:
                code = redact_secrets(getattr(exc, "code", None) or "preflight_verification_failed")
                if not is_recovery:
                    # Pre-flight verification is read-only and create_refund has not been called yet,
                    # so releasing the hold avoids stranding a stale pending reservation.
                    msg = redact_secrets(str(exc)) if hasattr(exc, "code") else (
                        f"Pre-flight payment verification failed ({type(exc).__name__}) before refund submission; hold released."
                    )
                    return self._record_failure(
                        request_obj.merchant_id,
                        request_obj.execution_id,
                        state="failed",
                        error_code=code,
                        error_message=msg,
                        source="preflight_verify",
                    )
                return self._record_unknown(
                    request_obj.merchant_id,
                    request_obj.execution_id,
                    error_code=code,
                    error_message=redact_secrets(
                        f"Payment verification failed during recovery ({type(exc).__name__}); hold retained."
                    ),
                    source="recovery",
                )

        if response is None:
            try:
                response = self.provider.create_refund(request_obj)
            except (ProviderValidationError, ProviderAuthError) as exc:
                return self._record_failure(
                    request_obj.merchant_id,
                    request_obj.execution_id,
                    state="failed",
                    error_code=exc.code,
                    error_message=redact_secrets(str(exc)),
                    source="provider_submit",
                )
            except (ProviderRateLimitError, ProviderTransientError, ProviderUnknownError) as exc:
                return self._record_unknown(
                    request_obj.merchant_id,
                    request_obj.execution_id,
                    error_code=exc.code,
                    error_message=redact_secrets(str(exc)),
                    source="provider_submit",
                )
            except Exception:
                return self._record_unknown(
                    request_obj.merchant_id,
                    request_obj.execution_id,
                    error_code="unexpected_provider_error",
                    error_message="Unexpected error contacting provider; hold retained pending reconciliation.",
                    source="provider_submit",
                )

        if self._after_provider_call_hook is not None:
            self._after_provider_call_hook(request_obj.execution_id, response)

        return self._apply_provider_response(
            request_obj.merchant_id,
            request_obj.execution_id,
            expected_cents=request_obj.amount_cents,
            expected_currency=request_obj.currency,
            response=response,
            source="provider_submit",
        )

    def _apply_provider_response(
        self,
        merchant_id: str,
        execution_id: str,
        *,
        expected_cents: int,
        expected_currency: str,
        response: ProviderRefundResponse,
        source: str,
    ) -> dict[str, Any]:
        if response.livemode:
            return self._record_unknown(
                merchant_id,
                execution_id,
                error_code="live_mode_rejected",
                error_message="Rejected live-mode provider response; hold retained for review.",
                source=source,
            )
        if response.currency.lower() != expected_currency.lower() or response.amount_cents != expected_cents:
            return self._record_unknown(
                merchant_id,
                execution_id,
                error_code="response_mismatch",
                error_message="Provider response amount or currency did not match authorized intent.",
                source=source,
            )

        now = int(time.time())
        next_state = response.status
        provider_refund_id = response.provider_refund_id if response.provider == "stripe_test" else None

        with self.history._transaction(write=True) as db:
            row = db.execute(
                "SELECT local_state, reservation_event_id FROM provider_executions WHERE merchant_id = ? AND execution_id = ?",
                (merchant_id, execution_id),
            ).fetchone()
            if row is None:
                raise ProviderExecutionNotFound("Execution record disappeared.")
            current_state = row["local_state"]
            if current_state in TERMINAL_STATES:
                # Never overwrite a previously settled/terminal state from a stale update.
                self._append_event(
                    db,
                    merchant_id,
                    execution_id,
                    current_state,
                    source,
                    f"Ignored {next_state} update because execution is already {current_state}.",
                    now,
                )
                record = self._load_record(db, merchant_id, execution_id)
                assert record is not None
                return record

            settled_at = now if next_state == "succeeded" else None
            db.execute(
                """UPDATE provider_executions
                   SET local_state = ?,
                       provider_refund_id = COALESCE(?, provider_refund_id),
                       provider_status = ?,
                       error_code = NULL,
                       error_message = NULL,
                       settled_at = COALESCE(settled_at, ?),
                       updated_at = ?
                   WHERE merchant_id = ? AND execution_id = ? AND local_state NOT IN ('succeeded', 'failed', 'canceled')""",
                (next_state, provider_refund_id, response.raw_status, settled_at, now, merchant_id, execution_id),
            )
            event_id = row["reservation_event_id"]
            if event_id:
                if next_state == "succeeded":
                    db.execute(
                        "UPDATE refund_events SET status = 'settled', event_at = ? WHERE merchant_id = ? AND event_id = ? AND status = 'pending'",
                        (now, merchant_id, event_id),
                    )
                elif next_state in ("failed", "canceled"):
                    db.execute(
                        "UPDATE refund_events SET status = ?, event_at = ? WHERE merchant_id = ? AND event_id = ? AND status = 'pending'",
                        (next_state, now, merchant_id, event_id),
                    )
            detail = (
                f"Provider status: {response.raw_status}"
                + (f" ({provider_refund_id})" if provider_refund_id else " (simulated)")
            )
            self._append_event(db, merchant_id, execution_id, next_state, source, detail, now)
            record = self._load_record(db, merchant_id, execution_id)
            assert record is not None
            return record

    def _record_failure(
        self,
        merchant_id: str,
        execution_id: str,
        *,
        state: str,
        error_code: str,
        error_message: str,
        source: str,
    ) -> dict[str, Any]:
        now = int(time.time())
        with self.history._transaction(write=True) as db:
            row = db.execute(
                "SELECT local_state, reservation_event_id FROM provider_executions WHERE merchant_id = ? AND execution_id = ?",
                (merchant_id, execution_id),
            ).fetchone()
            if row is None:
                raise ProviderExecutionNotFound("Execution record disappeared.")
            if row["local_state"] not in TERMINAL_STATES:
                db.execute(
                    """UPDATE provider_executions
                       SET local_state = ?, error_code = ?, error_message = ?, updated_at = ?
                       WHERE merchant_id = ? AND execution_id = ?""",
                    (state, error_code, error_message, now, merchant_id, execution_id),
                )
                if row["reservation_event_id"]:
                    db.execute(
                        "UPDATE refund_events SET status = 'failed', event_at = ? WHERE merchant_id = ? AND event_id = ? AND status = 'pending'",
                        (now, merchant_id, row["reservation_event_id"]),
                    )
                self._append_event(db, merchant_id, execution_id, state, source, error_message, now)
            record = self._load_record(db, merchant_id, execution_id)
            assert record is not None
            return record

    def _record_unknown(
        self,
        merchant_id: str,
        execution_id: str,
        *,
        error_code: str,
        error_message: str,
        source: str,
        state: str = "unknown",
    ) -> dict[str, Any]:
        now = int(time.time())
        with self.history._transaction(write=True) as db:
            row = db.execute(
                "SELECT local_state FROM provider_executions WHERE merchant_id = ? AND execution_id = ?",
                (merchant_id, execution_id),
            ).fetchone()
            if row is None:
                raise ProviderExecutionNotFound("Execution record disappeared.")
            if row["local_state"] not in TERMINAL_STATES:
                db.execute(
                    """UPDATE provider_executions
                       SET local_state = ?, error_code = ?, error_message = ?, updated_at = ?
                       WHERE merchant_id = ? AND execution_id = ?""",
                    (state, error_code, error_message, now, merchant_id, execution_id),
                )
                self._append_event(db, merchant_id, execution_id, state, source, error_message, now)
            record = self._load_record(db, merchant_id, execution_id)
            assert record is not None
            return record

    def reconcile(self, merchant_id: str, execution_id: str, *, allow_resubmit: bool = False) -> dict[str, Any]:
        """Reconcile a non-terminal provider execution without creating new refunds by default."""
        if not isinstance(execution_id, str) or not EXECUTION_ID_RE.fullmatch(execution_id):
            raise ValueError("Execution ID must be 1 to 128 ASCII identifier characters.")

        inflight_key = (merchant_id, execution_id)
        wait_event, own_event = self._acquire_inflight(inflight_key)
        if wait_event is not None:
            wait_event.wait(timeout=30)
            return self.get_execution(merchant_id, execution_id)

        try:
            with self.history._transaction() as db:
                row = db.execute(
                    "SELECT * FROM provider_executions WHERE merchant_id = ? AND execution_id = ?",
                    (merchant_id, execution_id),
                ).fetchone()
                if row is None:
                    raise ProviderExecutionNotFound("No execution found with this ID for the selected merchant.")
                record = self._load_record(db, merchant_id, execution_id)
                assert record is not None
                if row["local_state"] in TERMINAL_STATES:
                    return record

            if row["provider_mode"] != self.provider.mode:
                raise ProviderValidationError(
                    f"Execution was created in {row['provider_mode']} mode; enable {row['provider_mode']} to reconcile.",
                    code="provider_mode_mismatch",
                )

            now = int(time.time())
            target_dict = json.loads(row["provider_target_ref"]) if row["provider_target_ref"] else None
            target_ref = ProviderPaymentRef(**target_dict) if target_dict else None
            policy_version = json.loads(row["policy_snapshot"])["version"]
            request_obj = ProviderRefundRequest(
                merchant_id=merchant_id,
                execution_id=execution_id,
                scenario=row["scenario"],
                order_id=row["order_id"],
                amount_cents=row["authorized_cents"],
                currency=row["currency"],
                idempotency_key=row["idempotency_key"],
                policy_version=policy_version,
                target=target_ref,
            )

            try:
                response: ProviderRefundResponse | None = None
                if row["provider_refund_id"]:
                    response = self.provider.retrieve_refund(
                        row["provider_refund_id"],
                        expected_merchant_id=merchant_id,
                        expected_currency=row["currency"],
                    )
                else:
                    response = self.provider.find_refund_by_execution(request_obj)
                    if response is None:
                        if row["idempotency_expires_at"] and now > row["idempotency_expires_at"]:
                            return self._record_unknown(
                                merchant_id,
                                execution_id,
                                error_code="idempotency_window_expired",
                                error_message="Idempotency window expired; hold retained for manual review.",
                                source="reconcile",
                                state="manual_review_required",
                            )
                        if allow_resubmit and row["local_state"] in ("authorized", "unknown", "submitting"):
                            if target_ref is not None:
                                self.provider.verify_payment_target(
                                    target_ref,
                                    expected_merchant_id=merchant_id,
                                    expected_currency=row["currency"],
                                    min_paid_cents=row["authorized_cents"],
                                )
                            response = self.provider.create_refund(request_obj)
            except ProviderNotFoundError as exc:
                return self._record_unknown(
                    merchant_id,
                    execution_id,
                    error_code=exc.code,
                    error_message="Provider refund reference not found yet; hold retained.",
                    source="reconcile",
                )
            except (ProviderValidationError, ProviderAuthError) as exc:
                if row["provider_refund_id"] is None and row["local_state"] == "authorized":
                    return self._record_failure(
                        merchant_id,
                        execution_id,
                        state="failed",
                        error_code=exc.code,
                        error_message=redact_secrets(str(exc)),
                        source="reconcile",
                    )
                return self._record_unknown(
                    merchant_id,
                    execution_id,
                    error_code=exc.code,
                    error_message=redact_secrets(str(exc)),
                    source="reconcile",
                    state="manual_review_required",
                )
            except (ProviderRateLimitError, ProviderTransientError, ProviderUnknownError) as exc:
                return self._record_unknown(
                    merchant_id,
                    execution_id,
                    error_code=exc.code,
                    error_message=redact_secrets(str(exc)),
                    source="reconcile",
                )
            except Exception as exc:
                return self._record_unknown(
                    merchant_id,
                    execution_id,
                    error_code="unexpected_provider_error",
                    error_message=redact_secrets(
                        f"Unexpected provider error ({type(exc).__name__}); hold retained pending reconciliation."
                    ),
                    source="reconcile",
                )

            if response is None:
                return self._record_unknown(
                    merchant_id,
                    execution_id,
                    error_code="not_found",
                    error_message="No matching refund found at provider yet; hold and original idempotency key retained.",
                    source="reconcile",
                )

            return self._apply_provider_response(
                merchant_id,
                execution_id,
                expected_cents=row["authorized_cents"],
                expected_currency=row["currency"],
                response=response,
                source="reconcile",
            )
        finally:
            if own_event is not None:
                self._release_inflight(inflight_key, own_event)

    def apply_webhook_event(self, event: dict[str, Any]) -> dict[str, Any]:
        """Deduplicate and apply a verified Stripe test-mode refund webhook event."""
        if event.get("livemode") is not False:
            raise ProviderValidationError("Live-mode webhook events are rejected.", code="live_mode_rejected", status=400)
        event_id = str(event.get("id") or "")
        event_type = str(event.get("type") or "")
        if not event_id or not event_type:
            raise ProviderValidationError("Webhook event is missing id or type.", code="invalid_event", status=400)

        data_obj = (event.get("data") or {}).get("object")
        if not isinstance(data_obj, dict):
            data_obj = {}
        refund_id = data_obj.get("id") if data_obj.get("object") == "refund" else None
        now = int(time.time())

        with self.history._transaction(write=True) as db:
            seen = db.execute(
                "SELECT 1 FROM provider_webhook_events WHERE provider = 'stripe_test' AND event_id = ?",
                (event_id,),
            ).fetchone()
            if seen is not None:
                return {"received": True, "duplicate": True, "applied": False}

            db.execute(
                """INSERT INTO provider_webhook_events
                   (provider, event_id, event_type, provider_refund_id, received_at)
                   VALUES ('stripe_test', ?, ?, ?, ?)""",
                (event_id, event_type, refund_id, now),
            )

            if data_obj.get("object") != "refund":
                return {"received": True, "duplicate": False, "applied": False, "reason": "ignored_event_type"}
            if data_obj.get("livemode") not in (None, False):
                raise ProviderValidationError("Live-mode webhook refund object rejected.", code="live_mode_rejected", status=400)
            for parent_key in ("payment_intent", "charge"):
                parent = data_obj.get(parent_key)
                if isinstance(parent, dict) and parent.get("livemode") not in (None, False):
                    raise ProviderValidationError("Live-mode webhook parent object rejected.", code="live_mode_rejected", status=400)

            metadata = data_obj.get("metadata") if isinstance(data_obj.get("metadata"), dict) else {}
            row = None
            if refund_id:
                row = db.execute(
                    "SELECT * FROM provider_executions WHERE provider_mode = 'stripe_test' AND provider_refund_id = ?",
                    (refund_id,),
                ).fetchone()
            if row is None and metadata.get("rewind_merchant_id") and metadata.get("rewind_execution_id"):
                row = db.execute(
                    """SELECT * FROM provider_executions
                       WHERE provider_mode = 'stripe_test' AND merchant_id = ? AND execution_id = ?""",
                    (metadata["rewind_merchant_id"], metadata["rewind_execution_id"]),
                ).fetchone()

            if row is None:
                return {"received": True, "duplicate": False, "applied": False, "reason": "unknown_refund"}

            if row["provider_refund_id"] and refund_id and row["provider_refund_id"] != refund_id:
                self._append_event(
                    db,
                    row["merchant_id"],
                    row["execution_id"],
                    row["local_state"],
                    "webhook",
                    f"Ignored webhook {event_id}: refund ID mismatch.",
                    now,
                )
                return {"received": True, "duplicate": False, "applied": False, "reason": "refund_id_mismatch"}

            currency = str(data_obj.get("currency") or "").lower()
            raw_amount = data_obj.get("amount")
            if type(raw_amount) is not int or currency != row["currency"] or raw_amount != row["authorized_cents"]:
                self._append_event(
                    db,
                    row["merchant_id"],
                    row["execution_id"],
                    row["local_state"],
                    "webhook",
                    f"Ignored webhook {event_id}: amount/currency mismatch.",
                    now,
                )
                return {"received": True, "duplicate": False, "applied": False, "reason": "mismatch"}

            raw_status = str(data_obj.get("status") or "unknown")
            mapped = map_stripe_refund_status(raw_status)
            if row["local_state"] in TERMINAL_STATES:
                self._append_event(
                    db,
                    row["merchant_id"],
                    row["execution_id"],
                    row["local_state"],
                    "webhook",
                    f"Ignored stale webhook {event_id} ({raw_status}); already {row['local_state']}.",
                    now,
                )
                return {"received": True, "duplicate": False, "applied": False, "reason": "already_terminal"}

            settled_at = now if mapped == "succeeded" else None
            db.execute(
                """UPDATE provider_executions
                   SET local_state = ?,
                       provider_refund_id = COALESCE(provider_refund_id, ?),
                       provider_status = ?,
                       error_code = NULL,
                       error_message = NULL,
                       settled_at = COALESCE(settled_at, ?),
                       updated_at = ?
                   WHERE merchant_id = ? AND execution_id = ? AND local_state NOT IN ('succeeded', 'failed', 'canceled')""",
                (mapped, refund_id, raw_status, settled_at, now, row["merchant_id"], row["execution_id"]),
            )
            if row["reservation_event_id"]:
                if mapped == "succeeded":
                    db.execute(
                        "UPDATE refund_events SET status = 'settled', event_at = ? WHERE merchant_id = ? AND event_id = ? AND status = 'pending'",
                        (now, row["merchant_id"], row["reservation_event_id"]),
                    )
                elif mapped in ("failed", "canceled"):
                    db.execute(
                        "UPDATE refund_events SET status = ?, event_at = ? WHERE merchant_id = ? AND event_id = ? AND status = 'pending'",
                        (mapped, now, row["merchant_id"], row["reservation_event_id"]),
                    )
            self._append_event(
                db,
                row["merchant_id"],
                row["execution_id"],
                mapped,
                "webhook",
                f"Webhook {event_type} ({event_id}) -> {raw_status}.",
                now,
            )
            return {
                "received": True,
                "duplicate": False,
                "applied": True,
                "merchant_id": row["merchant_id"],
                "execution_id": row["execution_id"],
                "local_state": mapped,
            }

    def cleanup_local_records(self, merchant_id: str | None = None) -> int:
        """Explicitly remove resolved local provider execution rows after checking for unresolved ones."""
        with self.history._transaction(write=True) as db:
            unresolved_query = """
                SELECT COUNT(*) FROM provider_executions
                WHERE provider_mode = 'stripe_test'
                  AND local_state IN ('authorized', 'submitting', 'pending', 'unknown', 'manual_review_required')
            """
            params: tuple[Any, ...] = ()
            if merchant_id is not None:
                unresolved_query += " AND merchant_id = ?"
                params = (merchant_id,)
            if db.execute(unresolved_query, params).fetchone()[0]:
                raise UnresolvedProviderExecutionError(
                    "Unresolved Stripe test executions exist; reconcile them before cleaning local records."
                )
            if merchant_id is not None:
                db.execute("DELETE FROM provider_execution_events WHERE merchant_id = ?", (merchant_id,))
                deleted = db.execute("DELETE FROM provider_executions WHERE merchant_id = ?", (merchant_id,)).rowcount
            else:
                db.execute("DELETE FROM provider_execution_events")
                deleted = db.execute("DELETE FROM provider_executions").rowcount
            return deleted

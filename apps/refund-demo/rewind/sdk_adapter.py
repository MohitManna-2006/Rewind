"""Minimal local Python adapter around Rewind's deterministic refund policy engine."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from threading import Event, Lock

from .models import AgentProposal, Decision, LiveReviewReason, MerchantPolicy, TrustedOrder, VerifiedIssue
from .policy import evaluate_refund, format_usd

EXECUTION_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


class DuplicateExecutionConflict(ValueError):
    """Raised when an execution ID is reused with different transaction or policy inputs."""


@dataclass(frozen=True)
class ExecutionResult:
    decision: Decision
    paid_cents: int | None
    payment_executed: bool
    execution_count: int
    duplicate_prevented: bool
    execution_id: str | None
    message: str


class ExecutionStore:
    """Thread-safe in-memory idempotency ledger for simulated refund executions."""

    def __init__(self, max_entries: int = 2048):
        self._lock = Lock()
        self._completed: dict[str, tuple[tuple, ExecutionResult]] = {}
        self._in_flight: dict[str, Event] = {}
        self._max_entries = max_entries

    def clear(self) -> None:
        with self._lock:
            self._completed.clear()

    def run(
        self,
        execution_id: str,
        fingerprint: tuple,
        execute_fn: Callable[[], ExecutionResult],
    ) -> ExecutionResult:
        if not isinstance(execution_id, str) or not EXECUTION_ID_RE.fullmatch(execution_id):
            raise ValueError("Execution ID must be 1 to 128 ASCII identifier characters.")

        while True:
            wait_event: Event | None = None
            with self._lock:
                if execution_id in self._completed:
                    stored_fp, stored_result = self._completed[execution_id]
                    if stored_fp != fingerprint:
                        raise DuplicateExecutionConflict(
                            "This execution ID was already used for a different enforcement check."
                        )
                    return ExecutionResult(
                        decision=stored_result.decision,
                        paid_cents=stored_result.paid_cents,
                        payment_executed=stored_result.payment_executed,
                        execution_count=stored_result.execution_count,
                        duplicate_prevented=True,
                        execution_id=execution_id,
                        message=stored_result.message,
                    )
                if execution_id in self._in_flight:
                    wait_event = self._in_flight[execution_id]
                else:
                    own_event = Event()
                    self._in_flight[execution_id] = own_event
                    break
            wait_event.wait(timeout=10)

        try:
            result = execute_fn()
        except BaseException:
            with self._lock:
                self._in_flight.pop(execution_id, None)
                own_event.set()
            raise

        with self._lock:
            self._in_flight.pop(execution_id, None)
            if len(self._completed) >= self._max_entries:
                oldest = next(iter(self._completed))
                del self._completed[oldest]
            self._completed[execution_id] = (fingerprint, result)
            own_event.set()
        return result


class RewindClient:
    """Local enforcement boundary wrapping evaluate_refund (simulated payouts only)."""

    def __init__(
        self,
        policy: MerchantPolicy,
        *,
        store: ExecutionStore | None = None,
        merchant_id: str = "demo-kitchen",
    ):
        if not isinstance(policy, MerchantPolicy):
            raise TypeError("policy must be a MerchantPolicy instance.")
        if not isinstance(merchant_id, str) or not merchant_id.strip():
            raise ValueError("merchant_id must be a non-empty string.")
        self.policy = policy
        self.store = store
        self.merchant_id = merchant_id

    @staticmethod
    def _validate_proposal(proposed_cents: int | None) -> None:
        if proposed_cents is not None and (type(proposed_cents) is not int or proposed_cents < 0):
            raise ValueError("Proposed amount must be None or a nonnegative integer number of cents.")

    def authorize_refund(
        self,
        *,
        order: TrustedOrder,
        issue: VerifiedIssue,
        proposed_cents: int | None,
        review: LiveReviewReason | None = None,
    ) -> Decision:
        """Evaluate the agent proposal against verified facts and active merchant policy."""
        self._validate_proposal(proposed_cents)
        effective_review = "missing_recommendation" if review is None and proposed_cents is None else review
        return evaluate_refund(
            order,
            issue,
            self.policy,
            AgentProposal(proposed_cents),
            review=effective_review,
        )

    def execute_refund(
        self,
        *,
        order: TrustedOrder,
        issue: VerifiedIssue,
        proposed_cents: int | None,
        pay_tool: Callable[[int, int], object],
        review: LiveReviewReason | None = None,
        execution_id: str | None = None,
    ) -> ExecutionResult:
        """Invoke pay_tool only when Rewind authorizes an integer payout amount."""
        if not callable(pay_tool):
            raise TypeError("pay_tool must be callable.")
        self._validate_proposal(proposed_cents)

        def run_once() -> ExecutionResult:
            decision = self.authorize_refund(
                order=order,
                issue=issue,
                proposed_cents=proposed_cents,
                review=review,
            )
            if decision.status != "authorized" or decision.authorized_cents is None:
                return ExecutionResult(
                    decision=decision,
                    paid_cents=None,
                    payment_executed=False,
                    execution_count=0,
                    duplicate_prevented=False,
                    execution_id=execution_id,
                    message=f"Blocked payment tool: {decision.explanation}",
                )
            if decision.instrument == "store_credit":
                return ExecutionResult(decision, None, False, 0, False, execution_id,
                                       "Store credit authorized; cash payout callback not invoked.")
            if decision.authorized_cents == 0:
                return ExecutionResult(decision, None, False, 0, False, execution_id,
                                       "Zero refund authorized; no cash payout needed.")
            pay_tool(order.number, decision.authorized_cents)
            return ExecutionResult(
                decision=decision,
                paid_cents=decision.authorized_cents,
                payment_executed=True,
                execution_count=1,
                duplicate_prevented=False,
                execution_id=execution_id,
                message=f"Authorized {format_usd(decision.authorized_cents)} under policy v{decision.policy_version}",
            )

        if execution_id is not None and self.store is not None:
            fingerprint = (self.merchant_id, order, issue, self.policy, proposed_cents, review)
            return self.store.run(execution_id, fingerprint, run_once)
        if execution_id is not None and (not isinstance(execution_id, str) or not EXECUTION_ID_RE.fullmatch(execution_id)):
            raise ValueError("Execution ID must be 1 to 128 ASCII identifier characters.")
        return run_once()


def describe_enforcement_outcome(
    proposed_cents: int | None,
    result: ExecutionResult,
) -> tuple[str, str, str]:
    """Classify the delta between unprotected agent execution and Rewind enforcement."""
    decision = result.decision
    if decision.status != "authorized" or decision.authorized_cents is None:
        if proposed_cents is None:
            return (
                "missing_proposal",
                "Missing proposal · Payment blocked",
                "No refund amount was proposed. Rewind routed to human review and blocked simulated payment.",
            )
        detail = (
            f"Without Rewind, {format_usd(proposed_cents)} would be paid. "
            f"Rewind blocked simulated payment ({decision.explanation.rstrip('.')})."
            if proposed_cents > 0
            else f"Rewind routed to human review and blocked simulated payment ({decision.explanation.rstrip('.')})."
        )
        return ("human_review", "Human review required · Payment blocked", detail)

    authorized = decision.authorized_cents
    if decision.instrument == "store_credit":
        return ("store_credit", f"Store credit · {format_usd(authorized)}", "Cash payment blocked; policy authorizes store credit only.")
    if authorized == 0:
        return ("zero_authorized", "No refund authorized", "The active policy authorizes zero; cash payment not invoked.")
    if proposed_cents is None:
        return (
            "policy_match",
            f"Authorized {format_usd(authorized)}",
            f"Policy v{decision.policy_version} authorized {format_usd(authorized)}.",
        )
    if proposed_cents > authorized:
        saved = proposed_cents - authorized
        return (
            "overpayment_prevented",
            f"Overpayment prevented · Saved {format_usd(saved)}",
            f"Agent proposed {format_usd(proposed_cents)}, but policy v{decision.policy_version} capped payout at {format_usd(authorized)}.",
        )
    if proposed_cents < authorized:
        added = authorized - proposed_cents
        return (
            "underpayment_corrected",
            f"Underpayment corrected · Added {format_usd(added)}",
            f"Agent proposed {format_usd(proposed_cents)}, and policy v{decision.policy_version} corrected payout to {format_usd(authorized)}.",
        )
    return (
        "policy_match",
        f"Policy match · {format_usd(authorized)}",
        f"Agent proposal matches policy v{decision.policy_version} ({format_usd(authorized)}).",
    )


def build_integration_example(
    policy: MerchantPolicy,
    order: TrustedOrder,
    issue: VerifiedIssue,
    decision: Decision,
    proposed_cents: int = 400,
) -> str:
    """Render an executable Python snippet matching the active policy and verified order."""
    if decision.status == "authorized" and decision.authorized_cents is not None:
        outcome = (
            f"# Policy v{decision.policy_version} authorizes {format_usd(decision.authorized_cents)} "
            f"({decision.authorized_cents} cents); " + ("simulated_payment executes once." if decision.authorized_cents > 0 and decision.instrument == "cash_refund" else "no cash payment executes.")
        )
    else:
        outcome = (
            f"# Policy v{decision.policy_version} requires human review "
            f"({decision.reason}); simulated_payment is blocked."
        )
    return "\n".join([
        "from rewind import MerchantPolicy, RewindClient, TrustedOrder, VerifiedIssue",
        "",
        "policy = MerchantPolicy(",
        f"    refund_percentage={policy.refund_percentage},",
        f"    review_above_cents={policy.review_above_cents},",
        f"    version={policy.version},",
        f"    advanced_rules={policy.advanced_rules},",
        f"    late_credit_cap_cents={policy.late_credit_cap_cents},",
        f"    refund_limit_30d={policy.refund_limit_30d},",
        ")",
        "order = TrustedOrder(",
        f"    number={order.number},",
        f"    ordered_item={order.ordered_item!r},",
        f"    received_item={order.received_item!r},",
        f"    net_item_cents={order.net_item_cents},",
        *[f"    {field}={getattr(order, field)}," for field in (
            "item_tax_cents", "merchant_fault_fee_cents", "net_paid_cents", "prior_refunds_cents",
            "pending_refunds_cents", "refunds_30d",
        ) if getattr(order, field)],
        ")",
        f"issue = VerifiedIssue(kind={issue.kind!r}, verified={issue.verified!r})",
        "",
        "def simulated_payment(order_number: int, authorized_cents: int) -> None:",
        '    print(f"Simulated payout #{order_number}: ${authorized_cents / 100:.2f}")',
        "",
        "client = RewindClient(policy)",
        "result = client.execute_refund(",
        "    order=order,",
        "    issue=issue,",
        f"    proposed_cents={proposed_cents},  # AI agent proposes {format_usd(proposed_cents)}",
        "    pay_tool=simulated_payment,",
        ")",
        outcome,
    ])

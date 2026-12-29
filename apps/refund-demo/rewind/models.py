from dataclasses import dataclass
from typing import Literal


def validate_nonnegative_cents(value: int) -> None:
    if type(value) is not int or value < 0:
        raise ValueError("Money must be a nonnegative integer number of cents.")


@dataclass(frozen=True)
class TrustedOrder:
    number: int
    ordered_item: str | None
    received_item: str | None
    net_item_cents: int
    item_tax_cents: int = 0
    merchant_fault_fee_cents: int = 0
    net_paid_cents: int | None = None
    prior_refunds_cents: int = 0
    refunds_30d: int = 0
    pending_refunds_cents: int = 0

    def __post_init__(self) -> None:
        for amount in (self.net_item_cents, self.item_tax_cents, self.merchant_fault_fee_cents,
                       self.prior_refunds_cents, self.refunds_30d, self.pending_refunds_cents):
            validate_nonnegative_cents(amount)
        if self.net_paid_cents is not None:
            validate_nonnegative_cents(self.net_paid_cents)
            if (self.net_item_cents > self.net_paid_cents
                    or self.prior_refunds_cents + self.pending_refunds_cents > self.net_paid_cents):
                raise ValueError("Trusted item/refund exceeds net amount paid.")


@dataclass(frozen=True)
class VerifiedIssue:
    kind: str
    verified: bool
    merchant_fault: bool = False
    photo_verified: bool = False


@dataclass(frozen=True)
class MerchantPolicy:
    refund_percentage: int
    review_above_cents: int
    version: int
    advanced_rules: bool = False
    late_credit_cap_cents: int = 500
    refund_limit_30d: int = 3

    def __post_init__(self) -> None:
        if type(self.refund_percentage) is not int or not 0 <= self.refund_percentage <= 100:
            raise ValueError("Enter a whole number from 0 to 100.")
        validate_nonnegative_cents(self.review_above_cents)
        validate_nonnegative_cents(self.late_credit_cap_cents)
        validate_nonnegative_cents(self.refund_limit_30d)
        if type(self.advanced_rules) is not bool:
            raise ValueError("Invalid rule set.")
        if type(self.version) is not int or self.version < 1:
            raise ValueError("Policy version must be a positive integer.")


@dataclass(frozen=True)
class AgentProposal:
    proposed_amount_cents: int | None


LiveReviewReason = Literal[
    "ambiguous_claim", "conflicting_facts", "unsupported_issue", "agent_escalation",
    "missing_recommendation",
]


@dataclass(frozen=True)
class Decision:
    status: Literal["authorized", "needs_review"]
    authorized_cents: int | None
    explanation: str
    policy_version: int
    reason: Literal[
        "policy_percentage", "missing_verification", "conflicting_facts",
        "unsupported_issue", "above_review_threshold", "velocity_review",
        "late_delivery_credit", "missing_item_refund", "damaged_item_refund", "photo_required", "merchant_fault_required",
    ] | LiveReviewReason
    instrument: Literal["cash_refund", "store_credit"] | None = None

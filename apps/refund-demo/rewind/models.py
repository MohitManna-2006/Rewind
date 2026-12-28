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

    def __post_init__(self) -> None:
        validate_nonnegative_cents(self.net_item_cents)


@dataclass(frozen=True)
class VerifiedIssue:
    kind: str
    verified: bool


@dataclass(frozen=True)
class MerchantPolicy:
    refund_percentage: int
    review_above_cents: int
    version: int

    def __post_init__(self) -> None:
        if type(self.refund_percentage) is not int or not 1 <= self.refund_percentage <= 100:
            raise ValueError("Enter a whole number from 1 to 100.")
        validate_nonnegative_cents(self.review_above_cents)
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
        "unsupported_issue", "above_review_threshold",
    ] | LiveReviewReason

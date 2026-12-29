"""Narrow provider interface and normalized types for refund execution."""

from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

ProviderMode = Literal["simulated", "stripe_test"]
NormalizedProviderStatus = Literal["pending", "succeeded", "failed", "canceled", "unknown"]


class ProviderError(Exception):
    """Base error for payment provider operations."""

    def __init__(self, message: str, *, code: str = "provider_error", status: int = 502):
        super().__init__(message)
        self.code = code
        self.status = status


class ProviderValidationError(ProviderError):
    """Pre-submission or contract validation failed (fail closed; no hold needed if unsubmitted)."""

    def __init__(self, message: str, *, code: str = "validation_error", status: int = 422):
        super().__init__(message, code=code, status=status)


class ProviderAuthError(ProviderError):
    """Provider rejected credentials or mode configuration."""

    def __init__(self, message: str, *, code: str = "auth_error", status: int = 502):
        super().__init__(message, code=code, status=status)


class ProviderRateLimitError(ProviderError):
    """Provider rate-limited the request."""

    def __init__(self, message: str, *, code: str = "rate_limit", status: int = 429):
        super().__init__(message, code=code, status=status)


class ProviderTransientError(ProviderError):
    """Transient provider failure during read/lookup."""

    def __init__(self, message: str, *, code: str = "transient_error", status: int = 503):
        super().__init__(message, code=code, status=status)


class ProviderUnknownError(ProviderError):
    """Outcome after submission is ambiguous (timeout, connection drop, or 5xx); keep hold."""

    def __init__(self, message: str, *, code: str = "unknown_outcome", status: int = 504):
        super().__init__(message, code=code, status=status)


class ProviderNotFoundError(ProviderError):
    """Provider refund reference was not found."""

    def __init__(self, message: str, *, code: str = "not_found", status: int = 404):
        super().__init__(message, code=code, status=status)


@dataclass(frozen=True)
class ProviderConfig:
    mode: ProviderMode = "simulated"
    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""
    stripe_sdk_available: bool = False
    timeout_seconds: float = 15.0
    idempotency_retention_seconds: int = 86400


@dataclass(frozen=True)
class ProviderPaymentRef:
    merchant_id: str
    scenario: str
    order_id: int
    currency: str
    amount_cents: int
    payment_intent_id: str | None = None
    charge_id: str | None = None
    livemode: bool = False
    created_at: int = 0


@dataclass(frozen=True)
class ProviderRefundRequest:
    merchant_id: str
    execution_id: str
    scenario: str
    order_id: int
    amount_cents: int
    currency: str
    idempotency_key: str
    policy_version: int
    target: ProviderPaymentRef | None = None


@dataclass(frozen=True)
class ProviderRefundResponse:
    provider: ProviderMode
    status: NormalizedProviderStatus
    raw_status: str
    amount_cents: int
    currency: str
    livemode: bool
    provider_refund_id: str | None = None
    payment_intent_id: str | None = None
    charge_id: str | None = None
    created_at: int = 0


@runtime_checkable
class RefundProvider(Protocol):
    mode: ProviderMode

    def verify_payment_target(
        self,
        target: ProviderPaymentRef,
        *,
        expected_merchant_id: str,
        expected_currency: str,
        min_paid_cents: int,
    ) -> None:
        """Verify that the server-owned payment reference is paid, test-mode, and matches scope."""

    def create_refund(self, request: ProviderRefundRequest) -> ProviderRefundResponse:
        """Submit an explicit integer-cent refund with a stable idempotency key."""

    def retrieve_refund(
        self,
        provider_refund_id: str,
        *,
        expected_merchant_id: str | None = None,
        expected_currency: str = "usd",
    ) -> ProviderRefundResponse:
        """Retrieve current refund state by provider refund ID."""

    def find_refund_by_execution(self, request: ProviderRefundRequest) -> ProviderRefundResponse | None:
        """Look up a refund created for this execution when the provider refund ID was not persisted."""

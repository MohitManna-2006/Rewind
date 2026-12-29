"""Offline simulated refund provider (no network calls, no fake Stripe IDs)."""

import time

from .base import (
    ProviderMode,
    ProviderPaymentRef,
    ProviderRefundRequest,
    ProviderRefundResponse,
    ProviderValidationError,
)


class SimulatedRefundProvider:
    """Deterministic local simulator used by default when Stripe test mode is not enabled."""

    mode: ProviderMode = "simulated"

    def verify_payment_target(
        self,
        target: ProviderPaymentRef,
        *,
        expected_merchant_id: str,
        expected_currency: str,
        min_paid_cents: int,
    ) -> None:
        if target.livemode:
            raise ProviderValidationError("Live-mode objects are not permitted in simulated mode.", code="live_mode_rejected")
        if target.merchant_id != expected_merchant_id:
            raise ProviderValidationError("Payment target belongs to a different merchant.", code="merchant_mismatch")
        if target.currency.lower() != expected_currency.lower():
            raise ProviderValidationError("Payment target currency mismatch.", code="currency_mismatch")
        if target.amount_cents < min_paid_cents:
            raise ProviderValidationError("Payment target amount is less than the verified order amount.", code="insufficient_payment")

    def create_refund(self, request: ProviderRefundRequest) -> ProviderRefundResponse:
        if type(request.amount_cents) is not int or request.amount_cents <= 0:
            raise ProviderValidationError("Refund amount must be a positive integer number of cents.", code="invalid_amount")
        if request.currency.lower() != "usd":
            raise ProviderValidationError("Only USD refunds are supported in this sandbox.", code="currency_mismatch")
        # Never fabricate a Stripe refund ID (e.g. re_...) in simulated mode.
        return ProviderRefundResponse(
            provider="simulated",
            status="succeeded",
            raw_status="simulated_succeeded",
            amount_cents=request.amount_cents,
            currency="usd",
            livemode=False,
            provider_refund_id=None,
            payment_intent_id=None,
            charge_id=None,
            created_at=int(time.time()),
        )

    def retrieve_refund(
        self,
        provider_refund_id: str,
        *,
        expected_merchant_id: str | None = None,
        expected_currency: str = "usd",
    ) -> ProviderRefundResponse:
        raise ProviderValidationError("Simulated executions do not have remote Stripe refund IDs to fetch.", code="simulated_no_remote_id")

    def find_refund_by_execution(self, request: ProviderRefundRequest) -> ProviderRefundResponse | None:
        return None

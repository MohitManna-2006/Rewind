"""Browser test server with a mocked Stripe test-mode provider (no live credentials)."""

import time
from pathlib import Path
from tempfile import TemporaryDirectory

from rewind.agent import GroqRefundAgent
from rewind.providers import (
    ProviderConfig,
    ProviderPaymentRef,
    ProviderRefundResponse,
    ProviderUnknownError,
    save_stripe_fixtures,
)
from run import MERCHANTS, create_server


class MockStripeProvider:
    mode = "stripe_test"

    def __init__(self):
        self.calls = []
        self.created = {}

    def verify_payment_target(self, target, *, expected_merchant_id, expected_currency, min_paid_cents):
        assert target.merchant_id == expected_merchant_id
        assert expected_currency == "usd"
        assert not target.livemode

    def create_refund(self, request):
        self.calls.append(request.idempotency_key)
        resp = ProviderRefundResponse(
            provider="stripe_test",
            status="succeeded",
            raw_status="succeeded",
            amount_cents=request.amount_cents,
            currency=request.currency,
            livemode=False,
            provider_refund_id=f"re_mock_stripe_{len(self.calls)}",
            payment_intent_id=request.target.payment_intent_id if request.target else None,
            created_at=int(time.time()),
        )
        # Simulate Stripe accepting the refund before the response times out.
        self.created[request.idempotency_key] = resp
        if len(self.calls) == 1:
            raise ProviderUnknownError("Simulated network timeout after Stripe accepted request.")
        return resp

    def retrieve_refund(self, provider_refund_id, *, expected_merchant_id=None, expected_currency="usd"):
        for resp in self.created.values():
            if resp.provider_refund_id == provider_refund_id:
                return resp
        raise AssertionError("Unknown refund ID")

    def find_refund_by_execution(self, request):
        return self.created.get(request.idempotency_key)


if __name__ == "__main__":
    with TemporaryDirectory(prefix="rewind-mock-stripe-") as tmp:
        fixtures_path = Path(tmp) / "stripe-fixtures.json"
        save_stripe_fixtures(fixtures_path, {
            f"{m_id}:default:{m['order'].number}": ProviderPaymentRef(
                merchant_id=m_id,
                scenario="default",
                order_id=m["order"].number,
                currency="usd",
                amount_cents=m["order"].net_item_cents,
                payment_intent_id=f"pi_mock_{m['order'].number}",
                livemode=False,
            )
            for m_id, m in MERCHANTS.items()
        })
        cfg = ProviderConfig(mode="stripe_test", stripe_secret_key="sk_test_mockonly")
        with create_server(
            0,
            agent=GroqRefundAgent(""),
            provider=MockStripeProvider(),
            provider_config=cfg,
            fixtures_path=fixtures_path,
        ) as server:
            print(server.server_port, flush=True)
            server.serve_forever()

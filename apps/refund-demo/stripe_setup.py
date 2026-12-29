"""Explicit Stripe test-mode setup and local sandbox cleanup CLI.

Creates confirmed Stripe test PaymentIntents for the sandbox merchant orders
using Stripe's test payment method (`pm_card_visa`) and saves only nonsecret
object IDs to `data/stripe-fixtures.json`. Never runs automatically on page load.
"""

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from rewind.execution import ProviderExecutionService
from rewind.history import HistoryStore, UnresolvedProviderExecutionError
from rewind.models import TrustedOrder, VerifiedIssue
from rewind.providers import (
    ProviderPaymentRef,
    SimulatedRefundProvider,
    StripeTestRefundProvider,
    load_provider_config,
    load_stripe_fixtures,
    redact_secrets,
    save_stripe_fixtures,
)
from rewind.providers.stripe_test import _fixture_key, validate_test_secret_key

DEFAULT_FIXTURES_PATH = ROOT / "data" / "stripe-fixtures.json"
DEFAULT_HISTORY_DB = ROOT / "data" / "customer-history.sqlite3"
DEFAULT_EXAMPLES_PATH = ROOT / "data" / "examples.json"


def load_merchants(examples_path: Path = DEFAULT_EXAMPLES_PATH) -> dict[str, TrustedOrder]:
    raw = json.loads(examples_path.read_text(encoding="utf-8"))
    orders: dict[str, TrustedOrder] = {}
    for item in raw["merchants"]:
        order = TrustedOrder(**item["order"])
        paid = order.net_paid_cents if order.net_paid_cents is not None else (
            order.net_item_cents + order.item_tax_cents + order.merchant_fault_fee_cents
        )
        orders[item["id"]] = TrustedOrder(
            number=order.number,
            ordered_item=order.ordered_item,
            received_item=order.received_item,
            net_item_cents=order.net_item_cents,
            item_tax_cents=order.item_tax_cents,
            merchant_fault_fee_cents=order.merchant_fault_fee_cents,
            net_paid_cents=paid,
        )
    return orders


def create_test_payment_intent(
    provider: StripeTestRefundProvider,
    *,
    merchant_id: str,
    scenario: str,
    order: TrustedOrder,
) -> ProviderPaymentRef:
    paid = order.net_paid_cents or order.net_item_cents
    pi = provider._http_request(
        "POST",
        "/v1/payment_intents",
        {
            "amount": paid,
            "currency": "usd",
            "payment_method": "pm_card_visa",
            "confirm": True,
            "automatic_payment_methods": {"enabled": True, "allow_redirects": "never"},
            "description": f"Rewind sandbox {merchant_id} order #{order.number}",
            "metadata": {
                "rewind_merchant_id": merchant_id,
                "rewind_scenario": scenario,
                "rewind_order_id": str(order.number),
            },
        },
        idempotency_key=f"rewind-setup-{merchant_id}-{scenario}-{order.number}-{int(time.time() * 1000)}",
        is_mutation=True,
    )
    if pi.get("livemode") is not False:
        raise RuntimeError("Stripe returned a live-mode PaymentIntent; aborting.")
    if pi.get("status") != "succeeded":
        raise RuntimeError(f"Expected succeeded test PaymentIntent, got {pi.get('status')!r}.")
    return ProviderPaymentRef(
        merchant_id=merchant_id,
        scenario=scenario,
        order_id=order.number,
        currency="usd",
        amount_cents=paid,
        payment_intent_id=str(pi["id"]),
        charge_id=str(pi["latest_charge"]) if pi.get("latest_charge") else None,
        livemode=False,
        created_at=int(pi.get("created") or time.time()),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--merchant", help="Setup only this merchant ID (default: all sandbox merchants).")
    parser.add_argument("--scenario", default="default", help="History scenario tag (default: 'default' applies to all scenarios).")
    parser.add_argument("--fixtures-path", type=Path, default=DEFAULT_FIXTURES_PATH)
    parser.add_argument("--history-db", type=Path, default=DEFAULT_HISTORY_DB)
    parser.add_argument("--cleanup-local", action="store_true", help="Clean resolved local provider records after checking for unresolved Stripe operations.")
    args = parser.parse_args(argv)

    orders = load_merchants()
    if args.cleanup_local:
        store = HistoryStore(args.history_db, orders, VerifiedIssue("wrong_item", True))
        svc = ProviderExecutionService(store, SimulatedRefundProvider())
        try:
            removed = svc.cleanup_local_records(args.merchant)
        except UnresolvedProviderExecutionError as exc:
            print(f"Blocked cleanup: {exc}", file=sys.stderr)
            return 2
        print(f"Removed {removed} resolved local provider execution record(s).")
        return 0

    config = load_provider_config(ROOT / ".env")
    secret = validate_test_secret_key(config.stripe_secret_key)
    provider = StripeTestRefundProvider(secret, timeout_seconds=config.timeout_seconds)

    targets = [args.merchant] if args.merchant else list(orders.keys())
    for merchant_id in targets:
        if merchant_id not in orders:
            print(f"Unknown merchant: {merchant_id}", file=sys.stderr)
            return 2

    existing = load_stripe_fixtures(args.fixtures_path) if args.fixtures_path.exists() else {}
    for merchant_id in targets:
        order = orders[merchant_id]
        try:
            ref = create_test_payment_intent(provider, merchant_id=merchant_id, scenario=args.scenario, order=order)
        except Exception as exc:
            print(f"Setup failed for {merchant_id}: {redact_secrets(str(exc))}", file=sys.stderr)
            return 1
        existing[_fixture_key(merchant_id, args.scenario, order.number)] = ref
        print(f"{merchant_id} #{order.number} -> {ref.payment_intent_id} ({ref.amount_cents} cents, livemode=False)")

    save_stripe_fixtures(args.fixtures_path, existing)
    print(f"Saved nonsecret Stripe test mappings to {args.fixtures_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Opt-in genuine Stripe test-mode smoke test.

Run manually with a Stripe test secret key (`sk_test_...` or `rk_test_...`):
    REWIND_PAYMENT_PROVIDER=stripe_test STRIPE_TEST_SECRET_KEY=sk_test_... python3 apps/refund-demo/stripe_smoke_test.py

If no test key is configured, prints a clear notice and exits 0 unless `--require-credentials` is passed.
"""

import argparse
import sys
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from rewind.execution import ProviderExecutionService
from rewind.history import HistoryStore
from rewind.models import MerchantPolicy, TrustedOrder, VerifiedIssue
from rewind.providers import (
    ProviderAuthError,
    ProviderError,
    StripeTestRefundProvider,
    load_provider_config,
    load_stripe_fixtures,
    redact_secrets,
    save_stripe_fixtures,
)
from rewind.providers.stripe_test import _fixture_key, validate_test_secret_key
from stripe_setup import create_test_payment_intent, load_merchants


def _format_error_detail(record: dict[str, Any]) -> str:
    code = redact_secrets(str(record.get("error_code") or "none"))
    message = redact_secrets(str(record.get("error") or "no error message recorded"))
    return f"error_code={code} message={message}"


def _print_diagnostics(record: dict[str, Any]) -> None:
    print(f"Diagnostics: {_format_error_detail(record)}", file=sys.stderr)
    for event in record.get("timeline") or []:
        detail = redact_secrets(str(event.get("detail") or ""))
        print(f"  timeline: state={event.get('state')} source={event.get('source')} detail={detail}", file=sys.stderr)


def run_smoke_test(
    provider: Any,
    orders: dict[str, TrustedOrder],
    *,
    merchant_id: str = "demo-kitchen",
    payment_intent_creator=create_test_payment_intent,
) -> int:
    order = orders[merchant_id]
    policy = MerchantPolicy(refund_percentage=60, review_above_cents=2500, version=1, advanced_rules=True)
    issue = VerifiedIssue("wrong_item", True)

    with TemporaryDirectory(prefix="rewind-stripe-smoke-") as tmp:
        tmp_dir = Path(tmp)
        fixtures_path = tmp_dir / "stripe-fixtures.json"
        db_path = tmp_dir / "smoke.sqlite3"

        try:
            ref = payment_intent_creator(provider, merchant_id=merchant_id, scenario="none", order=order)
        except ProviderError as exc:
            print(
                f"Smoke test failed while creating test PaymentIntent: "
                f"error_code={redact_secrets(exc.code)} message={redact_secrets(str(exc))}",
                file=sys.stderr,
            )
            return 1
        print(f"Created test PaymentIntent: {ref.payment_intent_id} ({ref.amount_cents} cents, livemode={ref.livemode})")
        save_stripe_fixtures(fixtures_path, {_fixture_key(merchant_id, "none", order.number): ref})

        history = HistoryStore(db_path, orders, issue)
        svc = ProviderExecutionService(history, provider, fixture_loader=lambda: load_stripe_fixtures(fixtures_path))
        gen = history.snapshot(merchant_id, "none", order.number).generation
        execution_id = f"smoke-{uuid.uuid4().hex[:12]}"

        first = svc.execute(
            merchant_id=merchant_id,
            scenario="none",
            order_id=order.number,
            policy=policy,
            proposed_cents=1000,
            execution_id=execution_id,
            generation=gen,
        )
        print(
            f"First execute: state={first['local_state']} refund_id={first['provider_refund_id']} "
            f"amount={first['authorized_cents']} error_code={redact_secrets(str(first.get('error_code') or 'none'))}"
        )

        replay = svc.execute(
            merchant_id=merchant_id,
            scenario="none",
            order_id=order.number,
            policy=policy,
            proposed_cents=1000,
            execution_id=execution_id,
            generation=gen,
        )
        print(
            f"Retry execute: duplicate_prevented={replay['duplicate_prevented']} "
            f"state={replay['local_state']} refund_id={replay['provider_refund_id']}"
        )
        if first["local_state"] not in ("succeeded", "pending"):
            print(
                f"Smoke test failed: refund execution ended in state={first['local_state']}.",
                file=sys.stderr,
            )
            _print_diagnostics(first)
            if first["local_state"] == "failed":
                if not replay["duplicate_prevented"] or replay["provider_refund_id"] != first["provider_refund_id"]:
                    print("Smoke test warning: failed execution did not replay deterministically.", file=sys.stderr)
            return 1
        if not replay["duplicate_prevented"]:
            print("Smoke test failed: retry did not replay the original execution.", file=sys.stderr)
            _print_diagnostics(replay)
            return 1
        if replay["provider_refund_id"] != first["provider_refund_id"]:
            print("Smoke test failed: retry returned a different provider refund ID.", file=sys.stderr)
            _print_diagnostics(replay)
            return 1

        refund_id = first.get("provider_refund_id")
        if not isinstance(refund_id, str) or not refund_id.startswith("re_"):
            print(
                f"Smoke test failed: missing or invalid Stripe refund ID ({refund_id!r}); skipping retrieve_refund.",
                file=sys.stderr,
            )
            _print_diagnostics(first)
            return 1

        try:
            retrieved = provider.retrieve_refund(refund_id, expected_merchant_id=merchant_id)
            listing = provider._http_request("GET", "/v1/refunds", {"payment_intent": ref.payment_intent_id, "limit": 10})
        except ProviderError as exc:
            print(
                f"Smoke test failed while verifying refund {refund_id}: "
                f"error_code={redact_secrets(exc.code)} message={redact_secrets(str(exc))}",
                file=sys.stderr,
            )
            return 1

        refund_ids = [item.get("id") for item in listing.get("data", []) if isinstance(item, dict)]
        if refund_ids != [refund_id]:
            print(
                f"Smoke test failed: expected single refund [{refund_id}] on {ref.payment_intent_id}, found {refund_ids}.",
                file=sys.stderr,
            )
            return 1
        if retrieved.amount_cents != first["authorized_cents"]:
            print(
                f"Smoke test failed: retrieved refund amount {retrieved.amount_cents} != authorized {first['authorized_cents']}.",
                file=sys.stderr,
            )
            return 1
        print(f"Verified single Stripe refund on {ref.payment_intent_id}: {retrieved.provider_refund_id} ({retrieved.raw_status})")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--require-credentials", action="store_true", help="Exit non-zero if STRIPE_TEST_SECRET_KEY is absent.")
    args = parser.parse_args(argv)

    env_path = ROOT / ".env"
    try:
        cfg = load_provider_config(env_path)
    except ProviderAuthError as exc:
        print(f"Configuration rejected: {redact_secrets(str(exc))}", file=sys.stderr)
        return 2

    if not cfg.stripe_secret_key:
        msg = "Genuine Stripe test-mode smoke test skipped: STRIPE_TEST_SECRET_KEY is not configured."
        print(msg)
        return 2 if args.require_credentials else 0

    secret = validate_test_secret_key(cfg.stripe_secret_key)
    provider = StripeTestRefundProvider(secret, timeout_seconds=cfg.timeout_seconds)
    return run_smoke_test(provider, load_merchants())


if __name__ == "__main__":
    raise SystemExit(main())

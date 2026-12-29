"""Comprehensive offline, provider-contract, crash-recovery, and HTTP tests for durable provider execution."""

import io
import json
import sqlite3
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from rewind.execution import ProviderExecutionNotFound, ProviderExecutionService
from rewind.history import HistoryResetConflict, HistoryStore, UnresolvedProviderExecutionError
from rewind.models import MerchantPolicy
from rewind.providers import (
    ProviderAuthError,
    ProviderConfig,
    ProviderPaymentRef,
    ProviderRateLimitError,
    ProviderRefundRequest,
    ProviderRefundResponse,
    ProviderUnknownError,
    ProviderValidationError,
    SimulatedRefundProvider,
    StripeTestRefundProvider,
    load_provider_config,
    load_stripe_fixtures,
    redact_secrets,
    save_stripe_fixtures,
)
from rewind.providers.stripe_test import _flatten_params, serialize_stripe_object, verify_stripe_webhook
from rewind.sdk_adapter import DuplicateExecutionConflict
from run import DEFAULT_MERCHANT_ID, DEFAULT_POLICY, ISSUE, MERCHANTS, ORDER, create_server
import stripe_smoke_test

try:
    import stripe as _stripe_sdk  # type: ignore[import-not-found]
except ImportError:
    _stripe_sdk = None

MERCHANT = DEFAULT_MERCHANT_ID
ORDERS = {name: merchant["order"] for name, merchant in MERCHANTS.items()}


class RecordingFakeProvider:
    """Fake Stripe test-mode provider recording exact requests, amounts, and idempotency keys."""

    mode = "stripe_test"

    def __init__(self, *, verify_fn=None, create_fn=None, retrieve_fn=None, find_fn=None):
        self.verify_calls: list[dict] = []
        self.create_calls: list[ProviderRefundRequest] = []
        self.retrieve_calls: list[str] = []
        self.find_calls: list[ProviderRefundRequest] = []
        self.by_idempotency_key: dict[str, ProviderRefundResponse] = {}
        self.by_refund_id: dict[str, ProviderRefundResponse] = {}
        self._verify_fn = verify_fn
        self._create_fn = create_fn
        self._retrieve_fn = retrieve_fn
        self._find_fn = find_fn
        self._counter = 0

    def verify_payment_target(self, target, *, expected_merchant_id, expected_currency, min_paid_cents):
        self.verify_calls.append({
            "target": target,
            "expected_merchant_id": expected_merchant_id,
            "expected_currency": expected_currency,
            "min_paid_cents": min_paid_cents,
        })
        if self._verify_fn is not None:
            return self._verify_fn(target, expected_merchant_id, expected_currency, min_paid_cents)
        if target.livemode:
            raise ProviderValidationError("Live mode rejected.", code="live_mode_rejected")
        if target.merchant_id != expected_merchant_id:
            raise ProviderValidationError("Wrong merchant.", code="merchant_mismatch")
        if target.currency.lower() != expected_currency.lower():
            raise ProviderValidationError("Wrong currency.", code="currency_mismatch")

    def create_refund(self, request: ProviderRefundRequest) -> ProviderRefundResponse:
        self.create_calls.append(request)
        if self._create_fn is not None:
            resp = self._create_fn(request)
            self.by_idempotency_key[request.idempotency_key] = resp
            if resp.provider_refund_id:
                self.by_refund_id[resp.provider_refund_id] = resp
            return resp
        if request.idempotency_key in self.by_idempotency_key:
            return self.by_idempotency_key[request.idempotency_key]
        self._counter += 1
        resp = ProviderRefundResponse(
            provider="stripe_test",
            status="succeeded",
            raw_status="succeeded",
            amount_cents=request.amount_cents,
            currency=request.currency,
            livemode=False,
            provider_refund_id=f"re_test_{self._counter}",
            payment_intent_id=request.target.payment_intent_id if request.target else None,
            charge_id=request.target.charge_id if request.target else None,
            created_at=int(time.time()),
        )
        self.by_idempotency_key[request.idempotency_key] = resp
        self.by_refund_id[resp.provider_refund_id] = resp
        return resp

    def retrieve_refund(self, provider_refund_id: str, *, expected_merchant_id=None, expected_currency="usd") -> ProviderRefundResponse:
        self.retrieve_calls.append(provider_refund_id)
        if self._retrieve_fn is not None:
            return self._retrieve_fn(provider_refund_id)
        return self.by_refund_id[provider_refund_id]

    def find_refund_by_execution(self, request: ProviderRefundRequest) -> ProviderRefundResponse | None:
        self.find_calls.append(request)
        if self._find_fn is not None:
            return self._find_fn(request)
        return self.by_idempotency_key.get(request.idempotency_key)


class ProviderConfigAndGuardrailsTests(unittest.TestCase):
    def test_default_provider_is_simulated_and_live_keys_fail_closed(self):
        with TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env"
            env_file.write_text("REWIND_PAYMENT_PROVIDER=simulated\n", encoding="utf-8")
            with patch.dict("os.environ", {}, clear=True):
                cfg = load_provider_config(env_file)
                self.assertEqual(cfg.mode, "simulated")

            for bad_key in ("sk_live_123456", "rk_live_abcdef", "pk_test_123456", "not_a_key", ""):
                with self.subTest(bad_key=bad_key):
                    with patch.dict("os.environ", {"REWIND_PAYMENT_PROVIDER": "stripe_test", "STRIPE_TEST_SECRET_KEY": bad_key}, clear=True):
                        with self.assertRaises(ProviderAuthError):
                            load_provider_config(env_file)

            with patch.dict("os.environ", {"REWIND_PAYMENT_PROVIDER": "stripe_test", "STRIPE_TEST_SECRET_KEY": "sk_test_valid123"}, clear=True):
                cfg = load_provider_config(env_file)
                self.assertEqual(cfg.mode, "stripe_test")
                self.assertEqual(cfg.stripe_secret_key, "sk_test_valid123")

    def test_secret_redaction_and_stripe_http_error_mapping(self):
        secret = "sk_test_supersecret999"
        self.assertNotIn(secret, redact_secrets(f"Failed with {secret} and whsec_abc123"))

        def make_transport(status, payload):
            def transport(method, path, params, headers, timeout):
                self.assertEqual(headers["Authorization"], f"Bearer {secret}")
                return status, payload
            return transport

        provider = StripeTestRefundProvider(secret, transport=make_transport(401, {"error": {"message": f"Invalid key {secret}"}}), use_sdk=False)
        with self.assertRaises(ProviderAuthError) as ctx:
            provider.retrieve_refund("re_test_1")
        self.assertNotIn(secret, str(ctx.exception))

        rate_provider = StripeTestRefundProvider(secret, transport=make_transport(429, {"error": {"message": "Too many requests"}}), use_sdk=False)
        with self.assertRaises(ProviderRateLimitError):
            rate_provider.retrieve_refund("re_test_1")

        # Live-mode object returned by Stripe API must fail closed.
        live_provider = StripeTestRefundProvider(secret, transport=make_transport(200, {
            "id": "re_live_1", "object": "refund", "amount": 600, "currency": "usd", "status": "succeeded", "livemode": True,
        }), use_sdk=False)
        with self.assertRaises(ProviderValidationError):
            live_provider.retrieve_refund("re_live_1")

        # Wrong currency or merchant metadata fails closed.
        eur_provider = StripeTestRefundProvider(secret, transport=make_transport(200, {
            "id": "pi_1", "object": "payment_intent", "amount_received": 1000, "currency": "eur", "status": "succeeded", "livemode": False,
        }), use_sdk=False)
        ref = ProviderPaymentRef(MERCHANT, "none", ORDER.number, "usd", 1000, payment_intent_id="pi_1", livemode=False)
        with self.assertRaises(ProviderValidationError):
            eur_provider.verify_payment_target(ref, expected_merchant_id=MERCHANT, expected_currency="usd", min_paid_cents=600)

        wrong_merchant_provider = StripeTestRefundProvider(secret, transport=make_transport(200, {
            "id": "pi_1", "object": "payment_intent", "amount_received": 1000, "currency": "usd",
            "status": "succeeded", "livemode": False, "metadata": {"rewind_merchant_id": "retail-co"},
        }), use_sdk=False)
        with self.assertRaises(ProviderValidationError):
            wrong_merchant_provider.verify_payment_target(ref, expected_merchant_id=MERCHANT, expected_currency="usd", min_paid_cents=600)

        # Timeout on create_refund raises ProviderUnknownError (ambiguous outcome).
        def timeout_transport(*args):
            raise TimeoutError("socket timed out")
        timeout_provider = StripeTestRefundProvider(secret, transport=timeout_transport, use_sdk=False)
        with self.assertRaises(ProviderUnknownError):
            timeout_provider.create_refund(ProviderRefundRequest(
                merchant_id=MERCHANT, execution_id="exec-t", scenario="none",
                order_id=ORDER.number, amount_cents=600, currency="usd",
                idempotency_key="rewind:demo-kitchen:exec-t", policy_version=1, target=ref,
            ))

    def test_simulated_provider_never_produces_fake_stripe_ids(self):
        sim = SimulatedRefundProvider()
        resp = sim.create_refund(ProviderRefundRequest(
            merchant_id=MERCHANT, execution_id="e1", scenario="none",
            order_id=ORDER.number, amount_cents=600, currency="usd",
            idempotency_key="rewind:demo-kitchen:e1", policy_version=1,
        ))
        self.assertIsNone(resp.provider_refund_id)
        self.assertEqual(resp.status, "succeeded")

    def test_refund_without_top_level_livemode_verifies_via_parent_and_keeps_hold_on_post_2xx_error(self):
        secret = "sk_test_parentverify123"
        ref = ProviderPaymentRef(MERCHANT, "none", ORDER.number, "usd", 1000, payment_intent_id="pi_test_parent", livemode=False)
        req = ProviderRefundRequest(
            merchant_id=MERCHANT, execution_id="exec-nolive", scenario="none",
            order_id=ORDER.number, amount_cents=600, currency="usd",
            idempotency_key="rewind:demo-kitchen:exec-nolive", policy_version=1, target=ref,
        )

        # List expansion flattens to repeated expand[] parameters.
        self.assertEqual(
            _flatten_params({"expand": ["payment_intent", "charge"]}),
            [("expand[]", "payment_intent"), ("expand[]", "charge")],
        )

        # Real Stripe 2026-12-16.endive Refund shape: omits top-level `livemode`, expands payment_intent.
        seen_paths = []
        def expanded_transport(method, path, params, headers, timeout):
            seen_paths.append((method, path, params))
            if method == "POST" and path == "/v1/refunds":
                return 200, {
                    "id": "re_endive_1", "object": "refund", "amount": 600, "currency": "usd",
                    "status": "succeeded", "created": 1798561598,
                    "payment_intent": {"id": "pi_test_parent", "livemode": False},
                    "charge": "ch_test_parent",
                    "metadata": {"rewind_merchant_id": MERCHANT, "rewind_execution_id": "exec-nolive"},
                }
            if method == "GET" and path.startswith("/v1/refunds/re_endive_1"):
                return 200, {
                    "id": "re_endive_1", "object": "refund", "amount": 600, "currency": "usd",
                    "status": "succeeded", "created": 1798561598,
                    "payment_intent": {"id": "pi_test_parent", "livemode": False},
                    "charge": {"id": "ch_test_parent", "livemode": False},
                    "metadata": {"rewind_merchant_id": MERCHANT, "rewind_execution_id": "exec-nolive"},
                }
            if method == "GET" and path.startswith("/v1/refunds?"):
                return 200, {
                    "object": "list", "has_more": False, "url": "/v1/refunds",
                    "data": [{
                        "id": "re_endive_1", "object": "refund", "amount": 600, "currency": "usd",
                        "status": "succeeded", "created": 1798561598,
                        "payment_intent": {"id": "pi_test_parent", "livemode": False},
                        "charge": "ch_test_parent",
                        "metadata": {"rewind_merchant_id": MERCHANT, "rewind_execution_id": "exec-nolive"},
                    }],
                }
            raise AssertionError(f"Unexpected call: {method} {path}")

        provider = StripeTestRefundProvider(secret, transport=expanded_transport, use_sdk=False)
        created = provider.create_refund(req)
        self.assertEqual(created.provider_refund_id, "re_endive_1")
        self.assertEqual(created.payment_intent_id, "pi_test_parent")
        self.assertEqual(created.charge_id, "ch_test_parent")
        self.assertFalse(created.livemode)
        self.assertEqual(seen_paths[0][2]["expand"], ["payment_intent"])

        retrieved = provider.retrieve_refund("re_endive_1", expected_merchant_id=MERCHANT)
        self.assertEqual(retrieved.provider_refund_id, "re_endive_1")
        self.assertEqual(retrieved.charge_id, "ch_test_parent")

        found = provider.find_refund_by_execution(req)
        self.assertIsNotNone(found)
        self.assertEqual(found.provider_refund_id, "re_endive_1")

        # Unexpanded refund without top-level livemode falls back to GET parent PI.
        fallback_calls = []
        def fallback_transport(method, path, params, headers, timeout):
            fallback_calls.append((method, path))
            if path.startswith("/v1/refunds/re_endive_2"):
                return 200, {
                    "id": "re_endive_2", "object": "refund", "amount": 600, "currency": "usd",
                    "status": "succeeded", "payment_intent": "pi_test_parent", "charge": "ch_test_parent",
                }
            if path == "/v1/payment_intents/pi_test_parent":
                return 200, {"id": "pi_test_parent", "object": "payment_intent", "livemode": False}
            raise AssertionError(f"Unexpected call: {method} {path}")

        fallback_provider = StripeTestRefundProvider(secret, transport=fallback_transport, use_sdk=False)
        self.assertEqual(fallback_provider.retrieve_refund("re_endive_2").provider_refund_id, "re_endive_2")
        self.assertEqual(len(fallback_calls), 2)

        # Refund lacking livemode AND lacking parent references fails closed.
        unverifiable = StripeTestRefundProvider(
            secret,
            transport=lambda *args: (200, {"id": "re_no_parent", "object": "refund", "amount": 600, "currency": "usd", "status": "succeeded"}),
            use_sdk=False,
        )
        with self.assertRaises(ProviderValidationError) as ctx:
            unverifiable.retrieve_refund("re_no_parent")
        self.assertEqual(ctx.exception.code, "live_mode_unverifiable")

        # Post-2xx validation failure on create_refund (e.g. expanded live parent or invalid id)
        # MUST raise ProviderUnknownError so the pending hold is retained rather than released.
        for bad_payload, expected_code in (
            ({"id": "re_bad_live", "object": "refund", "amount": 600, "currency": "usd", "status": "succeeded",
              "payment_intent": {"id": "pi_live_1", "livemode": True}}, "live_mode_rejected"),
            ({"id": "re_bad_curr", "object": "refund", "amount": 600, "currency": "eur", "status": "succeeded",
              "payment_intent": {"id": "pi_test_1", "livemode": False}}, "currency_mismatch"),
            ({"object": "refund", "amount": 600, "currency": "usd", "status": "succeeded",
              "payment_intent": {"id": "pi_test_1", "livemode": False}}, "invalid_refund_id"),
        ):
            with self.subTest(expected_code=expected_code):
                bad_provider = StripeTestRefundProvider(
                    secret,
                    transport=lambda *args, p=bad_payload: (200, p),
                    use_sdk=False,
                )
                with self.assertRaises(ProviderUnknownError) as ctx:
                    bad_provider.create_refund(req)
                self.assertEqual(ctx.exception.code, expected_code)

    def test_payment_target_rejects_zero_received_uncaptured_charge_and_bad_ids(self):
        secret = "sk_test_verifyedge123"
        zero_received = StripeTestRefundProvider(
            secret,
            transport=lambda *args: (200, {
                "id": "pi_zero", "object": "payment_intent", "amount": 1000, "amount_received": 0,
                "currency": "usd", "status": "succeeded", "livemode": False,
            }),
            use_sdk=False,
        )
        pi_ref = ProviderPaymentRef(MERCHANT, "none", ORDER.number, "usd", 1000, payment_intent_id="pi_zero", livemode=False)
        with self.assertRaises(ProviderValidationError) as ctx:
            zero_received.verify_payment_target(pi_ref, expected_merchant_id=MERCHANT, expected_currency="usd", min_paid_cents=600)
        self.assertEqual(ctx.exception.code, "insufficient_payment")

        uncaptured_ch = StripeTestRefundProvider(
            secret,
            transport=lambda *args: (200, {
                "id": "ch_uncap", "object": "charge", "amount": 1000, "amount_captured": 0,
                "captured": False, "paid": True, "currency": "usd", "status": "succeeded", "livemode": False,
            }),
            use_sdk=False,
        )
        ch_ref = ProviderPaymentRef(MERCHANT, "none", ORDER.number, "usd", 1000, charge_id="ch_uncap", livemode=False)
        with self.assertRaises(ProviderValidationError) as ctx:
            uncaptured_ch.verify_payment_target(ch_ref, expected_merchant_id=MERCHANT, expected_currency="usd", min_paid_cents=600)
        self.assertEqual(ctx.exception.code, "payment_not_paid")

        no_call_provider = StripeTestRefundProvider(
            secret,
            transport=lambda *args: (_ for _ in ()).throw(AssertionError("should not call transport")),
            use_sdk=False,
        )
        for bad_ref, code in (
            (ProviderPaymentRef(MERCHANT, "none", ORDER.number, "usd", 1000, payment_intent_id="pi_1/../charges/ch_1", livemode=False), "invalid_payment_intent_id"),
            (ProviderPaymentRef(MERCHANT, "none", ORDER.number, "usd", 1000, charge_id="ch_1?expand=x", livemode=False), "invalid_charge_id"),
        ):
            with self.subTest(code=code):
                with self.assertRaises(ProviderValidationError) as ctx:
                    no_call_provider.verify_payment_target(bad_ref, expected_merchant_id=MERCHANT, expected_currency="usd", min_paid_cents=600)
                self.assertEqual(ctx.exception.code, code)
        with self.assertRaises(ProviderValidationError) as ctx:
            no_call_provider.retrieve_refund("re_1/../../payment_intents")
        self.assertEqual(ctx.exception.code, "invalid_refund_id")

    def test_find_refund_pagination_ambiguity_and_truncation(self):
        secret = "sk_test_listedge123"
        ref = ProviderPaymentRef(MERCHANT, "none", ORDER.number, "usd", 1000, payment_intent_id="pi_list_1", livemode=False)
        req = ProviderRefundRequest(
            merchant_id=MERCHANT, execution_id="exec-page", scenario="none",
            order_id=ORDER.number, amount_cents=600, currency="usd",
            idempotency_key="rewind:demo-kitchen:exec-page", policy_version=1, target=ref,
        )

        # Page 1 has unrelated refund + malformed amount; page 2 has the matching refund.
        pages = [
            {"object": "list", "has_more": True, "data": [
                {"id": "re_other_1", "object": "refund", "amount": "bad", "currency": "usd", "status": "succeeded",
                 "metadata": {"rewind_merchant_id": MERCHANT, "rewind_execution_id": "exec-page"}},
            ]},
            {"object": "list", "has_more": False, "data": [
                {"id": "re_found_p2", "object": "refund", "amount": 600, "currency": "usd", "status": "succeeded",
                 "payment_intent": {"id": "pi_list_1", "livemode": False},
                 "metadata": {"rewind_merchant_id": MERCHANT, "rewind_execution_id": "exec-page"}},
            ]},
        ]
        seen_paths = []
        def paged_transport(method, path, params, headers, timeout):
            seen_paths.append(path)
            return 200, pages.pop(0)

        found = StripeTestRefundProvider(secret, transport=paged_transport, use_sdk=False).find_refund_by_execution(req)
        self.assertIsNotNone(found)
        self.assertEqual(found.provider_refund_id, "re_found_p2")
        self.assertIn("starting_after=re_other_1", seen_paths[1])

        # Multiple matches raise ambiguous_refund_match rather than returning None.
        dup_provider = StripeTestRefundProvider(
            secret,
            transport=lambda *args: (200, {"object": "list", "has_more": False, "data": [
                {"id": "re_dup_1", "object": "refund", "amount": 600, "currency": "usd", "status": "succeeded",
                 "payment_intent": {"id": "pi_list_1", "livemode": False},
                 "metadata": {"rewind_merchant_id": MERCHANT, "rewind_execution_id": "exec-page"}},
                {"id": "re_dup_2", "object": "refund", "amount": 600, "currency": "usd", "status": "succeeded",
                 "payment_intent": {"id": "pi_list_1", "livemode": False},
                 "metadata": {"rewind_merchant_id": MERCHANT, "rewind_execution_id": "exec-page"}},
            ]}),
            use_sdk=False,
        )
        with self.assertRaises(ProviderUnknownError) as ctx:
            dup_provider.find_refund_by_execution(req)
        self.assertEqual(ctx.exception.code, "ambiguous_refund_match")

        # Infinite has_more stops at page cap and raises listing_truncated instead of silent not_found.
        call_n = {"n": 0}
        def endless_transport(*args):
            call_n["n"] += 1
            return 200, {"object": "list", "has_more": True, "data": [
                {"id": f"re_page_{call_n['n']}", "object": "refund", "amount": 100, "currency": "usd", "status": "succeeded",
                 "metadata": {"rewind_merchant_id": MERCHANT, "rewind_execution_id": "other"}},
            ]}

        with self.assertRaises(ProviderUnknownError) as ctx:
            StripeTestRefundProvider(secret, transport=endless_transport, use_sdk=False).find_refund_by_execution(req)
        self.assertEqual(ctx.exception.code, "listing_truncated")
        self.assertEqual(call_n["n"], 5)


class DurableExecutionAndReconciliationTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.db_path = self.dir / "history.sqlite3"
        self.fixtures_path = self.dir / "stripe-fixtures.json"
        save_stripe_fixtures(self.fixtures_path, {
            f"{MERCHANT}:default:{ORDER.number}": ProviderPaymentRef(
                merchant_id=MERCHANT, scenario="default", order_id=ORDER.number,
                currency="usd", amount_cents=1000, payment_intent_id="pi_test_4821", livemode=False,
            ),
        })
        self.history = HistoryStore(self.db_path, ORDERS, ISSUE)
        self.gen = self.history.snapshot(MERCHANT, "none", ORDER.number).generation

    def _service(self, provider, **kwargs):
        return ProviderExecutionService(
            self.history,
            provider,
            fixture_loader=lambda: load_stripe_fixtures(self.fixtures_path),
            **kwargs,
        )

    def test_sqlite_migration_v2_creates_provider_tables_alongside_v1(self):
        with closing(sqlite3.connect(self.db_path)) as db:
            versions = [r[0] for r in db.execute("SELECT version FROM schema_migrations ORDER BY version")]
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertEqual(versions, [1, 2])
        self.assertTrue({"orders", "refund_events", "refund_executions", "provider_executions", "provider_execution_events", "provider_webhook_events"}.issubset(tables))

    def test_entitlement_policy_changes_and_idempotent_replay(self):
        fake = RecordingFakeProvider()
        svc = self._service(fake)
        sixty = replace(DEFAULT_POLICY, refund_percentage=60, version=1)
        eighty = replace(DEFAULT_POLICY, refund_percentage=80, version=2)

        # $10 at 60% on partial ($4 settled) -> $2 authorized, explicit integer cents sent.
        res1 = svc.execute(
            merchant_id=MERCHANT, scenario="partial", order_id=ORDER.number,
            policy=sixty, proposed_cents=1000, execution_id="exec-partial-1", generation=self.gen,
        )
        self.assertEqual(res1["authorized_cents"], 200)
        self.assertEqual(res1["local_state"], "succeeded")
        self.assertEqual(res1["provider_refund_id"], "re_test_1")
        self.assertEqual(len(fake.create_calls), 1)
        self.assertEqual(fake.create_calls[0].amount_cents, 200)
        self.assertEqual(fake.create_calls[0].idempotency_key, "rewind:demo-kitchen:exec-partial-1")

        # Same execution ID replays stored result without a second provider refund.
        replay = svc.execute(
            merchant_id=MERCHANT, scenario="partial", order_id=ORDER.number,
            policy=sixty, proposed_cents=1000, execution_id="exec-partial-1", generation=self.gen,
        )
        self.assertTrue(replay["duplicate_prevented"])
        self.assertEqual(replay["provider_refund_id"], "re_test_1")
        self.assertEqual(len(fake.create_calls), 1)

        # Changed inputs with the same execution ID must conflict.
        with self.assertRaises(DuplicateExecutionConflict):
            svc.execute(
                merchant_id=MERCHANT, scenario="partial", order_id=ORDER.number,
                policy=eighty, proposed_cents=1000, execution_id="exec-partial-1", generation=self.gen,
            )

        # Different ID under same 60% policy sees $0 remaining and makes no provider call.
        zero = svc.execute(
            merchant_id=MERCHANT, scenario="partial", order_id=ORDER.number,
            policy=sixty, proposed_cents=1000, execution_id="exec-partial-zero", generation=self.gen,
        )
        self.assertEqual(zero["authorized_cents"], 0)
        self.assertEqual(zero["local_state"], "authorized_zero")
        self.assertFalse(zero["provider_called"])
        self.assertEqual(len(fake.create_calls), 1)

        # Policy edit to 80% unlocks remaining $2 for new execution ID while old ID still replays $2.
        res2 = svc.execute(
            merchant_id=MERCHANT, scenario="partial", order_id=ORDER.number,
            policy=eighty, proposed_cents=1000, execution_id="exec-partial-2", generation=self.gen,
        )
        self.assertEqual(res2["authorized_cents"], 200)
        self.assertEqual(res2["local_state"], "succeeded")
        self.assertEqual(len(fake.create_calls), 2)
        self.assertEqual(svc.execute(
            merchant_id=MERCHANT, scenario="partial", order_id=ORDER.number,
            policy=sixty, proposed_cents=1000, execution_id="exec-partial-1", generation=self.gen,
        )["policy_version"], 1)

    def test_no_provider_call_on_review_or_missing_proposal(self):
        fake = RecordingFakeProvider()
        svc = self._service(fake)
        low_threshold = replace(DEFAULT_POLICY, review_above_cents=800)

        for eid, pol, prop in [
            ("exec-review", low_threshold, 1000),
            ("exec-missing", DEFAULT_POLICY, None),
            ("exec-velocity", DEFAULT_POLICY, 1000),
        ]:
            scen = "recent" if eid == "exec-velocity" else "none"
            res = svc.execute(
                merchant_id=MERCHANT, scenario=scen, order_id=ORDER.number,
                policy=pol, proposed_cents=prop, execution_id=eid, generation=self.gen,
            )
            self.assertEqual(res["local_state"], "blocked_review")
            self.assertFalse(res["provider_called"])
            self.assertIsNone(res["provider_refund_id"])
        self.assertEqual(len(fake.create_calls), 0)

    def test_provider_pending_failed_canceled_and_unknown_reconciliation(self):
        # 1. Pending -> Reconcile -> Succeeded (single hold converts to settled without double counting)
        state_holder = {"status": "pending"}

        def create_pending(req):
            return ProviderRefundResponse(
                provider="stripe_test", status="pending", raw_status="requires_action",
                amount_cents=req.amount_cents, currency="usd", livemode=False,
                provider_refund_id="re_pend_1", created_at=int(time.time()),
            )

        def retrieve_state(refund_id):
            return ProviderRefundResponse(
                provider="stripe_test", status=state_holder["status"], raw_status=state_holder["status"],
                amount_cents=600, currency="usd", livemode=False,
                provider_refund_id=refund_id, created_at=int(time.time()),
            )

        fake = RecordingFakeProvider(create_fn=create_pending, retrieve_fn=retrieve_state)
        svc = self._service(fake)
        sixty = replace(DEFAULT_POLICY, refund_percentage=60)
        pending_res = svc.execute(
            merchant_id=MERCHANT, scenario="none", order_id=ORDER.number,
            policy=sixty, proposed_cents=1000, execution_id="exec-pend", generation=self.gen,
        )
        self.assertEqual(pending_res["local_state"], "pending")
        self.assertTrue(pending_res["hold_active"])
        snap = self.history.snapshot(MERCHANT, "none", ORDER.number)
        self.assertEqual(snap.order.pending_refunds_cents, 600)
        self.assertEqual(snap.order.prior_refunds_cents, 0)

        # Reset must refuse while Stripe execution is unresolved!
        with self.assertRaises(UnresolvedProviderExecutionError):
            self.history.reset_demo()

        # Reconcile to succeeded -> converts hold to settled (no double count!)
        state_holder["status"] = "succeeded"
        settled = svc.reconcile(MERCHANT, "exec-pend")
        self.assertEqual(settled["local_state"], "succeeded")
        self.assertFalse(settled["hold_active"])
        snap_after = self.history.snapshot(MERCHANT, "none", ORDER.number)
        self.assertEqual(snap_after.order.pending_refunds_cents, 0)
        self.assertEqual(snap_after.order.prior_refunds_cents, 600)

        # 2. Timeout leaves unknown hold; reconcile finds refund created with same key and settles;
        # failed/canceled releases hold.
        def timeout_once(req):
            raise ProviderUnknownError("timeout after accept")

        timeout_fake = RecordingFakeProvider(
            create_fn=timeout_once,
            find_fn=lambda req: ProviderRefundResponse(
                provider="stripe_test", status="canceled", raw_status="canceled",
                amount_cents=req.amount_cents, currency="usd", livemode=False,
                provider_refund_id="re_cancel_2", created_at=int(time.time()),
            ),
        )
        history2 = HistoryStore(self.dir / "h2.sqlite3", ORDERS, ISSUE)
        gen2 = history2.snapshot(MERCHANT, "none", ORDER.number).generation
        svc2 = ProviderExecutionService(history2, timeout_fake, fixture_loader=lambda: load_stripe_fixtures(self.fixtures_path))
        unknown = svc2.execute(
            merchant_id=MERCHANT, scenario="none", order_id=ORDER.number,
            policy=sixty, proposed_cents=1000, execution_id="exec-timeout", generation=gen2,
        )
        self.assertEqual(unknown["local_state"], "unknown")
        self.assertTrue(unknown["hold_active"])
        self.assertEqual(history2.snapshot(MERCHANT, "none", ORDER.number).order.pending_refunds_cents, 600)

        canceled = svc2.reconcile(MERCHANT, "exec-timeout")
        self.assertEqual(canceled["local_state"], "canceled")
        self.assertFalse(canceled["hold_active"])
        self.assertEqual(history2.snapshot(MERCHANT, "none", ORDER.number).order.pending_refunds_cents, 0)
        self.assertEqual(history2.snapshot(MERCHANT, "none", ORDER.number).order.prior_refunds_cents, 0)

    def test_crash_before_submission_and_crash_after_acceptance_recover_across_reopen(self):
        # Crash 1: Right after SQLite intent commit, before provider.create_refund is called.
        class CrashError(BaseException):
            pass

        fake = RecordingFakeProvider()
        svc_crash_before = self._service(fake, after_intent_commit_hook=lambda eid: (_ for _ in ()).throw(CrashError()))
        sixty = replace(DEFAULT_POLICY, refund_percentage=60)
        with self.assertRaises(CrashError):
            svc_crash_before.execute(
                merchant_id=MERCHANT, scenario="none", order_id=ORDER.number,
                policy=sixty, proposed_cents=1000, execution_id="crash-before", generation=self.gen,
            )
        self.assertEqual(len(fake.create_calls), 0)
        self.assertEqual(self.history.snapshot(MERCHANT, "none", ORDER.number).order.pending_refunds_cents, 600)

        # Reopen database in a fresh store/service instance and recover using same execution ID.
        reopened_history = HistoryStore(self.db_path, ORDERS, ISSUE)
        reopened_svc = ProviderExecutionService(
            reopened_history, fake, fixture_loader=lambda: load_stripe_fixtures(self.fixtures_path)
        )
        recovered = reopened_svc.execute(
            merchant_id=MERCHANT, scenario="none", order_id=ORDER.number,
            policy=sixty, proposed_cents=1000, execution_id="crash-before", generation=self.gen,
        )
        self.assertEqual(recovered["local_state"], "succeeded")
        self.assertIsNotNone(recovered["submitted_at"])
        self.assertEqual(len(fake.create_calls), 1)
        self.assertEqual(reopened_history.snapshot(MERCHANT, "none", ORDER.number).order.prior_refunds_cents, 600)

        # Crash 2: Right after Stripe accepted refund, before local persistence.
        def crash_after(eid, resp):
            raise CrashError()

        svc_crash_after = ProviderExecutionService(
            reopened_history, fake,
            fixture_loader=lambda: load_stripe_fixtures(self.fixtures_path),
            after_provider_call_hook=crash_after,
        )
        eighty = replace(DEFAULT_POLICY, refund_percentage=80, version=2)
        with self.assertRaises(CrashError):
            svc_crash_after.execute(
                merchant_id=MERCHANT, scenario="none", order_id=ORDER.number,
                policy=eighty, proposed_cents=1000, execution_id="crash-after", generation=self.gen,
            )
        # Reconciling via fresh service finds the already-created refund without issuing a second refund.
        fresh_svc = ProviderExecutionService(
            HistoryStore(self.db_path, ORDERS, ISSUE), fake,
            fixture_loader=lambda: load_stripe_fixtures(self.fixtures_path),
        )
        reconciled = fresh_svc.reconcile(MERCHANT, "crash-after")
        self.assertEqual(reconciled["local_state"], "succeeded")
        self.assertEqual(reconciled["authorized_cents"], 200)
        self.assertEqual(len(fake.create_calls), 2)  # Only 1 create for crash-before, 1 for crash-after!

    def test_expired_idempotency_window_requires_manual_review_without_fresh_key(self):
        fake = RecordingFakeProvider(create_fn=lambda req: (_ for _ in ()).throw(ProviderUnknownError("timeout")))
        svc = self._service(fake, idempotency_retention_seconds=10)
        with patch("rewind.execution.time.time", return_value=1_000_000):
            unknown = svc.execute(
                merchant_id=MERCHANT, scenario="none", order_id=ORDER.number,
                policy=DEFAULT_POLICY, proposed_cents=1000, execution_id="old-unknown", generation=self.gen,
            )
            self.assertEqual(unknown["local_state"], "unknown")
        with patch("rewind.execution.time.time", return_value=1_000_050):
            # Even reconcile after retention window does NOT call create_refund again!
            manual = svc.reconcile(MERCHANT, "old-unknown")
            self.assertEqual(manual["local_state"], "manual_review_required")
            self.assertTrue(manual["hold_active"])
            self.assertEqual(len(fake.create_calls), 1)

    def test_concurrent_same_id_and_different_ids_never_over_reserve(self):
        fake = RecordingFakeProvider()
        svc = self._service(fake)
        sixty = replace(DEFAULT_POLICY, refund_percentage=60)

        with ThreadPoolExecutor(max_workers=6) as pool:
            same_id_results = list(pool.map(
                lambda _: svc.execute(
                    merchant_id=MERCHANT, scenario="none", order_id=ORDER.number,
                    policy=sixty, proposed_cents=1000, execution_id="conc-same", generation=self.gen,
                ),
                range(6),
            ))
        self.assertEqual(len(fake.create_calls), 1)
        self.assertEqual(sum(1 for r in same_id_results if not r["duplicate_prevented"]), 1)
        self.assertEqual(sum(1 for r in same_id_results if r["duplicate_prevented"]), 5)

        # Concurrent different IDs on a fresh DB cannot exceed $6 ceiling.
        h2 = HistoryStore(self.dir / "conc.sqlite3", ORDERS, ISSUE)
        g2 = h2.snapshot(MERCHANT, "none", ORDER.number).generation
        fake2 = RecordingFakeProvider()
        svc2 = ProviderExecutionService(h2, fake2, fixture_loader=lambda: load_stripe_fixtures(self.fixtures_path))
        with ThreadPoolExecutor(max_workers=6) as pool:
            diff_results = list(pool.map(
                lambda idx: svc2.execute(
                    merchant_id=MERCHANT, scenario="none", order_id=ORDER.number,
                    policy=sixty, proposed_cents=1000, execution_id=f"conc-diff-{idx}", generation=g2,
                ),
                range(6),
            ))
        self.assertEqual(len(fake2.create_calls), 1)
        self.assertEqual(sum(r["authorized_cents"] or 0 for r in diff_results), 600)

    def test_webhook_deduplication_and_out_of_order_safety(self):
        fake = RecordingFakeProvider(create_fn=lambda req: ProviderRefundResponse(
            provider="stripe_test", status="pending", raw_status="pending",
            amount_cents=req.amount_cents, currency="usd", livemode=False,
            provider_refund_id="re_wh_1", created_at=int(time.time()),
        ))
        svc = self._service(fake)
        svc.execute(
            merchant_id=MERCHANT, scenario="none", order_id=ORDER.number,
            policy=DEFAULT_POLICY, proposed_cents=1000, execution_id="exec-wh", generation=self.gen,
        )
        succeeded_evt = {
            "id": "evt_1", "type": "refund.updated", "livemode": False,
            "data": {"object": {"id": "re_wh_1", "object": "refund", "amount": 1000, "currency": "usd", "status": "succeeded", "livemode": False}},
        }
        first = svc.apply_webhook_event(succeeded_evt)
        self.assertTrue(first["applied"])
        self.assertEqual(first["local_state"], "succeeded")
        # Duplicate event ID ignored.
        dup = svc.apply_webhook_event(succeeded_evt)
        self.assertTrue(dup["duplicate"])
        self.assertFalse(dup["applied"])
        # Out-of-order stale pending/failed event cannot overwrite succeeded.
        stale = {
            "id": "evt_2", "type": "refund.updated", "livemode": False,
            "data": {"object": {"id": "re_wh_1", "object": "refund", "amount": 1000, "currency": "usd", "status": "pending", "livemode": False}},
        }
        stale_res = svc.apply_webhook_event(stale)
        self.assertFalse(stale_res["applied"])
        self.assertEqual(stale_res["reason"], "already_terminal")
        self.assertEqual(svc.get_execution(MERCHANT, "exec-wh")["local_state"], "succeeded")

        # Real Stripe refund webhook omits `livemode` inside data.object while outer event has livemode=False.
        # Re-open fresh history to test webhook against pending execution without refund object livemode.
        h_wh = HistoryStore(self.dir / "wh.sqlite3", ORDERS, ISSUE)
        g_wh = h_wh.snapshot(MERCHANT, "none", ORDER.number).generation
        svc_wh = ProviderExecutionService(h_wh, fake, fixture_loader=lambda: load_stripe_fixtures(self.fixtures_path))
        svc_wh.execute(
            merchant_id=MERCHANT, scenario="none", order_id=ORDER.number,
            policy=DEFAULT_POLICY, proposed_cents=1000, execution_id="exec-wh-2", generation=g_wh,
        )
        endive_evt = {
            "id": "evt_endive_1", "type": "refund.updated", "livemode": False,
            "data": {"object": {"id": "re_wh_1", "object": "refund", "amount": 1000, "currency": "usd", "status": "succeeded"}},
        }
        applied_endive = svc_wh.apply_webhook_event(endive_evt)
        self.assertTrue(applied_endive["applied"])
        self.assertEqual(applied_endive["local_state"], "succeeded")
        with self.assertRaises(ProviderValidationError):
            svc_wh.apply_webhook_event({
                "id": "evt_bad_child", "type": "refund.updated", "livemode": False,
                "data": {"object": {"id": "re_wh_1", "object": "refund", "amount": 1000, "currency": "usd", "status": "succeeded", "livemode": True}},
            })

        # Live-mode webhook event rejected.
        with self.assertRaises(ProviderValidationError):
            verify_stripe_webhook(b"{}", "sig", "whsec_test", verifier=lambda b, s, w: {"id": "evt_live", "type": "refund.updated", "livemode": True})

        # Non-integer webhook amount, mismatched refund ID via metadata fallback, and stale error clearing.
        h_edge = HistoryStore(self.dir / "wh-edge.sqlite3", ORDERS, ISSUE)
        g_edge = h_edge.snapshot(MERCHANT, "none", ORDER.number).generation
        svc_edge = ProviderExecutionService(h_edge, fake, fixture_loader=lambda: load_stripe_fixtures(self.fixtures_path))
        svc_edge.execute(
            merchant_id=MERCHANT, scenario="none", order_id=ORDER.number,
            policy=DEFAULT_POLICY, proposed_cents=1000, execution_id="exec-wh-edge", generation=g_edge,
        )
        svc_edge._record_unknown(
            MERCHANT, "exec-wh-edge", error_code="timeout", error_message="Temporary timeout", source="provider_submit",
        )
        bad_amt = svc_edge.apply_webhook_event({
            "id": "evt_bad_amt", "type": "refund.updated", "livemode": False,
            "data": {"object": {"id": "re_wh_1", "object": "refund", "amount": "not-an-int", "currency": "usd", "status": "succeeded"}},
        })
        self.assertEqual((bad_amt["applied"], bad_amt["reason"]), (False, "mismatch"))
        wrong_ref = svc_edge.apply_webhook_event({
            "id": "evt_wrong_ref", "type": "refund.updated", "livemode": False,
            "data": {"object": {
                "id": "re_spoof_2", "object": "refund", "amount": 1000, "currency": "usd", "status": "failed",
                "metadata": {"rewind_merchant_id": MERCHANT, "rewind_execution_id": "exec-wh-edge"},
            }},
        })
        self.assertEqual((wrong_ref["applied"], wrong_ref["reason"]), (False, "refund_id_mismatch"))
        settled_edge = svc_edge.apply_webhook_event({
            "id": "evt_clear_err", "type": "refund.updated", "livemode": False,
            "data": {"object": {"id": "re_wh_1", "object": "refund", "amount": 1000, "currency": "usd", "status": "succeeded"}},
        })
        self.assertTrue(settled_edge["applied"])
        detail_edge = svc_edge.get_execution(MERCHANT, "exec-wh-edge")
        self.assertEqual(detail_edge["local_state"], "succeeded")
        self.assertIsNone(detail_edge["error_code"])
        self.assertIsNone(detail_edge["error"])

    def test_post_2xx_validation_error_retains_hold_instead_of_marking_failed(self):
        secret = "sk_test_holdkept999"
        def transport(method, path, params, headers, timeout):
            if method == "GET" and path.startswith("/v1/payment_intents/"):
                return 200, {
                    "id": "pi_test_4821", "object": "payment_intent", "currency": "usd",
                    "status": "succeeded", "amount_received": 1000, "livemode": False,
                    "metadata": {"rewind_merchant_id": MERCHANT},
                }
            if method == "POST" and path == "/v1/refunds":
                # Simulate unexpected live parent returned after 2xx.
                return 200, {
                    "id": "re_bad_1", "object": "refund", "amount": 600, "currency": "usd",
                    "status": "succeeded", "payment_intent": {"id": "pi_live_oops", "livemode": True},
                }
            raise AssertionError(f"Unexpected call: {method} {path}")

        stripe_provider = StripeTestRefundProvider(secret, transport=transport, use_sdk=False)
        svc = self._service(stripe_provider)
        sixty = replace(DEFAULT_POLICY, refund_percentage=60)
        res = svc.execute(
            merchant_id=MERCHANT, scenario="none", order_id=ORDER.number,
            policy=sixty, proposed_cents=1000, execution_id="exec-keep-hold", generation=self.gen,
        )
        self.assertEqual(res["local_state"], "unknown")
        self.assertTrue(res["hold_active"])
        self.assertEqual(res["error_code"], "live_mode_rejected")
        self.assertEqual(self.history.snapshot(MERCHANT, "none", ORDER.number).order.pending_refunds_cents, 600)

    def test_preflight_failure_releases_hold_instead_of_leaving_stale_pending_reservation(self):
        # A pre-flight verify_payment_target error happens BEFORE POST /v1/refunds is ever sent,
        # so the reservation must be released rather than stranded as an unknown hold.
        def preflight_boom(target, expected_merchant_id, expected_currency, min_paid_cents):
            raise TypeError("PaymentIntent is not iterable")

        fake = RecordingFakeProvider(verify_fn=preflight_boom)
        svc = self._service(fake)
        sixty = replace(DEFAULT_POLICY, refund_percentage=60)
        res = svc.execute(
            merchant_id=MERCHANT, scenario="none", order_id=ORDER.number,
            policy=sixty, proposed_cents=1000, execution_id="exec-preflight-boom", generation=self.gen,
        )
        self.assertEqual(res["local_state"], "failed")
        self.assertFalse(res["hold_active"])
        self.assertEqual(len(fake.create_calls), 0)
        snap = self.history.snapshot(MERCHANT, "none", ORDER.number)
        self.assertEqual(snap.order.pending_refunds_cents, 0)
        self.assertEqual(snap.order.prior_refunds_cents, 0)

    def test_stale_pending_reservations_reconcile_without_creating_new_refunds(self):
        # Reproduce the Demo Kitchen #4821 state: $6 + $4 unknown holds consuming the full $10 order.
        unknown_fake = RecordingFakeProvider(create_fn=lambda req: (_ for _ in ()).throw(ProviderUnknownError("timeout")))
        svc = self._service(unknown_fake)
        sixty_v2 = replace(DEFAULT_POLICY, refund_percentage=60, version=2)
        hundred_v1 = replace(DEFAULT_POLICY, refund_percentage=100, version=1)

        r6 = svc.execute(
            merchant_id=MERCHANT, scenario="none", order_id=ORDER.number,
            policy=sixty_v2, proposed_cents=1000, execution_id="stale-600", generation=self.gen,
        )
        r4 = svc.execute(
            merchant_id=MERCHANT, scenario="none", order_id=ORDER.number,
            policy=hundred_v1, proposed_cents=1000, execution_id="stale-400", generation=self.gen,
        )
        self.assertEqual((r6["local_state"], r4["local_state"]), ("unknown", "unknown"))
        snap = self.history.snapshot(MERCHANT, "none", ORDER.number)
        self.assertEqual(snap.order.pending_refunds_cents, 1000)
        self.assertEqual(snap.order.prior_refunds_cents, 0)
        create_calls_before = len(unknown_fake.create_calls)

        # Case 1: Uncertain on Stripe (no matching refund object) -> retain BOTH holds and original keys,
        # never create new refunds, and keep blocking a third execution as $0 remaining.
        not_found_fake = RecordingFakeProvider(find_fn=lambda req: None)
        reconcile_uncertain = self._service(not_found_fake)
        rec6 = reconcile_uncertain.reconcile(MERCHANT, "stale-600")
        rec4 = reconcile_uncertain.reconcile(MERCHANT, "stale-400")
        self.assertEqual((rec6["local_state"], rec6["hold_active"], rec6["error_code"]), ("unknown", True, "not_found"))
        self.assertEqual((rec4["local_state"], rec4["hold_active"], rec4["error_code"]), ("unknown", True, "not_found"))
        self.assertEqual(rec6["idempotency_key"], r6["idempotency_key"])
        self.assertEqual(rec4["idempotency_key"], r4["idempotency_key"])
        self.assertEqual(len(not_found_fake.create_calls), 0)
        self.assertEqual(len(unknown_fake.create_calls), create_calls_before)
        blocked = reconcile_uncertain.execute(
            merchant_id=MERCHANT, scenario="none", order_id=ORDER.number,
            policy=hundred_v1, proposed_cents=1000, execution_id="stale-third", generation=self.gen,
        )
        self.assertEqual(blocked["local_state"], "authorized_zero")
        self.assertEqual(len(not_found_fake.create_calls), 0)

        # Case 2: Stripe reports $6 succeeded and $4 canceled -> settle $6 (no double count),
        # release $4 hold, restore $4 refundable balance, and create ZERO new refunds.
        def find_resolved(req):
            if req.execution_id == "stale-600":
                return ProviderRefundResponse(
                    provider="stripe_test", status="succeeded", raw_status="succeeded",
                    amount_cents=600, currency="usd", livemode=False,
                    provider_refund_id="re_stale_600", created_at=int(time.time()),
                )
            if req.execution_id == "stale-400":
                return ProviderRefundResponse(
                    provider="stripe_test", status="canceled", raw_status="canceled",
                    amount_cents=400, currency="usd", livemode=False,
                    provider_refund_id="re_stale_400", created_at=int(time.time()),
                )
            return None

        resolved_fake = RecordingFakeProvider(find_fn=find_resolved)
        reconcile_resolved = self._service(resolved_fake)
        settled6 = reconcile_resolved.reconcile(MERCHANT, "stale-600")
        released4 = reconcile_resolved.reconcile(MERCHANT, "stale-400")
        self.assertEqual((settled6["local_state"], settled6["hold_active"], settled6["provider_refund_id"]), ("succeeded", False, "re_stale_600"))
        self.assertEqual((released4["local_state"], released4["hold_active"], released4["provider_refund_id"]), ("canceled", False, "re_stale_400"))
        self.assertEqual(len(resolved_fake.create_calls), 0)
        final_snap = self.history.snapshot(MERCHANT, "none", ORDER.number)
        self.assertEqual(final_snap.order.prior_refunds_cents, 600)
        self.assertEqual(final_snap.order.pending_refunds_cents, 0)
        self.assertEqual(final_snap.payload(hundred_v1)["remaining_entitlement_cents"], 400)
        self.assertEqual(final_snap.payload(sixty_v2)["remaining_entitlement_cents"], 0)


class SmokeTestDiagnosticsTests(unittest.TestCase):
    @staticmethod
    def _creator(provider, *, merchant_id, scenario, order):
        return ProviderPaymentRef(
            merchant_id=merchant_id, scenario=scenario, order_id=order.number,
            currency="usd", amount_cents=order.net_paid_cents or order.net_item_cents,
            payment_intent_id="pi_smoke_1", charge_id="ch_smoke_1", livemode=False,
        )

    def test_failed_execution_reports_sanitized_error_and_never_retrieves_missing_id(self):
        secret = "sk_test_leakcheck999"
        retrieve_called = []

        def fail_create(req):
            raise ProviderValidationError(f"Charge already refunded using key {secret}", code="charge_already_refunded")

        def fail_retrieve(rid):
            retrieve_called.append(rid)
            raise AssertionError("retrieve_refund must never be called for a missing refund ID")

        fake = RecordingFakeProvider(create_fn=fail_create, retrieve_fn=fail_retrieve)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = stripe_smoke_test.run_smoke_test(fake, ORDERS, payment_intent_creator=self._creator)

        self.assertEqual(rc, 1)
        self.assertEqual(retrieve_called, [])
        self.assertEqual(len(fake.create_calls), 1)  # Retry replayed failed execution idempotently.
        self.assertIn("duplicate_prevented=True", out.getvalue())
        self.assertIn("error_code=charge_already_refunded", err.getvalue())
        self.assertIn("[REDACTED]", err.getvalue())
        self.assertNotIn(secret, err.getvalue())

    def test_missing_refund_id_skips_retrieve_and_fails_clearly(self):
        retrieve_called = []
        fake = RecordingFakeProvider(
            create_fn=lambda req: ProviderRefundResponse(
                provider="stripe_test", status="succeeded", raw_status="succeeded",
                amount_cents=req.amount_cents, currency="usd", livemode=False,
                provider_refund_id=None, created_at=int(time.time()),
            ),
            retrieve_fn=lambda rid: retrieve_called.append(rid),
        )
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = stripe_smoke_test.run_smoke_test(fake, ORDERS, payment_intent_creator=self._creator)

        self.assertEqual(rc, 1)
        self.assertEqual(retrieve_called, [])
        self.assertIn("skipping retrieve_refund", err.getvalue())

    def test_smoke_test_passes_with_endive_refund_shape_without_livemode(self):
        def transport(method, path, params, headers, timeout):
            if method == "GET" and path.startswith("/v1/payment_intents/"):
                return 200, {
                    "id": "pi_smoke_1", "object": "payment_intent", "currency": "usd",
                    "status": "succeeded", "amount_received": 1000, "livemode": False,
                    "metadata": {"rewind_merchant_id": MERCHANT},
                }
            if method == "POST" and path == "/v1/refunds":
                return 200, {
                    "id": "re_smoke_endive", "object": "refund", "amount": 600, "currency": "usd",
                    "status": "succeeded", "payment_intent": {"id": "pi_smoke_1", "livemode": False},
                    "metadata": {"rewind_merchant_id": MERCHANT},
                }
            if method == "GET" and path.startswith("/v1/refunds/re_smoke_endive"):
                return 200, {
                    "id": "re_smoke_endive", "object": "refund", "amount": 600, "currency": "usd",
                    "status": "succeeded", "payment_intent": {"id": "pi_smoke_1", "livemode": False},
                    "metadata": {"rewind_merchant_id": MERCHANT},
                }
            if method == "GET" and path.startswith("/v1/refunds?"):
                return 200, {
                    "object": "list", "has_more": False, "url": "/v1/refunds",
                    "data": [{"id": "re_smoke_endive", "object": "refund", "amount": 600, "currency": "usd", "status": "succeeded"}],
                }
            raise AssertionError(f"Unexpected call: {method} {path}")

        provider = StripeTestRefundProvider("sk_test_smokefake", transport=transport, use_sdk=False)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = stripe_smoke_test.run_smoke_test(provider, ORDERS, payment_intent_creator=self._creator)

        self.assertEqual(rc, 0, msg=err.getvalue())
        self.assertIn("Verified single Stripe refund on pi_smoke_1: re_smoke_endive (succeeded)", out.getvalue())


class ProviderHTTPTests(unittest.TestCase):
    @contextmanager
    def serving(self, provider=None, provider_config=None, fixtures_path=None, webhook_verifier=None):
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "http-provider.sqlite3"
            with create_server(
                0,
                history_path=db_path,
                provider=provider,
                provider_config=provider_config,
                fixtures_path=fixtures_path,
                webhook_verifier=webhook_verifier,
            ) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    def request(method, path, body=None, headers=None):
                        with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=10)) as conn:
                            req_headers = {"Content-Type": "application/json", **(headers or {})}
                            raw = body if isinstance(body, (bytes, str)) else (json.dumps(body) if body is not None else None)
                            conn.request(method, path, raw, req_headers)
                            resp = conn.getresponse()
                            return resp.status, json.loads(resp.read())
                    yield request, server
                finally:
                    server.shutdown()
                    thread.join()

    def test_simulated_provider_http_execute_replay_conflict_and_read(self):
        with self.serving(
            provider=SimulatedRefundProvider(),
            provider_config=ProviderConfig(mode="simulated"),
        ) as (request, _):
            st, status_payload = request("GET", "/api/provider/status")
            self.assertEqual(st, 200)
            self.assertEqual(status_payload["mode"], "simulated")
            self.assertTrue(status_payload["simulated"])

            demo = request("GET", "/api/demo")[1]
            policy = demo["result"]["policy"]
            gen = demo["result"]["history"]["generation"]

            # Execute $10 at 100% -> simulated succeeded, no fake Stripe ID.
            st, exec_res = request("POST", "/api/provider/execute", {
                "merchant_id": MERCHANT,
                "active": policy,
                "proposed_amount": "10.00",
                "history_scenario": "none",
                "history_generation": gen,
                "execution_id": "http-sim-1",
            })
            self.assertEqual(st, 200)
            self.assertTrue(exec_res["simulated"])
            self.assertIsNone(exec_res["provider_refund_id"])
            self.assertEqual(exec_res["local_state"], "succeeded")
            self.assertEqual(exec_res["history"]["remaining_entitlement_cents"], 0)

            # Replay returns same result with duplicate_prevented=True.
            st, replay = request("POST", "/api/provider/execute", {
                "merchant_id": MERCHANT,
                "active": policy,
                "proposed_amount": "10.00",
                "history_scenario": "none",
                "history_generation": gen,
                "execution_id": "http-sim-1",
            })
            self.assertEqual(st, 200)
            self.assertTrue(replay["duplicate_prevented"])

            # Changed input conflicts (409).
            st, _ = request("POST", "/api/provider/execute", {
                "merchant_id": MERCHANT,
                "active": policy,
                "proposed_amount": "5.00",
                "history_scenario": "none",
                "history_generation": gen,
                "execution_id": "http-sim-1",
            })
            self.assertEqual(st, 409)

            # Read-only detail route returns stored receipt.
            st, detail = request("GET", f"/api/provider/executions?merchant_id={MERCHANT}&execution_id=http-sim-1")
            self.assertEqual(st, 200)
            self.assertEqual(detail["execution_id"], "http-sim-1")
            self.assertEqual(len(detail["timeline"]), 3)

            # Non-localhost Host rejected on mutating route.
            st, _ = request("POST", "/api/provider/execute", {
                "merchant_id": MERCHANT, "active": policy, "proposed_amount": "10.00",
                "history_scenario": "none", "history_generation": gen, "execution_id": "host-check",
            }, headers={"Host": "evil.example:8000"})
            self.assertEqual(st, 403)

    def test_mocked_stripe_http_reconcile_and_webhook_routes(self):
        with TemporaryDirectory() as fdir:
            fixtures_path = Path(fdir) / "stripe-fixtures.json"
            save_stripe_fixtures(fixtures_path, {
                f"{MERCHANT}:default:{ORDER.number}": ProviderPaymentRef(
                    merchant_id=MERCHANT, scenario="default", order_id=ORDER.number,
                    currency="usd", amount_cents=1000, payment_intent_id="pi_mock_1", livemode=False,
                ),
            })
            attempt = {"n": 0}

            def create_timeout_then_ok(req):
                attempt["n"] += 1
                if attempt["n"] == 1:
                    raise ProviderUnknownError("network drop")
                return ProviderRefundResponse(
                    provider="stripe_test", status="pending", raw_status="pending",
                    amount_cents=req.amount_cents, currency="usd", livemode=False,
                    provider_refund_id="re_http_1", created_at=int(time.time()),
                )

            fake = RecordingFakeProvider(
                create_fn=create_timeout_then_ok,
                find_fn=lambda req: None if attempt["n"] == 1 else fake.by_idempotency_key.get(req.idempotency_key),
                retrieve_fn=lambda rid: ProviderRefundResponse(
                    provider="stripe_test", status="succeeded", raw_status="succeeded",
                    amount_cents=600, currency="usd", livemode=False,
                    provider_refund_id=rid, created_at=int(time.time()),
                ),
            )
            cfg = ProviderConfig(mode="stripe_test", stripe_secret_key="sk_test_fake", stripe_webhook_secret="whsec_fake")
            verifier = lambda raw, sig, secret: json.loads(raw) if sig == "valid-sig" else (_ for _ in ()).throw(ValueError("bad sig"))
            with self.serving(provider=fake, provider_config=cfg, fixtures_path=fixtures_path, webhook_verifier=verifier) as (request, _):
                policy = {**request("GET", "/api/demo")[1]["result"]["policy"], "refund_percentage": "60"}
                st, res = request("POST", "/api/provider/execute", {
                    "merchant_id": MERCHANT, "active": policy, "proposed_amount": "10.00",
                    "history_scenario": "none", "history_generation": 1, "execution_id": "stripe-http-1",
                })
                self.assertEqual(st, 200)
                self.assertEqual(res["local_state"], "unknown")
                self.assertTrue(res["reconciliation_needed"])

                # Reset blocked while unresolved Stripe execution exists.
                st, _ = request("POST", "/api/reset", {})
                self.assertEqual(st, 409)

                # Reconcile (Refresh status) is read-only: preserves unknown hold and original
                # idempotency key without creating a new refund.
                st, rec = request("POST", "/api/provider/reconcile", {
                    "merchant_id": MERCHANT, "execution_id": "stripe-http-1", "active": policy,
                })
                self.assertEqual(st, 200)
                self.assertEqual(rec["local_state"], "unknown")
                self.assertTrue(rec["hold_active"])
                self.assertEqual(rec["idempotency_key"], res["idempotency_key"])
                self.assertEqual(attempt["n"], 1)
                self.assertEqual(len(fake.create_calls), 1)

                # Explicit retry via /api/provider/execute recovers safely with the same idempotency key.
                st, recovered = request("POST", "/api/provider/execute", {
                    "merchant_id": MERCHANT, "active": policy, "proposed_amount": "10.00",
                    "history_scenario": "none", "history_generation": 1, "execution_id": "stripe-http-1",
                })
                self.assertEqual(st, 200)
                self.assertEqual(recovered["local_state"], "pending")
                self.assertEqual(recovered["provider_refund_id"], "re_http_1")
                self.assertEqual(recovered["idempotency_key"], res["idempotency_key"])
                self.assertEqual(fake.create_calls[0].idempotency_key, fake.create_calls[1].idempotency_key)

                # Unsigned webhook rejected.
                st, _ = request("POST", "/api/provider/webhook", {"id": "evt_1"}, headers={"Stripe-Signature": "bad"})
                self.assertEqual(st, 400)

                # Valid webhook settles execution.
                evt_payload = json.dumps({
                    "id": "evt_ok_1", "type": "refund.updated", "livemode": False,
                    "data": {"object": {"id": "re_http_1", "object": "refund", "amount": 600, "currency": "usd", "status": "succeeded", "livemode": False}},
                })
                st, wh = request("POST", "/api/provider/webhook", evt_payload, headers={"Stripe-Signature": "valid-sig"})
                self.assertEqual(st, 200)
                self.assertTrue(wh["applied"])

                st, detail = request("GET", f"/api/provider/executions?merchant_id={MERCHANT}&execution_id=stripe-http-1")
                self.assertEqual(st, 200)
                self.assertEqual(detail["local_state"], "succeeded")
                self.assertEqual(detail["history"]["settled_cents"], 600)
                self.assertEqual(detail["history"]["remaining_entitlement_cents"], 0)

    def test_reconcile_handles_unexpected_sdk_exception_without_crashing_http(self):
        with TemporaryDirectory() as fdir:
            fixtures_path = Path(fdir) / "stripe-fixtures.json"
            save_stripe_fixtures(fixtures_path, {
                f"{MERCHANT}:default:{ORDER.number}": ProviderPaymentRef(
                    merchant_id=MERCHANT, scenario="default", order_id=ORDER.number,
                    currency="usd", amount_cents=1000, payment_intent_id="pi_sdk_err_1", livemode=False,
                ),
            })

            def boom_create(req):
                raise TypeError("StripeObject is not iterable")

            def boom_find(req):
                raise TypeError("ListObject is not iterable")

            fake = RecordingFakeProvider(create_fn=boom_create, find_fn=boom_find)
            cfg = ProviderConfig(mode="stripe_test", stripe_secret_key="sk_test_fake")
            with self.serving(provider=fake, provider_config=cfg, fixtures_path=fixtures_path) as (request, _):
                policy = {**request("GET", "/api/demo")[1]["result"]["policy"], "refund_percentage": "60"}
                st, res = request("POST", "/api/provider/execute", {
                    "merchant_id": MERCHANT, "active": policy, "proposed_amount": "10.00",
                    "history_scenario": "none", "history_generation": 1, "execution_id": "stripe-boom-1",
                })
                self.assertEqual(st, 200)
                self.assertEqual(res["local_state"], "unknown")
                self.assertTrue(res["hold_active"])

                st, rec = request("POST", "/api/provider/reconcile", {
                    "merchant_id": MERCHANT, "execution_id": "stripe-boom-1", "active": policy,
                })
                self.assertEqual(st, 200)
                self.assertEqual(rec["local_state"], "unknown")
                self.assertTrue(rec["hold_active"])
                self.assertEqual(rec["error_code"], "unexpected_provider_error")
                self.assertEqual(rec["idempotency_key"], res["idempotency_key"])
                self.assertEqual(len(fake.create_calls), 1)
                self.assertEqual(rec["history"]["remaining_entitlement_cents"], 0)

    def test_provider_status_checks_fixture_scope_and_target_id(self):
        with TemporaryDirectory() as fdir:
            fixtures_path = Path(fdir) / "stripe-fixtures.json"
            save_stripe_fixtures(fixtures_path, {
                f"{MERCHANT}:default:{ORDER.number}": ProviderPaymentRef(
                    merchant_id="retail-co", scenario="default", order_id=ORDER.number,
                    currency="usd", amount_cents=1000, payment_intent_id="pi_wrong_m", livemode=False,
                ),
                f"mealkit-co:default:{MERCHANTS['mealkit-co']['order'].number}": ProviderPaymentRef(
                    merchant_id="mealkit-co", scenario="default", order_id=MERCHANTS["mealkit-co"]["order"].number,
                    currency="usd", amount_cents=1500, payment_intent_id=None, charge_id=None, livemode=False,
                ),
                f"retail-co:default:{MERCHANTS['retail-co']['order'].number}": ProviderPaymentRef(
                    merchant_id="retail-co", scenario="default", order_id=MERCHANTS["retail-co"]["order"].number,
                    currency="usd", amount_cents=3500, payment_intent_id="pi_ok_retail", livemode=False,
                ),
            })
            cfg = ProviderConfig(mode="stripe_test", stripe_secret_key="sk_test_fake")
            with self.serving(provider=RecordingFakeProvider(), provider_config=cfg, fixtures_path=fixtures_path) as (request, _):
                st, payload = request("GET", "/api/provider/status")
                self.assertEqual(st, 200)
                self.assertFalse(payload["fixtures_ready"][MERCHANT])
                self.assertFalse(payload["fixtures_ready"]["mealkit-co"])
                self.assertTrue(payload["fixtures_ready"]["retail-co"])


class StripeSDKResourceSerializationTests(unittest.TestCase):
    def test_serializer_handles_non_dict_objects_and_rejects_bad_types(self):
        class RecursiveOnly:
            def to_dict(self, recursive=True):
                assert recursive is True
                return {"id": "pi_fake", "nested": {"k": "v"}}

        class LegacyOnly:
            def to_dict(self):
                return {"shallow": True}

            def to_dict_recursive(self):
                return {"id": "ch_fake", "nested": {"ok": True}}

        class BadNested:
            def to_dict(self, recursive=True):
                raise RuntimeError("nested serialization boom")

        self.assertEqual(serialize_stripe_object(RecursiveOnly()), {"id": "pi_fake", "nested": {"k": "v"}})
        self.assertEqual(serialize_stripe_object(LegacyOnly()), {"id": "ch_fake", "nested": {"ok": True}})
        with self.assertRaises(ProviderUnknownError):
            serialize_stripe_object(object(), is_mutation=True)
        with self.assertRaises(ProviderUnknownError) as nested_ctx:
            serialize_stripe_object({"id": "re_nested", "payment_intent": BadNested()}, is_mutation=True)
        self.assertEqual(nested_ctx.exception.code, "invalid_sdk_response")
        with self.assertRaises(Exception) as ctx:
            serialize_stripe_object(["not", "a", "dict"], is_mutation=False)
        self.assertEqual(getattr(ctx.exception, "code", None), "invalid_sdk_response")

    @unittest.skipUnless(_stripe_sdk is not None, "stripe SDK not installed in this Python interpreter")
    def test_real_stripe_sdk_resources_serialize_end_to_end(self):
        from unittest.mock import MagicMock

        pi_obj = _stripe_sdk.PaymentIntent.construct_from({
            "id": "pi_sdk_1", "object": "payment_intent", "amount": 1000, "amount_received": 1000,
            "currency": "usd", "status": "succeeded", "livemode": False,
            "metadata": {"rewind_merchant_id": MERCHANT, "rewind_order_id": str(ORDER.number)},
        }, "sk_test_fake")
        ch_obj = _stripe_sdk.Charge.construct_from({
            "id": "ch_sdk_1", "object": "charge", "amount": 1000, "currency": "usd",
            "paid": True, "status": "succeeded", "livemode": False,
            "metadata": {"rewind_merchant_id": MERCHANT},
        }, "sk_test_fake")
        rf_obj = _stripe_sdk.Refund.construct_from({
            "id": "re_sdk_1", "object": "refund", "amount": 600, "currency": "usd",
            "status": "succeeded", "created": 1798561598,
            "payment_intent": {"id": "pi_sdk_1", "object": "payment_intent", "livemode": False},
            "charge": {"id": "ch_sdk_1", "object": "charge", "livemode": False},
            "metadata": {"rewind_merchant_id": MERCHANT, "rewind_execution_id": "exec-sdk-1"},
        }, "sk_test_fake")
        list_obj = _stripe_sdk.ListObject.construct_from({
            "object": "list", "has_more": False, "url": "/v1/refunds",
            "data": [{
                "id": "re_sdk_1", "object": "refund", "amount": 600, "currency": "usd",
                "status": "succeeded", "created": 1798561598,
                "payment_intent": {"id": "pi_sdk_1", "object": "payment_intent", "livemode": False},
                "charge": "ch_sdk_1",
                "metadata": {"rewind_merchant_id": MERCHANT, "rewind_execution_id": "exec-sdk-1"},
            }],
        }, "sk_test_fake")
        ev_obj = _stripe_sdk.Event.construct_from({
            "id": "evt_sdk_1", "object": "event", "type": "refund.updated", "livemode": False,
            "data": {"object": {
                "id": "re_sdk_1", "object": "refund", "amount": 600, "currency": "usd",
                "status": "succeeded", "metadata": {"rewind_merchant_id": MERCHANT},
            }},
        }, "sk_test_fake")

        # Verify each real Stripe 17.x resource serializes to a plain dict recursively.
        for obj in (pi_obj, ch_obj, rf_obj, list_obj, ev_obj):
            plain = serialize_stripe_object(obj)
            self.assertIs(type(plain), dict)
        self.assertIs(type(serialize_stripe_object(rf_obj)["payment_intent"]), dict)
        self.assertIs(type(serialize_stripe_object(list_obj)["data"][0]), dict)
        self.assertIs(type(serialize_stripe_object(ev_obj)["data"]["object"]), dict)

        # Exercise StripeTestRefundProvider SDK paths end-to-end with real resource objects.
        fake_client = MagicMock()
        fake_client.v1.payment_intents.retrieve.return_value = pi_obj
        fake_client.v1.payment_intents.create.return_value = pi_obj
        fake_client.v1.charges.retrieve.return_value = ch_obj
        fake_client.v1.refunds.create.return_value = rf_obj
        fake_client.v1.refunds.retrieve.return_value = rf_obj
        fake_client.v1.refunds.list.return_value = list_obj

        provider = StripeTestRefundProvider("sk_test_fake", use_sdk=True)
        pi_ref = ProviderPaymentRef(MERCHANT, "none", ORDER.number, "usd", 1000, payment_intent_id="pi_sdk_1", livemode=False)
        ch_ref = ProviderPaymentRef(MERCHANT, "none", ORDER.number, "usd", 1000, charge_id="ch_sdk_1", livemode=False)
        req = ProviderRefundRequest(
            merchant_id=MERCHANT, execution_id="exec-sdk-1", scenario="none",
            order_id=ORDER.number, amount_cents=600, currency="usd",
            idempotency_key="rewind:demo-kitchen:exec-sdk-1", policy_version=1, target=pi_ref,
        )

        with patch.object(_stripe_sdk, "StripeClient", return_value=fake_client):
            provider.verify_payment_target(pi_ref, expected_merchant_id=MERCHANT, expected_currency="usd", min_paid_cents=600)
            provider.verify_payment_target(ch_ref, expected_merchant_id=MERCHANT, expected_currency="usd", min_paid_cents=600)
            created = provider.create_refund(req)
            self.assertEqual(created.provider_refund_id, "re_sdk_1")
            self.assertEqual(created.payment_intent_id, "pi_sdk_1")
            retrieved = provider.retrieve_refund("re_sdk_1", expected_merchant_id=MERCHANT)
            self.assertEqual(retrieved.charge_id, "ch_sdk_1")
            found = provider.find_refund_by_execution(req)
            self.assertIsNotNone(found)
            self.assertEqual(found.provider_refund_id, "re_sdk_1")
            created_pi = provider._http_request("POST", "/v1/payment_intents", {"amount": 1000, "currency": "usd"}, is_mutation=True)
            self.assertIs(type(created_pi), dict)
            self.assertEqual(created_pi["id"], "pi_sdk_1")

        # Verify webhook serialization accepts real Stripe Event resource object.
        verified_ev = verify_stripe_webhook(b"{}", "sig", "whsec_fake", verifier=lambda b, s, w: ev_obj)
        self.assertIs(type(verified_ev), dict)
        self.assertEqual(verified_ev["id"], "evt_sdk_1")
        self.assertIs(type(verified_ev["data"]["object"]), dict)

        # Verify unexpected SDK exception during read/mutation is wrapped cleanly without crashing.
        boom_client = MagicMock()
        boom_client.v1.refunds.list.side_effect = RuntimeError("unexpected sdk glitch sk_test_secret")
        with patch.object(_stripe_sdk, "StripeClient", return_value=boom_client):
            with self.assertRaises(Exception) as ctx:
                provider.find_refund_by_execution(req)
            self.assertEqual(getattr(ctx.exception, "code", None), "unexpected_sdk_error")
            self.assertNotIn("sk_test_secret", str(ctx.exception))

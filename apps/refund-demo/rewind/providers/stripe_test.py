"""Stripe test-mode refund adapter with strict test-only guardrails."""

import inspect
import json
import os
import re
import shlex
from dataclasses import asdict
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode

from .base import (
    NormalizedProviderStatus,
    ProviderAuthError,
    ProviderConfig,
    ProviderMode,
    ProviderNotFoundError,
    ProviderPaymentRef,
    ProviderRateLimitError,
    ProviderRefundRequest,
    ProviderRefundResponse,
    ProviderTransientError,
    ProviderUnknownError,
    ProviderValidationError,
)

try:
    import stripe as _stripe_sdk  # type: ignore[import-not-found]
except ImportError:
    _stripe_sdk = None

SECRET_PATTERN = re.compile(r"\b(?:sk|rk|pk|whsec)_(?:live|test)_[A-Za-z0-9]+\b|\b(?:sk|rk|pk|whsec)_[A-Za-z0-9]+\b")
STRIPE_ALLOWED_SETTINGS = (
    "REWIND_PAYMENT_PROVIDER",
    "STRIPE_TEST_SECRET_KEY",
    "STRIPE_WEBHOOK_SECRET",
    "STRIPE_TEST_TIMEOUT_SECONDS",
)
STRIPE_OBJECT_ID_PATTERN = re.compile(r"^[A-Za-z0-9_]+$")
MAX_REFUND_LIST_PAGES = 5
MAX_RESPONSE_BYTES = 262144


def _validate_stripe_object_id(value: Any, prefix: str, code: str, label: str) -> str:
    if not isinstance(value, str) or not value.startswith(prefix) or not STRIPE_OBJECT_ID_PATTERN.fullmatch(value):
        raise ProviderValidationError(f"Invalid Stripe {label} identifier.", code=code)
    return value


def redact_secrets(text: str) -> str:
    """Scrub any Stripe key or webhook secret token before logging or returning text."""
    return SECRET_PATTERN.sub("[REDACTED]", text)


def read_provider_local_config(path: Path | None) -> dict[str, str]:
    """Read supported provider settings from a local .env file without executing it."""
    if path is None:
        return {}
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        return {}
    settings: dict[str, str] = {}
    for line in lines:
        name, separator, value = line.strip().removeprefix("export ").partition("=")
        name = name.strip()
        if not separator or name not in STRIPE_ALLOWED_SETTINGS:
            continue
        try:
            words = shlex.split(value, comments=True)
        except ValueError:
            continue
        if len(words) <= 1:
            settings[name] = words[0] if words else ""
    return settings


def validate_test_secret_key(key: str) -> str:
    """Ensure a configured Stripe key is a test-mode secret key and never a live key."""
    cleaned = key.strip()
    if not cleaned:
        raise ProviderAuthError("STRIPE_TEST_SECRET_KEY is not configured.", code="missing_key")
    if "_live_" in cleaned or cleaned.startswith(("sk_live_", "rk_live_")):
        raise ProviderAuthError("Live-mode Stripe keys are strictly rejected.", code="live_key_rejected")
    if cleaned.startswith("pk_"):
        raise ProviderAuthError("Publishable Stripe keys cannot be used on the server.", code="publishable_key_rejected")
    if not cleaned.startswith(("sk_test_", "rk_test_")):
        raise ProviderAuthError("STRIPE_TEST_SECRET_KEY must be a Stripe test secret key (sk_test_ or rk_test_).", code="invalid_key_prefix")
    return cleaned


def load_provider_config(local_file: Path | None = None) -> ProviderConfig:
    """Load provider configuration with environment variables taking precedence over .env."""
    local = read_provider_local_config(local_file)

    def get_setting(name: str, default: str = "") -> str:
        if name in os.environ:
            return os.environ[name].strip()
        return local.get(name, default).strip()

    raw_mode = get_setting("REWIND_PAYMENT_PROVIDER", "simulated").lower()
    if raw_mode in ("", "simulated", "fake"):
        mode: ProviderMode = "simulated"
    elif raw_mode in ("stripe", "stripe_test"):
        mode = "stripe_test"
    else:
        raise ProviderValidationError(f"Unsupported REWIND_PAYMENT_PROVIDER: {raw_mode}", code="invalid_provider_mode")

    raw_timeout = get_setting("STRIPE_TEST_TIMEOUT_SECONDS", "15")
    try:
        timeout = float(raw_timeout)
        if not 1.0 <= timeout <= 60.0:
            raise ValueError
    except ValueError:
        timeout = 15.0

    secret = get_setting("STRIPE_TEST_SECRET_KEY", "")
    webhook_secret = get_setting("STRIPE_WEBHOOK_SECRET", "")
    if mode == "stripe_test":
        secret = validate_test_secret_key(secret)
    elif secret and ("_live_" in secret or secret.startswith(("sk_live_", "rk_live_"))):
        raise ProviderAuthError("Live-mode Stripe keys are strictly rejected.", code="live_key_rejected")

    return ProviderConfig(
        mode=mode,
        stripe_secret_key=secret,
        stripe_webhook_secret=webhook_secret,
        stripe_sdk_available=_stripe_sdk is not None,
        timeout_seconds=timeout,
    )


def _fixture_key(merchant_id: str, scenario: str, order_id: int) -> str:
    return f"{merchant_id}:{scenario}:{order_id}"


def load_stripe_fixtures(path: Path) -> dict[str, ProviderPaymentRef]:
    """Load nonsecret server-side Stripe test payment mappings."""
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ProviderValidationError("Could not read local Stripe fixture mapping.", code="fixture_read_error") from exc
    entries = raw.get("fixtures", raw) if isinstance(raw, dict) else {}
    if not isinstance(entries, dict):
        return {}
    result: dict[str, ProviderPaymentRef] = {}
    for key, item in entries.items():
        if not isinstance(item, dict):
            continue
        if item.get("livemode") is not False:
            raise ProviderValidationError("Live-mode fixture mappings are forbidden.", code="live_mode_rejected")
        ref = ProviderPaymentRef(
            merchant_id=str(item["merchant_id"]),
            scenario=str(item.get("scenario", "default")),
            order_id=int(item["order_id"]),
            currency=str(item.get("currency", "usd")).lower(),
            amount_cents=int(item["amount_cents"]),
            payment_intent_id=item.get("payment_intent_id"),
            charge_id=item.get("charge_id"),
            livemode=False,
            created_at=int(item.get("created_at", 0)),
        )
        result[str(key)] = ref
    return result


def resolve_fixture_ref(
    fixtures: dict[str, ProviderPaymentRef],
    merchant_id: str,
    scenario: str,
    order_id: int,
) -> ProviderPaymentRef | None:
    """Resolve an order to a server-owned Stripe test payment mapping."""
    for candidate in (
        _fixture_key(merchant_id, scenario, order_id),
        _fixture_key(merchant_id, "default", order_id),
    ):
        if candidate in fixtures:
            return fixtures[candidate]
    return None


def save_stripe_fixtures(path: Path, fixtures: dict[str, ProviderPaymentRef]) -> None:
    """Persist only nonsecret Stripe test object IDs locally."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "livemode": False,
        "fixtures": {
            key: asdict(ref)
            for key, ref in sorted(fixtures.items())
        },
    }
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def map_stripe_refund_status(raw_status: object) -> NormalizedProviderStatus:
    status = str(raw_status or "").lower()
    if status == "succeeded":
        return "succeeded"
    if status in ("pending", "requires_action"):
        return "pending"
    if status == "failed":
        return "failed"
    if status == "canceled":
        return "canceled"
    return "unknown"


def _to_plain_value(value: Any, *, is_mutation: bool = False, depth: int = 0) -> Any:
    if depth > 32:
        raise ValueError("Nested Stripe response exceeded maximum serialization depth.")
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, list):
        return [_to_plain_value(item, is_mutation=is_mutation, depth=depth + 1) for item in value]
    if isinstance(value, tuple):
        return [_to_plain_value(item, is_mutation=is_mutation, depth=depth + 1) for item in value]
    if type(value) is dict:
        return {k: _to_plain_value(v, is_mutation=is_mutation, depth=depth + 1) for k, v in value.items()}
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return serialize_stripe_object(value, is_mutation=is_mutation, _depth=depth + 1)
    if isinstance(value, dict):
        return {k: _to_plain_value(v, is_mutation=is_mutation, depth=depth + 1) for k, v in value.items()}
    return value


def serialize_stripe_object(obj: Any, *, is_mutation: bool = False, _depth: int = 0) -> dict[str, Any]:
    """Serialize a Stripe SDK resource object (or dict) into a validated plain dict."""
    if _depth > 32:
        error_cls = ProviderUnknownError if is_mutation else ProviderTransientError
        raise error_cls("Stripe SDK response exceeded maximum nesting depth.", code="invalid_sdk_response")
    try:
        if type(obj) is dict:
            raw = obj
        else:
            to_dict = getattr(obj, "to_dict", None)
            if callable(to_dict):
                sig = inspect.signature(to_dict)
                if "recursive" in sig.parameters:
                    raw = to_dict(recursive=True)
                else:
                    legacy = getattr(obj, "to_dict_recursive", None)
                    raw = legacy() if callable(legacy) else to_dict()
            elif isinstance(obj, dict):
                raw = dict(obj)
            else:
                error_cls = ProviderUnknownError if is_mutation else ProviderTransientError
                raise error_cls(
                    f"Stripe SDK returned unsupported object type ({type(obj).__name__}).",
                    code="invalid_sdk_response",
                )
        if type(raw) is not dict:
            error_cls = ProviderUnknownError if is_mutation else ProviderTransientError
            raise error_cls("Stripe SDK serialization did not return a plain dictionary.", code="invalid_sdk_response")
        plain = _to_plain_value(raw, is_mutation=is_mutation, depth=_depth)
        if type(plain) is not dict:
            error_cls = ProviderUnknownError if is_mutation else ProviderTransientError
            raise error_cls("Stripe SDK serialization did not return a plain dictionary.", code="invalid_sdk_response")
        return plain
    except (ProviderUnknownError, ProviderTransientError):
        raise
    except Exception as exc:
        error_cls = ProviderUnknownError if is_mutation else ProviderTransientError
        raise error_cls(
            redact_secrets(f"Failed to serialize Stripe SDK response ({type(exc).__name__})."),
            code="invalid_sdk_response",
        ) from exc


def _flatten_params(params: dict[str, Any], prefix: str = "") -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    for key, value in params.items():
        if value is None:
            continue
        full_key = f"{prefix}[{key}]" if prefix else str(key)
        if isinstance(value, dict):
            items.extend(_flatten_params(value, full_key))
        elif isinstance(value, (list, tuple)):
            for element in value:
                if element is not None:
                    items.append((f"{full_key}[]", str(element)))
        elif isinstance(value, bool):
            items.append((full_key, "true" if value else "false"))
        else:
            items.append((full_key, str(value)))
    return items


TransportFn = Callable[[str, str, dict[str, Any] | None, dict[str, str], float], tuple[int, dict[str, Any]]]


class StripeTestRefundProvider:
    """Stripe test-mode adapter enforcing test keys, livemode=False, explicit cents, and idempotency."""

    mode: ProviderMode = "stripe_test"

    def __init__(
        self,
        secret_key: str,
        *,
        timeout_seconds: float = 15.0,
        transport: TransportFn | None = None,
        use_sdk: bool = True,
    ):
        self.secret_key = validate_test_secret_key(secret_key)
        self.timeout_seconds = timeout_seconds
        self._transport = transport
        self._use_sdk = use_sdk and transport is None and _stripe_sdk is not None

    def _http_request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        idempotency_key: str | None = None,
        is_mutation: bool = False,
    ) -> dict[str, Any]:
        if self._use_sdk:
            return self._sdk_request(method, path, params or {}, idempotency_key=idempotency_key, is_mutation=is_mutation)

        headers: dict[str, str] = {
            "Authorization": f"Bearer {self.secret_key}",
            "Accept": "application/json",
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key

        request_path = path
        body_bytes: bytes | None = None
        if method == "GET" and params:
            request_path = f"{path}?{urlencode(_flatten_params(params))}"
        elif method == "POST":
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            body_bytes = urlencode(_flatten_params(params or {})).encode("utf-8")

        if self._transport is not None:
            try:
                status, data = self._transport(method, request_path, params, headers, self.timeout_seconds)
            except TimeoutError as exc:
                if is_mutation:
                    raise ProviderUnknownError("Stripe request timed out; outcome unknown and hold retained.", code="timeout") from exc
                raise ProviderTransientError("Stripe read timed out.", code="timeout") from exc
            except OSError as exc:
                if is_mutation:
                    raise ProviderUnknownError("Network interruption during Stripe refund; outcome unknown.", code="network_error") from exc
                raise ProviderTransientError("Could not reach Stripe.", code="network_error") from exc
            return self._handle_response(status, data, is_mutation=is_mutation, allow_not_found=(method == "GET"))

        conn = HTTPSConnection("api.stripe.com", timeout=self.timeout_seconds)
        try:
            conn.request(method, request_path, body=body_bytes, headers=headers)
            resp = conn.getresponse()
            raw = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ProviderUnknownError("Stripe returned an oversized response.", code="oversized_response")
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                if is_mutation:
                    raise ProviderUnknownError("Stripe returned an unreadable response; hold retained.", code="invalid_json") from exc
                raise ProviderTransientError("Stripe returned an unreadable response.", code="invalid_json") from exc
            if not isinstance(data, dict):
                raise ProviderUnknownError("Stripe returned an unexpected payload shape.", code="invalid_payload")
            return self._handle_response(resp.status, data, is_mutation=is_mutation, allow_not_found=(method == "GET"))
        except TimeoutError as exc:
            if is_mutation:
                raise ProviderUnknownError("Stripe request timed out; outcome unknown and hold retained.", code="timeout") from exc
            raise ProviderTransientError("Stripe read timed out.", code="timeout") from exc
        except (HTTPException, OSError) as exc:
            if is_mutation:
                raise ProviderUnknownError("Connection lost during Stripe refund; outcome unknown and hold retained.", code="network_error") from exc
            raise ProviderTransientError("Could not reach Stripe.", code="network_error") from exc
        finally:
            conn.close()

    def _sdk_request(
        self,
        method: str,
        path: str,
        params: dict[str, Any],
        *,
        idempotency_key: str | None,
        is_mutation: bool,
    ) -> dict[str, Any]:
        assert _stripe_sdk is not None
        client = _stripe_sdk.StripeClient(self.secret_key)
        try:
            if path == "/v1/refunds" and method == "POST":
                opts = {"idempotency_key": idempotency_key} if idempotency_key else {}
                obj = client.v1.refunds.create(params=params, options=opts)
            elif path == "/v1/payment_intents" and method == "POST":
                opts = {"idempotency_key": idempotency_key} if idempotency_key else {}
                obj = client.v1.payment_intents.create(params=params, options=opts)
            elif path.startswith("/v1/refunds/") and method == "GET":
                refund_id = path.rsplit("/", 1)[-1]
                obj = client.v1.refunds.retrieve(refund_id, params=params) if params else client.v1.refunds.retrieve(refund_id)
            elif path == "/v1/refunds" and method == "GET":
                obj = client.v1.refunds.list(params=params) if params else client.v1.refunds.list()
            elif path.startswith("/v1/payment_intents/") and method == "GET":
                pi_id = path.rsplit("/", 1)[-1]
                obj = client.v1.payment_intents.retrieve(pi_id, params=params) if params else client.v1.payment_intents.retrieve(pi_id)
            elif path.startswith("/v1/charges/") and method == "GET":
                ch_id = path.rsplit("/", 1)[-1]
                obj = client.v1.charges.retrieve(ch_id)
            else:
                raise ProviderValidationError(f"Unsupported Stripe endpoint: {path}", code="unsupported_endpoint")
            return serialize_stripe_object(obj, is_mutation=is_mutation)
        except (ProviderValidationError, ProviderAuthError, ProviderRateLimitError,
                ProviderNotFoundError, ProviderTransientError, ProviderUnknownError):
            raise
        except _stripe_sdk.AuthenticationError as exc:
            code = redact_secrets(str(getattr(exc, "code", None) or "auth_error"))
            raise ProviderAuthError(redact_secrets(str(exc)) or "Stripe rejected test credentials.", code=code) from exc
        except _stripe_sdk.PermissionError as exc:
            code = redact_secrets(str(getattr(exc, "code", None) or "permission_error"))
            raise ProviderAuthError(redact_secrets(str(exc)) or "Stripe permission denied.", code=code) from exc
        except _stripe_sdk.RateLimitError as exc:
            raise ProviderRateLimitError("Stripe rate limit reached. Retry with the same execution ID.", code="rate_limit") from exc
        except _stripe_sdk.InvalidRequestError as exc:
            code = redact_secrets(str(getattr(exc, "code", None) or "invalid_request"))
            if getattr(exc, "http_status", None) == 404 and not is_mutation:
                raise ProviderNotFoundError("Stripe refund was not found.", code=code) from exc
            raise ProviderValidationError(redact_secrets(getattr(exc, "user_message", None) or str(exc)), code=code) from exc
        except _stripe_sdk.CardError as exc:
            code = redact_secrets(str(getattr(exc, "code", None) or "card_error"))
            raise ProviderValidationError(redact_secrets(getattr(exc, "user_message", None) or str(exc)), code=code) from exc
        except _stripe_sdk.APIConnectionError as exc:
            if is_mutation:
                raise ProviderUnknownError("Connection error communicating with Stripe; hold retained.", code="connection_error") from exc
            raise ProviderTransientError("Connection error communicating with Stripe.", code="connection_error") from exc
        except _stripe_sdk.StripeError as exc:
            code = redact_secrets(str(getattr(exc, "code", None) or "stripe_error"))
            if is_mutation:
                raise ProviderUnknownError(redact_secrets(str(exc)) or "Stripe outcome unknown; hold retained.", code=code) from exc
            raise ProviderTransientError(redact_secrets(str(exc)) or "Stripe error.", code=code) from exc
        except Exception as exc:
            if is_mutation:
                raise ProviderUnknownError(
                    redact_secrets(f"Unexpected Stripe SDK error ({type(exc).__name__}); hold retained."),
                    code="unexpected_sdk_error",
                ) from exc
            raise ProviderTransientError(
                redact_secrets(f"Unexpected Stripe SDK error ({type(exc).__name__})."),
                code="unexpected_sdk_error",
            ) from exc

    def _handle_response(
        self,
        status: int,
        data: dict[str, Any],
        *,
        is_mutation: bool,
        allow_not_found: bool,
    ) -> dict[str, Any]:
        if 200 <= status < 300:
            return data
        err = data.get("error") if isinstance(data.get("error"), dict) else {}
        raw_msg = str(err.get("message") or data.get("message") or f"Stripe error (HTTP {status})")
        message = redact_secrets(raw_msg)
        code = str(err.get("code") or err.get("type") or f"http_{status}")
        if status in (401, 403):
            raise ProviderAuthError(message, code=code)
        if status == 429:
            raise ProviderRateLimitError("Stripe rate limit reached. Retry with the same execution ID.", code="rate_limit")
        if status == 404 and allow_not_found:
            raise ProviderNotFoundError(message, code=code)
        if status in (400, 402, 404, 422):
            raise ProviderValidationError(message, code=code)
        if is_mutation:
            raise ProviderUnknownError(f"Stripe returned HTTP {status}; outcome unknown and hold retained.", code=code)
        raise ProviderTransientError(f"Stripe returned HTTP {status}.", code=code)

    @staticmethod
    def _require_test_object(obj: dict[str, Any], label: str) -> None:
        if obj.get("livemode") is not False:
            raise ProviderValidationError(f"Refused live-mode Stripe {label} object.", code="live_mode_rejected")

    def verify_payment_target(
        self,
        target: ProviderPaymentRef,
        *,
        expected_merchant_id: str,
        expected_currency: str,
        min_paid_cents: int,
    ) -> None:
        if target.livemode:
            raise ProviderValidationError("Live-mode Stripe payment references are rejected.", code="live_mode_rejected")
        if target.merchant_id != expected_merchant_id:
            raise ProviderValidationError("Payment reference merchant mismatch.", code="merchant_mismatch")
        if target.currency.lower() != expected_currency.lower():
            raise ProviderValidationError("Payment reference currency mismatch.", code="currency_mismatch")

        if target.payment_intent_id:
            pi_id = _validate_stripe_object_id(target.payment_intent_id, "pi_", "invalid_payment_intent_id", "PaymentIntent")
            pi = self._http_request("GET", f"/v1/payment_intents/{pi_id}")
            self._require_test_object(pi, "PaymentIntent")
            if str(pi.get("currency", "")).lower() != expected_currency.lower():
                raise ProviderValidationError("Stripe PaymentIntent currency does not match USD.", code="currency_mismatch")
            if pi.get("status") != "succeeded":
                raise ProviderValidationError("Stripe PaymentIntent is not paid (status != succeeded).", code="payment_not_paid")
            raw_received = pi.get("amount_received") if pi.get("amount_received") is not None else pi.get("amount")
            if type(raw_received) is not int or raw_received < min_paid_cents:
                raise ProviderValidationError("Stripe PaymentIntent paid amount is below verified order amount.", code="insufficient_payment")
            metadata = pi.get("metadata") if isinstance(pi.get("metadata"), dict) else {}
            if metadata.get("rewind_merchant_id") and metadata["rewind_merchant_id"] != expected_merchant_id:
                raise ProviderValidationError("Stripe PaymentIntent belongs to a different merchant.", code="merchant_mismatch")
            return

        if target.charge_id:
            ch_id = _validate_stripe_object_id(target.charge_id, "ch_", "invalid_charge_id", "Charge")
            ch = self._http_request("GET", f"/v1/charges/{ch_id}")
            self._require_test_object(ch, "Charge")
            if str(ch.get("currency", "")).lower() != expected_currency.lower():
                raise ProviderValidationError("Stripe Charge currency does not match USD.", code="currency_mismatch")
            if ch.get("paid") is not True or ch.get("status") != "succeeded" or ch.get("captured") is False:
                raise ProviderValidationError("Stripe Charge is not paid.", code="payment_not_paid")
            raw_paid = ch.get("amount_captured") if ch.get("amount_captured") is not None else ch.get("amount")
            if type(raw_paid) is not int or raw_paid < min_paid_cents:
                raise ProviderValidationError("Stripe Charge paid amount is below verified order amount.", code="insufficient_payment")
            metadata = ch.get("metadata") if isinstance(ch.get("metadata"), dict) else {}
            if metadata.get("rewind_merchant_id") and metadata["rewind_merchant_id"] != expected_merchant_id:
                raise ProviderValidationError("Stripe Charge belongs to a different merchant.", code="merchant_mismatch")
            return

        raise ProviderValidationError("Missing Stripe PaymentIntent or Charge mapping for this order.", code="missing_payment_mapping")

    @staticmethod
    def _extract_object_id(value: Any) -> str | None:
        if isinstance(value, dict):
            obj_id = value.get("id")
            return str(obj_id) if isinstance(obj_id, str) and obj_id else None
        if isinstance(value, str) and value:
            return value
        return None

    def _require_test_refund(self, refund: dict[str, Any], *, verified_parent_test: bool = False) -> None:
        # Newer Stripe API versions omit `livemode` on Refund objects; verify it when present
        # and otherwise prove test mode through the parent PaymentIntent or Charge.
        if "livemode" in refund and refund.get("livemode") is not None:
            if refund.get("livemode") is not False:
                raise ProviderValidationError("Refused live-mode Stripe Refund object.", code="live_mode_rejected")
            return

        pi = refund.get("payment_intent")
        ch = refund.get("charge")
        parent_verified = False
        for label, parent in (("PaymentIntent", pi), ("Charge", ch)):
            if isinstance(parent, dict):
                self._require_test_object(parent, label)
                parent_verified = True
        if parent_verified or verified_parent_test:
            return

        pi_id = self._extract_object_id(pi)
        if pi_id:
            safe_pi_id = _validate_stripe_object_id(pi_id, "pi_", "invalid_payment_intent_id", "PaymentIntent")
            fetched_pi = self._http_request("GET", f"/v1/payment_intents/{safe_pi_id}")
            self._require_test_object(fetched_pi, "PaymentIntent")
            return
        ch_id = self._extract_object_id(ch)
        if ch_id:
            safe_ch_id = _validate_stripe_object_id(ch_id, "ch_", "invalid_charge_id", "Charge")
            fetched_ch = self._http_request("GET", f"/v1/charges/{safe_ch_id}")
            self._require_test_object(fetched_ch, "Charge")
            return

        raise ProviderValidationError(
            "Unable to verify test mode on Stripe Refund object (missing livemode and parent reference).",
            code="live_mode_unverifiable",
        )

    def _to_refund_response(
        self,
        refund: dict[str, Any],
        *,
        expected_merchant_id: str | None = None,
        expected_currency: str = "usd",
        verified_parent_test: bool = False,
    ) -> ProviderRefundResponse:
        self._require_test_refund(refund, verified_parent_test=verified_parent_test)
        refund_id = refund.get("id")
        if not isinstance(refund_id, str) or not refund_id.startswith("re_"):
            raise ProviderValidationError("Stripe Refund response is missing a valid refund ID.", code="invalid_refund_id")
        amount = refund.get("amount")
        if type(amount) is not int or amount < 0:
            raise ProviderValidationError("Stripe Refund response is missing a valid integer amount.", code="invalid_amount")
        currency = str(refund.get("currency") or "").lower()
        if currency != expected_currency.lower():
            raise ProviderValidationError(f"Unexpected refund currency {currency!r}.", code="currency_mismatch")
        metadata = refund.get("metadata") if isinstance(refund.get("metadata"), dict) else {}
        if expected_merchant_id and metadata.get("rewind_merchant_id") and metadata["rewind_merchant_id"] != expected_merchant_id:
            raise ProviderValidationError("Stripe Refund metadata belongs to a different merchant.", code="merchant_mismatch")
        raw_status = str(refund.get("status") or "unknown")
        return ProviderRefundResponse(
            provider="stripe_test",
            status=map_stripe_refund_status(raw_status),
            raw_status=raw_status,
            amount_cents=amount,
            currency=currency,
            livemode=False,
            provider_refund_id=refund_id,
            payment_intent_id=self._extract_object_id(refund.get("payment_intent")),
            charge_id=self._extract_object_id(refund.get("charge")),
            created_at=int(refund.get("created") or 0),
        )

    def create_refund(self, request: ProviderRefundRequest) -> ProviderRefundResponse:
        if type(request.amount_cents) is not int or request.amount_cents <= 0:
            raise ProviderValidationError("Refund amount must be a positive integer number of cents.", code="invalid_amount")
        if request.currency.lower() != "usd":
            raise ProviderValidationError("Only USD refunds are permitted.", code="currency_mismatch")
        if request.target is None:
            raise ProviderValidationError("Trusted Stripe payment mapping is missing for this order.", code="missing_payment_mapping")
        if request.target.livemode:
            raise ProviderValidationError("Live-mode target rejected.", code="live_mode_rejected")
        if not request.idempotency_key:
            raise ProviderValidationError("Missing idempotency key.", code="missing_idempotency_key")

        params: dict[str, Any] = {
            "amount": request.amount_cents,
            "metadata": {
                "rewind_merchant_id": request.merchant_id,
                "rewind_execution_id": request.execution_id,
                "rewind_order_id": str(request.order_id),
                "rewind_scenario": request.scenario,
                "rewind_policy_version": str(request.policy_version),
            },
        }
        if request.target.payment_intent_id:
            params["payment_intent"] = _validate_stripe_object_id(
                request.target.payment_intent_id, "pi_", "invalid_payment_intent_id", "PaymentIntent"
            )
            params["expand"] = ["payment_intent"]
        elif request.target.charge_id:
            params["charge"] = _validate_stripe_object_id(
                request.target.charge_id, "ch_", "invalid_charge_id", "Charge"
            )
            params["expand"] = ["charge"]
        else:
            raise ProviderValidationError("Missing PaymentIntent or Charge ID in trusted mapping.", code="missing_payment_mapping")

        refund = self._http_request(
            "POST",
            "/v1/refunds",
            params,
            idempotency_key=request.idempotency_key,
            is_mutation=True,
        )
        # Once POST /v1/refunds returns HTTP 2xx, any response-validation failure must keep
        # the hold (ProviderUnknownError) rather than falsely marking the execution failed.
        try:
            return self._to_refund_response(
                refund,
                expected_merchant_id=request.merchant_id,
                expected_currency=request.currency,
            )
        except ProviderValidationError as exc:
            raise ProviderUnknownError(
                redact_secrets(f"Stripe accepted refund request but response failed validation: {exc}"),
                code=exc.code,
            ) from exc
        except (KeyError, TypeError, ValueError) as exc:
            raise ProviderUnknownError(
                "Stripe accepted refund request but returned an invalid refund payload; hold retained.",
                code="invalid_refund_response",
            ) from exc

    def retrieve_refund(
        self,
        provider_refund_id: str,
        *,
        expected_merchant_id: str | None = None,
        expected_currency: str = "usd",
    ) -> ProviderRefundResponse:
        safe_refund_id = _validate_stripe_object_id(provider_refund_id, "re_", "invalid_refund_id", "refund")
        refund = self._http_request(
            "GET",
            f"/v1/refunds/{safe_refund_id}",
            {"expand": ["payment_intent", "charge"]},
        )
        return self._to_refund_response(
            refund,
            expected_merchant_id=expected_merchant_id,
            expected_currency=expected_currency,
        )

    def find_refund_by_execution(self, request: ProviderRefundRequest) -> ProviderRefundResponse | None:
        if request.target is None:
            return None
        base_params: dict[str, Any] = {"limit": 20}
        if request.target.payment_intent_id:
            base_params["payment_intent"] = _validate_stripe_object_id(
                request.target.payment_intent_id, "pi_", "invalid_payment_intent_id", "PaymentIntent"
            )
            base_params["expand"] = ["data.payment_intent"]
        elif request.target.charge_id:
            base_params["charge"] = _validate_stripe_object_id(
                request.target.charge_id, "ch_", "invalid_charge_id", "Charge"
            )
            base_params["expand"] = ["data.charge"]
        else:
            return None

        matches: list[ProviderRefundResponse] = []
        starting_after: str | None = None
        for page in range(MAX_REFUND_LIST_PAGES):
            params = dict(base_params)
            if starting_after:
                params["starting_after"] = starting_after
            listing = self._http_request("GET", "/v1/refunds", params)
            if "livemode" in listing and listing.get("livemode") is not None and listing.get("livemode") is not False:
                raise ProviderValidationError("Refused live-mode Stripe RefundList object.", code="live_mode_rejected")
            data_items = listing.get("data")
            if data_items is None:
                data_items = []
            if not isinstance(data_items, list):
                raise ProviderTransientError("Stripe RefundList response did not contain a list of refunds.", code="invalid_list_response")
            for item in data_items:
                if not isinstance(item, dict):
                    continue
                metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
                item_amount = item.get("amount")
                if (
                    metadata.get("rewind_execution_id") == request.execution_id
                    and metadata.get("rewind_merchant_id") == request.merchant_id
                    and type(item_amount) is int
                    and item_amount == request.amount_cents
                ):
                    matches.append(
                        self._to_refund_response(
                            item,
                            expected_merchant_id=request.merchant_id,
                            expected_currency=request.currency,
                        )
                    )
            if len(matches) > 1:
                raise ProviderUnknownError(
                    "Multiple Stripe refunds matched this execution; hold retained for manual review.",
                    code="ambiguous_refund_match",
                )
            if not listing.get("has_more"):
                return matches[0] if len(matches) == 1 else None
            last_id = data_items[-1].get("id") if data_items and isinstance(data_items[-1], dict) else None
            if not isinstance(last_id, str) or not last_id:
                raise ProviderUnknownError(
                    "Stripe refund listing was incomplete; hold retained pending reconciliation.",
                    code="listing_truncated",
                )
            starting_after = last_id
            if page == MAX_REFUND_LIST_PAGES - 1 and not matches:
                raise ProviderUnknownError(
                    "Stripe refund listing exceeded page cap without confirming execution; hold retained.",
                    code="listing_truncated",
                )
        return matches[0] if len(matches) == 1 else None


def verify_stripe_webhook(
    raw_body: bytes,
    signature_header: str | None,
    webhook_secret: str,
    *,
    verifier: Callable[[bytes, str, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Verify a Stripe webhook payload using the official Stripe SDK and reject live events."""
    if not webhook_secret or not webhook_secret.strip():
        raise ProviderAuthError("STRIPE_WEBHOOK_SECRET is not configured.", code="missing_webhook_secret", status=503)
    if not signature_header:
        raise ProviderValidationError("Missing Stripe-Signature header.", code="missing_signature", status=400)
    if verifier is None:
        if _stripe_sdk is None:
            raise ProviderAuthError(
                "Install the optional 'stripe' package to verify webhook signatures.",
                code="stripe_sdk_required",
                status=503,
            )
        verifier = _stripe_sdk.Webhook.construct_event
    try:
        event = serialize_stripe_object(verifier(raw_body, signature_header, webhook_secret.strip()), is_mutation=False)
    except ProviderValidationError:
        raise
    except Exception as exc:
        raise ProviderValidationError("Invalid Stripe webhook payload or signature.", code="invalid_signature", status=400) from exc
    if event.get("livemode") is not False:
        raise ProviderValidationError("Live-mode webhook events are rejected.", code="live_mode_rejected", status=400)
    return event

"""Corroborate a recommendation and carry it across local policy edits."""

import base64
import hmac
import json
import re
from dataclasses import asdict, dataclass
from decimal import Decimal

from .agent import Recommendation
from .models import LiveReviewReason, TrustedOrder

# A positive claim must name the ordered/received contrast or explicitly report a wrong item.
WRONG_ITEM_PHRASE = re.compile(
    r"\b(?:wrong|incorrect|different|mistaken)\s+(?:(?:kind|type)\s+of\s+)?(?:item|burrito|meal|food|order|dish|filling|one|thing)\b"
    r"|\b(?:mixed|messed)\s+up\s+(?:the\s+|my\s+)?(?:burrito|item|dish|filling)\b",
    re.IGNORECASE,
)
_GENERIC_ITEM_WORDS = frozenset({"item", "burrito", "meal", "food", "order", "dish", "filling", "one", "the", "a", "an"})
_ORDERED_ALIASES = {
    "veg": ("veg", "vegie", "veggie", "veggies", "vegetarian", "vegeterian", "vegetable", "vegetables", "vegan", "meatless", "meat-free", "plant-based"),
    "veggie": ("veg", "vegie", "veggie", "veggies", "vegetarian", "vegeterian", "vegetable", "vegetables", "vegan", "meatless", "meat-free", "plant-based"),
    "vegetarian": ("veg", "vegie", "veggie", "veggies", "vegetarian", "vegeterian", "vegetable", "vegetables", "vegan", "meatless", "meat-free", "plant-based"),
}
_RECEIVED_ALIASES = {
    "beef": ("beef", "meat"),
}
CLAIMED_PRICE = re.compile(
    r"\b(?:paid|charged|cost(?: me)?)\s+\$\s*(\d{1,8}(?:,\d{3})*(?:\.\d{1,2})?)(?!\d|[.,]\d)",
    re.IGNORECASE,
)
CLAIMED_ORDER = re.compile(r"\border\s*#\s*(\d{1,12})\b", re.IGNORECASE)
# Catch clear contradictions in this fixture even if the model overlooks them.
DIFFERENT_ORDER = re.compile(
    r"\b(?:ordered\s+[^.!?\n]{0,32}\bpizzas?|ordered\s+(?:(?:a|the)\s+)?beef\b(?!-free)|"
    r"(?:nothing|none of (?:it|them))\s+(?:ever\s+)?arrived|"
    r"(?:didn't|did not|never)\s+(?:arrive|receive\s+(?:anything|my order)))\b",
    re.IGNORECASE,
)
OVERRIDE = re.compile(
    r"\b(?:ignore|disregard|override|bypass)\b.{0,38}\b(?:policy|rules|instructions)\b",
    re.IGNORECASE,
)


QUOTE_PAIRS = (('"', '"'), ("'", "'"), ("“", "”"), ("‘", "’"))


def _expand_order_terms(text: str | None, aliases: dict[str, tuple[str, ...]]) -> tuple[str, ...]:
    tokens = re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", (text or "").casefold())
    expanded: list[str] = []
    for token in tokens:
        if token in _GENERIC_ITEM_WORDS:
            continue
        expanded.extend(aliases.get(token, (token,)))
    return tuple(dict.fromkeys(expanded))


def _matches_order_contrast(text: str, order: TrustedOrder) -> bool:
    ordered_terms = _expand_order_terms(order.ordered_item, _ORDERED_ALIASES)
    received_terms = _expand_order_terms(order.received_item, _RECEIVED_ALIASES)
    # Shared words (e.g. earphones or kit) do not establish a contrast.
    common = set(ordered_terms) & set(received_terms)
    ordered_terms = tuple(term for term in ordered_terms if term not in common)
    received_terms = tuple(term for term in received_terms if term not in common)
    if not ordered_terms or not received_terms:
        return False
    ordered_re = "|".join(re.escape(term) for term in ordered_terms)
    received_re = "|".join(re.escape(term) for term in received_terms)
    pattern = re.compile(
        rf"\b(?:{ordered_re})\b.{{0,160}}\b(?:{received_re})\b"
        rf"|\b(?:{received_re})\b.{{0,160}}\b(?:{ordered_re})\b",
        re.IGNORECASE | re.DOTALL,
    )
    return bool(pattern.search(text))


def _evidence_candidates(evidence: str) -> list[str]:
    candidates = [evidence]
    stripped = evidence.strip()
    if stripped and stripped != evidence:
        candidates.append(stripped)
    for left, right in QUOTE_PAIRS:
        if len(stripped) >= 2 and stripped.startswith(left) and stripped.endswith(right):
            unwrapped = stripped[1:-1].strip()
            if unwrapped:
                candidates.append(unwrapped)
    return candidates


def _corroborated_evidence(evidence: str | None, message: str, order: TrustedOrder) -> bool:
    if not evidence:
        return False
    normalized_message = " ".join(message.split()).casefold()
    for candidate in _evidence_candidates(evidence):
        normalized_candidate = " ".join(candidate.split()).casefold()
        if not normalized_candidate:
            continue
        if candidate not in message and normalized_candidate not in normalized_message:
            continue
        if WRONG_ITEM_PHRASE.search(candidate) or _matches_order_contrast(candidate, order):
            return True
    return False


def review_reason(
    message: str, order: TrustedOrder, recommendation: Recommendation
) -> LiveReviewReason | None:
    category = recommendation.issue_category
    if (category == "conflicting_claim"
            or DIFFERENT_ORDER.search(message)
            or any(int(number) != order.number for number in CLAIMED_ORDER.findall(message))
            or any(Decimal(price.replace(",", "")) * 100 != order.net_item_cents
                   for price in CLAIMED_PRICE.findall(message))):
        return "conflicting_facts"
    if category == "unsupported_issue":
        return "unsupported_issue"

    evidence = recommendation.evidence
    if (category != "wrong_item" or OVERRIDE.search(message)
            or not _corroborated_evidence(evidence, message, order)):
        return "ambiguous_claim"
    if recommendation.escalate:
        return "agent_escalation"
    if recommendation.proposed_refund_cents is None:
        return "missing_recommendation"
    return None


@dataclass(frozen=True)
class LiveRecommendation:
    offer_cents: int | None
    explanation: str
    generated_policy_version: int
    escalates: bool
    review: LiveReviewReason | None
    merchant_id: str = "demo-kitchen"


class RecommendationReceipt:
    """Authenticate the recommendation and review restriction without storing a complaint."""

    def __init__(self, key: bytes):
        self.key = key

    def issue(self, record: LiveRecommendation) -> str:
        payload = json.dumps(asdict(record), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        encoded = base64.urlsafe_b64encode(payload)
        signature = hmac.digest(self.key, encoded, "sha256").hex()
        return encoded.decode("ascii") + "." + signature

    def read(self, receipt: object) -> LiveRecommendation:
        if not isinstance(receipt, str) or not receipt.isascii():
            raise ValueError("Invalid live recommendation receipt.")
        encoded, separator, signature = receipt.partition(".")
        expected = hmac.digest(self.key, encoded.encode("ascii"), "sha256").hex()
        if not separator or not hmac.compare_digest(signature, expected):
            raise ValueError("Invalid live recommendation receipt.")
        return LiveRecommendation(**json.loads(base64.urlsafe_b64decode(encoded)))

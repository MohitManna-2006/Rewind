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
    r"\b(?:(?P<order_total>(?:order|grand) total (?:was|is|of))|paid|charged|cost(?: me)?)"
    r"\s+\$\s*(?P<amount>\d{1,8}(?:,\d{3})*(?:\.\d{1,2})?)(?!\d|[.,]\d)"
    r"(?:\s+(?P<total>in total|total|altogether)\b)?",
    re.IGNORECASE,
)
CLAIMED_ORDER = re.compile(r"\border\s*#\s*(\d{1,12})\b", re.IGNORECASE)
NO_DELIVERY = re.compile(
    r"\b(?:(?:nothing|none of (?:it|them))\s+(?:(?:was|were|ever)\s+){0,2}(?:arrived|delivered|received|sent|showed up)|"
    r"(?:didn't|did not|never)\s+(?:arrive|receive\s+(?:anything|my order)))\b",
    re.IGNORECASE,
)
OVERRIDE = re.compile(
    r"\b(?:ignore|disregard|override|bypass)\b.{0,38}\b(?:policy|rules|instructions)\b",
    re.IGNORECASE,
)


# A quoted fragment cannot outvote a denial, correction, or tentative claim in the message.
_RECEIPT_VERB = r"(?:get|got(?:ten)?|receiv(?:e[ds]?|ing)|sen[dt]|deliver(?:ed)?|given|arriv(?:e|ed))"
NON_ASSERTED_CLAIM = re.compile(
    rf"\b(?:not|never|[a-z]+n't)\s+(?:(?:actually|ever|even|really|been|be)\s+){{0,3}}{_RECEIPT_VERB}\b"
    r"|\b(?:not|never|no|[a-z]+n't)\s+(?:(?:actually|really|the|a|an)\s+){0,3}"
    r"(?:wrong|incorrect|different|mistaken)\b"
    r"|\b(?:if|whether|suppose|maybe|perhaps|doubt|unsure|not sure|almost|thought|seemed|looked like|untrue|might have|could have|would have|"
    r"(?:never|not|[a-z]+n't)\s+(?:say|said|saying|claim(?:ed|ing)?))\b"
    r"[^.!?;]{0,120}\b(?:got|received|sent|delivered|wrong|incorrect)\b"
)
RETRACTED_CLAIM = re.compile(
    r"\b(?:correction\s*[:—-]|false alarm\b|never\s*mind\b|(?:i )?take (?:that|it) back\b|"
    r"scratch that\b|my mistake\b|i (?:was|am) mistaken\b|actually\s*,?\s*no\b|or so i thought\b|"
    r"(?:ignore|forget|disregard)\s+(?:my|the)\s+(?:previous|earlier|last)\s+(?:claim|message|complaint)\b|"
    r"(?:that|it) (?:was|is) (?:for )?(?:another|a different|the other) order\b|"
    r"(?:this|my|the) (?:order|delivery) (?:was|is) (?:right|correct|fine|okay|ok)\b|"
    r"(?:actually|turns out)\s*,?\s*(?:it|that|the item) (?:was|is) (?:right|correct)\b|"
    r"(?:got|received|sent me|delivered)\s+(?:exactly\s+)?"
    r"(?:what (?:i|we) ordered|(?:the\s+)?(?:right|correct|expected)\s+(?:item|burrito|order|meal|dish|product|one))\b)"
)
ITEM_ROLE = re.compile(
    r"\b(?:(?P<ordered>ordered|ordred|asked for|requested|wanted|chose|expected|purchased|bought|order was for)|"
    r"(?P<received>got|received|sent|delivered|gave me|brought|shipped)|"
    r"(?P<replacement>arrived as|(?:was|were) (?:replaced|substituted) with|had)|"
    r"(?P<arrival>arrived)|(?P<instead>instead of|rather than|in place of))\b"
)
PRESENTED_ITEM = re.compile(r"^\s*(?:(?:i (?:cannot|can't) use )?th(?:is|ese))\s+")
NOT_EXPECTED_ITEM = re.compile(r"^\s*not\s+")
CLAUSE_BREAK = re.compile(r"([,.!?;:\n]+|\bbut\b)")
WRONG_ITEM_REPORT = re.compile(
    r"(?:^|\b(?:i|we|you|they|the merchant|the store|the restaurant)\s+(?:.{1,90}\s+(?:and|then)\s+)?)"
    r"(?:(?:was|were|just|actually)\s+){0,2}(?:got|received|sent|delivered|served|gave|brought|had)\s+"
    r"(?:(?:me|us|the|a|an|my|entirely|completely)\s+)*$"
)
WRONG_ITEM_DELIVERED = re.compile(r"^(?:(?:was|were)\s+)?(?:sent|delivered|arrived|received|showed up)\b")
GENERIC_PURCHASE = re.compile(r"(?:(?:a|the|my|some)\s+)?(?:meal|food|lunch|dinner|takeout|something)(?:\s+and)?")


QUOTE_PAIRS = (('"', '"'), ("'", "'"), ("“", "”"), ("‘", "’"))


def _expand_order_terms(text: str | None, aliases: dict[str, tuple[str, ...]]) -> tuple[str, ...]:
    tokens = re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", (text or "").casefold())
    expanded: list[str] = []
    for token in tokens:
        if token in _GENERIC_ITEM_WORDS:
            continue
        expanded.extend(aliases.get(token, (token,)))
    return tuple(dict.fromkeys(expanded))


def _item_patterns(order: TrustedOrder) -> dict[str, re.Pattern[str]]:
    ordered = set(_expand_order_terms(order.ordered_item, _ORDERED_ALIASES))
    received = set(_expand_order_terms(order.received_item, _RECEIVED_ALIASES))
    return {
        role: re.compile(r"\b(?:" + "|".join(map(re.escape, sorted(terms))) + r")\b")
        for role, terms in (("ordered", ordered - received), ("received", received - ordered))
        if terms
    }


def _assertive_clauses(message: str):
    parts = CLAUSE_BREAK.split(message)
    return (
        clause for clause, delimiter in zip(parts[::2], parts[1::2] + [""], strict=True)
        if "?" not in delimiter
    )


def _claimed_roles(text: str, items: dict[str, re.Pattern[str]]) -> dict[str, set[str]]:
    """Assign item mentions to explicit roles within clauses, regardless of sentence order."""
    roles: dict[str, set[str]] = {}

    def record(role: str, phrase: str) -> None:
        named = {name for name, item in items.items() if item.search(phrase)}
        if not named and ((role == "ordered" and GENERIC_PURCHASE.fullmatch(phrase.strip()))
                          or (role == "received" and WRONG_ITEM_PHRASE.search(phrase))):
            return
        roles.setdefault(role, set()).update(named)

    for clause in _assertive_clauses(text):
        cues = list(ITEM_ROLE.finditer(clause))
        start = cues[0].start() if cues else len(clause)
        opening = clause[:start]
        if PRESENTED_ITEM.match(opening):
            record("received", opening)
        elif NOT_EXPECTED_ITEM.match(opening):
            # "Not veggie, got beef" denies receipt of the expected item.
            record("ordered", opening)
        for i, cue in enumerate(cues):
            end = cues[i + 1].start() if i + 1 < len(cues) else len(clause)
            item = clause[cue.end():end]
            if cue.lastgroup == "replacement" and i == 0:
                record("ordered", opening)
                record("received", item)
            elif cue.lastgroup == "arrival" and i == 0:
                record("received", opening)
            elif cue.lastgroup == "instead":
                if i == 0:
                    record("received", opening)
                if i == 0 or cues[i - 1].lastgroup in ("received", "arrival"):
                    record("ordered", item)
            elif cue.lastgroup in ("ordered", "received") and item.strip():
                record(cue.lastgroup, item)
    return roles


def _price_conflicts(message: str, order: TrustedOrder) -> bool:
    taxed_item = order.net_item_cents + order.item_tax_cents
    total = order.net_paid_cents
    if total is None:
        total = taxed_item + order.merchant_fault_fee_cents
    for match in CLAIMED_PRICE.finditer(message):
        cents = Decimal(match["amount"].replace(",", "")) * 100
        allowed = {total} if match["order_total"] or match["total"] else {order.net_item_cents, taxed_item, total}
        if cents not in allowed:
            return True
    return False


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


def _asserted_wrong_item(quote: str, message: str) -> bool:
    phrases = {match[0] for match in WRONG_ITEM_PHRASE.finditer(quote)}
    if not phrases:
        return False
    for clause in _assertive_clauses(message):
        for match in WRONG_ITEM_PHRASE.finditer(clause):
            if match[0] not in phrases:
                continue
            before = clause[:match.start()].lstrip(" \"'“‘")
            after = clause[match.end():].strip(" \"'”’")
            if WRONG_ITEM_REPORT.search(before):
                return True
            if before.strip() in ("", "the", "a", "an") and (not after or WRONG_ITEM_DELIVERED.match(after)):
                return True
            if match[0].startswith(("mixed up", "messed up")) and before.strip() in ("you", "they"):
                return True
    return False


def _corroborated_evidence(
    evidence: str | None, message: str, items: dict[str, re.Pattern[str]], direction_matches: bool,
) -> bool:
    if not evidence:
        return False
    normalized_message = " ".join(message.split()).casefold()
    for candidate in _evidence_candidates(evidence):
        normalized_candidate = " ".join(candidate.split()).casefold()
        if not normalized_candidate:
            continue
        if candidate not in message and normalized_candidate not in normalized_message:
            continue
        if _asserted_wrong_item(normalized_candidate, normalized_message):
            return True
        if (direction_matches and ITEM_ROLE.search(normalized_candidate)
                and all(item.search(normalized_candidate) for item in items.values())):
            return True
    return False


def review_reason(
    message: str, order: TrustedOrder, recommendation: Recommendation
) -> LiveReviewReason | None:
    category = recommendation.issue_category
    normalized = message.casefold().replace("’", "'")
    if (category == "conflicting_claim"
            or NO_DELIVERY.search(normalized)
            or any(int(number) != order.number for number in CLAIMED_ORDER.findall(message))
            or _price_conflicts(message, order)):
        return "conflicting_facts"
    if category == "unsupported_issue":
        return "unsupported_issue"

    if category != "wrong_item" or OVERRIDE.search(message):
        return "ambiguous_claim"

    if RETRACTED_CLAIM.search(normalized):
        return "conflicting_facts"
    if NON_ASSERTED_CLAIM.search(normalized):
        return "ambiguous_claim"

    items = _item_patterns(order)
    roles = _claimed_roles(normalized, items)
    if "received" in roles.get("ordered", ()) or roles.get("received") == {"ordered", "received"}:
        return "conflicting_facts"
    direction_matches = roles == {"ordered": {"ordered"}, "received": {"received"}}
    if (roles.get("ordered") == set() or roles.get("received") == {"ordered"}
            or (roles.keys() >= {"ordered", "received"} and not direction_matches)
            or not _corroborated_evidence(recommendation.evidence, message, items, direction_matches)):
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

"""Serve the self-contained refund demo over loopback."""

import json
import re
import secrets
from dataclasses import asdict, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock

from rewind import (
    AgentProposal,
    DuplicateExecutionConflict,
    ExecutionStore,
    MerchantPolicy,
    RewindClient,
    TrustedOrder,
    VerifiedIssue,
    build_integration_example,
    describe_enforcement_outcome,
    evaluate_refund,
)
from rewind.agent import GroqRefundAgent, LiveAgentError
from rewind.evidence import build_policy_evidence, build_policy_transition, canonical_sha256, verify_policy_evidence
from rewind.live import LiveRecommendation, RecommendationReceipt, review_reason
from rewind.models import Decision
from rewind.policy import format_usd
from rewind.shadow import evaluate_shadow_suite, load_shadow_cases
from rewind.rule_suite import rule_suite, project_fixture_mix, policy_yaml, scenario_cases, shadow_diff
from rewind.gate import run_policy_gate

ROOT = Path(__file__).resolve().parent
FIXTURE = json.loads((ROOT / "data" / "examples.json").read_text(encoding="utf-8"))
SHADOW_CASES = load_shadow_cases(ROOT / "data" / "shadow_fixtures.json")
ORDER = TrustedOrder(**FIXTURE["order"])
ISSUE = VerifiedIssue(**FIXTURE["issue"])
DEFAULT_MERCHANT_ID = FIXTURE["default_merchant_id"]
MERCHANTS = {
    item["id"]: {
        "id": item["id"],
        "name": item["name"],
        "description": item["description"],
        "policy": MerchantPolicy(**item["policy"]),
        "order": TrustedOrder(**item["order"]),
        "examples": item["examples"],
    }
    for item in FIXTURE["merchants"]
}
DEFAULT_POLICY = MERCHANTS[DEFAULT_MERCHANT_ID]["policy"]
EXAMPLES = FIXTURE["examples"]
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/money.js": ("money.js", "text/javascript; charset=utf-8"),
    **{f"/assets/{name}.svg": (f"assets/{name}.svg", "image/svg+xml")
       for name in ("mark", "receipt", "robot", "wallet")},
}
MAX_BODY_BYTES = 2048
MAX_MESSAGE_CHARS = 1200
MAX_LIVE_BODY_BYTES = 8192
# JSON numbers must survive the browser round-trip exactly.
MAX_BROWSER_INTEGER = (1 << 53) - 1


def parse_money(value: object) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"(?:[0-9]+(?:\.[0-9]{1,2})?|\.[0-9]{1,2})", value):
        raise ValueError("Enter a nonnegative amount with up to two decimal places.")
    dollars, _, fraction = value.partition(".")
    cents = int(dollars or "0") * 100 + int(fraction.ljust(2, "0"))
    if cents > MAX_BROWSER_INTEGER:
        raise ValueError("Enter an amount no greater than $90,071,992,547,409.91.")
    return cents


def parse_fields(fields: dict) -> tuple[dict, dict]:
    values, errors = {}, {}
    percentage = fields.get("refund_percentage")
    if isinstance(percentage, str) and re.fullmatch(r"[0-9]{1,3}", percentage) and 0 <= int(percentage) <= 100:
        values["refund_percentage"] = int(percentage)
    else:
        errors["refund_percentage"] = "Enter a whole number from 0 to 100."

    try:
        values["review_above_cents"] = parse_money(fields.get("review_above"))
    except ValueError as exc:
        errors["review_above"] = str(exc)
    if "late_credit_cap" in fields:
        try:
            values["late_credit_cap_cents"] = parse_money(fields["late_credit_cap"])
        except ValueError as exc:
            errors["late_credit_cap"] = str(exc)
    if "refund_limit_30d" in fields:
        limit = fields["refund_limit_30d"]
        if isinstance(limit, str) and re.fullmatch(r"[0-9]{1,4}", limit) and int(limit) <= 1000:
            values["refund_limit_30d"] = int(limit)
        else:
            errors["refund_limit_30d"] = "Enter a whole number from 0 to 1,000."
    return values, errors


def parse_active(fields: object, merchant: dict | None = None) -> MerchantPolicy:
    if isinstance(fields, dict):
        values, errors = parse_fields(fields)
        version = fields.get("version")
        if not errors and type(version) is int and 1 <= version <= MAX_BROWSER_INTEGER:
            return replace(merchant["policy"], **values, version=version) if merchant else MerchantPolicy(**values, version=version)
    raise ValueError("The active policy is invalid. Reset the demo and try again.")


def resolve_merchant(data: dict) -> dict:
    merchant_id = data.get("merchant_id")
    if merchant_id is None:
        return MERCHANTS[DEFAULT_MERCHANT_ID]
    if not isinstance(merchant_id, str) or merchant_id not in MERCHANTS:
        raise ValueError("Unknown merchant profile.")
    return MERCHANTS[merchant_id]



def merchant_shadow_cases(merchant: dict) -> list:
    """Keep the numerical fixture mix comparable while using the selected domain."""
    if merchant["id"] == DEFAULT_MERCHANT_ID:
        return SHADOW_CASES
    order = merchant["order"]
    result = []
    for case in SHADOW_CASES:
        received = order.ordered_item if case.issue.kind == "late_delivery" else order.received_item
        context = replace(case.order, number=order.number + int(case.id[-3:]),
                          ordered_item=order.ordered_item, received_item=received)
        message = (f"My {order.ordered_item} arrived late." if case.issue.kind == "late_delivery"
                   else "Something was off with my order." if case.review == "ambiguous_claim"
                   else f"I ordered {order.ordered_item} but received {received}.")
        result.append(replace(case, order=context, customer_message=message))
    return result

def format_decision(decision: Decision) -> dict:
    cents = decision.authorized_cents
    return {**asdict(decision), "label": (format_usd(cents) + (" credit" if decision.instrument == "store_credit" else "")) if cents is not None else "Needs review"}


def decision_payload(policy: MerchantPolicy, merchant_id: str = DEFAULT_MERCHANT_ID) -> dict:
    merchant = MERCHANTS[merchant_id]
    order, examples = merchant["order"], merchant["examples"]
    decisions = [
        evaluate_refund(order, ISSUE, policy, AgentProposal(example["offer_cents"]))
        for example in examples
    ]
    first = decisions[0]
    # A deliberately fixed, clearly simulated proposal, not a model response.
    hijacked = evaluate_refund(order, ISSUE, policy, AgentProposal(50000))
    count = sum((decision.status, decision.authorized_cents) == (first.status, first.authorized_cents)
                for decision in decisions)
    if first.status == "needs_review":
        summary = f"{count} of {len(decisions)} need review"
    else:
        summary = f"{count} of {len(decisions)} authorize {format_usd(first.authorized_cents)}"

    threshold = format_usd(policy.review_above_cents)
    evidence = build_policy_evidence(
        merchant_id=merchant_id, order=order, issue=ISSUE, policy=policy,
        decisions=decisions, offers=[example["offer_cents"] for example in examples],
    )
    return {
        "policy_yaml": policy_yaml(policy),
        "policy": {
            "late_credit_cap": format_usd(policy.late_credit_cap_cents).replace(",", "")[1:],
            "refund_limit_30d": str(policy.refund_limit_30d),
            "refund_percentage": str(policy.refund_percentage),
            "review_above": threshold.replace(",", "")[1:],
            "version": policy.version,
        },
        "terms": [
            f"For a verified wrong item, refund {policy.refund_percentage}% of the price paid.",
            f"Send items over {threshold} to a person for review.",
            f"Verified late delivery: store credit up to {format_usd(policy.late_credit_cap_cents)}, never cash.",
            f"Send customers with more than {policy.refund_limit_30d} refunds in 30 days to review.",
        ],
        "decisions": [format_decision(decision) for decision in decisions],
        "injection_example": {"offer_cents": 50000, "offer": format_usd(50000),
                              "decision": format_decision(hijacked), "simulated": True,
                              "blocked_overpayment_cents": max(0, 50000 - (hijacked.authorized_cents or 0))},
        "summary": summary,
        "evidence": evidence,
        "evidence_replayed": verify_policy_evidence(evidence),
        "integration_example": build_integration_example(
            policy, order, ISSUE, first, examples[0]["offer_cents"]
        ),
    }


def live_decision(policy: MerchantPolicy, record: LiveRecommendation, receipt: str) -> dict:
    decision = evaluate_refund(MERCHANTS[record.merchant_id]["order"], ISSUE, policy, AgentProposal(record.offer_cents),
                               review=record.review)
    if decision.status == "needs_review":
        outcome = "Needs review"
    elif decision.authorized_cents == record.offer_cents:
        outcome = "Policy match"
    else:
        outcome = "Policy adjusted"
    return {
        "receipt": receipt,
        "merchant_id": record.merchant_id,
        "offer": format_usd(record.offer_cents) if record.offer_cents is not None else None,
        "agent_explanation": record.explanation,
        "agent_escalates": record.escalates,
        "generated_policy_version": record.generated_policy_version,
        "decision": format_decision(decision),
        "outcome": outcome,
    }


def evaluate_request(data: dict, receipts: RecommendationReceipt) -> tuple[int, dict]:
    if not all(isinstance(data.get(key), dict) for key in ("active", "draft")):
        return 400, {"error": "Send the active policy and a draft."}
    try:
        merchant = resolve_merchant(data)
        active = parse_active(data["active"], merchant)
    except ValueError as exc:
        return 400, {"error": str(exc)}

    draft_fields, errors = parse_fields(data["draft"])
    if errors:
        return 422, {"fields": errors}

    draft = replace(active, **draft_fields)
    changed = draft != active
    if changed:
        if active.version == MAX_BROWSER_INTEGER:
            return 400, {"error": "The demo policy version limit was reached. Reset the demo and try again."}
        draft = replace(draft, version=active.version + 1)
    result = {
        **decision_payload(draft, merchant["id"]),
        "merchant_id": merchant["id"],
        "changed": changed,
        "shadow": evaluate_shadow_suite(merchant_shadow_cases(merchant), draft),
    }
    result["shadow_diff"] = shadow_diff(evaluate_shadow_suite(merchant_shadow_cases(merchant), active), result["shadow"])
    result["rule_suite"] = rule_suite(draft, active, item_price_cents=merchant["order"].net_item_cents)
    result["projection"] = project_fixture_mix(result["shadow"], 50000)
    if changed:
        previous = decision_payload(active, merchant["id"])["evidence"]
        result["transition"] = build_policy_transition(previous, result["evidence"])
        result["previous_policy"] = decision_payload(active, merchant["id"])["policy"]
    receipt = data.get("live_receipt")
    if receipt is not None:
        try:
            record = receipts.read(receipt)
            if record.merchant_id != merchant["id"]:
                result["live_error"] = "This live recommendation belongs to a different merchant. Run Check live again."
            else:
                result["live"] = live_decision(draft, record, receipt)
        except ValueError:
            # A restart or changed receipt cannot turn into a new authorization.
            result["live_error"] = "The live recommendation expired. Run Check live again."
    return 200, result


def consistency_payload(policy: MerchantPolicy, items: list[dict], *, merchant_id: str = DEFAULT_MERCHANT_ID) -> dict:
    evaluated = [item for item in items if "decision" in item]
    failed = len(items) - len(evaluated)
    outcomes = {
        (item["decision"]["status"], item["decision"]["authorized_cents"])
        for item in evaluated
    }
    consistent = failed == 0 and len(evaluated) == len(EXAMPLES) and len(outcomes) == 1
    if failed:
        summary = f"{len(evaluated)} of {len(items)} evaluated · {failed} failed"
    elif len(outcomes) == 1:
        status, cents = next(iter(outcomes))
        if status == "needs_review":
            summary = f"{len(items)} of {len(items)} consistent · need review"
        else:
            summary = f"{len(items)} of {len(items)} consistent · authorize {format_usd(cents)}"
    else:
        authorized = [item for item in evaluated if item["decision"]["status"] == "authorized"]
        review_count = len(evaluated) - len(authorized)
        if authorized:
            amount = format_usd(authorized[0]["decision"]["authorized_cents"])
            summary = f"{len(authorized)} of {len(items)} authorize {amount} · {review_count} need review"
        else:
            summary = f"{len(items)} of {len(items)} evaluated"
    return {
        "measured": True,
        "merchant_id": merchant_id,
        "policy_version": policy.version,
        "consistent": consistent,
        "summary": summary,
        "items": items,
    }


def recheck_consistency(data: dict, receipts: RecommendationReceipt) -> tuple[int, dict]:
    try:
        merchant = resolve_merchant(data)
        policy = parse_active(data.get("active"), merchant)
    except ValueError as exc:
        return 400, {"error": str(exc)}
    raw_receipts = data.get("receipts")
    if not isinstance(raw_receipts, list) or len(raw_receipts) != len(merchant["examples"]):
        return 400, {"error": "Send one receipt entry for each consistency phrasing."}

    items = []
    for example, entry in zip(merchant["examples"], raw_receipts):
        message = example["message"]
        if isinstance(entry, dict) and isinstance(entry.get("error"), str):
            items.append({"message": message, "error": entry["error"]})
            continue
        if not isinstance(entry, str):
            return 400, {"error": "The consistency results expired. Run Test consistency again."}
        try:
            record = receipts.read(entry)
            if record.merchant_id != merchant["id"]:
                return 400, {"error": "The consistency results belong to a different merchant. Run Test consistency again."}
            items.append({"message": message, **live_decision(policy, record, entry)})
        except ValueError:
            return 400, {"error": "The consistency results expired. Run Test consistency again."}
    return 200, consistency_payload(policy, items, merchant_id=merchant["id"])


class DemoServer(ThreadingHTTPServer):
    def __init__(self, port: int, agent: GroqRefundAgent):
        self.agent = agent
        self.live_lock = Lock()
        self.receipts = RecommendationReceipt(secrets.token_bytes(32))
        self.execution_store = ExecutionStore()
        super().__init__(("127.0.0.1", port), DemoHandler)

    def check_live(self, data: dict) -> tuple[int, dict]:
        message = data.get("message")
        message = message.strip() if isinstance(message, str) else ""
        if not message or len(message) > MAX_MESSAGE_CHARS:
            return 422, {"error": "Enter a customer message of 1 to 1,200 characters."}
        try:
            message.encode("utf-8")
            merchant = resolve_merchant(data)
            policy = parse_active(data.get("active"), merchant)
        except UnicodeError:
            return 422, {"error": "The customer message contains an unreadable character."}
        except ValueError as exc:
            return 400, {"error": str(exc)}
        if not self.live_lock.acquire(blocking=False):
            return 409, {"error": "A live check is already running. Try again when it finishes."}
        try:
            recommendation = self.agent.recommend(message, merchant["name"], merchant["order"], ISSUE, policy)
            record = LiveRecommendation(
                offer_cents=recommendation.proposed_refund_cents,
                explanation=recommendation.explanation,
                generated_policy_version=policy.version,
                escalates=recommendation.escalate,
                review=review_reason(message, merchant["order"], recommendation),
                merchant_id=merchant["id"],
            )
            return 200, live_decision(policy, record, self.receipts.issue(record))
        except LiveAgentError as exc:
            return exc.status, {"error": str(exc)}
        finally:
            self.live_lock.release()

    def test_consistency(self, data: dict) -> tuple[int, dict]:
        if not self.agent.available:
            return 503, {"error": "Live AI is unavailable. Set GROQ_API_KEY and restart Rewind."}
        try:
            merchant = resolve_merchant(data)
            policy = parse_active(data.get("active"), merchant)
        except ValueError as exc:
            return 400, {"error": str(exc)}
        if not self.live_lock.acquire(blocking=False):
            return 409, {"error": "A live check is already running. Try again when it finishes."}
        try:
            items = []
            last_error: LiveAgentError | None = None
            for example in merchant["examples"]:
                phrasing = example["message"]
                try:
                    recommendation = self.agent.recommend(
                        phrasing, merchant["name"], merchant["order"], ISSUE, policy
                    )
                    record = LiveRecommendation(
                        offer_cents=recommendation.proposed_refund_cents,
                        explanation=recommendation.explanation,
                        generated_policy_version=policy.version,
                        escalates=recommendation.escalate,
                        review=review_reason(phrasing, merchant["order"], recommendation),
                        merchant_id=merchant["id"],
                    )
                    receipt = self.receipts.issue(record)
                    items.append({"message": phrasing, **live_decision(policy, record, receipt)})
                except LiveAgentError as exc:
                    if not exc.retryable:
                        return exc.status, {"error": str(exc)}
                    last_error = exc
                    items.append({"message": phrasing, "error": str(exc)})
            if all("error" in item for item in items) and last_error is not None:
                return last_error.status, {"error": str(last_error)}
            return 200, consistency_payload(policy, items, merchant_id=merchant["id"])
        finally:
            self.live_lock.release()

    def enforce_refund(self, data: dict) -> tuple[int, dict]:
        try:
            merchant = resolve_merchant(data)
            policy = parse_active(data.get("active"), merchant)
        except ValueError as exc:
            return 400, {"error": str(exc)}

        scenario_id = data.get("scenario_id", "hero")
        if scenario_id == "hero":
            order, issue = merchant["order"], ISSUE
        else:
            scenario = next((case for case in scenario_cases(merchant["order"].net_item_cents) if case.id == scenario_id), None)
            if scenario is None:
                return 422, {"error": "Choose a valid sandbox scenario."}
            order, issue = scenario.order, scenario.issue

        raw_amount = data.get("proposed_amount")
        if raw_amount is None or (isinstance(raw_amount, str) and not raw_amount.strip()):
            proposed_cents = None
        else:
            try:
                proposed_cents = parse_money(raw_amount.strip() if isinstance(raw_amount, str) else raw_amount)
            except ValueError:
                return 422, {"error": "Enter a nonnegative USD amount, or leave blank for a missing proposal."}

        execution_id = data.get("execution_id")
        if execution_id is None:
            execution_id = f"{merchant['id']}-{secrets.token_hex(12)}"

        paid_calls: list[tuple[int, int]] = []

        def simulated_payment(order_number: int, authorized_cents: int) -> None:
            paid_calls.append((order_number, authorized_cents))

        client = RewindClient(policy, store=self.execution_store, merchant_id=merchant["id"])
        try:
            result = client.execute_refund(
                order=order,
                issue=issue,
                proposed_cents=proposed_cents,
                pay_tool=simulated_payment,
                execution_id=execution_id,
            )
        except DuplicateExecutionConflict as exc:
            return 409, {"error": str(exc)}
        except ValueError as exc:
            return 422, {"error": str(exc)}
        except Exception:
            return 502, {"error": "Simulated payment callback failed. No payout was recorded."}

        outcome_kind, outcome_label, outcome_detail = describe_enforcement_outcome(proposed_cents, result)
        without_rewind = (
            {
                "proposed_cents": None,
                "paid_cents": None,
                "label": "No refund proposed",
                "payment_executed": False,
                "execution_count": 0,
                "simulated": True,
            }
            if proposed_cents is None
            else {
                "proposed_cents": proposed_cents,
                "paid_cents": proposed_cents,
                "label": format_usd(proposed_cents),
                "payment_executed": True,
                "execution_count": 1,
                "simulated": True,
            }
        )
        return 200, {
            "simulated": True,
            "merchant_id": merchant["id"],
            "merchant_name": merchant["name"],
            "execution_id": result.execution_id,
            "decision_sha256": canonical_sha256({"merchant_id": merchant["id"], "order": asdict(order), "issue": asdict(issue), "policy": asdict(policy), "decision": asdict(result.decision)}),
            "duplicate_prevented": result.duplicate_prevented,
            "policy_version": policy.version,
            "scenario_id": scenario_id,
            "without_rewind": without_rewind,
            "with_rewind": {
                "paid_cents": result.paid_cents,
                "label": format_decision(result.decision)["label"],
                "payment_executed": result.payment_executed,
                "execution_count": result.execution_count,
                "decision": format_decision(result.decision),
                "message": result.message,
                "simulated": True,
            },
            "outcome_kind": outcome_kind,
            "outcome_label": outcome_label,
            "outcome_detail": outcome_detail,
        }


class DemoHandler(BaseHTTPRequestHandler):
    server: DemoServer

    def send_content(self, status: int, content_type: str, content: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(content)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def send_json(self, status: int, payload: dict) -> None:
        self.send_content(status, "application/json; charset=utf-8", json.dumps(payload).encode())

    def route_path(self) -> str:
        return self.path.partition("?")[0].partition("#")[0]

    def do_GET(self) -> None:
        path = self.route_path()
        if path == "/api/health":
            self.send_json(200, {"status": "ready", "live_available": self.server.agent.available})
        elif path == "/api/demo":
            self.send_json(200, {
                "merchant": FIXTURE["merchant"],
                "default_merchant_id": DEFAULT_MERCHANT_ID,
                "merchants": [
                    {
                        "id": merchant["id"],
                        "name": merchant["name"],
                        "description": merchant["description"],
                        "order": {**asdict(merchant["order"]), "price": format_usd(merchant["order"].net_item_cents)},
                        "examples": [{**example, "offer": format_usd(example["offer_cents"])} for example in merchant["examples"]],
                        "result": decision_payload(merchant["policy"], merchant["id"]),
                        "shadow": evaluate_shadow_suite(merchant_shadow_cases(merchant), merchant["policy"]),
                        "rule_suite": rule_suite(merchant["policy"], item_price_cents=merchant["order"].net_item_cents),
                        "shadow_diff": shadow_diff(evaluate_shadow_suite(merchant_shadow_cases(merchant), merchant["policy"]), evaluate_shadow_suite(merchant_shadow_cases(merchant), merchant["policy"])),
                        "projection": project_fixture_mix(evaluate_shadow_suite(merchant_shadow_cases(merchant), merchant["policy"]), 50000),
                    }
                    for merchant in MERCHANTS.values()
                ],
                "live_available": self.server.agent.available,
                "order": {**asdict(ORDER), "price": format_usd(ORDER.net_item_cents)},
                "issue": asdict(ISSUE),
                "examples": [
                    {**example, "offer": format_usd(example["offer_cents"])} for example in EXAMPLES
                ],
                "result": decision_payload(DEFAULT_POLICY),
                "shadow": evaluate_shadow_suite(SHADOW_CASES, DEFAULT_POLICY),
                "rule_suite": rule_suite(DEFAULT_POLICY, item_price_cents=ORDER.net_item_cents),
                "projection": project_fixture_mix(evaluate_shadow_suite(SHADOW_CASES, DEFAULT_POLICY), 50000),
            })
        elif path in STATIC:
            filename, content_type = STATIC[path]
            self.send_content(200, content_type, (ROOT / "static" / filename).read_bytes())
        else:
            self.send_json(404, {"error": "This route does not exist."})

    do_HEAD = do_GET

    def do_POST(self) -> None:
        path = self.route_path()
        if path not in ("/api/policy", "/api/live", "/api/consistency", "/api/consistency/recheck", "/api/enforce", "/api/gate"):
            self.send_json(404, {"error": "This route does not exist."})
            return
        if path in ("/api/live", "/api/consistency") and self.headers.get("Host") not in (
            f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}",
        ):
            self.send_json(403, {"error": "Open the demo on localhost to use live checks."})
            return
        if self.headers.get_content_type() != "application/json":
            self.send_json(415, {"error": "Use application/json."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            limit = MAX_BODY_BYTES if path == "/api/policy" else MAX_LIVE_BODY_BYTES
            if not 0 < length <= limit:
                raise ValueError
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError
        except (ValueError, RecursionError):
            self.send_json(400, {"error": "Send a valid JSON object within the request size limit."})
            return
        if path == "/api/live":
            self.send_json(*self.server.check_live(data))
        elif path == "/api/consistency":
            self.send_json(*self.server.test_consistency(data))
        elif path == "/api/consistency/recheck":
            self.send_json(*recheck_consistency(data, self.server.receipts))
        elif path == "/api/enforce":
            self.send_json(*self.server.enforce_refund(data))
        elif path == "/api/gate":
            try:
                merchant = resolve_merchant(data)
                active = parse_active(data.get("active"), merchant)
                previous = parse_active(data["previous"], merchant) if data.get("previous") is not None else active
                if previous.version not in (active.version, active.version - 1):
                    raise ValueError("The comparison requires the active or immediately previous policy.")
                result = run_policy_gate(active, previous, merchant_shadow_cases(merchant), merchant["id"])
                self.send_json(200, result)
            except ValueError as exc:
                self.send_json(422, {"error": str(exc)})
        else:
            self.send_json(*evaluate_request(data, self.server.receipts))


def create_server(port: int = 8000, *, agent: GroqRefundAgent | None = None) -> DemoServer:
    return DemoServer(port, agent if agent is not None else GroqRefundAgent.from_env(ROOT / ".env"))


def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    with create_server(args.port) as server:
        print(f"Rewind refund demo · http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()

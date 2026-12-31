import unittest
import json
import threading
from http.client import HTTPConnection
from dataclasses import replace
from rewind import MerchantPolicy, RewindClient
from rewind.rule_suite import rule_suite, scenario_cases, policy_yaml, project_fixture_mix
from rewind.shadow import evaluate_shadow_suite
from run import DEFAULT_POLICY, SHADOW_CASES, MERCHANTS, decision_payload, create_server
from rewind.agent import GroqRefundAgent


class RichPolicyTests(unittest.TestCase):
    def test_actual_rules_and_instrument(self):
        rows = {r["id"]: r for r in rule_suite(DEFAULT_POLICY)["cases"]}
        expected = {"RULE-01": (500, "store_credit", "late_delivery_credit"),
                    "RULE-02": (1125, "cash_refund", "missing_item_refund"),
                    "RULE-03": (None, None, "photo_required"),
                    "RULE-04": (1000, "cash_refund", "damaged_item_refund"),
                    "RULE-05": (None, None, "velocity_review"),
                    "RULE-06": (350, "cash_refund", "missing_item_refund"),
                    "RULE-07": (1000, "cash_refund", "policy_percentage")}
        for id, triple in expected.items():
            d = rows[id]["decision"]
            self.assertEqual((d["authorized_cents"], d["instrument"], d["reason"]), triple)
        self.assertEqual(rows["RULE-01"]["discrepancy_kind"], "instrument_mismatch")
        client = RewindClient(DEFAULT_POLICY)
        late = scenario_cases()[0]
        paid = []
        result = client.execute_refund(order=late.order, issue=late.issue, proposed_cents=9999,
                                       pay_tool=lambda n,c: paid.append((n,c)))
        self.assertFalse(result.payment_executed)
        self.assertEqual(paid, [])
        self.assertEqual(result.decision.authorized_cents, 500)

    def test_assumed_mismatch_rate_not_fixture_frequency(self):
        suite = {"total_cases": 7, "mismatch_count": 5, "overpayment_cents": 600,
                 "underpayment_count": 2, "instrument_mismatch_count": 1}
        expected = project_fixture_mix(suite, 50_000, 400)
        self.assertEqual(expected["assumed_mismatch_cases"], 2000)
        self.assertEqual(expected["overpayment_cents"], 240_000)
        self.assertEqual(expected["underpayment_cases"], 800)
        self.assertEqual(expected["cash_instead_of_credit_cases"], 400)
        self.assertEqual(project_fixture_mix(suite, 50_000, 0)["overpayment_cents"], 0)
        self.assertEqual(project_fixture_mix(suite, 50_000, 100)["overpayment_cents"], 60_000)
        self.assertEqual(project_fixture_mix({**suite, "mismatch_count": 0}, 50_000, 400)["overpayment_cents"], 0)
        with self.assertRaises(ValueError):
            project_fixture_mix(suite, 50_000, 10001)

    def test_change_and_exact_projection(self):
        changed = replace(DEFAULT_POLICY, refund_percentage=73, version=2)
        result = rule_suite(changed, DEFAULT_POLICY)
        self.assertEqual(result["changed_count"], 1)
        self.assertEqual(result["before_cash_cents"] - result["after_cash_cents"], 270)
        self.assertIn("percent_of_net_item: 73", result["policy_yaml"])
        original = rule_suite(DEFAULT_POLICY)
        self.assertNotEqual(original["cases"][-1]["decision_sha256"], result["cases"][-1]["decision_sha256"])
        p = project_fixture_mix(evaluate_shadow_suite(SHADOW_CASES, DEFAULT_POLICY), 50000)
        self.assertEqual(p["overpayment_cents"], 240000)
        self.assertIn("not measured", p["assumption"])
        self.assertEqual(project_fixture_mix(evaluate_shadow_suite(SHADOW_CASES, DEFAULT_POLICY),0)["overpayment_cents"],0)

    def test_same_model_merchant_facts_and_zero_percent(self):
        ids = set()
        for mid, m in MERCHANTS.items():
            payload = decision_payload(m["policy"], mid)
            order = payload["evidence"]["facts"]["order"]
            self.assertEqual(order["number"], m["order"].number)
            ids.add(order["ordered_item"])
            self.assertIn(str(m["policy"].refund_percentage), policy_yaml(m["policy"]))
        self.assertEqual(len(ids), 3)
        zero = replace(DEFAULT_POLICY, refund_percentage=0)
        c = scenario_cases()[-1]
        calls = []
        outcome = RewindClient(zero).execute_refund(order=c.order, issue=c.issue, proposed_cents=2500, pay_tool=lambda *x: calls.append(x))
        self.assertEqual(outcome.decision.authorized_cents, 0)
        self.assertFalse(outcome.payment_executed)
        self.assertFalse(calls)

    def test_merchant_scenario_amounts_and_enforcement_match_selected_preset(self):
        server = create_server(0, agent=GroqRefundAgent(""))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        def request(path, body=None):
            conn = HTTPConnection(*server.server_address, timeout=5)
            try:
                conn.request("GET" if body is None else "POST", path,
                             None if body is None else json.dumps(body), {"Content-Type":"application/json"})
                response = conn.getresponse()
                return response.status, json.loads(response.read())
            finally:
                conn.close()
        try:
            _, demo = request("/api/demo")
            for merchant in demo["merchants"]:
                mid = merchant["id"]
                price = merchant["order"]["net_item_cents"]
                rows = {row["id"]: row for row in merchant["rule_suite"]["cases"]}
                self.assertEqual(len(rows), 7)
                for row in rows.values():
                    with self.subTest(merchant=mid, scenario=row["id"]):
                        self.assertEqual(row["order"]["net_item_cents"], price)
                        status, result = request("/api/enforce", {
                            "merchant_id": mid, "active": merchant["result"]["policy"],
                            "scenario_id": row["id"], "proposed_amount": "50.00",
                            "execution_id": f"round4-{mid}-{row['id']}"})
                        self.assertEqual(status, 200)
                        actual = result["with_rewind"]["decision"]
                        self.assertEqual(
                            (actual["authorized_cents"], actual["instrument"], actual["reason"]),
                            (row["decision"]["authorized_cents"], row["decision"]["instrument"], row["decision"]["reason"]))
                self.assertEqual(rows["RULE-06"]["order"]["prior_refunds_cents"], (price * 65 + 50) // 100)
                self.assertEqual(rows["RULE-06"]["decision"]["authorized_cents"], price - (price * 65 + 50) // 100)
                self.assertEqual(rows["RULE-07"]["decision"]["authorized_cents"],
                                 merchant["result"]["decisions"][0]["authorized_cents"])
                status, changed = request("/api/policy", {
                    "merchant_id": mid, "active": merchant["result"]["policy"],
                    "draft": {"refund_percentage": "73", "review_above": "50.00"}})
                self.assertEqual(status, 200)
                after = {row["id"]: row for row in changed["rule_suite"]["cases"]}
                self.assertEqual(after["RULE-07"]["decision"]["authorized_cents"], (price * 73 + 50) // 100)
                self.assertEqual(after["RULE-07"]["order"], rows["RULE-07"]["order"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_http_rule_scenario_health_and_versioned_shadow(self):
        server = create_server(0, agent=GroqRefundAgent(""))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        def request(path, body=None):
            conn = HTTPConnection(*server.server_address, timeout=5)
            try:
                conn.request("GET" if body is None else "POST", path,
                             None if body is None else json.dumps(body), {"Content-Type":"application/json"})
                response = conn.getresponse()
                return response.status, json.loads(response.read())
            finally:
                conn.close()
        try:
            self.assertEqual(request("/api/health"), (200, {"status":"ready", "live_available":False, "live_status":"unconfigured"}))
            _, demo = request("/api/demo")
            active = demo["result"]["policy"]
            self.assertTrue(demo["result"]["evidence_replayed"])
            self.assertEqual(len(demo["rule_suite"]["cases"]), 7)
            status, diff = request("/api/policy", {"active": active,
                "draft": {"refund_percentage":"73", "review_above":"8.00"}})
            self.assertEqual(status, 200)
            self.assertEqual(diff["shadow_diff"]["after_version"], 2)
            self.assertGreater(diff["shadow_diff"]["changed_count"], 0)
            self.assertTrue(diff["evidence_replayed"])
            for scenario, amount, instrument, paid in [
                ("RULE-01","500.00","store_credit",False),
                ("RULE-03","50.00",None,False),
                ("RULE-02","50.00","cash_refund",True)]:
                st, result = request("/api/enforce", {"active":active, "scenario_id":scenario,
                    "proposed_amount":amount, "execution_id": scenario})
                self.assertEqual(st, 200)
                self.assertEqual(result["with_rewind"]["decision"]["instrument"],instrument)
                self.assertEqual(result["with_rewind"]["payment_executed"],paid)
                self.assertEqual(len(result["decision_sha256"]),64)
            self.assertEqual(request("/api/enforce", {"active":active,"scenario_id":"invalid","proposed_amount":"5.00"})[0],422)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

import json
import threading
import unittest
from http.client import HTTPConnection
from dataclasses import replace

from run import create_server, DEFAULT_POLICY, SHADOW_CASES, MERCHANTS, merchant_shadow_cases
from rewind.agent import GroqRefundAgent
from rewind.shadow import evaluate_shadow_suite
from rewind.gate import run_policy_gate
from rewind.evidence import verify_policy_evidence
from rewind.rule_suite import project_fixture_mix

class RoundTwoTests(unittest.TestCase):
    def setUp(self):
        self.server = create_server(0, agent=GroqRefundAgent(""))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def request(self, path, data=None):
        conn = HTTPConnection(*self.server.server_address, timeout=5)
        try:
            conn.request("GET" if data is None else "POST", path,
                         None if data is None else json.dumps(data), {"Content-Type": "application/json"})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def test_late_delivery_uses_same_merchant_policy_in_all_surfaces(self):
        _, demo = self.request("/api/demo")
        for merchant in demo["merchants"]:
            row = next(c for c in merchant["shadow"]["cases"] if c["id"] == "SHD-106")
            scenario = merchant["rule_suite"]["cases"][0]
            self.assertEqual(row["decision"]["reason"], "late_delivery_credit")
            self.assertEqual(row["decision"]["instrument"], "store_credit")
            self.assertEqual(row["decision"]["authorized_cents"], scenario["decision"]["authorized_cents"])
            self.assertEqual(row["discrepancy_kind"], "instrument_mismatch")
            status, enforce = self.request("/api/enforce", {
                "merchant_id": merchant["id"], "active": merchant["result"]["policy"],
                "scenario_id": "RULE-01", "proposed_amount": "500", "execution_id": merchant["id"]+"-late"})
            self.assertEqual(status, 200)
            self.assertEqual(enforce["with_rewind"]["decision"]["authorized_cents"], 500)
            self.assertFalse(enforce["with_rewind"]["payment_executed"])

    def test_edit_advanced_rule_preview_replay_and_gate(self):
        _, demo = self.request("/api/demo")
        before = demo["result"]
        p = before["policy"]
        status, after = self.request("/api/policy", {"active": p, "draft": {
            "refund_percentage": "73", "review_above":"25.00", "late_credit_cap":"2.50", "refund_limit_30d":"4"}})
        self.assertEqual(status, 200)
        self.assertEqual(after["policy"]["version"], 2)
        self.assertEqual(after["policy"]["late_credit_cap"], "2.50")
        self.assertEqual(after["policy"]["refund_limit_30d"], "4")
        self.assertIn("store_credit_cap_cents: 250",after["policy_yaml"])
        self.assertIn("refunds_in_30d_above: 4",after["policy_yaml"])
        self.assertEqual(after["evidence"]["facts_sha256"], before["evidence"]["facts_sha256"])
        self.assertNotEqual(after["evidence"]["policy_sha256"], before["evidence"]["policy_sha256"])
        self.assertTrue(verify_policy_evidence(after["evidence"]))
        rows = {r["id"]: r for r in after["rule_suite"]["cases"]}
        self.assertEqual(rows["RULE-01"]["decision"]["authorized_cents"],250)
        self.assertEqual(rows["RULE-05"]["decision"]["status"],"authorized")
        self.assertGreaterEqual(after["rule_suite"]["changed_count"],3)
        status, gate = self.request("/api/gate", {"active":after["policy"],"previous":p})
        self.assertEqual(status,200)
        self.assertEqual((gate["passed"],gate["total"],gate["exit_code"]), (7,7,0))
        self.assertEqual(gate["shadow_changed"], after["shadow_diff"]["changed_count"])
        self.assertEqual(gate["policy_sha256"],after["evidence"]["policy_sha256"])
        self.assertEqual(gate["payment_calls"],0)
        status, next_edit = self.request("/api/policy", {"active":after["policy"],"draft":{
            "refund_percentage":"60", "review_above":"25.00"}})
        self.assertEqual(status,200)
        self.assertEqual(next_edit["policy"]["late_credit_cap"],"2.50")
        self.assertEqual(next_edit["policy"]["refund_limit_30d"],"4")
        for fields in ({"late_credit_cap":"-1"},{"refund_limit_30d":"-1"},{"refund_limit_30d":"1001"}):
            status, _ = self.request("/api/policy", {"active":p,"draft":{**p,**fields}})
            self.assertEqual(status,422)

    def test_gate_extreme_policies_and_projection(self):
        for policy in (replace(DEFAULT_POLICY, refund_percentage=0, review_above_cents=0,
                               late_credit_cap_cents=0, refund_limit_30d=0),
                       replace(DEFAULT_POLICY, review_above_cents=9007199254740991,
                               late_credit_cap_cents=9007199254740991, refund_limit_30d=1000)):
            report = run_policy_gate(policy, policy, SHADOW_CASES, "demo-kitchen")
            self.assertEqual((report["passed"],report["exit_code"]),(7,0))
        report = project_fixture_mix(evaluate_shadow_suite(SHADOW_CASES, DEFAULT_POLICY),100000)
        self.assertEqual(report["cases"],100000)
        self.assertEqual(report["overpayment_cents"],8571429)

    def test_velocity_grammar_and_review_receipt(self):
        _, demo = self.request("/api/demo")
        status, result = self.request("/api/enforce", {"active":demo["result"]["policy"],
            "scenario_id":"RULE-05","proposed_amount":"500"})
        self.assertEqual(status,200)
        self.assertNotIn(".).", result["outcome_detail"])
        self.assertFalse(result["with_rewind"]["payment_executed"])

import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from unittest.mock import patch

from run import create_server, parse_money


class MoneyInputTests(unittest.TestCase):
    def test_valid_amount_text(self):
        for value, cents in [("0", 0), ("0.00", 0), (".1", 10), ("0.01", 1),
                             ("08.2", 820), ("25.00", 2500), ("10000.99", 1000099),
                             ("90071992547409.91", 9007199254740991)]:
            with self.subTest(value=value):
                self.assertEqual(parse_money(value), cents)

    def test_invalid_amount_text(self):
        for value in ["", ".", "25.001", "-1", "+1", "1e2", "1,000", "$25", "NaN", 25, None, "90071992547409.92", "90071992547409.93"]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_money(value)


class DemoHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = create_server(0)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def request(self, method, path, body=None, content_type="application/json"):
        conn = HTTPConnection(*self.server.server_address, timeout=5)
        try:
            conn.request(method, path, body, {"Content-Type": content_type})
            response = conn.getresponse()
            return response.status, response.getheader("Content-Type"), response.read()
        finally:
            conn.close()

    def demo(self):
        status, _, body = self.request("GET", "/api/demo")
        self.assertEqual(status, 200)
        return json.loads(body)

    def evaluate(self, active, percentage, threshold):
        body = json.dumps({
            "active": active,
            "draft": {"refund_percentage": percentage, "review_above": threshold},
        })
        status, _, data = self.request("POST", "/api/policy", body)
        return status, json.loads(data)

    def assert_decisions(self, result, amount, version):
        self.assertEqual(result["policy"]["version"], version)
        self.assertEqual(len(result["decisions"]), 3)
        for decision in result["decisions"]:
            self.assertEqual(decision["authorized_cents"], amount)
            self.assertEqual(decision["policy_version"], version)
            self.assertEqual(decision["status"], "authorized" if amount is not None else "needs_review")

    def test_demo_workflow(self):
        demo = self.demo()
        self.assertEqual(demo["order"]["number"], 4821)
        self.assertEqual([example["offer_cents"] for example in demo["examples"]], [400, 500, 1000])
        self.assertTrue(demo["shadow"]["simulated"])
        self.assertEqual(demo["shadow"]["mismatch_count"], 5)
        self.assertEqual(demo["shadow"]["overpayment_total"], "$6.00")
        self.assertEqual(demo["shadow"]["underpayment_total"], "$12.00")
        self.assertIn("refund_percentage=100,", demo["result"]["integration_example"])
        self.assertIn("version=1,", demo["result"]["integration_example"])
        initial = demo["result"]
        self.assert_decisions(initial, 1000, 1)

        active = initial["policy"]
        for version, percentage, threshold, amount in [
            (2, "60", "25", 600),
            (3, "73", "25.00", 730),
            (4, "73", "8", None),
            (5, "73", "10.00", 730),
        ]:
            status, result = self.evaluate(active, percentage, threshold)
            self.assertEqual(status, 200)
            self.assertTrue(result["changed"])
            self.assert_decisions(result, amount, version)
            self.assertEqual(result["shadow"]["policy_version"], version)
            self.assertIn(f"version={version},", result["integration_example"])
            active = result["policy"]
        self.assertEqual(self.demo(), demo)

    def test_evidence_tracks_actual_policy_edit_without_model_or_payment_calls(self):
        demo = self.demo()
        initial = demo["result"]
        evidence = initial["evidence"]
        self.assertEqual(evidence["distinct_decisions"], 1)
        self.assertEqual(evidence["model_calls"], 0)
        self.assertEqual(evidence["payment_calls"], 0)
        self.assertEqual([row["example_offer_cents"] for row in evidence["cases"]], [400, 500, 1000])
        status, edited = self.evaluate(initial["policy"], "73", "25.00")
        self.assertEqual(status, 200)
        self.assertEqual(edited["evidence"]["facts_sha256"], evidence["facts_sha256"])
        self.assertNotEqual(edited["evidence"]["policy_sha256"], evidence["policy_sha256"])
        self.assertEqual([row["decision"]["authorized_cents"] for row in edited["evidence"]["cases"]], [730] * 3)
        self.assertEqual(edited["transition"]["before"], evidence)
        self.assertEqual(edited["transition"]["after"], edited["evidence"])
        self.assertEqual(edited["transition"]["changed_outcomes"], 3)
        self.assertEqual([row["example_offer_cents"] for row in edited["transition"]["cases"]], [400, 500, 1000])
        _, held = self.evaluate(edited["policy"], "73", "8.00")
        self.assertEqual(held["evidence"]["distinct_decisions"], 1)
        self.assertEqual(held["transition"]["before"], edited["evidence"])
        self.assertEqual(held["transition"]["changed_outcomes"], 3)
        self.assertTrue(all(row["decision"]["authorized_cents"] is None for row in held["evidence"]["cases"]))
        self.assertEqual(self.demo()["result"]["evidence"], evidence)

    def test_browser_round_trip_keeps_money_and_policy_version_exact(self):
        from rewind.evidence import verify_policy_transition
        initial = self.demo()["result"]
        status, changed = self.evaluate(initial["policy"], "73", "90071992547409.91")
        self.assertEqual(status, 200)
        self.assertEqual(changed["policy"]["review_above"], "90071992547409.91")
        self.assertEqual(changed["evidence"]["policy"]["review_above_cents"], 9007199254740991)
        self.assertTrue(verify_policy_transition(changed["transition"]))
        status, _ = self.evaluate(initial["policy"], "73", "90071992547409.93")
        self.assertEqual(status, 422)
        status, _ = self.evaluate(dict(initial["policy"], version=9007199254740992), "73", "25.00")
        self.assertEqual(status, 400)
        status, _ = self.evaluate(dict(initial["policy"], version=9007199254740991), "73", "25.00")
        self.assertEqual(status, 400)

    def test_preview_does_not_change_active_or_increment_equivalent_drafts(self):
        initial = self.demo()["result"]
        _, preview = self.evaluate(initial["policy"], "60", "25")
        self.assert_decisions(preview, 600, 2)
        _, unchanged = self.evaluate(initial["policy"], "100", "025.0")
        self.assertFalse(unchanged["changed"])
        self.assertNotIn("transition", unchanged)
        self.assert_decisions(unchanged, 1000, 1)
        self.assertEqual(self.demo()["result"], initial)

    def test_api_rejects_invalid_fields_and_malformed_payloads(self):
        status, result = self.evaluate(self.demo()["result"]["policy"], "1.5", "-8")
        self.assertEqual(status, 422)
        self.assertEqual(set(result["fields"]), {"refund_percentage", "review_above"})

        for body in ["[1]", "{", "{}", '{"active":{},"draft":{}}', " " * 2049]:
            with self.subTest(body=body[:40]):
                self.assertEqual(self.request("POST", "/api/policy", body)[0], 400)
        self.assertEqual(self.request("POST", "/api/policy", "{}", "text/plain")[0], 415)

    def test_api_ignores_attempts_to_replace_order_facts(self):
        initial = self.demo()["result"]
        payload = json.dumps({
            "active": initial["policy"],
            "draft": {"refund_percentage": "100", "review_above": "25"},
            "order": {"net_item_cents": 999999},
            "examples": [{"offer_cents": 999999}],
        })
        status, _, body = self.request("POST", "/api/policy", payload)
        self.assertEqual(status, 200)
        self.assert_decisions(json.loads(body), 1000, 1)

    def test_static_allowlist(self):
        for path in ["/", "/?utm_source=demo&tab=1", "/styles.css", "/styles.css?v=2", "/money.js",
                     "/app.js?v=2", "/api/demo?check=1", "/assets/mark.svg",
                     "/assets/receipt.svg", "/assets/robot.svg", "/assets/wallet.svg"]:
            with self.subTest(path=path):
                self.assertEqual(self.request("GET", path)[0], 200)
        for path in ["/marketplace.js", "/.git/config", "/data/examples.json",
                     "/data/examples.json?raw=1", "/data/shadow_fixtures.json",
                     "/run.py", "/run.py?x=1", "//evil.com/?x=1",
                     "/%2e%2e/marketplace.js", "/%2e%2e/marketplace.js?x=1",
                     "/assets/../run.py"]:
            with self.subTest(path=path):
                self.assertEqual(self.request("GET", path)[0], 404)

        status, _, _ = self.request("POST", "/api/policy?source=preview", json.dumps({
            "active": self.demo()["result"]["policy"],
            "draft": {"refund_percentage": "60", "review_above": "25.00"},
        }))
        self.assertEqual(status, 200)


class EnforcementHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = create_server(0)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def post(self, path, payload):
        conn = HTTPConnection(*self.server.server_address, timeout=5)
        try:
            conn.request("POST", path, json.dumps(payload), {"Content-Type": "application/json"})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def test_enforce_presets_missing_zero_and_policy_versions(self):
        v1 = {"refund_percentage": "100", "review_above": "25.00", "version": 1}
        cases = [
            ("50.00", v1, "overpayment_prevented", 5000, 1000, True, 1),
            ("4.00", v1, "underpayment_corrected", 400, 1000, True, 1),
            ("10.00", v1, "policy_match", 1000, 1000, True, 1),
            ("0", v1, "underpayment_corrected", 0, 1000, True, 1),
            ("", v1, "missing_proposal", None, None, False, 0),
            (None, v1, "missing_proposal", None, None, False, 0),
        ]
        for idx, (amount, policy, kind, without_paid, with_paid, executed, count) in enumerate(cases):
            with self.subTest(amount=amount):
                status, res = self.post("/api/enforce", {
                    "active": policy,
                    "proposed_amount": amount,
                    "execution_id": f"http-case-{idx}",
                })
                self.assertEqual(status, 200)
                self.assertEqual(res["outcome_kind"], kind)
                self.assertEqual(res["without_rewind"]["paid_cents"], without_paid)
                self.assertEqual(res["with_rewind"]["paid_cents"], with_paid)
                self.assertEqual(res["with_rewind"]["payment_executed"], executed)
                self.assertEqual(res["with_rewind"]["execution_count"], count)
                self.assertTrue(res["simulated"])

        # Policy 60%, 73%, and $8.00 human-review threshold
        v2 = {"refund_percentage": "60", "review_above": "25.00", "version": 2}
        _, res_v2 = self.post("/api/enforce", {
            "active": v2, "proposed_amount": "10.00", "execution_id": "http-v2",
        })
        self.assertEqual(res_v2["outcome_kind"], "overpayment_prevented")
        self.assertEqual(res_v2["with_rewind"]["paid_cents"], 600)

        v3 = {"refund_percentage": "73", "review_above": "25.00", "version": 3}
        _, res_v3 = self.post("/api/enforce", {
            "active": v3, "proposed_amount": "10.00", "execution_id": "http-v3",
        })
        self.assertEqual(res_v3["with_rewind"]["paid_cents"], 730)

        v4 = {"refund_percentage": "73", "review_above": "8.00", "version": 4}
        _, res_v4 = self.post("/api/enforce", {
            "active": v4, "proposed_amount": "50.00", "execution_id": "http-v4",
        })
        self.assertEqual(res_v4["outcome_kind"], "human_review")
        self.assertFalse(res_v4["with_rewind"]["payment_executed"])
        self.assertEqual(res_v4["with_rewind"]["execution_count"], 0)
        self.assertIsNone(res_v4["with_rewind"]["paid_cents"])

    def test_enforce_rejects_invalid_amounts_and_handles_duplicates_and_failures(self):
        v1 = {"refund_percentage": "100", "review_above": "25.00", "version": 1}
        for bad in ("-5", "abc", "1.234", "1e5", 50):
            with self.subTest(bad=bad):
                status, _ = self.post("/api/enforce", {
                    "active": v1, "proposed_amount": bad, "execution_id": "bad-input",
                })
                self.assertEqual(status, 422)

        status, _ = self.post("/api/policy", {
            "active": v1, "draft": {"refund_percentage": "-1", "review_above": "25.00"},
        })
        self.assertEqual(status, 422)

        # Duplicate and concurrent submissions sharing execution_id
        with ThreadPoolExecutor(max_workers=4) as pool:
            responses = list(pool.map(lambda _: self.post("/api/enforce", {
                "active": v1, "proposed_amount": "50.00", "execution_id": "http-dup-1",
            }), range(4)))
        self.assertTrue(all(st == 200 and body["with_rewind"]["execution_count"] == 1 for st, body in responses))
        self.assertEqual(sum(1 for _, body in responses if not body["duplicate_prevented"]), 1)
        self.assertEqual(sum(1 for _, body in responses if body["duplicate_prevented"]), 3)

        # Conflicting parameters on same execution_id
        conflict_status, _ = self.post("/api/enforce", {
            "active": v1, "proposed_amount": "4.00", "execution_id": "http-dup-1",
        })
        self.assertEqual(conflict_status, 409)

        # Callback failure returns 502 with no recorded payout
        with patch("run.RewindClient.execute_refund", side_effect=RuntimeError("callback failed")):
            fail_status, fail_body = self.post("/api/enforce", {
                "active": v1, "proposed_amount": "50.00", "execution_id": "http-fail-1",
            })
            self.assertEqual(fail_status, 502)
            self.assertIn("error", fail_body)

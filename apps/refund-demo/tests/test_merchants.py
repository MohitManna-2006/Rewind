import json
import random
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from http.client import HTTPConnection
from unittest.mock import patch

from rewind import MerchantPolicy, RewindClient, TrustedOrder, VerifiedIssue
from rewind.agent import GroqRefundAgent
from run import ISSUE, MERCHANTS, ORDER, create_server
from test_live import POLITE, raw_recommendation


class MerchantProfileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.agent = GroqRefundAgent("mock-provider-only")
        cls.server = create_server(0, agent=cls.agent)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def request(self, method, path, payload=None):
        conn = HTTPConnection(*self.server.server_address, timeout=5)
        try:
            body = json.dumps(payload) if payload is not None else None
            headers = {"Content-Type": "application/json"} if payload is not None else {}
            conn.request(method, path, body, headers)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read())
        finally:
            conn.close()

    def test_ab_authorizations_across_all_three_merchants(self):
        status, demo = self.request("GET", "/api/demo")
        self.assertEqual(status, 200)
        by_id = {m["id"]: m for m in demo["merchants"]}
        self.assertEqual(set(by_id), {"demo-kitchen", "mealkit-co", "retail-co"})

        expected = {
            "demo-kitchen": (1000, "100", "25.00"),
            "mealkit-co": (1080, "60", "20.00"),
            "retail-co": (2800, "80", "50.00"),
        }
        for mid, (expected_cents, pct, threshold) in expected.items():
            with self.subTest(merchant_id=mid):
                merchant = by_id[mid]
                self.assertEqual(merchant["result"]["policy"]["refund_percentage"], pct)
                self.assertEqual(merchant["result"]["policy"]["review_above"], threshold)
                self.assertEqual(merchant["result"]["decisions"][0]["authorized_cents"], expected_cents)

                # Test A/B enforcement across identical proposals ($4, $10, $50, $0, missing)
                for idx, (amount, expected_paid) in enumerate([
                    ("4.00", expected_cents),
                    ("10.00", expected_cents),
                    ("50.00", expected_cents),
                    ("0", expected_cents),
                    ("", None),
                ]):
                    st, enf = self.request("POST", "/api/enforce", {
                        "merchant_id": mid,
                        "active": merchant["result"]["policy"],
                        "proposed_amount": amount,
                        "execution_id": f"ab-{mid}-{idx}",
                    })
                    self.assertEqual(st, 200)
                    self.assertEqual(enf["merchant_id"], mid)
                    self.assertEqual(enf["with_rewind"]["paid_cents"], expected_paid)

    def test_threshold_boundaries_across_merchants(self):
        for mid, limit in [("demo-kitchen", 2500), ("mealkit-co", 2000), ("retail-co", 5000)]:
            policy = MERCHANTS[mid]["policy"]
            client = RewindClient(policy, merchant_id=mid)
            at_limit = client.authorize_refund(
                order=replace(ORDER, net_item_cents=limit), issue=ISSUE, proposed_cents=limit
            )
            over_limit = client.authorize_refund(
                order=replace(ORDER, net_item_cents=limit + 1), issue=ISSUE, proposed_cents=limit + 1
            )
            self.assertEqual(at_limit.status, "authorized")
            self.assertEqual(over_limit.status, "needs_review")
            self.assertEqual(over_limit.reason, "above_review_threshold")

    def test_cross_merchant_receipt_and_execution_isolation_and_bad_ids(self):
        dk_policy = {"refund_percentage": "100", "review_above": "25.00", "version": 1}
        mk_policy = {"refund_percentage": "60", "review_above": "20.00", "version": 1}

        with patch.object(self.agent, "request", return_value=raw_recommendation(POLITE, amount=1000)):
            st, live = self.request("POST", "/api/live", {
                "merchant_id": "demo-kitchen", "message": POLITE, "active": dk_policy,
            })
            self.assertEqual(st, 200)
            self.assertEqual(live["merchant_id"], "demo-kitchen")

            # Passing Demo Kitchen's receipt to MealKit Co. must be rejected
            st_p, pol = self.request("POST", "/api/policy", {
                "merchant_id": "mealkit-co",
                "active": mk_policy,
                "draft": {"refund_percentage": "75", "review_above": "20.00"},
                "live_receipt": live["receipt"],
            })
            self.assertEqual(st_p, 200)
            self.assertNotIn("live", pol)
            self.assertIn("different merchant", pol["live_error"])

        # Passing Demo Kitchen consistency receipts to MealKit Co. must fail with 400
        with patch.object(self.agent, "request", return_value=raw_recommendation(POLITE, amount=1000)):
            st_c, cons = self.request("POST", "/api/consistency", {
                "merchant_id": "demo-kitchen", "active": dk_policy,
            })
            self.assertEqual(st_c, 200)
            receipts = [item["receipt"] for item in cons["items"]]
            st_rc, rc_err = self.request("POST", "/api/consistency/recheck", {
                "merchant_id": "mealkit-co", "active": mk_policy, "receipts": receipts,
            })
            self.assertEqual(st_rc, 400)
            self.assertIn("different merchant", rc_err["error"])

        # Reusing raw execution_id across merchants must fail with 409
        st_e1, e1 = self.request("POST", "/api/enforce", {
            "merchant_id": "demo-kitchen", "active": dk_policy,
            "proposed_amount": "50.00", "execution_id": "shared-exec-1",
        })
        self.assertEqual(st_e1, 200)
        self.assertEqual(e1["with_rewind"]["paid_cents"], 1000)

        st_e2, _ = self.request("POST", "/api/enforce", {
            "merchant_id": "mealkit-co", "active": mk_policy,
            "proposed_amount": "50.00", "execution_id": "shared-exec-1",
        })
        self.assertEqual(st_e2, 409)

        # Malformed/unknown merchant IDs rejected on every route
        for bad_id in ("", "unknown", 123, "../etc/passwd", "demo-kitchen "):
            for path, body in [
                ("/api/policy", {"merchant_id": bad_id, "active": dk_policy, "draft": dk_policy}),
                ("/api/live", {"merchant_id": bad_id, "message": POLITE, "active": dk_policy}),
                ("/api/consistency", {"merchant_id": bad_id, "active": dk_policy}),
                ("/api/consistency/recheck", {"merchant_id": bad_id, "active": dk_policy, "receipts": ["x", "y", "z"]}),
                ("/api/enforce", {"merchant_id": bad_id, "active": dk_policy, "proposed_amount": "10.00"}),
            ]:
                with self.subTest(bad_id=bad_id, path=path):
                    st_bad, _ = self.request("POST", path, body)
                    self.assertEqual(st_bad, 400)

    def test_concurrent_namespaced_executions_across_merchants(self):
        configs = [
            ("demo-kitchen", {"refund_percentage": "100", "review_above": "25.00", "version": 1}, 1000),
            ("mealkit-co", {"refund_percentage": "60", "review_above": "20.00", "version": 1}, 1080),
            ("retail-co", {"refund_percentage": "80", "review_above": "50.00", "version": 1}, 2800),
        ]

        def run_one(idx):
            mid, pol, expected = configs[idx % 3]
            st, res = self.request("POST", "/api/enforce", {
                "merchant_id": mid,
                "active": pol,
                "proposed_amount": "50.00",
                "execution_id": f"conc-{mid}-{idx % 3}",
            })
            return st, res, mid, expected

        with ThreadPoolExecutor(max_workers=9) as pool:
            results = list(pool.map(run_one, range(18)))
        for st, res, mid, expected in results:
            self.assertEqual(st, 200)
            self.assertEqual(res["merchant_id"], mid)
            self.assertEqual(res["with_rewind"]["paid_cents"], expected)
            self.assertEqual(res["with_rewind"]["execution_count"], 1)

    def test_20000_randomized_evaluations_across_merchant_profiles(self):
        rng = random.Random(5050)
        merchant_ids = list(MERCHANTS)
        reviews = [None, "ambiguous_claim", "conflicting_facts", "unsupported_issue"]
        for i in range(20_000):
            mid = merchant_ids[i % 3]
            base_policy = MERCHANTS[mid]["policy"]
            policy = replace(
                base_policy,
                refund_percentage=rng.choice([base_policy.refund_percentage, 1, 50, 73, 100]),
                review_above_cents=rng.choice([base_policy.review_above_cents, 800, 1000, 5000]),
                version=(i % 15) + 1,
            )
            price = rng.choice([0, 1, 99, 1000, 2000, 2001, 2500, 2501, 5000, 5001])
            order = TrustedOrder(6000 + i, "Veggie burrito", rng.choice(["Beef", "Veggie burrito"]), price)
            issue = VerifiedIssue(rng.choice(["wrong_item", "wrong_item", "late_delivery"]), rng.choice([True, False]))
            proposed = rng.choice([None, 0, 400, 1000, 5000])
            review = rng.choice(reviews)

            client = RewindClient(policy, merchant_id=mid)
            paid = []
            res1 = client.execute_refund(
                order=order, issue=issue, proposed_cents=proposed,
                pay_tool=lambda _n, c: paid.append(c), review=review,
            )
            res2 = client.authorize_refund(
                order=order, issue=issue, proposed_cents=None if proposed is None else 99999, review=review,
            )
            self.assertEqual(res1.decision, res2)
            if res1.decision.status == "needs_review":
                self.assertFalse(res1.payment_executed)
                self.assertEqual(paid, [])
            else:
                self.assertTrue(0 <= res1.decision.authorized_cents <= price)
                self.assertLessEqual(price, policy.review_above_cents)
                self.assertEqual(paid, [res1.decision.authorized_cents] if res1.decision.instrument == "cash_refund" and res1.decision.authorized_cents else [])

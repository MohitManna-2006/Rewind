import json
import random
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import asdict, replace
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
from unittest.mock import Mock, patch

from rewind.agent import GroqRefundAgent, Recommendation
from rewind.evidence import verify_policy_transition
from rewind.history import DAY, HistoryResetConflict, HistoryStore, ReservationNotFound, ReservationTransitionConflict
from rewind.policy import refundable_balance, remaining_wrong_item_entitlement
from rewind.sdk_adapter import DuplicateExecutionConflict
from run import DEFAULT_MERCHANT_ID, DEFAULT_POLICY, ISSUE, MERCHANTS, ORDER, create_server

MERCHANT = DEFAULT_MERCHANT_ID
ORDERS = {name: merchant["order"] for name, merchant in MERCHANTS.items()}
NOW = 1_800_000_000


class HistoryStoreTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "demo.sqlite3"
        self.store = HistoryStore(self.path, ORDERS, ISSUE)
        self.generation = self.snapshot().generation

    def snapshot(self, scenario="none"):
        return self.store.snapshot(MERCHANT, scenario, ORDER.number)

    def reserve(self, key, *, scenario="none", policy=DEFAULT_POLICY, proposal=1000):
        return self.store.reserve(MERCHANT, scenario, ORDER.number, policy, proposal, key, self.generation)[2]

    def test_seeded_scenarios_and_merchant_scoped_idempotency(self):
        empty = self.snapshot()
        self.assertEqual(empty.events, [])
        self.assertEqual(refundable_balance(empty.order), 1000)
        partial = self.snapshot("partial")
        self.assertEqual(partial.order.prior_refunds_cents, 400)
        self.assertEqual([(event["channel"], event["status"]) for event in partial.events], [("email", "settled")])
        self.assertEqual(refundable_balance(partial.order), 600)
        self.assertEqual(refundable_balance(self.snapshot("full").order), 0)

        # The same customer/order IDs and the same key can exist independently at another merchant.
        other = HistoryStore(self.path, ORDERS, ISSUE)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""INSERT INTO orders (merchant_id, scenario, order_id, customer_id, facts, issue)
                          SELECT ?, scenario, order_id, customer_id, facts, issue FROM orders
                          WHERE merchant_id = ? AND scenario = 'none' AND order_id = ?""",
                       ("other-merchant", MERCHANT, ORDER.number))
        policy = replace(DEFAULT_POLICY, refund_percentage=60)
        other.reserve("other-merchant", "none", ORDER.number, policy, 1000, "shared-key", self.generation)
        other.finish_reservation("other-merchant", "shared-key", "settled", self.generation)
        self.assertEqual(refundable_balance(self.snapshot().order), 1000)
        self.assertEqual(self.reserve("shared-key", policy=policy).paid_cents, 600)

    def test_pending_and_settled_refunds_use_one_entitlement(self):
        policy = replace(DEFAULT_POLICY, refund_percentage=60)
        self.assertEqual(self.reserve("first", policy=policy).paid_cents, 600)
        blocked = self.reserve("different-key-while-pending", policy=policy)
        self.assertEqual(blocked.decision.authorized_cents, 0)
        self.assertFalse(blocked.payment_executed)
        self.assertIn("policy entitlement", blocked.decision.explanation)
        self.assertEqual(refundable_balance(self.snapshot().order), 400)
        self.assertEqual(remaining_wrong_item_entitlement(self.snapshot().order, policy), 0)

        self.store.finish_reservation(MERCHANT, "first", "settled", self.generation)
        reopened = HistoryStore(self.path, ORDERS, ISSUE)
        snapshot = reopened.snapshot(MERCHANT, "none", ORDER.number)
        self.assertEqual(snapshot.order.prior_refunds_cents, 600)
        self.assertEqual(snapshot.order.pending_refunds_cents, 0)
        args = (MERCHANT, "none", ORDER.number, policy, 1000)
        blocked = reopened.reserve(*args, "different-key-after-settlement", self.generation)[2]
        self.assertEqual(blocked.decision.authorized_cents, 0)
        duplicate = reopened.reserve(*args, "first", self.generation)[2]
        self.assertTrue(duplicate.duplicate_prevented)
        self.assertEqual(duplicate.paid_cents, 600)

    def test_released_holds_restore_only_the_unused_entitlement(self):
        policy = replace(DEFAULT_POLICY, refund_percentage=60)
        for status in ("failed", "canceled"):
            with self.subTest(status=status):
                key = f"hold-{status}"
                self.assertEqual(self.reserve(key, scenario="partial", policy=policy).paid_cents, 200)
                self.assertEqual(self.reserve(f"overlap-{status}", scenario="partial",
                                              policy=policy).decision.authorized_cents, 0)
                self.store.finish_reservation(MERCHANT, key, status, self.generation)
                snapshot = self.snapshot("partial")
                self.assertEqual(snapshot.order.prior_refunds_cents, 400)
                self.assertEqual(snapshot.order.pending_refunds_cents, 0)
                self.assertEqual(remaining_wrong_item_entitlement(snapshot.order, policy), 200)
                self.assertTrue(self.reserve(key, scenario="partial", policy=policy).duplicate_prevented)
                self.assertEqual(self.snapshot("partial").order.pending_refunds_cents, 0)
        self.assertEqual(self.reserve("fresh-after-cancel", scenario="partial", policy=policy).paid_cents, 200)

    def test_other_orders_keep_separate_entitlement_for_the_same_customer(self):
        policy = replace(DEFAULT_POLICY, refund_percentage=60, refund_limit_30d=5)
        other_order = ORDER.number + 1  # Recent history seeds $2 settled on this order.
        other = self.store.reserve(MERCHANT, "recent", other_order, policy, 1000, "other-order", self.generation)[2]
        self.assertEqual(other.paid_cents, 400)
        self.store.finish_reservation(MERCHANT, "other-order", "settled", self.generation)
        self.assertEqual(self.snapshot("recent").order.refunds_30d, 5)
        self.assertEqual(self.reserve("target-order", scenario="recent", policy=policy).paid_cents, 600)

    def test_policy_edits_recompute_the_ceiling_without_reopening_reservations(self):
        sixty = replace(DEFAULT_POLICY, refund_percentage=60)
        fifty = replace(sixty, refund_percentage=50, version=2)
        eighty = replace(fifty, refund_percentage=80, version=3)
        self.assertEqual(self.reserve("original", policy=sixty).paid_cents, 600)
        self.assertEqual(self.reserve("lower-policy", policy=fifty).decision.authorized_cents, 0)
        self.assertEqual(self.snapshot().order.pending_refunds_cents, 600)
        with self.assertRaises(DuplicateExecutionConflict):
            self.reserve("original", policy=fifty)
        self.assertEqual(self.reserve("original", policy=sixty).paid_cents, 600)
        self.assertEqual(self.reserve("higher-policy", policy=eighty).paid_cents, 200)
        self.store.finish_reservation(MERCHANT, "original", "settled", self.generation)
        self.assertEqual(self.reserve("no-more", policy=eighty).decision.authorized_cents, 0)
        held = self.reserve("review-still-first", policy=replace(eighty, review_above_cents=999, version=4))
        self.assertEqual(held.decision.reason, "above_review_threshold")
        self.assertIsNone(held.paid_cents)

    def test_pending_settled_failed_and_canceled(self):
        for status in ("failed", "canceled", "settled"):
            with self.subTest(status=status):
                key = "transition-" + status
                result = self.reserve(key, scenario="partial")
                self.assertEqual(result.paid_cents, 600)
                pending = self.snapshot("partial")
                self.assertEqual(pending.order.prior_refunds_cents, 400)
                self.assertEqual(pending.order.pending_refunds_cents, 600)
                self.assertEqual(pending.order.refunds_30d, 1)
                event_id = next(event["event_id"] for event in pending.events if event["status"] == "pending")
                self.assertEqual(self.reserve("blocked-" + status, scenario="partial").decision.authorized_cents, 0)
                self.assertTrue(self.store.finish_reservation(MERCHANT, key, status, self.generation))
                self.assertFalse(self.store.finish_reservation(MERCHANT, key, status, self.generation))
                different = "failed" if status == "settled" else "settled"
                with self.assertRaises(ReservationTransitionConflict):
                    self.store.finish_reservation(MERCHANT, key, different, self.generation)
                snapshot = self.snapshot("partial")
                self.assertEqual(snapshot.order.pending_refunds_cents, 0)
                self.assertEqual(snapshot.order.prior_refunds_cents, 1000 if status == "settled" else 400)
                self.assertEqual(snapshot.order.refunds_30d, 2 if status == "settled" else 1)
                self.assertEqual(next(event["status"] for event in snapshot.events if event["event_id"] == event_id), status)
                self.assertTrue(self.reserve(key, scenario="partial").duplicate_prevented)

    def test_concurrent_terminal_outcomes_are_scoped_and_replay_after_restart(self):
        key = "concurrent-release"
        self.reserve(key, scenario="partial")
        with self.assertRaises(ReservationNotFound):
            self.store.finish_reservation("mealkit-co", key, "canceled", self.generation)

        def finish(status):
            try:
                return self.store.finish_reservation(MERCHANT, key, status, self.generation)
            except ReservationTransitionConflict:
                return "conflict"

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(finish, ["failed", "canceled"] * 4))
        self.assertEqual(sum(result is True for result in results), 1)
        self.assertEqual(sum(result is False for result in results), 3)
        self.assertEqual(results.count("conflict"), 4)

        reopened = HistoryStore(self.path, ORDERS, ISSUE)
        snapshot = reopened.snapshot(MERCHANT, "partial", ORDER.number)
        self.assertEqual(refundable_balance(snapshot.order), 600)
        event = next(event for event in snapshot.events if event["channel"] == "chat")
        with patch("rewind.history.time.time", return_value=event["event_at"] + 10):
            self.assertFalse(reopened.finish_reservation(MERCHANT, key, event["status"], self.generation))
        self.assertEqual(reopened.snapshot(MERCHANT, "partial", ORDER.number).events, snapshot.events)

    def test_order_isolation_velocity_time_window_and_review(self):
        with patch("rewind.history.time.time", return_value=NOW):
            self.store.reset_demo()
            self.generation = self.snapshot().generation
            snapshot = self.snapshot("recent")
            self.assertEqual(snapshot.order.refunds_30d, 4)
            self.assertEqual(snapshot.order.prior_refunds_cents, 0)
            self.assertTrue(all(event["order_id"] != ORDER.number for event in snapshot.events))
            self.assertEqual(self.reserve("review", scenario="recent").decision.reason, "velocity_review")
            self.assertEqual(len(self.snapshot("recent").events), 4)

        with patch("rewind.history.time.time", return_value=NOW + 26 * DAY):
            boundary = self.snapshot("recent")
            self.assertEqual(boundary.order.refunds_30d, 4)
        with patch("rewind.history.time.time", return_value=NOW + 26 * DAY + 1):
            self.assertEqual(self.snapshot("recent").order.refunds_30d, 3)
            self.assertEqual(self.reserve("at-limit", scenario="recent").paid_cents, 1000)
        with patch("rewind.history.time.time", return_value=NOW + 31 * DAY):
            self.assertEqual(self.snapshot("partial").order.refunds_30d, 0)
            self.assertEqual(self.snapshot("partial").order.prior_refunds_cents, 400)

    def test_reset_preserves_unrelated_data_and_rejects_stale_mutations(self):
        other_order = replace(ORDER, number=90000, net_paid_cents=1000)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""INSERT INTO orders (merchant_id, scenario, order_id, customer_id, facts, issue)
                          VALUES (?, 'none', ?, 'unrelated-customer', ?, ?)""",
                       (MERCHANT, other_order.number, json.dumps(asdict(other_order)), json.dumps(asdict(ISSUE))))
        self.store.reserve(MERCHANT, "none", other_order.number, DEFAULT_POLICY, 100, "keep", self.generation)
        self.reserve("discard")
        self.store.reset_demo()
        self.assertEqual(self.snapshot().events, [])
        self.assertEqual(self.snapshot("partial").order.prior_refunds_cents, 400)
        unrelated = self.store.snapshot(MERCHANT, "none", other_order.number)
        self.assertEqual(unrelated.order.pending_refunds_cents, 1000)
        preserved = self.store.reserve(MERCHANT, "none", other_order.number, DEFAULT_POLICY, 100, "keep",
                                       unrelated.generation)[2]
        self.assertTrue(preserved.duplicate_prevented)
        with self.assertRaises(HistoryResetConflict):
            self.reserve("discard")
        with self.assertRaises(HistoryResetConflict):
            self.store.finish_reservation(MERCHANT, "discard", "settled", self.generation)

    def test_concurrent_randomized_reservations_use_serial_balance(self):
        rng = random.Random(4821)
        with ThreadPoolExecutor(max_workers=8) as executor:
            for trial in range(32):
                self.store.reset_demo()
                before = self.snapshot("partial")
                self.generation = before.generation
                percentage = rng.randrange(101)
                proposed_amounts = [rng.randrange(10001) for _ in range(8)]
                policy = replace(DEFAULT_POLICY, refund_percentage=percentage, version=trial + 1)

                def run(index):
                    return self.reserve(f"attempt-{index}", scenario="partial", policy=policy,
                                        proposal=proposed_amounts[index])

                results = list(executor.map(run, range(len(proposed_amounts))))
                snapshot = self.snapshot("partial")
                paid = sum(result.paid_cents or 0 for result in results)
                expected = max(0, percentage * 10 - 400)
                self.assertEqual(paid, expected)
                self.assertEqual(snapshot.order.prior_refunds_cents + snapshot.order.pending_refunds_cents, 400 + paid)
                self.assertLessEqual(400 + paid, snapshot.order.net_paid_cents)
                self.assertEqual(sum(event["amount_cents"] for event in snapshot.events if event["status"] == "pending"), paid)
                self.assertTrue(run(0).duplicate_prevented)
                with self.assertRaises(DuplicateExecutionConflict):
                    self.reserve("attempt-0", scenario="partial", policy=policy, proposal=proposed_amounts[0] + 1)

    def test_invalid_and_failed_execution_leave_no_reservation(self):
        for key in (None, 42, "bad key", ""):
            with self.assertRaises(ValueError):
                self.reserve(key)
        with self.assertRaises(ValueError):
            self.reserve("invalid-proposal", proposal=-1)
        with patch("rewind.history.RewindClient.execute_refund", side_effect=RuntimeError("simulator failed")):
            with self.assertRaises(RuntimeError):
                self.reserve("retryable")
        self.assertEqual(self.snapshot().events, [])
        self.assertTrue(self.reserve("retryable").payment_executed)


class HistoryHTTPTests(unittest.TestCase):
    @contextmanager
    def serving(self, path, agent):
        with create_server(0, agent=agent, history_path=path) as server:
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                def request(route, payload=None):
                    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=10)) as connection:
                        connection.request("GET" if payload is None else "POST", route,
                                           None if payload is None else json.dumps(payload),
                                           {"Content-Type": "application/json"})
                        response = connection.getresponse()
                        return response.status, json.load(response)
                yield request, server.history
            finally:
                server.shutdown()
                thread.join()

    def test_offline_policy_bounds_reset_and_durable_duplicate_execution(self):
        agent = GroqRefundAgent("")
        with TemporaryDirectory() as directory:
            path = Path(directory) / "ledger.sqlite3"
            with self.serving(path, agent) as (request, _):
                self.assertFalse(request("/api/health")[1]["live_available"])
                policy = request("/api/demo")[1]["result"]["policy"]
                base = {"active": policy, "draft": policy, "prior_refunds_cents": 999999, "refunds_30d": 999999}
                for scenario, expected in (("none", 1000), ("partial", 600), ("full", 0), ("recent", None)):
                    status, result = request("/api/policy", {**base, "history_scenario": scenario})
                    self.assertEqual(status, 200)
                    self.assertEqual(result["decisions"][0]["authorized_cents"], expected)
                    self.assertTrue(result["evidence_replayed"])
                self.assertEqual(result["decisions"][0]["reason"], "velocity_review")
                status, result = request("/api/policy", {**base, "history_scenario": "partial",
                                                        "draft": {**policy, "refund_percentage": "50", "review_above": "10"}})
                self.assertEqual(status, 200)
                self.assertEqual(result["decisions"][0]["authorized_cents"], 100)
                self.assertEqual(result["history"]["remaining_cents"], 600)
                self.assertEqual(result["history"]["remaining_entitlement_cents"], 100)
                self.assertEqual(result["policy"]["version"], 2)
                self.assertTrue(verify_policy_transition(result["transition"]))
                _, below = request("/api/policy", {**base, "history_scenario": "partial",
                                                  "draft": {**policy, "review_above": "9.99"}})
                self.assertEqual(below["decisions"][0]["reason"], "above_review_threshold")
                _, at_limit = request("/api/policy", {**base, "history_scenario": "recent",
                                                     "draft": {**policy, "refund_limit_30d": "4"}})
                self.assertEqual(at_limit["decisions"][0]["authorized_cents"], 1000)

                action = {"active": policy, "history_scenario": "partial", "execution_id": "restart-key",
                          "history_generation": result["history"]["generation"], "proposed_amount": "10.00"}
                with ThreadPoolExecutor(max_workers=6) as pool:
                    responses = list(pool.map(lambda _: request("/api/enforce", action), range(6)))
                self.assertTrue(all(code == 200 for code, _ in responses))
                first = [entry for _, entry in responses if not entry["duplicate_prevented"]]
                self.assertEqual(len(first), 1)
                self.assertEqual(first[0]["with_rewind"]["reserved_cents"], 600)
                self.assertFalse(first[0]["with_rewind"]["payment_executed"])
                self.assertEqual(request("/api/enforce", {**action, "execution_id": ""})[0], 422)
                self.assertEqual(request("/api/enforce", {**action, "history_generation": True})[0], 422)
                self.assertEqual(request("/api/enforce", {**action, "history_scenario": "wrong"})[0], 422)
                self.assertEqual(request("/api/policy", {**base, "history_scenario": []})[0], 400)

            with self.serving(path, agent) as (request, history):
                _, saved = request("/api/policy", {**base, "history_scenario": "partial"})
                self.assertEqual(saved["history"]["reserved_cents"], 600)
                self.assertEqual(saved["history"]["settled_cents"], 400)
                self.assertEqual(saved["decisions"][0]["authorized_cents"], 0)
                self.assertTrue(saved["evidence_replayed"])
                status, replay = request("/api/enforce", action)
                self.assertEqual(status, 200)
                self.assertTrue(replay["duplicate_prevented"])
                self.assertEqual(replay["decision_sha256"], first[0]["decision_sha256"])
                self.assertEqual(request("/api/enforce", {**action, "proposed_amount": "9.00"})[0], 409)
                self.assertEqual(request("/api/enforce", {**action, "active": {**policy, "version": 2}})[0], 409)
                history.finish_reservation(MERCHANT, action["execution_id"], "settled", action["history_generation"])

            with self.serving(path, agent) as (request, _):
                _, saved = request("/api/policy", {**base, "history_scenario": "partial"})
                self.assertEqual(saved["history"]["settled_cents"], 1000)
                self.assertEqual(saved["history"]["reserved_cents"], 0)
                self.assertIn("fully refunded", saved["decisions"][0]["explanation"])
                other = {"merchant_id": "mealkit-co", "active": policy, "history_scenario": "none",
                         "history_generation": saved["history"]["generation"],
                         "execution_id": "other-merchant-before-reset", "proposed_amount": "10"}
                self.assertEqual(request("/api/enforce", other)[1]["with_rewind"]["reserved_cents"], 1800)
                self.assertEqual(request("/api/reset", {"merchant_id": MERCHANT})[0], 200)
                self.assertEqual(request("/api/enforce", action)[0], 409)
                self.assertEqual(request("/api/enforce", other)[0], 409)
                other_history = request("/api/policy", {**other, "draft": policy})[1]["history"]
                self.assertEqual(other_history["reserved_cents"], 0)
                _, reset = request("/api/policy", {**base, "history_scenario": "partial"})
                self.assertEqual(reset["history"]["remaining_cents"], 600)
                self.assertEqual(len(reset["history"]["events"]), 1)

    def test_mocked_live_recommendation_and_recheck_use_the_same_history(self):
        agent = Mock(spec=GroqRefundAgent)
        agent.available = True
        quote = "I ordered a veggie burrito but received beef."
        agent.recommend.return_value = Recommendation("wrong_item", quote, 49999, "Mock refund", False)
        with TemporaryDirectory() as directory, self.serving(Path(directory) / "ledger.sqlite3", agent) as (request, _):
            policy = request("/api/demo")[1]["result"]["policy"]
            status, result = request("/api/live", {"active": policy, "history_scenario": "partial", "message": quote})
            self.assertEqual(status, 200)
            self.assertEqual(result["decision"]["authorized_cents"], 600)
            _, checked = request("/api/policy", {
                "active": policy, "draft": policy, "history_scenario": "full", "live_receipt": result["receipt"],
            })
            self.assertEqual(checked["live"]["decision"]["authorized_cents"], 0)
            agent.recommend.assert_called_once()

    def test_http_reservation_burst_keeps_balance_and_deduplicates(self):
        agent = GroqRefundAgent("")
        with TemporaryDirectory() as directory, self.serving(Path(directory) / "ledger.sqlite3", agent) as (request, _):
            result = request("/api/demo")[1]["result"]
            policy = {**result["policy"], "refund_percentage": "60"}
            action = {"active": policy, "history_scenario": "partial",
                      "history_generation": result["history"]["generation"], "proposed_amount": "10"}
            ready = Barrier(32)

            def reserve(index):
                ready.wait(timeout=10)
                return request("/api/enforce", {**action, "execution_id": f"burst-{index % 16}"})

            with ThreadPoolExecutor(max_workers=32) as pool:
                responses = list(pool.map(reserve, range(32)))
            self.assertTrue(all(status == 200 for status, _ in responses))
            unique = [body for _, body in responses if not body["duplicate_prevented"]]
            self.assertEqual(len(unique), 16)
            self.assertEqual(sum(body["with_rewind"]["reserved_cents"] for body in unique), 200)

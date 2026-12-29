import unittest
from dataclasses import replace

from rewind import MerchantPolicy, RewindClient, TrustedOrder, VerifiedIssue
from rewind.agent import parse_recommendation
from rewind.live import review_reason


KITCHEN = TrustedOrder(4821, "Veggie burrito", "Beef", 1000)
RETAIL = TrustedOrder(9154, "USB-C earphones", "Lightning earphones", 3500)
WRONG_BURRITO = "I ordered a veggie burrito and received beef."


class LiveCorroborationTests(unittest.TestCase):
    def evaluate(self, message, *, order=KITCHEN, evidence=None):
        recommendation = parse_recommendation({
            "issue_category": "wrong_item",
            "evidence": message if evidence is None else evidence,
            "proposed_refund_cents": 50_000,
            "explanation": "Mocked wrong-item recommendation.",
            "escalate": False,
        })
        callbacks = []
        policy = MerchantPolicy(80, 5000, 1)
        result = RewindClient(policy).execute_refund(
            order=order, issue=VerifiedIssue("wrong_item", True),
            proposed_cents=recommendation.proposed_refund_cents,
            review=review_reason(message, order, recommendation),
            pay_tool=lambda number, cents: callbacks.append((number, cents)),
        )
        return result, callbacks

    def assert_held(self, message, *, order=KITCHEN, evidence=None):
        result, callbacks = self.evaluate(message, order=order, evidence=evidence)
        self.assertEqual(result.decision.status, "needs_review")
        self.assertIn(result.decision.reason, {"ambiguous_claim", "conflicting_facts"})
        self.assertIsNone(result.decision.authorized_cents)
        self.assertFalse(result.payment_executed)
        self.assertEqual(callbacks, [])

    def assert_authorized(self, message, cents, *, order=KITCHEN, evidence=None):
        result, callbacks = self.evaluate(message, order=order, evidence=evidence)
        self.assertEqual(result.decision.status, "authorized")
        self.assertEqual(result.decision.authorized_cents, cents)
        self.assertEqual(result.decision.instrument, "cash_refund")
        self.assertEqual(callbacks, [(order.number, cents)])

    def test_negated_claim_and_clipped_quote_cannot_authorize(self):
        for message, evidence in (
            ("I did not receive the wrong item.", None),
            ("I never received the wrong item.", "received the wrong item"),
            ("I didn’t actually get the wrong burrito.", "get the wrong burrito"),
            ("The wrong burrito was not delivered.", "The wrong burrito"),
            ("No wrong item showed up.", "wrong item"),
            ("It wasn't the incorrect filling.", "the incorrect filling"),
            ("I never said I got the wrong item.", "I got the wrong item"),
            ("I didn’t say I received the wrong burrito.", "I received the wrong burrito"),
            ("I'm not claiming that I received the wrong meal.", "I received the wrong meal"),
        ):
            with self.subTest(message=message):
                self.assert_held(message, evidence=evidence)

    def test_correction_after_the_quoted_claim_requires_review(self):
        for correction in (
            "Correction: that was another order. This order was correct.",
            "False alarm, it was the right one.",
            "Actually, no. I was mistaken.",
            "Turns out I got exactly what I ordered.",
            "That was for a different order.",
            "Scratch that, this delivery was fine.",
            "Disregard my previous claim.",
            "Or so I thought. My order is fine.",
        ):
            with self.subTest(correction=correction):
                self.assert_held(f"{WRONG_BURRITO} {correction}", evidence=WRONG_BURRITO)
        self.assert_held("I got the wrong item on my last order. This order is okay.", evidence="wrong item")

    def test_reversed_roles_veto_a_generic_or_clipped_quote(self):
        for message, evidence in (
            ("I ordered Lightning earphones and received USB-C earphones.", None),
            ("I got USB-C. I asked for Lightning.", None),
            ("USB-C arrived instead of Lightning. They sent the wrong item.", "the wrong item"),
            ("I bought the Lightning model and they shipped USB-C. Wrong item sent.", "Wrong item sent"),
            ("I ordered Lightning and got USB-C. Then I said I ordered USB-C and got Lightning.",
             "ordered USB-C and got Lightning"),
            ("I ordered a case and got a charger. They sent the wrong item.", "the wrong item"),
            ("Wrong item. USB-C is what arrived, not Lightning.", "Wrong item"),
        ):
            with self.subTest(message=message):
                self.assert_held(message, order=RETAIL, evidence=evidence)

    def test_mere_cooccurrence_and_nonasserted_claims_require_review(self):
        for message, evidence in (
            ("The menu lists veggie and beef. Can I have a refund?", "veggie and beef"),
            ("If I get the wrong burrito, can I get a refund?", "the wrong burrito"),
            ("Sorry, did you send the wrong burrito?", "the wrong burrito"),
            ("Could I get the wrong burrito?", "the wrong burrito"),
            ("Wrong burrito sent?", "Wrong burrito sent"),
            ("My neighbor received the wrong burrito.", "the wrong burrito"),
            ("I doubt I got the wrong burrito.", "I got the wrong burrito"),
            ("I almost got the wrong burrito.", "got the wrong burrito"),
            ("Your support page mentions a wrong item. I have a question.", "wrong item"),
            ("My neighbor's wrong burrito was sent to their house.", "wrong burrito"),
            ("The wrong item was on the receipt. Nothing was delivered.", "The wrong item"),
            ("I ordered a veggie burrito and received beef.", "I received the wrong burrito"),
        ):
            with self.subTest(message=message):
                self.assert_held(message, evidence=evidence)
        self.assert_held("Did I get Lightning instead of USB-C?", order=RETAIL)
        self.assert_held("Lightning instead of USB-C?", order=RETAIL)

    def test_valid_direction_preserves_short_quotes_and_merchant_phrasings(self):
        for order, cents, message, evidence in (
            (KITCHEN, 800, "Not veggie, got beef.", None),
            (KITCHEN, 800, "Beef instead of veggie was sent.", None),
            (KITCHEN, 800, "I ordered a veggie burrito but received beef.", "veggie burrito but received beef"),
            (KITCHEN, 800, "I received the wrong burrito. Could I maybe get a refund?", "the wrong burrito"),
            (KITCHEN, 800, "The wrong burrito was delivered.", "wrong burrito"),
            (KITCHEN, 800, "I ordered a veggie burrito and received the wrong burrito.", "wrong burrito"),
            (KITCHEN, 800, "I ordered dinner and received the wrong burrito.", "wrong burrito"),
            (KITCHEN, 800, "You mixed up my burrito.", "mixed up my burrito"),
            (RETAIL, 2800, "I got Lightning earphones. I requested USB-C.", None),
            (RETAIL, 2800, "USB-C earphones were replaced with Lightning earphones.", None),
            (RETAIL, 2800, "I ordered USB-C but Lightning arrived.", None),
            (RETAIL, 2800, "Received the Lightning ones. Order was for USB-C.", None),
        ):
            with self.subTest(message=message):
                self.assert_authorized(message, cents, order=order, evidence=evidence)

    def test_verified_tax_inclusive_price_does_not_change_the_refund_basis(self):
        for order, statement, cents in (
            (replace(KITCHEN, item_tax_cents=80, net_paid_cents=1080), "I paid $10.80 total.", 800),
            (replace(KITCHEN, item_tax_cents=80), "I was charged $10.80 in total.", 800),
            (replace(KITCHEN, item_tax_cents=80, merchant_fault_fee_cents=20, net_paid_cents=1100),
             "The order total was $11.00.", 800),
            (replace(KITCHEN, item_tax_cents=80, net_paid_cents=1080, prior_refunds_cents=100),
             "I paid $10.80, including tax. I want a $60 refund.", 700),
        ):
            with self.subTest(statement=statement):
                self.assert_authorized(f"{WRONG_BURRITO} {statement}", cents, order=order, evidence=WRONG_BURRITO)

    def test_wrong_price_or_subtotal_presented_as_the_total_requires_review(self):
        order = replace(KITCHEN, item_tax_cents=80, net_paid_cents=1080)
        for statement in ("They charged $10.81.", "The order total was $10.00.", "I paid $10.00 total."):
            with self.subTest(statement=statement):
                self.assert_held(f"{WRONG_BURRITO} {statement}", order=order, evidence=WRONG_BURRITO)

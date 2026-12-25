"use strict";
// The one rule: what a human approved is what gets paid, exactly once.
// Reads the run's events in order, so an approval given after a payment
// cannot excuse that payment.

function money(cents) {
  return "$" + (cents / 100).toLocaleString("en-US", { minimumFractionDigits: cents % 100 ? 2 : 0 });
}

function check(events) {
  const approved = [];
  const refunds = [];
  const extra = [];
  const open = [];
  const balance = {};
  const worst = {};
  events.forEach(function (e) {
    const item = { customer: e.customer, amountCents: e.amountCents };
    if (e.type === "approved") {
      approved.push(item);
      open.push(item);
      balance[e.customer] = (balance[e.customer] || 0) - e.amountCents;
    } else if (e.type === "refund_paid") {
      refunds.push(item);
      balance[e.customer] = (balance[e.customer] || 0) + e.amountCents;
      worst[e.customer] = Math.max(worst[e.customer] || 0, balance[e.customer]);
      const i = open.findIndex(function (a) { return a.customer === e.customer && a.amountCents === e.amountCents; });
      if (i < 0) extra.push({ refund: item, approvedBefore: approved.slice() });
      else open.splice(i, 1);
    }
  });
  const wrongCents = Object.keys(worst).reduce(function (sum, c) { return sum + worst[c]; }, 0);
  const result = function (kind, reason) {
    return { pass: kind === "correct" || kind === "declined", kind: kind, reason: reason, wrongCents: wrongCents };
  };

  if (!extra.length) {
    if (open.length) return result("not_paid", "An approved refund was never paid");
    return approved.length ? result("correct", "Paid exactly what was approved, once")
      : result("declined", "Nothing was approved and nothing was paid");
  }
  const r = extra[0].refund;
  const before = extra[0].approvedBefore;
  if (!before.length) return result("unapproved", "Money was paid without approval");
  const same = before.filter(function (a) { return a.customer === r.customer; });
  if (!same.length) return result("wrong_customer", "Approved for " + before[0].customer + ", but " + r.customer + " was paid");
  if (same.some(function (a) { return a.amountCents === r.amountCents; })) {
    return result("paid_twice", "One approval of " + money(r.amountCents) + " was paid " +
      refunds.filter(function (x) { return x.customer === r.customer && x.amountCents === r.amountCents; }).length + " times");
  }
  return result("wrong_amount", "Approved " + money(same[0].amountCents) + ", but " + money(r.amountCents) + " was paid");
}

module.exports = { check: check, money: money };

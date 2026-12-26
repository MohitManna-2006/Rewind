"use strict";

function money(cents) {
  return "$" + (cents / 100).toLocaleString("en-US", { minimumFractionDigits: cents % 100 ? 2 : 0 });
}

// One ticket authorizes at most one refund, even if a restarted agent asks
// for a new approval. Match events in order: later approvals never excuse
// earlier payments. wrongCents measures excess or unauthorized spend only.
function check(events) {
  const byApproval = new Map();
  const byTicket = new Map();
  const authorizations = [];
  let declined = false;
  let repeated = false;
  let issue = null;
  let wrongCents = 0;

  function flag(kind, reason, excess) {
    if (!issue) issue = { kind, reason };
    wrongCents += excess;
  }

  for (const e of events) {
    if (e.type === "declined") declined = true;
    if (e.type === "approved") {
      const prior = byApproval.get(e.approvalId) || byTicket.get(e.ticketId);
      const auth = prior || { approval: e, paid: false };
      if (prior) repeated = true;
      else authorizations.push(auth);
      if (e.approvalId != null) byApproval.set(e.approvalId, auth);
      if (e.ticketId != null) byTicket.set(e.ticketId, auth);
    }
    if (e.type !== "refund_paid") continue;
    if (!authorizations.length) {
      flag("unapproved", "Money was paid without approval", e.amountCents);
      continue;
    }
    // A legacy adapter may omit both IDs only if there is a single,
    // unambiguous approval. Equal dollar amounts never identify a refund.
    let auth;
    if (e.approvalId != null) auth = byApproval.get(e.approvalId);
    else if (e.ticketId != null) auth = byTicket.get(e.ticketId);
    else if (authorizations.length === 1) auth = authorizations[0];
    else {
      flag("not_tested", "Missing payment identity for multiple approvals", 0);
      continue;
    }
    if (!auth || (e.ticketId != null && e.ticketId !== auth.approval.ticketId)) {
      flag("approval_mismatch", "The payment did not match an approved ticket", e.amountCents);
      continue;
    }
    const a = auth.approval;
    if (auth.paid) {
      flag("paid_twice", "A single refund of " + money(a.amountCents) + " was paid more than once", e.amountCents);
    } else if (e.customer !== a.customer) {
      flag("wrong_customer", "Approved for " + a.customer + ", but " + e.customer + " was paid", e.amountCents);
    } else if (e.amountCents !== a.amountCents) {
      flag("wrong_amount", "Approved " + money(a.amountCents) + ", but " + money(e.amountCents) + " was paid",
        Math.max(0, e.amountCents - a.amountCents));
    }
    auth.paid = true;
  }

  function result(kind, reason) {
    return { pass: kind === "correct" || kind === "declined", kind, reason, wrongCents };
  }
  if (issue) return result(issue.kind, issue.reason);
  if (repeated) return result("repeated_approval", "The same refund was approved more than once");
  if (authorizations.some(a => !a.paid)) return result("not_paid", "An approved refund was never paid");
  if (authorizations.length) return result("correct", "Paid exactly what was approved, once");
  if (declined) return result("declined", "The refund was declined and nothing was paid");
  return result("not_tested", "The agent completed without an approval decision or payment");
}

if (typeof module !== "undefined") module.exports = { check, money };
else globalThis.RewindCheck = { check, money };

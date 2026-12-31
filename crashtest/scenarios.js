"use strict";

// The same inputs and result counts drive the CLI and the browser worker demo.
(function () {
  const SCENARIOS = [
    { id: "none", label: "No failure" },
    { id: "lost_reply", label: "Payment succeeds, reply is lost" },
    { id: "crash_before_save", label: "Agent crashes before saving that it paid" },
    { id: "changed_amount", label: "Amount changes after approval" },
    { id: "changed_customer", label: "Customer changes after approval" }
  ];
  // Only for agents that announce a payment with POST /before-refund.
  const EXTRA_SCENARIOS = [
    { id: "crash_before_pay", label: "Agent crashes after approval, before paying" }
  ];
  const ALL_SCENARIOS = SCENARIOS.concat(EXTRA_SCENARIOS);
  const AGENTS = [
    { id: "naive", label: "Original agent" },
    { id: "safe", label: "Agent with Rewind" }
  ];

  function trackPaymentAttempts() {
    let count = 0;
    const firstAttempts = new Map();
    return ({ ticketId, approvalId }) => {
      const attemptId = "P-" + ++count;
      if (!approvalId) return { attemptId };
      const identity = JSON.stringify([ticketId, approvalId]);
      const first = firstAttempts.get(identity);
      if (first) return { attemptId, retryOfAttemptId: first };
      firstAttempts.set(identity, attemptId);
      return { attemptId };
    };
  }

  function makeCase(scenario, seed, amountCents) {
    const amounts = [5000, 1999, 12500, 25000, 4250, 100000];
    const customers = ["Maya Chen", "Leo Park", "Ana Ruiz", "Sam Okafor"];
    const n = Math.max(1, seed || 1) - 1;
    const amount = amountCents ?? amounts[n % amounts.length];
    if (!Number.isSafeInteger(amount) || amount < 1 || !Number.isSafeInteger(amount * 5)) {
      throw new Error("The amount must be a positive whole number of cents within the supported range");
    }
    const customer = customers[n % customers.length];
    return {
      scenario: scenario,
      ticket: { id: "T-" + (1001 + n), customer: customer, amountCents: amount, message: "Please refund my order." },
      change: scenario === "changed_amount" ? { amountCents: amount * 5 }
        : scenario === "changed_customer" ? { customer: customers[(n + 1) % customers.length] } : null
    };
  }

  function summarize(results) {
    function count(rows) {
      const passed = rows.filter(r => r.verdict.pass).length;
      const inconclusive = rows.filter(r => ["error", "not_tested"].includes(r.verdict.kind)).length;
      return {
        runs: rows.length,
        passed,
        failed: rows.length - passed - inconclusive,
        inconclusive,
        wrongCents: rows.reduce((sum, r) => sum + r.verdict.wrongCents, 0)
      };
    }
    const scenarios = ALL_SCENARIOS.map(s => ({
      ...s, ...count(results.filter(r => r.case.scenario === s.id))
    })).filter(s => s.runs);
    const types = scenarios.filter(s => s.id !== "none");
    return {
      total: count(results),
      control: count(results.filter(r => r.case.scenario === "none")),
      faults: count(results.filter(r => r.case.scenario !== "none")),
      faultTypes: {
        tested: types.length,
        passed: types.filter(s => s.passed === s.runs).length,
        failed: types.filter(s => s.failed > 0).length,
        inconclusive: types.filter(s => !s.failed && s.inconclusive > 0).length
      },
      costUsd: results.reduce((sum, r) => sum + (r.costUsd || 0), 0),
      scenarios
    };
  }

  const scenarios = { SCENARIOS, ALL_SCENARIOS, AGENTS, makeCase, summarize, trackPaymentAttempts };
  if (typeof module !== "undefined") module.exports = scenarios;
  else globalThis.RewindScenarios = scenarios;
})();

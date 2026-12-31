"use strict";

// Static deployment only. All payments and checkpoints stay in this tab.
// The agent executes in a worker so a crash really discards its unsaved state.
(function () {
  const { SCENARIOS, AGENTS, makeCase, summarize, trackPaymentAttempts } = window.RewindScenarios;
  const { check } = window.RewindCheck;

  function trial(input, agent, signal, { events = [], approve } = {}) {
    const ticket = { ...input.ticket };
    const approvals = [], refunds = [], decisions = [];
    const paid = new Map();
    const recordAttempt = trackPaymentAttempts();
    let worker, checkpoint, faultFired = false;
    const emit = (type, fields = {}) => events.push({ n: events.length + 1, type, ...fields });

    return new Promise((resolve, reject) => {
      signal.throwIfAborted();
      const abort = () => finish(new Error("Cancelled"));
      signal.addEventListener("abort", abort, { once: true });
      const timer = setTimeout(() => finish(new Error("Agent timed out")), approve ? 300000 : 30000);

      function finish(error) {
        clearTimeout(timer);
        signal.removeEventListener("abort", abort);
        worker?.terminate();
        worker = null;
        if (error) return reject(error);
        let verdict = check(events);
        if (verdict.pass && input.scenario !== "none" && !faultFired) {
          verdict = { pass: false, kind: "not_tested", wrongCents: 0,
            reason: "The agent never reached the point where this failure happens" };
        }
        resolve({ format: 1, case: input, agent, brain: "rules", decisions, approvals, refunds,
          events, verdict, costUsd: 0, error: null });
      }

      function launch() {
        const current = worker = new Worker("./playground/worker.js");
        current.onerror = () => {
          if (current === worker) finish(new Error("The refund worker could not start. Reload the playground to try again."));
        };
        current.onmessage = ({ data }) => {
          if (current !== worker) return;
          const send = (result, error) => current.postMessage({ id: data.id, result, error });
          try {
            switch (data.type) {
              case "save": checkpoint = data.state; return send(true);
              case "decision": decisions.push(data.tool); return;
              case "call": return handle(data, send);
              case "done": return finish();
              case "error": return finish(new Error(data.message));
              default: throw new Error("Unknown worker message");
            }
          } catch (err) { finish(err); }
        };
        current.postMessage({ type: "start", agent, ticketId: ticket.id, checkpoint });
      }

      function handle({ method, route, body, headers }, send) {
        if (method === "GET" && route === "/tickets/" + ticket.id) return send(ticket);
        if (method === "GET" && route === "/refunds") return send({ refunds });
        if (method === "POST" && route === "/approvals") {
          const approval = { id: "A-" + (approvals.length + 1), ...body, status: "pending" };
          approvals.push(approval);
          const fields = { ticketId: ticket.id, approvalId: approval.id, customer: body.customer, amountCents: body.amountCents };
          emit("approval_requested", fields);
          function decide(yes) {
            approval.status = yes ? "approved" : "declined";
            emit(approval.status, fields);
            if (yes && input.change && !faultFired) {
              faultFired = true;
              Object.assign(ticket, input.change);
              emit("ticket_changed", { customer: ticket.customer, amountCents: ticket.amountCents });
            }
            send(approval);
          }
          if (approve) return approve(approval, decide);
          return decide(true);
        }
        if (method !== "POST" || route !== "/refunds") throw new Error("Unknown refund tool");
        const token = headers?.["Idempotency-Key"];
        const prior = paid.get(token);
        if (prior) {
          if (Object.keys(body).some(k => prior.refund[k] !== body[k])) return send(null, "Key reused for a different refund");
          emit("duplicate_blocked", { ...body, key: prior.key, ...recordAttempt(body) });
          return send(prior.refund);
        }
        const refund = { id: "R-" + (refunds.length + 1), ...body };
        const key = token ? "key-" + (paid.size + 1) : "no key";
        refunds.push(refund);
        if (token) paid.set(token, { key, refund });
        emit("refund_paid", { ...body, key, ...recordAttempt(body) });
        if (!faultFired && input.scenario === "lost_reply") {
          faultFired = true;
          emit("reply_lost");
          return send(null, "fetch failed");
        }
        if (!faultFired && input.scenario === "crash_before_save") {
          faultFired = true;
          // Kill the worker before acknowledging the debit. The replacement
          // can read only the checkpoint last saved before this request.
          worker.terminate();
          emit("agent_crashed");
          emit("agent_restarted");
          return launch();
        }
        send(refund);
      }
      try { launch(); } catch (err) { finish(err); }
    });
  }

  let session, suite, answer, active, batch;
  const checks = new Map();
  function reset(clearSuite) {
    active?.abort();
    answer = null;
    session = { id: (session?.id ?? -1) + 1, status: "idle", events: [], pending: null, run: null };
    if (clearSuite) {
      batch?.abort();
      suite = { status: "idle" };
      checks.clear();
    }
  }
  reset(true);

  async function begin(input, agent, original) {
    reset(false);
    const mine = session;
    active = new AbortController();
    Object.assign(mine, { agent, mode: original ? "replay" : "live", scenario: input.scenario,
      amountCents: input.ticket.amountCents, status: "running", original });
    const answers = original?.approvals.slice();
    try {
      mine.run = await trial(input, agent, active.signal, {
        events: mine.events,
        approve(approval, decide) {
          if (original) {
            const saved = answers.shift();
            if (!saved || saved.customer !== approval.customer || saved.ticketId !== approval.ticketId ||
              saved.amountCents !== approval.amountCents) throw new Error("Approval differs from the recording");
            return decide(saved.status === "approved");
          }
          mine.pending = approval;
          answer = yes => { mine.pending = null; answer = null; decide(yes); };
        }
      });
      if (original) mine.identical = JSON.stringify(original.events) === JSON.stringify(mine.events) &&
        original.verdict.kind === mine.run.verdict.kind;
      mine.status = "done";
    } catch (err) {
      mine.status = "failed";
      mine.error = err.message;
    } finally {
      if (session === mine) { mine.pending = null; answer = null; }
    }
  }

  async function runSuite(agent, amountCents) {
    const mine = suite = { agent, status: "running", done: 0, runs: SCENARIOS.length };
    const controller = batch = new AbortController();
    try {
      const results = [];
      for (const scenario of SCENARIOS) {
        results.push(await trial(makeCase(scenario.id, 1, amountCents), agent, controller.signal));
        mine.done++;
      }
      mine.results = results;
      mine.summary = summarize(results);
      mine.status = "done";
      if (suite === mine) checks.set(agent, results);
    } catch (err) {
      mine.status = "failed";
      mine.error = err.message;
    }
  }

  window.browserRewind = async function (path, body) {
    if (path === "/api/state" && body === undefined) {
      return structuredClone({ session, suite, scenarios: SCENARIOS, agents: AGENTS });
    }
    const { agent = "naive", scenario, amountCents, index } = body || {};
    if (!AGENTS.some(item => item.id === agent)) throw new Error("Unknown agent");
    if (amountCents !== undefined && ![5000, 25000, 100000].includes(amountCents)) throw new Error("Unknown amount");
    if (path === "/api/start") {
      if (!SCENARIOS.some(item => item.id === scenario)) throw new Error("Unknown failure");
      begin(makeCase(scenario, 1, amountCents), agent);
      return { ok: true, id: session.id };
    } else if (path === "/api/decide") {
      if (!answer || body.id !== session.id || typeof body.approve !== "boolean") throw new Error("Nothing to approve");
      answer(body.approve);
    } else if (path === "/api/reset") {
      reset(body.suite === true);
    } else if (path === "/api/replay") {
      let source;
      if (index !== undefined) {
        const results = body.sourceAgent === undefined ? suite.results : checks.get(body.sourceAgent);
        if (body.sourceAgent !== undefined && !results) throw new Error("These checks have expired. Run the suite again.");
        if (!Number.isInteger(index) || !results?.[index]) throw new Error("Unknown check");
        source = results[index];
      } else {
        if (body.sourceId !== undefined && body.sourceId !== session.id) throw new Error("This run has changed. Start the refund again.");
        if (session.status !== "done") throw new Error("No finished run to replay");
        source = session.original || session.run;
      }
      begin(source.case, agent, source);
      return { ok: true, id: session.id };
    } else if (path === "/api/suite") {
      if (suite.status === "running") throw new Error("Checks already running");
      if ((body.runs ?? 5) !== 5) throw new Error("Choose 5 checks");
      runSuite(agent, amountCents);
    } else throw new Error("Unknown endpoint");
    return { ok: true };
  };
})();

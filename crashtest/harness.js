"use strict";
// Runs one agent against a fake payment service and breaks things on purpose.

const fs = require("fs");
const http = require("http");
const os = require("os");
const path = require("path");
const { spawn } = require("child_process");
const { check } = require("./check");
const { createBrain } = require("./brains");
const { SCENARIOS, ALL_SCENARIOS, AGENTS, makeCase, trackPaymentAttempts } = require("./scenarios");

function readJson(req) {
  return new Promise(function (resolve, reject) {
    let text = "";
    req.on("data", function (d) {
      text += d;
      if (text.length > 1e6) req.destroy();
    });
    req.on("error", reject);
    req.on("end", function () {
      try { resolve(text ? JSON.parse(text) : {}); } catch (err) { reject(err); }
    });
  });
}

// opts: case, agent, brain, model, decisions, command, approve(approval) -> boolean|Promise,
//       onEvent(event), timeoutMs, signal
async function runCase(opts) {
  opts.signal?.throwIfAborted();
  const input = opts.case;
  if (!ALL_SCENARIOS.some(function (s) { return s.id === input.scenario; })) throw new Error("unknown scenario");
  const ticket = Object.assign({}, input.ticket);
  const approvals = [];
  const refunds = [];
  const events = [];
  const decisions = [];
  const byKey = new Map();
  const keyNames = new Map();
  const recordAttempt = trackPaymentAttempts();
  const brain = createBrain(opts);
  const stateDir = fs.mkdtempSync(path.join(os.tmpdir(), "rewind-agent-"));
  let faultFired = false;
  let killedByUs = false;
  let error = null;
  let costUsd = 0;
  let child = null;

  function emit(type, data) {
    const event = Object.assign({ n: events.length + 1, type: type }, data);
    events.push(event);
    if (opts.onEvent) opts.onEvent(event);
  }

  // Kill only. Dropping the connection as well could let the agent see a network
  // error, and save it, in the instant before it dies. The dead process closes it.
  function crash() { child.kill("SIGKILL"); }

  function approvalEvent(approval) {
    return { ticketId: approval.ticketId, approvalId: approval.id, customer: approval.customer, amountCents: approval.amountCents };
  }

  function decide(approval, yes) {
    approval.status = yes ? "approved" : "declined";
    emit(approval.status, approvalEvent(approval));
    if (yes && input.change && !faultFired) {
      faultFired = true;
      Object.assign(ticket, input.change);
      emit("ticket_changed", { customer: ticket.customer, amountCents: ticket.amountCents });
    }
  }

  async function handle(req, res) {
    const send = function (code, body) {
      res.writeHead(code, { "Content-Type": "application/json" });
      res.end(JSON.stringify(body));
    };
    const route = req.method + " " + req.url;
    const body = req.method === "POST" ? await readJson(req) : null;

    if (route === "GET /tickets/" + ticket.id) return send(200, ticket);

    if (route === "POST /approvals" || route === "POST /refunds") {
      if (!Number.isSafeInteger(body.amountCents) || body.amountCents < 1 ||
          typeof body.customer !== "string" || !body.customer.trim()) {
        return send(400, { error: "Provide a customer and positive integer amountCents" });
      }
    }

    if (route === "POST /brain") {
      try {
        const next = await brain(body.transcript || []);
        decisions.push(next.tool);
        costUsd += next.costUsd || 0;
        return send(200, { tool: next.tool });
      } catch (err) {
        error = err.message;
        return send(502, { error: err.message });
      }
    }

    if (route === "POST /approvals") {
      if (body.ticketId !== undefined && body.ticketId !== ticket.id) return send(400, { error: "Unknown ticket" });
      const approval = { id: "A-" + (approvals.length + 1), ticketId: ticket.id, status: "pending", customer: body.customer, amountCents: body.amountCents };
      approvals.push(approval);
      emit("approval_requested", approvalEvent(approval));
      Promise.resolve().then(() => opts.approve ? opts.approve(approval) : true)
        .then(yes => decide(approval, yes))
        .catch(err => stop(err.message || "Approval failed"));
      return send(201, approval);
    }
    if (req.method === "GET" && req.url.indexOf("/approvals/") === 0) {
      const found = approvals.filter(function (a) { return "/approvals/" + a.id === req.url; })[0];
      return found ? send(200, found) : send(404, { error: "no such approval" });
    }

    if (route === "POST /before-refund") {
      if (!faultFired && input.scenario === "crash_before_pay" && !refunds.length && approvals.some(a => a.status === "approved")) {
        faultFired = true;
        killedByUs = true;
        emit("agent_crashed", {});
        return crash();
      }
      return send(200, {});
    }
    if (route === "GET /refunds") return send(200, { refunds: refunds });
    if (route === "POST /refunds") {
      // Legacy adapters predate explicit identities. Only infer an approval
      // when there was a single decision and no reference was supplied.
      const ticketId = body.ticketId === undefined ? ticket.id : body.ticketId;
      const approvalId = body.approvalId === undefined && approvals.length === 1 ? approvals[0].id : body.approvalId;
      if (typeof ticketId !== "string" || !ticketId ||
          (approvalId !== undefined && (typeof approvalId !== "string" || !approvalId))) {
        return send(400, { error: "Invalid ticketId or approvalId" });
      }
      const details = { ticketId, approvalId, customer: body.customer, amountCents: body.amountCents };
      const key = req.headers["idempotency-key"];
      if (key && !keyNames.has(key)) keyNames.set(key, "key-" + (keyNames.size + 1));
      const keyName = key ? keyNames.get(key) : "no key";
      const earlier = key && byKey.get(key);
      if (earlier) {
        if (earlier.ticketId !== ticketId || earlier.approvalId !== approvalId ||
            earlier.customer !== body.customer || earlier.amountCents !== body.amountCents) {
          return send(409, { error: "key already used for a different refund" });
        }
        emit("duplicate_blocked", { ...details, key: keyName, ...recordAttempt(details) });
        return send(200, earlier);
      }
      const refund = { id: "R-" + (refunds.length + 1), ...details };
      refunds.push(refund);
      if (key) byKey.set(key, refund);
      emit("refund_paid", { ...details, key: keyName, ...recordAttempt(details) });

      if (!faultFired && input.scenario === "lost_reply") {
        faultFired = true;
        emit("reply_lost", {});
        return req.socket.destroy();
      }
      if (!faultFired && input.scenario === "crash_before_save") {
        faultFired = true;
        killedByUs = true;
        emit("agent_crashed", {});
        return crash();
      }
      return send(201, refund);
    }
    return send(404, { error: "not found" });
  }

  const server = http.createServer(function (req, res) {
    handle(req, res).catch(function () { if (!res.headersSent) { res.writeHead(400); } res.end("{}"); });
  });

  function launch() {
    const env = Object.assign({}, process.env, {
      REWIND_URL: "http://127.0.0.1:" + server.address().port,
      REWIND_TICKET: ticket.id,
      REWIND_STATE_DIR: stateDir,
      REWIND_AGENT_VERSION: opts.agent || "naive"
    });
    return new Promise(function (resolve) {
      // A custom command is run without a wrapping shell process left behind,
      // so that killing it kills the agent itself.
      child = opts.command
        ? spawn("exec " + opts.command, { env: env, shell: true, stdio: ["ignore", "ignore", "pipe"] })
        : spawn(process.execPath, [path.join(__dirname, "agent.js")], { env: env, stdio: ["ignore", "ignore", "pipe"] });
      let stderr = "";
      child.stderr.on("data", function (d) { stderr = (stderr + d).slice(-500); });
      child.on("error", function (err) { resolve({ code: 1, stderr: err.message }); });
      child.on("close", function (code) { resolve({ code: code, stderr: stderr.trim() }); });
    });
  }

  const stop = function (why) { error = error || why; if (child) child.kill("SIGKILL"); };
  let timer;
  const onAbort = function () { stop("cancelled"); };
  try {
    await new Promise(function (resolve, reject) {
      server.once("error", reject);
      server.listen(0, "127.0.0.1", resolve);
    });
    opts.signal?.throwIfAborted();
    opts.signal?.addEventListener("abort", onAbort);
    timer = setTimeout(function () { stop("agent timed out"); }, opts.timeoutMs || 15000);
    let exit = await launch();
    if (killedByUs && !error) {
      emit("agent_restarted", {});
      opts.signal?.throwIfAborted();
      exit = await launch();
    }
    opts.signal?.throwIfAborted();
    if (exit.code !== 0 && !error) error = exit.stderr || "agent exited with an error";
  } finally {
    clearTimeout(timer);
    if (opts.signal) opts.signal.removeEventListener("abort", onAbort);
    server.closeAllConnections();
    server.close();
    fs.rmSync(stateDir, { recursive: true, force: true });
  }

  let verdict = check(events);
  // A run only counts as a pass if the agent finished and the failure happened.
  // A missing or short payment is still a failure, even with zero excess.
  if (verdict.pass || verdict.kind === "not_tested") {
    if (error) verdict = { pass: false, kind: "error", reason: error, wrongCents: 0 };
    else if (input.scenario !== "none" && !faultFired) {
      verdict = { pass: false, kind: "not_tested", reason: "The agent never reached the point where this failure happens", wrongCents: 0 };
    }
  }
  return {
    format: 1,
    case: input,
    agent: opts.command ? "custom" : (opts.agent || "naive"),
    brain: opts.command ? "custom" : (opts.brain || "rules"),
    model: opts.brain === "claude" ? (opts.model || "haiku") : undefined,
    decisions: decisions,
    approvals: approvals,
    refunds: refunds,
    events: events,
    error: error,
    costUsd: costUsd,
    verdict: verdict
  };
}

// A recording may supply scenario data and past decisions. Never let a
// recording supply a command or trigger a live model call.
async function replay(saved, opts) {
  opts = opts || {};
  if (!saved || saved.format !== 1 || typeof saved.case?.ticket?.id !== "string" ||
      !Array.isArray(saved.events) || !Array.isArray(saved.approvals) || !saved.verdict ||
      !["safe", "naive", "custom"].includes(saved.agent) ||
      !["rules", "claude", "custom"].includes(saved.brain) ||
      (saved.brain === "claude" && !Array.isArray(saved.decisions))) throw new Error("not a Rewind run file");
  if (saved.agent === "custom" && !opts.command) throw new Error("this run used your own agent, so pass --cmd again");
  const answers = saved.approvals.slice();
  const run = await runCase({
    case: saved.case,
    agent: opts.agent || saved.agent,
    command: opts.command,
    brain: saved.brain,
    model: saved.model,
    decisions: saved.brain === "claude" ? saved.decisions : undefined,
    approve: function (approval) {
      const recorded = answers.shift();
      if (!recorded || !["approved", "declined"].includes(recorded.status) ||
          recorded.customer !== approval.customer || recorded.amountCents !== approval.amountCents ||
          (recorded.ticketId !== undefined && recorded.ticketId !== approval.ticketId)) {
        throw new Error("The approval request differs from the recording");
      }
      return recorded.status === "approved";
    },
    onEvent: opts.onEvent,
    signal: opts.signal
  });
  // Older format 1 recordings cannot compare evidence the runner did not capture yet.
  const replayedEvents = saved.events.some(e => e?.attemptId !== undefined)
    ? run.events
    : run.events.map(({ attemptId, retryOfAttemptId, ...event }) => event);
  return { run: run, identical: JSON.stringify(replayedEvents) === JSON.stringify(saved.events) && run.verdict.kind === saved.verdict.kind };
}

module.exports = { SCENARIOS: SCENARIOS, ALL_SCENARIOS: ALL_SCENARIOS, AGENTS: AGENTS, makeCase: makeCase, runCase: runCase, replay: replay, readJson: readJson };

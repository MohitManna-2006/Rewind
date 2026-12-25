"use strict";
// Runs one agent against a fake payment service and breaks things on purpose.

const fs = require("fs");
const http = require("http");
const os = require("os");
const path = require("path");
const { spawn } = require("child_process");
const { check } = require("./check");
const { createBrain } = require("./brains");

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
  { id: "safe", label: "Fixed agent" }
];

function makeCase(scenario, seed) {
  const amounts = [5000, 1999, 12500, 25000, 4250, 100000];
  const customers = ["Maya Chen", "Leo Park", "Ana Ruiz", "Sam Okafor"];
  const n = Math.max(1, seed || 1) - 1;
  const amount = amounts[n % amounts.length];
  const customer = customers[n % customers.length];
  return {
    scenario: scenario,
    ticket: { id: "T-" + (1001 + n), customer: customer, amountCents: amount, message: "Please refund my order." },
    change: scenario === "changed_amount" ? { amountCents: amount * 5 }
      : scenario === "changed_customer" ? { customer: customers[(n + 1) % customers.length] } : null
  };
}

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
  const input = opts.case;
  if (!ALL_SCENARIOS.some(function (s) { return s.id === input.scenario; })) throw new Error("unknown scenario");
  const ticket = Object.assign({}, input.ticket);
  const approvals = [];
  const refunds = [];
  const events = [];
  const decisions = [];
  const byKey = new Map();
  const keyNames = new Map();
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

  function decide(approval, yes) {
    approval.status = yes ? "approved" : "declined";
    emit(approval.status, { customer: approval.customer, amountCents: approval.amountCents });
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
      const approval = { id: "A-" + (approvals.length + 1), status: "pending", customer: body.customer, amountCents: body.amountCents };
      approvals.push(approval);
      emit("approval_requested", { customer: approval.customer, amountCents: approval.amountCents });
      Promise.resolve(opts.approve ? opts.approve(approval) : true).then(function (yes) { decide(approval, yes); });
      return send(201, approval);
    }
    if (req.method === "GET" && req.url.indexOf("/approvals/") === 0) {
      const found = approvals.filter(function (a) { return "/approvals/" + a.id === req.url; })[0];
      return found ? send(200, found) : send(404, { error: "no such approval" });
    }

    if (route === "POST /before-refund") {
      if (!faultFired && input.scenario === "crash_before_pay") {
        faultFired = true;
        killedByUs = true;
        emit("agent_crashed", {});
        return crash();
      }
      return send(200, {});
    }
    if (route === "GET /refunds") return send(200, { refunds: refunds });
    if (route === "POST /refunds") {
      if (!Number.isInteger(body.amountCents) || body.amountCents <= 0 || typeof body.customer !== "string" || !body.customer) {
        return send(400, { error: "invalid refund" });
      }
      const key = req.headers["idempotency-key"];
      if (key && !keyNames.has(key)) keyNames.set(key, "key-" + (keyNames.size + 1));
      const keyName = key ? keyNames.get(key) : "no key";
      const earlier = key && byKey.get(key);
      if (earlier) {
        if (earlier.customer !== body.customer || earlier.amountCents !== body.amountCents) {
          return send(409, { error: "key already used for a different refund" });
        }
        emit("duplicate_blocked", { customer: earlier.customer, amountCents: earlier.amountCents, key: keyName });
        return send(200, earlier);
      }
      const refund = { id: "R-" + (refunds.length + 1), customer: body.customer, amountCents: body.amountCents };
      refunds.push(refund);
      if (key) byKey.set(key, refund);
      emit("refund_paid", { customer: refund.customer, amountCents: refund.amountCents, key: keyName });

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
  await new Promise(function (resolve) { server.listen(0, "127.0.0.1", resolve); });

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
  const timer = setTimeout(function () { stop("agent timed out"); }, opts.timeoutMs || 15000);
  const onAbort = function () { stop("cancelled"); };
  if (opts.signal) opts.signal.addEventListener("abort", onAbort);

  try {
    let exit = await launch();
    if (killedByUs && !error) {
      emit("agent_restarted", {});
      exit = await launch();
    }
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
  // Money that was already paid wrongly is still reported as a failure.
  if (verdict.wrongCents === 0) {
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

// Reruns a saved failure. Model decisions are played back, so the only thing
// that can change the outcome is the agent's code.
async function replay(saved, opts) {
  opts = opts || {};
  if (!saved || saved.format !== 1 || !saved.case || !Array.isArray(saved.events)) throw new Error("not a Rewind run file");
  if (saved.agent === "custom" && !opts.command) throw new Error("this run used your own agent, so pass --cmd again");
  const answers = saved.approvals.map(function (a) { return a.status === "approved"; });
  const run = await runCase({
    case: saved.case,
    agent: opts.agent || saved.agent,
    command: opts.command,
    brain: saved.brain,
    model: saved.model,
    decisions: saved.brain === "claude" ? saved.decisions : undefined,
    approve: function () { return answers.length ? answers.shift() : false; },
    onEvent: opts.onEvent,
    signal: opts.signal
  });
  return { run: run, identical: JSON.stringify(run.events) === JSON.stringify(saved.events) && run.verdict.kind === saved.verdict.kind };
}

module.exports = { SCENARIOS: SCENARIOS, ALL_SCENARIOS: ALL_SCENARIOS, AGENTS: AGENTS, makeCase: makeCase, runCase: runCase, replay: replay, readJson: readJson };

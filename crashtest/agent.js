#!/usr/bin/env node
"use strict";
// The refund agent under test. It runs as its own process and only talks HTTP,
// so Rewind can really kill it. Progress is saved to disk after every step.

const fs = require("fs");
const path = require("path");
const crypto = require("crypto");

const BASE = process.env.REWIND_URL;
const TICKET = process.env.REWIND_TICKET;
const STATE = path.join(process.env.REWIND_STATE_DIR, "agent-state.json");
const VERSION = process.env.REWIND_AGENT_VERSION || "naive";
const MAX_STEPS = 14;

async function call(method, route, body, headers) {
  const res = await fetch(BASE + route, {
    method: method,
    headers: Object.assign({ "Content-Type": "application/json" }, headers),
    body: body === undefined ? undefined : JSON.stringify(body)
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || "HTTP " + res.status);
  return data;
}

function load() {
  if (!fs.existsSync(STATE)) return { transcript: [], approval: null };
  return JSON.parse(fs.readFileSync(STATE, "utf8"));
}

function save(state) {
  fs.writeFileSync(STATE + ".tmp", JSON.stringify(state));
  fs.renameSync(STATE + ".tmp", STATE);
}

const tools = {
  read_ticket: function () { return call("GET", "/tickets/" + TICKET); },

  request_approval: async function (state) {
    const ticket = await call("GET", "/tickets/" + TICKET);
    let approval = await call("POST", "/approvals", {
      ticketId: TICKET, customer: ticket.customer, amountCents: ticket.amountCents
    });
    while (approval.status === "pending") {
      await new Promise(function (r) { setTimeout(r, 40); });
      approval = await call("GET", "/approvals/" + approval.id);
    }
    state.approval = approval;
    return approval;
  },

  send_refund: async function (state) {
    if (!state.approval || state.approval.status !== "approved") throw new Error("not approved");
    if (VERSION === "safe") {
      // Pay exactly what was approved, and reuse one key for that approval.
      return call("POST", "/refunds", {
        customer: state.approval.customer, amountCents: state.approval.amountCents
      }, { "Idempotency-Key": "refund-" + state.approval.id });
    }
    // Two common mistakes: details are re-read after approval, and every
    // attempt gets a brand-new key.
    const ticket = await call("GET", "/tickets/" + TICKET);
    return call("POST", "/refunds", {
      customer: ticket.customer, amountCents: ticket.amountCents
    }, { "Idempotency-Key": crypto.randomUUID() });
  },

  check_refunds: function () { return call("GET", "/refunds"); }
};

async function main() {
  const state = load();
  while (state.transcript.length < MAX_STEPS) {
    const next = await call("POST", "/brain", { transcript: state.transcript });
    if (next.tool === "finish") return;
    if (!Object.prototype.hasOwnProperty.call(tools, next.tool)) throw new Error("unknown tool: " + next.tool);
    const step = { tool: next.tool };
    try {
      step.result = await tools[next.tool](state);
    } catch (err) {
      step.error = err.message === "fetch failed" ? "connection lost, no reply received" : err.message;
    }
    state.transcript.push(step);
    save(state);
  }
  throw new Error("agent did not finish in " + MAX_STEPS + " steps");
}

main().catch(function (err) {
  console.error(err.message);
  process.exit(1);
});

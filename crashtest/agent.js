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
const runRefundAgent = require("./refund");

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

runRefundAgent({
  call,
  load,
  save,
  uuid: crypto.randomUUID,
  version: VERSION,
  ticketId: TICKET
}).catch(function (err) {
  console.error(err.message);
  process.exit(1);
});

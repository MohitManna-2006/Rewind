#!/usr/bin/env node
"use strict";

const fs = require("fs");
const path = require("path");
const vm = require("vm");

const html = fs.readFileSync(path.join(__dirname, "index.html"), "utf8");
const start = html.indexOf("/* REWIND_ENGINE_START */");
const end = html.indexOf("/* REWIND_ENGINE_END */");
const sandbox = { console, AbortController, setTimeout, clearTimeout, Promise };
vm.createContext(sandbox);
vm.runInContext(html.slice(start, end) + "\nthis.RewindEngine = RewindEngine;", sandbox);
const engine = sandbox.RewindEngine;

let failures = 0;
function assert(condition, message) {
  if (!condition) {
    failures += 1;
    console.error("FAIL:", message);
  }
}

const run = engine.runCase("creditFirst", 25000, "interrupt_between");
const evidence = engine.evidenceRecord(run, engine.runCase("atomic", 25000, "interrupt_between"));
const valid = {
  cause: "The seller was credited and the receipt was missing.",
  effect: "The retry treated the same order as unpaid.",
  nextCheck: "Replay the same crash after both saves happen together.",
  evidenceIds: [evidence.jumpEventId]
};

async function main() {
  const disabled = engine.createExplainClient(async function () { return valid; });
  const disabledResult = await disabled.explain(evidence);
  assert(disabledResult.reason === "disabled", "unconfigured client stays disabled");

  const okClient = engine.createExplainClient(async function () { return valid; });
  okClient.configure({ endpoint: "http://127.0.0.1:9/explain" });
  const ok = await okClient.explain(evidence, { timeoutMs: 500 });
  assert(ok.ok && ok.source === "ai", "valid mocked response is accepted");

  const badClient = engine.createExplainClient(async function () { return { cause: "nope" }; });
  badClient.configure({ endpoint: "mock" });
  const bad = await badClient.explain(evidence, { timeoutMs: 500 });
  assert(!bad.ok && bad.reason === "malformed", "malformed output is rejected");

  const unknownClient = engine.createExplainClient(async function () {
    return Object.assign({}, valid, { evidenceIds: ["e999"] });
  });
  unknownClient.configure({ endpoint: "mock" });
  const unknown = await unknownClient.explain(evidence, { timeoutMs: 500 });
  assert(!unknown.ok && unknown.reason === "unknown-evidence", "unknown evidence ids are rejected");

  const slowClient = engine.createExplainClient(function () {
    return new Promise(function (resolve) { setTimeout(function () { resolve(valid); }, 80); });
  });
  slowClient.configure({ endpoint: "mock" });
  const timed = await slowClient.explain(evidence, { timeoutMs: 20 });
  assert(!timed.ok && timed.reason === "timeout", "timeout falls back");

  let current = true;
  const lateClient = engine.createExplainClient(function () {
    return new Promise(function (resolve) { setTimeout(function () { resolve(valid); }, 40); });
  });
  lateClient.configure({ endpoint: "mock" });
  const latePromise = lateClient.explain(evidence, {
    timeoutMs: 400,
    isCurrent: function () { return current; }
  });
  current = false;
  const late = await latePromise;
  assert(!late.ok && late.reason === "stale", "late response after switching runs is ignored");

  if (failures) {
    console.error(failures + " AI adapter assertion(s) failed");
    process.exit(1);
  }
  console.log("AI adapter contract: disabled, valid, malformed, unknown evidence, timeout, and stale responses checked.");
  console.log("No live model was called.");
}

main().catch(function (err) {
  console.error(err);
  process.exit(1);
});

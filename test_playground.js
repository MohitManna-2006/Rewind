#!/usr/bin/env node
"use strict";
// Test the static deployment using real worker threads. Adapt only the Web Worker
// API, then compare the worker's full events and decisions to the Node runner.
const assert = require("node:assert/strict");
const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { setTimeout: delay } = require("node:timers/promises");
const { isMainThread, parentPort, Worker } = require("node:worker_threads");

function evaluate(context, filename) {
  const source = fs.readFileSync(path.join(__dirname, filename), "utf8");
  vm.runInContext(source, context, { filename });
}

if (!isMainThread) {
  const context = vm.createContext({ setTimeout, crypto: crypto.webcrypto,
    postMessage: value => parentPort.postMessage(value),
    importScripts(...urls) {
      for (const url of urls) {
        if (url === "./refund.js") evaluate(context, "crashtest/refund.js");
        else if (url === "./rules.js") evaluate(context, "crashtest/rules.js");
        else throw Error("Unexpected import " + url);
      }
    }
  });
  context.self = context;
  evaluate(context, "playground/worker.js");
  parentPort.on("message", data => context.onmessage({ data }));
} else {
  main().catch(error => { console.error(error); process.exitCode = 1; });
}

async function main() {
  const { runCase, makeCase, SCENARIOS } = require("./crashtest/harness");
  let started = 0, stopped = 0;
  class WebWorker {
    constructor(url) {
      assert.equal(url, "./playground/worker.js");
      this.worker = new Worker(__filename);
      started++;
      this.worker.on("message", data => this.onmessage({ data }));
      this.worker.on("error", err => { console.error(err); this.onerror(err); });
    }
    postMessage(data) { this.worker.postMessage(data); }
    terminate() { stopped++; this.worker.terminate(); }
  }
  const context = vm.createContext({ structuredClone, Worker: WebWorker, AbortController, setTimeout, clearTimeout });
  context.window = context;
  for (const script of ["crashtest/check.js", "crashtest/scenarios.js", "playground/offline.js"]) evaluate(context, script);
  const api = context.browserRewind;
  async function waitFor(condition) {
    const until = Date.now() + 15_000;
    while (Date.now() < until) {
      const state = await api("/api/state");
      if (state.session.status === "failed") throw Error(state.session.error);
      if (state.suite.status === "failed") throw Error(state.suite.error);
      if (condition(state)) return state;
      await delay(10);
    }
    throw Error("Timed out waiting for " + condition);
  }
  const pending = () => waitFor(s => s.session.pending);
  const done = () => waitFor(s => s.session.status === "done");
  const crash = { scenario: "crash_before_save", amountCents: 25000, agent: "naive" };

  try {
    const startRun = await api("/api/start", crash);
    const { session: initial } = await pending();
    assert.equal(startRun.id, initial.id);
    assert.equal(initial.pending.amountCents, 25000);
    assert.equal(initial.events.length, 1);
    assert.equal(initial.events[0].type, "approval_requested");
    await assert.rejects(api("/api/decide", { id: initial.id + 1, approve: true }), /Nothing to approve/);
    await api("/api/decide", { id: initial.id, approve: true });
    const { session: broken } = await done();
    assert.equal(broken.run.verdict.kind, "paid_twice");
    assert.equal(started, 2, "a new worker started after the crash");
    assert.equal(stopped, 2, "the crashed and completed workers were both terminated");
    const newRun = await api("/api/replay", { agent: "safe", sourceId: startRun.id });
    const { session: fixed } = await done();
    assert.equal(newRun.id, fixed.id);
    assert.notEqual(newRun.id, startRun.id);
    await assert.rejects(api("/api/replay", { agent: "safe", sourceId: startRun.id }), /run has changed/);
    assert.equal((await api("/api/state")).session.id, newRun.id);
    assert.equal(fixed.run.verdict.kind, "correct");
    assert.equal(fixed.run.refunds[0].amountCents, 25000);
    assert.equal(fixed.run.events.at(-1).type, "duplicate_blocked");
    await api("/api/replay", { agent: "naive" });
    assert.equal((await done()).session.identical, true);

    await api("/api/start", { scenario: "none" });
    await api("/api/decide", { id: (await pending()).session.id, approve: false });
    assert.equal((await done()).session.run.verdict.kind, "declined");
    await api("/api/start", crash);
    const stale = (await pending()).session.id;
    await api("/api/reset", {});
    await assert.rejects(api("/api/decide", { id: stale, approve: true }), /Nothing to approve/);

    for (const agent of ["naive", "safe"]) {
      await api("/api/suite", { agent, runs: 5, amountCents: 100000 });
      const { suite } = await waitFor(s => s.suite.status === "done");
      assert.equal(suite.done, 5);
      assert.equal(suite.summary.total.failed, agent === "safe" ? 0 : 4);
      for (const [index, scenario] of SCENARIOS.entries()) {
        const fromNode = await runCase({ case: makeCase(scenario.id, 1, 100000), agent });
        assert.deepEqual(suite.results[index], JSON.parse(JSON.stringify(fromNode)), agent + " " + scenario.id);
      }
      if (agent === "naive") {
        await api("/api/replay", { index: 3, agent: "safe" });
        const { session: replay } = await done();
        assert.equal(replay.original.verdict.kind, "wrong_amount");
        assert.equal(replay.run.verdict.kind, "correct");
      }
    }
    await api("/api/replay", { index: 3, agent: "safe", sourceAgent: "naive" });
    const cached = await done();
    assert.equal(cached.session.original.agent, "naive");
    assert.equal(cached.session.original.verdict.kind, "wrong_amount");
    assert.equal(cached.session.run.verdict.kind, "correct");
    await api("/api/suite", { agent: "naive" });
    await api("/api/reset", { suite: true });
    await assert.rejects(api("/api/replay", { index: 3, agent: "safe", sourceAgent: "naive" }), /expired/);
    assert.equal((await api("/api/state")).suite.status, "idle");
    assert.equal(started, stopped, "no worker left behind");
    console.log("Static playground passed. Real worker restarts, replay, reset and approval checked. All ten results matched Node.");
  } finally {
    await api("/api/reset", { suite: true });
  }
}

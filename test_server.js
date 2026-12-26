#!/usr/bin/env node
"use strict";

const assert = require("node:assert/strict");
const { once } = require("node:events");
const http = require("node:http");
const { setTimeout: delay } = require("node:timers/promises");
const { createServer } = require("./crashtest/server");

function browser(port, host = "127.0.0.1:" + port) {
  let cookie = "";
  async function request(path, body, options = {}) {
    const headers = { Host: host, Cookie: cookie, "Content-Type": "application/json", ...options.headers };
    return new Promise((resolve, reject) => {
      const req = http.request({ host: "127.0.0.1", port, method: body === undefined ? "GET" : "POST", path, headers }, res => {
        const token = res.headers["set-cookie"]?.[0];
        if (token) cookie = token.split(";")[0];
        let result = "";
        res.setEncoding("utf8");
        res.on("data", part => { result += part; });
        res.on("end", () => {
          const data = res.headers["content-type"] === "application/json" ? JSON.parse(result) : result;
          resolve({ status: res.statusCode, headers: res.headers, data });
        });
      });
      req.on("error", reject);
      req.end(body === undefined ? undefined : JSON.stringify(body));
    });
  }
  async function state() {
    const result = await request("/api/state");
    assert.equal(result.status, 200);
    return result.data;
  }
  async function until(test) {
    const limit = Date.now() + 15_000;
    while (Date.now() < limit) {
      const snapshot = await state();
      if (test(snapshot)) return snapshot;
      await delay(25);
    }
    throw Error("Timed out waiting for " + test);
  }
  async function post(path, body, code = 200) {
    const result = await request("/api/" + path, body);
    assert.equal(result.status, code, path + " returned " + JSON.stringify(result.data));
    return result.data;
  }
  return { request, state, until, post };
}

async function exercise(server) {
  const port = server.address().port;
  const a = browser(port), b = browser(port);
  const publicPage = browser(port, "demo.example");
  const homepage = await publicPage.request("/");
  assert.equal(homepage.status, 200);
  assert.match(homepage.data, /Agent playground/i);
  assert.match(homepage.headers["content-security-policy"], /script-src 'self'$/);
  assert.match(homepage.headers["set-cookie"][0], /^__Host-rewind=.+; Path=\/; HttpOnly; SameSite=Strict; Secure/);
  const supported = ["/legacy", "/healthz", "/classic/?mode=market", "/classic/retail-fixture.js",
    "/classic/marketplace.js", "/retail-fixture.js", "/marketplace.js"];
  for (const url of supported) assert.equal((await a.request(url)).status, 200, url);
  const engine = await a.request("/playground/rewind-engine.js");
  assert.match(engine.data, /root\.RewindEngine =/);
  assert.doesNotMatch(engine.data, /RewindGuide/);
  for (const url of ["/.git/config", "/crashtest/harness.js", "/playground/../test_ai.js", "/playground/unknown.zip"]) {
    assert.equal((await a.request(url)).status, 404, url);
  }

  assert.equal((await browser(port, "unexpected.example").request("/")).status, 403);
  const hosted = await publicPage.request("/api/state");
  assert.equal(hosted.headers["set-cookie"], undefined);
  const payload = { scenario: "none" };
  const start = headers => publicPage.request("/api/start", payload, { headers });
  assert.equal((await start({})).status, 403);
  assert.equal((await start({ Origin: "https://other.example" })).status, 403);
  assert.equal((await start({ Origin: "https://demo.example" })).status, 200);
  assert.equal((await publicPage.request("/api/reset", {}, { headers: { Origin: "https://demo.example" } })).status, 200);
  assert.equal((await publicPage.state()).session.status, "idle");

  await a.post("start", { scenario: "none", command: "arbitrary" }, 400);
  await a.post("start", { scenario: "none", brain: "claude" }, 400);
  await a.post("start", { scenario: "none", agent: "custom" }, 400);
  await a.post("start", { scenario: "none", amountCents: -5 }, 400);
  await a.post("start", { scenario: "x".repeat(8192) }, 400);
  await a.post("suite", { runs: 5000 }, 400);
  await a.post("decide", { approve: "true" }, 400);

  // Distinct browsers can run the same ticket ID at different amounts.
  const startRun = await a.post("start", { scenario: "crash_before_save", amountCents: 25000 });
  const first = await a.until(s => s.session.pending);
  assert.equal(startRun.id, first.session.id);
  assert.equal(first.session.pending.amountCents, 25000);
  assert.equal((await b.state()).session.status, "idle");
  await b.post("decide", { id: first.session.id, approve: true }, 409);
  await b.post("start", { scenario: "none", amountCents: 100000 });
  const second = await b.until(s => s.session.pending);
  assert.equal(second.session.pending.amountCents, 100000);
  await b.post("decide", { id: second.session.id, approve: false });
  const declined = await b.until(s => s.session.status === "done");
  assert.equal(declined.session.run.verdict.kind, "declined");
  assert.equal((await a.state()).session.pending.amountCents, 25000);
  await a.post("decide", { id: first.session.id, approve: true });
  const done = await a.until(s => s.session.status === "done");
  assert.equal(done.session.run.verdict.kind, "paid_twice");
  assert.equal(done.session.run.refunds.length, 2);
  const newRun = await a.post("replay", { agent: "safe", sourceId: startRun.id });
  const replay = await a.until(s => s.session.status === "done");
  assert.equal(newRun.id, replay.session.id);
  assert.notEqual(startRun.id, newRun.id);
  await a.post("replay", { agent: "safe", sourceId: startRun.id }, 409);
  assert.equal((await a.state()).session.id, newRun.id);
  assert.equal(replay.session.run.verdict.kind, "correct");
  assert.equal(replay.session.run.refunds[0].amountCents, 25000);

  await a.post("suite", { agent: "naive", amountCents: 100000 });
  await a.post("suite", { agent: "safe" }, 409);
  const { suite } = await a.until(s => s.suite.status === "done");
  assert.equal(suite.summary.total.failed, 4);
  assert.equal(suite.results.length, 5);
  assert.ok(suite.results.every(r => r.case.ticket.amountCents === 100000));
  const change = suite.results.findIndex(r => r.case.scenario === "changed_amount");
  assert.equal(suite.results[change].case.change.amountCents, 500000);
  assert.equal((await b.state()).suite.status, "idle");
  assert.equal((await b.request("/report")).status, 404);
  const report = await a.request("/report");
  assert.equal(report.status, 200);
  assert.match(report.data, /Rewind/);
  await b.post("replay", { index: change }, 400);
  await a.post("replay", { agent: "safe", index: change });
  const fixed = await a.until(s => s.session.status === "done");
  assert.equal(fixed.session.run.verdict.kind, "correct");
  assert.equal(fixed.session.original.verdict.kind, "wrong_amount");
  assert.equal(fixed.session.run.case.scenario, "changed_amount");

  await a.post("suite", { agent: "safe", runs: 5, amountCents: 25000 });
  await a.until(s => s.suite.status === "done");
  await b.post("replay", { agent: "safe", index: change, sourceAgent: "naive" }, 409);
  await a.post("replay", { agent: "safe", index: change, sourceAgent: "naive" });
  const fromFirst = await a.until(s => s.session.status === "done");
  assert.equal(fromFirst.session.original.agent, "naive");
  assert.equal(fromFirst.session.original.case.ticket.amountCents, 100000);
  assert.equal(fromFirst.session.run.verdict.kind, "correct");

  await a.post("reset", {});
  assert.equal((await a.state()).suite.status, "done");
  await a.post("suite", { agent: "safe", runs: 100 });
  await a.post("reset", { suite: true });
  await a.post("replay", { agent: "safe", index: change, sourceAgent: "naive" }, 409);
  await a.post("suite", { agent: "safe", runs: 100 }, 429);
  const after = await a.state();
  assert.equal(after.session.status, "idle");
  assert.equal(after.suite.status, "idle");
  assert.equal((await a.request("/report")).status, 404);
  console.log("Playground server passed. Checked isolation, host and input limits, approvals, replay, reports, reset and quotas.");
}

async function main() {
  const server = createServer(new Set(["demo.example"]));
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  try { await exercise(server); }
  finally {
    server.close();
    server.closeAllConnections();
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });

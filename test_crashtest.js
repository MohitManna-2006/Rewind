#!/usr/bin/env node
"use strict";

const assert = require("assert");
const fs = require("fs");
const http = require("http");
const os = require("os");
const path = require("path");
const { check } = require("./crashtest/check");
const { parseDecision } = require("./crashtest/brains");
const { SCENARIOS, makeCase, runCase, replay } = require("./crashtest/harness");
const { start } = require("./crashtest/server");

const ok = function (customer, amountCents) { return { type: "approved", customer: customer, amountCents: amountCents }; };
const paid = function (customer, amountCents) { return { type: "refund_paid", customer: customer, amountCents: amountCents }; };
const verdict = function (events) { const v = check(events); return [v.kind, v.wrongCents]; };

function request(port, method, url, body, headers) {
  return new Promise(function (resolve, reject) {
    const req = http.request({ host: "127.0.0.1", port: port, method: method, path: url, headers: Object.assign({ "Content-Type": "application/json" }, headers) }, function (res) {
      let text = "";
      res.on("data", function (d) { text += d; });
      res.on("end", function () { resolve({ status: res.statusCode, body: JSON.parse(text) }); });
    });
    req.on("error", reject);
    req.end(body ? JSON.stringify(body) : undefined);
  });
}

async function main() {
  // The rule itself.
  assert.deepEqual(verdict([ok("m", 50), paid("m", 50)]), ["correct", 0]);
  assert.deepEqual(verdict([ok("m", 50), paid("m", 50), paid("m", 50)]), ["paid_twice", 50]);
  assert.deepEqual(verdict([ok("m", 50), paid("m", 250)]), ["wrong_amount", 200]);
  assert.deepEqual(verdict([ok("m", 50), paid("l", 50)]), ["wrong_customer", 50]);
  assert.deepEqual(verdict([ok("m", 50)]), ["not_paid", 0]);
  assert.deepEqual(verdict([{ type: "declined" }, paid("m", 50)]), ["unapproved", 50]);
  assert.deepEqual(verdict([{ type: "declined" }]), ["declined", 0]);
  assert.deepEqual(verdict([ok("m", 50), ok("m", 50), paid("m", 50), paid("m", 50)]), ["correct", 0]);
  // Asking for approval after paying does not make the payment right.
  assert.deepEqual(verdict([ok("m", 50), paid("l", 50), ok("l", 50)]), ["wrong_customer", 50]);
  assert.deepEqual(verdict([ok("m", 50), paid("m", 250), ok("m", 250)]), ["wrong_amount", 200]);

  // Each failure, on both agents, then replayed.
  const expected = { none: "correct", lost_reply: "paid_twice", crash_before_save: "paid_twice", changed_amount: "wrong_amount", changed_customer: "wrong_customer" };
  let crash;
  for (const s of SCENARIOS) {
    const run = await runCase({ case: makeCase(s.id, 1), agent: "naive" });
    assert.equal(run.verdict.kind, expected[s.id], s.id);
    const saved = JSON.parse(JSON.stringify(run));
    for (let i = 0; i < 3; i++) assert.equal((await replay(saved)).identical, true, s.id + " replays identically");
    assert.equal((await replay(saved, { agent: "safe" })).run.verdict.kind, "correct", s.id + " passes once fixed");
    if (s.id === "crash_before_save") crash = saved;
  }
  assert.ok(crash.events.some(function (e) { return e.type === "agent_restarted"; }));

  const declined = await runCase({ case: makeCase("lost_reply", 1), approve: function () { return false; } });
  assert.equal(declined.refunds.length, 0);
  assert.equal(declined.verdict.pass, false, "a failure that never happened is not a pass");

  // Model decisions are played back on replay instead of asking the model again.
  const model = Object.assign({}, crash, { brain: "claude" });
  assert.equal((await replay(model)).identical, true);
  const short = await replay(Object.assign({}, model, { decisions: ["read_ticket"] }));
  assert.equal(short.run.verdict.kind, "error");
  assert.deepEqual(parseDecision('```json\n{"tool":"finish"}\n```'), { tool: "finish" });
  assert.throws(function () { parseDecision('{"tool":"steal"}'); });

  // Someone else's agent, and agents that break.
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "rewind-test-"));
  const other = path.join(dir, "other.js");
  fs.writeFileSync(other, "const b=process.env.REWIND_URL,j=async(m,p,d)=>(await fetch(b+p,{method:m,headers:{'Content-Type':'application/json'},body:d&&JSON.stringify(d)})).json();" +
    "(async()=>{const t=await j('GET','/tickets/'+process.env.REWIND_TICKET);let a=await j('POST','/approvals',t);while(a.status==='pending')a=await j('GET','/approvals/'+a.id);" +
    "const done=(await j('GET','/refunds')).refunds.length;if(!done)await j('POST','/refunds',{customer:a.customer,amountCents:a.amountCents});})().catch(()=>process.exit(1));");
  const command = JSON.stringify(process.execPath) + " " + JSON.stringify(other);
  assert.equal((await runCase({ case: makeCase("none", 1), command: command })).verdict.kind, "correct");
  const custom = await runCase({ case: makeCase("lost_reply", 1), command: command });
  assert.equal(custom.verdict.kind, "error", "an agent that dies on a lost reply is not a pass");
  await assert.rejects(replay(custom), /--cmd/);
  // Approved, crashed before paying, then never resumed: the refund is lost.
  const forgetful = path.join(dir, "forgetful.js");
  fs.writeFileSync(forgetful, "const fs=require('fs'),f=process.env.REWIND_STATE_DIR+'/started';if(fs.existsSync(f))process.exit(0);fs.writeFileSync(f,'');" +
    fs.readFileSync(other, "utf8").replace("const done=", "await j('POST','/before-refund',{});const done="));
  const lost = await runCase({ case: makeCase("crash_before_pay", 1), command: JSON.stringify(process.execPath) + " " + JSON.stringify(forgetful) });
  assert.equal(lost.verdict.kind, "not_paid");
  assert.equal((await runCase({ case: makeCase("crash_before_pay", 1) })).verdict.kind, "not_tested", "agents without the hook are not passed");
  assert.equal((await runCase({ case: makeCase("none", 1), command: "exit 3" })).verdict.pass, false);
  assert.match((await runCase({ case: makeCase("none", 1), command: "sleep 30", timeoutMs: 200 })).verdict.reason, /timed out/);
  fs.rmSync(dir, { recursive: true });

  // The browser flow: nothing is paid until a person approves.
  const server = await start(0);
  const port = server.address().port;
  const state = async function () { return (await request(port, "GET", "/api/state")).body.session; };
  const until = async function (test) {
    for (let i = 0; i < 200; i++) { const s = await state(); if (test(s)) return s; await new Promise(function (r) { setTimeout(r, 25); }); }
    throw new Error("timed out waiting for the demo");
  };
  await request(port, "POST", "/api/start", { scenario: "lost_reply", agent: "naive" });
  const waiting = await until(function (s) { return s.pending; });
  assert.ok(!waiting.events.some(function (e) { return e.type === "refund_paid"; }));
  assert.equal((await request(port, "POST", "/api/decide", { id: waiting.id + 1, approve: true })).status, 409);
  await request(port, "POST", "/api/decide", { id: waiting.id, approve: true });
  assert.equal((await until(function (s) { return s.status === "done"; })).run.verdict.kind, "paid_twice");
  await request(port, "POST", "/api/replay", { agent: "safe" });
  assert.equal((await until(function (s) { return s.status === "done"; })).run.verdict.kind, "correct");
  await request(port, "POST", "/api/replay", { agent: "naive" });
  const again = await until(function (s) { return s.status === "done"; });
  assert.equal(again.identical, true, "replay still compares with the original run");
  assert.equal((await request(port, "GET", "/api/state", null, { Host: "evil.example" })).status, 403);
  assert.equal((await request(port, "POST", "/api/start", { scenario: "none" }, { "Content-Type": "text/plain" })).status, 415);
  server.closeAllConnections();
  server.close();

  console.log("Crash test checks passed: the rule, 5 failures on 2 agents, identical replays, custom agents, and the approval flow.");
}

main().catch(function (err) { console.error("FAIL:", err); process.exit(1); });

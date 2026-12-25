#!/usr/bin/env node
"use strict";

const { spawn } = require("child_process");
const http = require("http");
const fs = require("fs");
const path = require("path");

const CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";
const PORT = 9333;
const APP = "http://127.0.0.1:5173/?intro=0";
const PROFILE = "/tmp/rewind-chrome-regression";

let failures = 0;
function assert(condition, message) {
  if (!condition) {
    failures += 1;
    console.error("FAIL:", message);
  } else {
    console.log("PASS:", message);
  }
}

function getJson(url) {
  return new Promise(function (resolve, reject) {
    http.get(url, function (res) {
      let data = "";
      res.on("data", function (chunk) { data += chunk; });
      res.on("end", function () {
        try { resolve(JSON.parse(data)); } catch (err) { reject(err); }
      });
    }).on("error", reject);
  });
}

function wait(ms) { return new Promise(function (resolve) { setTimeout(resolve, ms); }); }

async function connect(wsUrl) {
  const ws = new WebSocket(wsUrl);
  await new Promise(function (resolve, reject) {
    ws.addEventListener("open", resolve);
    ws.addEventListener("error", reject);
  });
  let nextId = 0;
  const pending = new Map();
  ws.addEventListener("message", function (event) {
    const msg = JSON.parse(event.data);
    if (msg.id && pending.has(msg.id)) {
      const item = pending.get(msg.id);
      pending.delete(msg.id);
      if (msg.error) item.reject(new Error(msg.error.message));
      else item.resolve(msg.result);
    }
  });
  function send(method, params) {
    const id = ++nextId;
    ws.send(JSON.stringify({ id: id, method: method, params: params || {} }));
    return new Promise(function (resolve, reject) { pending.set(id, { resolve: resolve, reject: reject }); });
  }
  return { ws: ws, send: send };
}

async function evaluate(client, expression) {
  const result = await client.send("Runtime.evaluate", { expression: expression, returnByValue: true, awaitPromise: true });
  if (result.exceptionDetails) throw new Error(result.exceptionDetails.text || "evaluate failed");
  return result.result.value;
}

async function waitFor(client, expression, timeoutMs) {
  const start = Date.now();
  while (Date.now() - start < timeoutMs) {
    const value = await evaluate(client, expression);
    if (value) return value;
    await wait(80);
  }
  throw new Error("Timed out waiting for " + expression);
}

async function clickText(client, text) {
  const found = await evaluate(client, `(() => {
    const nodes = Array.from(document.querySelectorAll("button, [role='radio']"));
    const match = nodes.find(function (node) {
      const label = (node.getAttribute("aria-label") || node.textContent || "").replace(/\\s+/g, " ").trim();
      return label === ${JSON.stringify(text)} || label.indexOf(${JSON.stringify(text)}) >= 0;
    });
    if (!match || match.disabled || match.closest("dialog:not([open])") || match.hidden) return false;
    match.click();
    return true;
  })()`);
  if (!found) throw new Error("Could not click " + text);
}

async function text(client, selector) {
  return evaluate(client, `document.querySelector(${JSON.stringify(selector)}).textContent.trim()`);
}

async function reachResult(client) {
  await evaluate(client, `(() => {
    const skip = document.getElementById("btn-skip");
    if (skip && !skip.hidden) skip.click();
    const end = document.getElementById("tl-track");
    if (end) {
      end.dispatchEvent(new KeyboardEvent("keydown", { key: "End", bubbles: true }));
    }
  })()`);
  await wait(60);
}

async function openMissedOrDuplicate(client, handlerLabel, amountLabel) {
  await clickText(client, "Restart");
  await waitFor(client, `window.RewindApp && window.RewindApp.snapshot().mode === "summary"`, 8000);
  if (amountLabel !== "$50") {
    await clickText(client, amountLabel);
    await waitFor(client, `window.RewindApp.snapshot().amountCents === ${amountLabel === "$250" ? 25000 : 100000} && window.RewindApp.snapshot().mode === "summary"`, 4000);
  }
  await clickText(client, "Test report");
  await waitFor(client, `document.getElementById("overlay").classList.contains("open")`, 2000);
  await clickText(client, "Compare versions");
  await wait(40);
  await evaluate(client, `(() => {
    const rows = Array.from(document.querySelectorAll("#report-body tr.report-row"));
    const row = rows.find(function (item) {
      return item.textContent.indexOf(${JSON.stringify(handlerLabel)}) >= 0 &&
        item.textContent.indexOf("Crash between the two saves") >= 0 &&
        item.textContent.indexOf(${JSON.stringify(amountLabel)}) >= 0;
    });
    if (!row) throw new Error("missing report row for " + ${JSON.stringify(handlerLabel)} + " " + ${JSON.stringify(amountLabel)});
    row.click();
    const detail = row.nextElementSibling;
    const replay = detail && detail.querySelector("button");
    if (!replay) throw new Error("missing replay");
    replay.click();
  })()`);
  await waitFor(client, `window.RewindApp.snapshot().mode === "replay"`, 4000);
  await reachResult(client);
}

async function main() {
  fs.rmSync(PROFILE, { recursive: true, force: true });
  const chrome = spawn(CHROME, [
    "--headless=new",
    "--disable-gpu",
    "--no-first-run",
    "--user-data-dir=" + PROFILE,
    "--remote-debugging-port=" + PORT,
    "--force-prefers-reduced-motion",
    "about:blank"
  ], { stdio: "ignore" });

  let version;
  for (let i = 0; i < 40; i++) {
    try { version = await getJson("http://127.0.0.1:" + PORT + "/json/version"); break; }
    catch (err) { await wait(100); }
  }
  if (!version) throw new Error("Chrome debugging port did not start");
  const pages = await getJson("http://127.0.0.1:" + PORT + "/json/list");
  const page = pages.find(function (item) { return item.type === "page"; }) || pages[0];
  const client = await connect(page.webSocketDebuggerUrl);
  await client.send("Page.enable");
  await client.send("Runtime.enable");
  await client.send("Emulation.setEmulatedMedia", { features: [{ name: "prefers-reduced-motion", value: "reduce" }] });
  await client.send("Page.navigate", { url: APP });
  await waitFor(client, `window.RewindApp && window.RewindApp.snapshot().mode === "summary"`, 10000);

  const amounts = [
    { label: "$50", beforeDup: "$100", beforeMiss: "$0", after: "$50" },
    { label: "$250", beforeDup: "$500", beforeMiss: "$0", after: "$250" },
    { label: "$1,000", beforeDup: "$2,000", beforeMiss: "$0", after: "$1,000" }
  ];

  for (const amount of amounts) {
    for (const entry of ["dialog", "stage"]) {
      await openMissedOrDuplicate(client, "Record first, then credit", amount.label);
      const wallet = await text(client, "#wallet-amount");
      const note = await text(client, "#check-note");
      assert(wallet === "$0", amount.label + " missed payout result is $0 via " + entry);
      assert(note.indexOf("short") >= 0, amount.label + " missed payout shows a shortfall via " + entry);
      if (entry === "dialog") {
        await clickText(client, "Why did this happen?");
        await waitFor(client, `document.getElementById("rw-guide").open`, 2000);
        const title = await text(client, "#rw-title");
        assert(title.indexOf("no payout") >= 0, amount.label + " dialog describes the missed payout");
        await clickText(client, "Test the fix");
      } else {
        await evaluate(client, `document.getElementById("btn-primary").click()`);
      }
      await waitFor(client, `window.RewindApp.snapshot().mode === "verified" || window.RewindApp.snapshot().mode === "compare"`, 6000);
      await wait(80);
      const before = await text(client, "#before-balance");
      const after = await text(client, "#after-balance");
      assert(before === amount.beforeMiss, amount.label + " missed " + entry + " keeps Before fix " + amount.beforeMiss + ", got " + before);
      assert(after === amount.after, amount.label + " missed " + entry + " shows After fix " + amount.after + ", got " + after);
      assert(before !== amount.beforeDup, amount.label + " missed path must not become the duplicate result");
    }
  }

  for (const amount of amounts) {
    for (const entry of ["dialog", "stage"]) {
      await openMissedOrDuplicate(client, "Credit first, then record", amount.label);
      const wallet = await text(client, "#wallet-amount");
      assert(wallet === amount.beforeDup, amount.label + " duplicate result is " + amount.beforeDup + " via " + entry);
      if (entry === "dialog") {
        await clickText(client, "Why did this happen?");
        await waitFor(client, `document.getElementById("rw-guide").open`, 2000);
        await clickText(client, "Test the fix");
      } else {
        await evaluate(client, `document.getElementById("btn-primary").click()`);
      }
      await waitFor(client, `window.RewindApp.snapshot().mode === "verified" || window.RewindApp.snapshot().mode === "compare"`, 6000);
      await wait(80);
      const before = await text(client, "#before-balance");
      const after = await text(client, "#after-balance");
      assert(before === amount.beforeDup, amount.label + " duplicate " + entry + " keeps Before fix " + amount.beforeDup + ", got " + before);
      assert(after === amount.after, amount.label + " duplicate " + entry + " shows After fix " + amount.after + ", got " + after);
    }
  }

  await clickText(client, "Restart");
  await waitFor(client, `window.RewindApp.snapshot().mode === "summary" && window.RewindApp.snapshot().amountCents === 5000`, 8000);
  await clickText(client, "Find failures");
  await waitFor(client, `document.getElementById("scan-overlay").classList.contains("open") && document.querySelector('.case-btn[data-scenario="interrupt_between"][data-amount="25000"]') && !document.querySelector('.case-btn[data-scenario="interrupt_between"][data-amount="25000"]').disabled`, 4000);
  await evaluate(client, `document.querySelector('.case-btn[data-scenario="interrupt_between"][data-amount="25000"]').click()`);
  await waitFor(client, `window.RewindApp.snapshot().mode === "replay" && window.RewindApp.snapshot().amountCents === 25000`, 4000);
  await reachResult(client);
  await waitFor(client, `document.getElementById("btn-primary").textContent.indexOf("Test the fix") >= 0`, 3000);
  await evaluate(client, `document.getElementById("btn-primary").click()`);
  await waitFor(client, `window.RewindApp.snapshot().mode === "verified" || window.RewindApp.snapshot().mode === "compare"`, 6000);
  const scanBefore = await text(client, "#before-balance");
  const scanAfter = await text(client, "#after-balance");
  assert(scanBefore === "$500" && scanAfter === "$250", "scan selection of $250 from a $50 stage verifies the $250 failure");

  await evaluate(client, `(() => {
    const original = window.RewindEngine.discover;
    window.RewindEngine.discover = function (handlerId, amounts) {
      const result = original(handlerId, amounts);
      if (handlerId === "atomic") {
        result.cases = result.cases.map(function (c, i) { return i === 0 ? Object.assign({}, c, { pass: false }) : c; });
        result.failures = result.cases.filter(function (c) { return !c.pass; });
        result.passed = result.cases.filter(function (c) { return c.pass; }).length;
        result.failed = result.failures.length;
        result.groups = window.RewindEngine.groupDefects(result.cases);
      }
      return result;
    };
  })()`);
  await evaluate(client, `window.RewindApp.verifyFix(window.RewindApp.snapshot().failed || window.RewindEngine.runCase("creditFirst", 25000, "interrupt_between"))`);
  await waitFor(client, `document.getElementById("decision").textContent.indexOf("blocked") >= 0 || document.getElementById("decision").textContent.indexOf("Blocked") >= 0`, 4000);
  const blockedDecision = await text(client, "#decision");
  assert(blockedDecision.indexOf("blocked") >= 0 || blockedDecision.indexOf("Blocked") >= 0,
    "a selected passing case cannot make a failing corrected suite look verified");

  client.ws.close();
  chrome.kill();
  if (failures) {
    console.error(failures + " browser assertion(s) failed");
    process.exit(1);
  }
  console.log("Browser regression covered 12 fix paths plus a scan amount change.");
}

main().catch(function (err) {
  console.error(err);
  try { require("child_process").execSync("lsof -ti tcp:9333 | xargs kill", { stdio: "ignore" }); } catch (e) {}
  process.exit(1);
});

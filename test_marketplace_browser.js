#!/usr/bin/env node
"use strict";

const { spawn } = require("child_process");
const http = require("http");
const fs = require("fs");

const CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";
const PORT = 9334;
const APP = "http://127.0.0.1:5173/?intro=0&mode=market";
const PROFILE = "/tmp/rewind-chrome-marketplace";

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

async function main() {
  fs.rmSync(PROFILE, { recursive: true, force: true });
  const chrome = spawn(CHROME, [
    "--headless=new",
    "--disable-gpu",
    "--no-first-run",
    "--user-data-dir=" + PROFILE,
    "--remote-debugging-port=" + PORT,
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
  await client.send("Page.navigate", { url: APP });
  await waitFor(client, `window.RewindMarketApp && document.getElementById("market-app") && !document.getElementById("market-app").hidden`, 10000);

  const badges = await evaluate(client, `({
    workload: document.getElementById("badge-workload").textContent,
    payout: document.getElementById("badge-payout").textContent,
    note: document.getElementById("market-note").textContent
  })`);
  assert(badges.workload === "Real retail source", "marketplace opens with a real retail source badge");
  assert(badges.payout === "Simulated payout results", "payout badge stays simulated");
  assert(badges.note.indexOf("not payout failures") >= 0, "provenance note refuses to treat retail rows as payout failures");

  await evaluate(client, `document.getElementById("market-primary").click()`);
  await waitFor(client, `window.RewindMarketApp.state.workload && window.RewindMarketApp.state.workload.orders.length === 100`, 4000);
  const firstIds = await evaluate(client, `window.RewindMarketApp.state.workload.orders.map(function (order) { return order.orderId + ":" + order.amountCents; }).join(",")`);
  await evaluate(client, `document.getElementById("market-primary").click()`);
  await waitFor(client, `window.RewindMarketApp.state.comparison && window.RewindMarketApp.state.comparison.unsafeMetrics.processedOrders === 100`, 6000);

  const metrics = await evaluate(client, `window.RewindMarketApp.state.comparison.unsafeMetrics`);
  const ledgerDup = await evaluate(client, `window.RewindMarketApp.state.comparison.unsafe.rows.filter(function (row) { return row.cause === "duplicate-credit"; }).length`);
  assert(metrics.duplicateCredits === ledgerDup, "duplicate credit metric matches the ledger");
  assert(metrics.processedOrders === 100, "processed orders come from the ledger");

  await evaluate(client, `window.RewindMarketApp.pause()`);
  const pausedFrame = await evaluate(client, `window.RewindMarketApp.state.frame`);
  await wait(250);
  const stillPaused = await evaluate(client, `window.RewindMarketApp.state.frame`);
  assert(stillPaused === pausedFrame, "pause freezes marketplace animation");
  await evaluate(client, `window.RewindMarketApp.resume()`);
  await wait(250);
  const resumed = await evaluate(client, `window.RewindMarketApp.state.frame`);
  assert(resumed > pausedFrame, "resume continues marketplace animation");

  const selected = await evaluate(client, `window.RewindMarketApp.state.selected && window.RewindMarketApp.state.selected.order.orderId`);
  assert(Boolean(selected), "a failure is selected after the unsafe run");
  await evaluate(client, `window.RewindMarketApp.scrub(0)`);
  const scrubbed = await evaluate(client, `window.RewindMarketApp.state.inspectFrame`);
  assert(scrubbed === 0, "investigation replay can scrub to the first event");

  await evaluate(client, `window.RewindMarketApp.restart()`);
  await waitFor(client, `!window.RewindMarketApp.state.comparison && window.RewindMarketApp.state.workload`, 3000);
  const restartedIds = await evaluate(client, `window.RewindMarketApp.state.workload.orders.map(function (order) { return order.orderId + ":" + order.amountCents; }).join(",")`);
  assert(restartedIds === firstIds, "restart rebuilds the same seeded workload");

  await evaluate(client, `window.RewindMarketApp.setSandbox({ size: 10, seed: 128, distribution: "retail" })`);
  await evaluate(client, `window.RewindMarketApp.runComparison()`);
  await waitFor(client, `window.RewindMarketApp.state.comparison && window.RewindMarketApp.state.comparison.unsafe.rows.length === 10`, 4000);
  await evaluate(client, `window.RewindMarketApp.setSandbox({ size: 100, seed: 128, distribution: "retail" })`);
  const midRun = await evaluate(client, `({ size: window.RewindMarketApp.state.workload.orders.length, comparison: window.RewindMarketApp.state.comparison })`);
  assert(midRun.size === 100 && !midRun.comparison, "changing workload size mid-run replaces the previous results");

  await evaluate(client, `document.getElementById("btn-classic").click()`);
  const classicVisible = await evaluate(client, `!document.getElementById("classic-app").hidden && document.getElementById("market-app").hidden`);
  assert(classicVisible, "classic demo remains available");

  client.ws.close();
  chrome.kill();
  if (failures) {
    console.error(failures + " marketplace browser assertion(s) failed");
    process.exit(1);
  }
  console.log("Marketplace browser checks covered pause, restart, scrubbing, and mid-run workload changes.");
}

main().catch(function (err) {
  console.error(err);
  try { require("child_process").execSync("lsof -ti tcp:9334 | xargs kill", { stdio: "ignore" }); } catch (e) {}
  process.exit(1);
});

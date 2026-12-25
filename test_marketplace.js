#!/usr/bin/env node
"use strict";

const fs = require("fs");
const path = require("path");
const vm = require("vm");

const html = fs.readFileSync(path.join(__dirname, "index.html"), "utf8");
const start = html.indexOf("/* REWIND_ENGINE_START */");
const end = html.indexOf("/* REWIND_ENGINE_END */");
const sandbox = { console, window: {}, document: undefined };
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(html.slice(start, end) + "\nthis.RewindEngine = RewindEngine;", sandbox);
vm.runInContext(fs.readFileSync(path.join(__dirname, "retail-fixture.js"), "utf8").replace("window.REWIND_RETAIL_FIXTURE", "this.REWIND_RETAIL_FIXTURE"), sandbox);
vm.runInContext(fs.readFileSync(path.join(__dirname, "marketplace.js"), "utf8"), sandbox);

const engine = sandbox.RewindEngine;
const market = sandbox.RewindMarket;
const fixture = sandbox.REWIND_RETAIL_FIXTURE;

let failures = 0;
function assert(condition, message) {
  if (!condition) {
    failures += 1;
    console.error("FAIL:", message);
  }
}

assert(fixture && fixture.invoices.length > 0, "retail fixture is present");
assert(fixture.invoices.every(function (row) { return !("customerId" in row) && !("Customer ID" in row); }), "fixture excludes customer identifiers");
assert(fixture.provenance.note.indexOf("payout failures") >= 0, "fixture states retail data has no payout failures");

const a = market.generateWorkload({ seed: 128, size: 10, distribution: "retail" }, fixture);
const b = market.generateWorkload({ seed: 128, size: 10, distribution: "retail" }, fixture);
const c = market.generateWorkload({ seed: 129, size: 10, distribution: "retail" }, fixture);
assert(JSON.stringify(a.orders) === JSON.stringify(b.orders), "same seed rebuilds the same workload");
assert(JSON.stringify(a.orders) !== JSON.stringify(c.orders), "different seeds change the workload");
assert(a.orders.every(function (order, i) { return order.orderId === "RW-" + String(i + 1).padStart(5, "0"); }), "order IDs stay stable");

[10, 100, 1000, 10000].forEach(function (size) {
  const workload = market.generateWorkload({ seed: 7, size: size, distribution: "retail", crashTiming: "between" }, fixture);
  assert(workload.orders.length === size, size + " order workload");
  const unsafe = market.runWorkload(engine, workload, "creditFirst");
  const corrected = market.runWorkload(engine, workload, "atomic");
  const unsafeMetrics = market.analyticsFrom(unsafe);
  const correctedMetrics = market.analyticsFrom(corrected);
  assert(unsafeMetrics.processedOrders === size, size + " unsafe processed count");
  assert(correctedMetrics.processedOrders === size, size + " corrected processed count");
  assert(correctedMetrics.duplicateCredits === 0, size + " corrected handler has no duplicate credits");
  assert(correctedMetrics.missingCredits === 0, size + " corrected handler has no missing credits");
  unsafe.rows.forEach(function (row) {
    assert(Number.isInteger(row.order.amountCents), size + " amounts stay in integer cents");
    assert(row.run.orderId === row.order.orderId, size + " run keeps the stable order id");
  });
});

const crashy = market.generateWorkload({
  seed: 42,
  size: 100,
  distribution: "synthetic",
  crashTiming: "between",
  crashRate: 1,
  duplicateRate: 0,
  lostAckRate: 0,
  cancellationRate: 0
}, fixture);
crashy.orders.forEach(function (order) {
  order.cancelled = false;
  order.crashAt = "between";
  order.lostAck = false;
  order.duplicateDelivery = false;
});
const crashUnsafe = market.runWorkload(engine, crashy, "creditFirst");
const crashMiss = market.runWorkload(engine, crashy, "markerFirst");
const crashFix = market.runWorkload(engine, crashy, "atomic");
assert(market.analyticsFrom(crashUnsafe).duplicateCredits === 100, "between-save crashes create duplicate credits on the unsafe handler");
assert(market.analyticsFrom(crashMiss).missingCredits === 100, "between-save crashes create missing credits on the receipt-first handler");
assert(market.analyticsFrom(crashFix).correctPayouts === 100, "corrected handler pays each crashed order once");

const dup = market.generateWorkload({
  seed: 9,
  size: 10,
  distribution: "synthetic",
  crashTiming: "none",
  duplicateRate: 1,
  lostAckRate: 0,
  cancellationRate: 0
}, fixture);
dup.orders.forEach(function (order) {
  order.cancelled = false;
  order.crashAt = null;
  order.lostAck = false;
  order.duplicateDelivery = true;
});
const dupRun = market.runWorkload(engine, dup, "creditFirst");
assert(dupRun.rows.every(function (row) { return row.run.final.creditCount === 1 && row.pass; }), "duplicate delivery of a completed order does not pay twice");

const retail = market.generateWorkload({ seed: 128, size: 100, distribution: "retail" }, fixture);
assert(retail.orders.some(function (order) { return order.cancelled; }), "retail workloads include imported cancellations");
assert(retail.orders.some(function (order) { return order.sourceInvoiceId; }), "retail workloads keep source invoice ids");
assert(retail.provenance.workload === "Real retail source", "retail workloads are labeled as real retail source");
assert(retail.provenance.payouts === "Simulated payout results", "payouts stay labeled as simulated");

const sized = market.generateWorkload({ seed: 3, size: 10, distribution: "synthetic", minCents: 1200, maxCents: 1800, cancellationRate: 0 }, fixture);
assert(sized.orders.every(function (order) { return order.amountCents >= 1200 && order.amountCents <= 1800; }), "adjustable order sizes stay inside the requested range");

const heat = market.heatmapFrom(crashUnsafe);
assert(heat.length === 1 && heat[0].cause === "duplicate-credit", "heatmap groups duplicate credits");
assert(market.sampleVisual(crashUnsafe, 48).length <= 48, "visual sampling stays bounded");

const again = market.runWorkload(engine, crashy, "creditFirst");
assert(JSON.stringify(again.rows.map(function (row) { return row.run.final; })) ===
  JSON.stringify(crashUnsafe.rows.map(function (row) { return row.run.final; })), "rerunning the same workload is reproducible");

if (failures) {
  console.error(failures + " marketplace assertion(s) failed");
  process.exit(1);
}
console.log("Marketplace checks covered seeds, sizes, duplicates, crashes, missed credits, and corrected outcomes.");
console.log("No live model was called.");

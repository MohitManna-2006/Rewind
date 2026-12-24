#!/usr/bin/env node
"use strict";

const fs = require("fs");
const path = require("path");
const vm = require("vm");

const html = fs.readFileSync(path.join(__dirname, "index.html"), "utf8");
const start = html.indexOf("/* REWIND_ENGINE_START */");
const end = html.indexOf("/* REWIND_ENGINE_END */");
if (start < 0 || end < 0) {
  console.error("Could not find the Rewind engine in index.html");
  process.exit(1);
}

const sandbox = { console };
vm.createContext(sandbox);
vm.runInContext(html.slice(start, end) + "\nthis.RewindEngine = RewindEngine;", sandbox);
const engine = sandbox.RewindEngine;

const amounts = [5000, 25000, 100000];
const expectedFail = new Set([
  "creditFirst:interrupt_between",
  "markerFirst:interrupt_between"
]);

let failures = 0;
function assert(condition, message) {
  if (!condition) {
    failures += 1;
    console.error("FAIL:", message);
  }
}

amounts.forEach(function (amount) {
  const rows = engine.runAll(amount);
  assert(rows.length === 15, amount + " should produce 15 outcomes");
  const passed = rows.filter(function (row) { return row.pass; }).length;
  assert(passed === 13, amount + " should have 13 passing checks, got " + passed);

  rows.forEach(function (row) {
    const key = row.handlerId + ":" + row.scenarioId;
    const shouldPass = !expectedFail.has(key);
    assert(row.pass === shouldPass, amount + " " + key + " pass=" + row.pass);
    assert(row.orderId === "A-1042", amount + " " + key + " kept a constant order id");

    if (row.scenarioId.indexOf("interrupt_") === 0) {
      assert(row.afterCrash && row.afterCrash.after, amount + " " + key + " recorded the after-crash state");
    }

    if (shouldPass) {
      assert(row.final.creditCount === 1, amount + " " + key + " credit count");
      assert(row.final.balanceCents === amount, amount + " " + key + " balance");
      assert(row.final.completed === true, amount + " " + key + " completion record");
    }
  });

  const creditCrash = engine.runCase("creditFirst", amount, "interrupt_between");
  const markerCrash = engine.runCase("markerFirst", amount, "interrupt_between");
  const atomicCrash = engine.runCase("atomic", amount, "interrupt_between");

  assert(creditCrash.afterCrash.after.balanceCents === amount, amount + " credit-first after crash kept the first credit");
  assert(creditCrash.afterCrash.after.creditCount === 1, amount + " credit-first after crash credit count");
  assert(creditCrash.afterCrash.after.completed === false, amount + " credit-first after crash had no completion record");
  assert(creditCrash.final.creditCount === 2, amount + " credit-first retry credit count");
  assert(creditCrash.final.balanceCents === amount * 2, amount + " credit-first retry balance");

  assert(markerCrash.afterCrash.after.balanceCents === 0, amount + " marker-first after crash balance");
  assert(markerCrash.afterCrash.after.creditCount === 0, amount + " marker-first after crash credit count");
  assert(markerCrash.afterCrash.after.completed === true, amount + " marker-first after crash completion record");
  assert(markerCrash.final.creditCount === 0, amount + " marker-first retry credit count");
  assert(markerCrash.final.balanceCents === 0, amount + " marker-first retry balance");

  assert(atomicCrash.afterCrash.after.balanceCents === 0, amount + " atomic after crash rolled back the credit");
  assert(atomicCrash.afterCrash.after.creditCount === 0, amount + " atomic after crash rolled back credit count");
  assert(atomicCrash.afterCrash.after.completed === false, amount + " atomic after crash rolled back completion");
  assert(atomicCrash.final.creditCount === 1, amount + " atomic retry credit count");
  assert(atomicCrash.final.balanceCents === amount, amount + " atomic retry balance");

  const story = engine.storyRuns(amount);
  assert(story.opening.final.balanceCents === amount, amount + " opening story balance");
  assert(story.crash.final.balanceCents === amount * 2, amount + " crash story balance");
  assert(story.fix.final.balanceCents === amount, amount + " fix story balance");
});

if (failures) {
  console.error(failures + " assertion(s) failed");
  process.exit(1);
}

console.log("45 outcomes checked across $50, $250, and $1,000.");
console.log("Each amount: 13 of 15 checks passed.");
console.log("Between-write retries: 2x, 0x, and 1x the order amount.");
console.log("Atomic interruption left neither partial change.");

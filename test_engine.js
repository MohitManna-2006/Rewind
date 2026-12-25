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

const discovered = { creditFirst: 0, markerFirst: 0, atomic: 0 };
engine.handlers.forEach(function (handler) {
  const scan = engine.discover(handler.id);
  assert(scan.cases.length === 15, handler.id + " discovery should sweep 5 cases at 3 amounts");
  discovered[handler.id] = scan.failures.length;
  scan.cases.forEach(function (c) {
    const run = engine.runCase(c.handlerId, c.amountCents, c.scenarioId);
    assert(c.pass === run.pass, handler.id + " " + c.scenarioId + " discovery matches runCase");
    assert(c.balanceCents === run.final.balanceCents, handler.id + " " + c.scenarioId + " discovery balance");
    assert(c.reason === engine.failureReason(run), handler.id + " " + c.scenarioId + " discovery reason");
  });
  scan.failures.forEach(function (c) {
    assert(c.scenarioId === "interrupt_between", handler.id + " only fails between the two saves, got " + c.scenarioId);
  });
});
assert(discovered.creditFirst === 3, "credit-first discovery should find 3 failures, got " + discovered.creditFirst);
assert(discovered.markerFirst === 3, "marker-first discovery should find 3 failures, got " + discovered.markerFirst);
assert(discovered.atomic === 0, "the fix should have no discovered failures, got " + discovered.atomic);
const creditScan = engine.discover("creditFirst", [5000]);
assert(creditScan.cases.length === 5 && creditScan.failures.length === 1, "single-amount discovery");
assert(creditScan.failures[0].reason === "The seller was paid $50 too much", "credit-first failure reason");
assert(engine.discover("markerFirst", [5000]).failures[0].reason === "The seller was never paid", "marker-first failure reason");

let stepCount = 0;
amounts.forEach(function (amount) {
  engine.runAll(amount).forEach(function (run) {
    const key = amount + " " + run.handlerId + ":" + run.scenarioId;
    const replay = engine.replaySteps(run);
    const steps = replay.steps;
    stepCount += steps.length;
    const last = steps[steps.length - 1];
    assert(last.kind === "result", key + " replay ends with the result");
    assert(last.balanceCents === run.final.balanceCents, key + " replay final balance");
    assert(last.creditCount === run.final.creditCount, key + " replay final credit count");
    assert(last.completed === run.final.completed, key + " replay final receipt");
    steps.forEach(function (s, i) { assert(s.index === i, key + " replay step index"); });

    const deliveries = run.observations.filter(function (o) { return o.events; });
    const arrivals = steps.filter(function (s) { return s.kind === "arrive"; });
    assert(arrivals.length === deliveries.length, key + " one arrival per delivery");
    deliveries.forEach(function (obs, d) {
      const startAt = arrivals[d].index;
      const endAt = d + 1 < arrivals.length ? arrivals[d + 1].index - 1 : steps.length - 2;
      assert(steps[startAt].balanceCents === obs.before.balanceCents, key + " delivery " + d + " starts from the recorded snapshot");
      assert(steps[endAt].balanceCents === obs.after.balanceCents, key + " delivery " + d + " ends at the recorded balance");
      assert(steps[endAt].completed === obs.after.completed, key + " delivery " + d + " ends with the recorded receipt");
    });

    const interrupted = run.scenarioId.indexOf("interrupt_") === 0;
    assert((replay.crashIndex >= 0) === interrupted, key + " crash marker only for crash cases");
    assert((replay.retryIndex >= 0) === (run.scenarioId !== "success"), key + " retry marker for second deliveries");
    if (interrupted) {
      const crash = steps[replay.crashIndex];
      assert(crash.crash && crash.kind === "interrupt", key + " crash marker points at the crash");
      assert(replay.retryIndex > replay.crashIndex, key + " retry comes after the crash");
      if (run.handlerId !== "atomic") {
        assert(crash.balanceCents === run.afterCrash.after.balanceCents, key + " crash step shows what survived");
      }
      const beforeRetry = steps[replay.retryIndex - 1];
      assert(beforeRetry.balanceCents === run.afterCrash.after.balanceCents, key + " retry starts from the after-crash ledger");
    }
  });

  const crashReplay = engine.replaySteps(engine.runCase("creditFirst", amount, "interrupt_between"));
  const credits = crashReplay.steps.filter(function (s) { return s.kind === "credit"; });
  assert(credits.length === 2 && credits[1].retry && credits[1].balanceCents === amount * 2, amount + " crash replay shows the retry double credit");
  const fixReplay = engine.replaySteps(engine.runCase("atomic", amount, "interrupt_between"));
  assert(fixReplay.steps.some(function (s) { return s.kind === "rollback" && s.balanceCents === 0; }), amount + " fix replay shows the rollback");
  assert(fixReplay.steps.filter(function (s) { return s.kind === "credit"; }).length === 1, amount + " fix replay shows one credit");
});

if (failures) {
  console.error(failures + " assertion(s) failed");
  process.exit(1);
}

console.log("45 outcomes checked across $50, $250, and $1,000.");
console.log("Each amount: 13 of 15 checks passed.");
console.log("Between-write retries: 2x, 0x, and 1x the order amount.");
console.log("Atomic interruption left neither partial change.");
console.log("Discovery found " + discovered.creditFirst + " failures for credit-first, " + discovered.markerFirst +
  " for marker-first, and " + discovered.atomic + " for the fix, out of 15 cases each.");
console.log("Replay timelines: " + stepCount + " steps across 45 runs matched every recorded snapshot.");

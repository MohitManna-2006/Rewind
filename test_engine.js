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

const matrix = engine.matrixRows();
assert(matrix.length === 45, "full matrix should contain 45 measured outcomes");
const incorrect = matrix.filter(function (row) { return !row.pass; });
assert(incorrect.length === 6, "the 6 intentionally incorrect payouts must still be detected, got " + incorrect.length);
assert(matrix.filter(function (row) { return row.pass; }).length === 39, "39 payouts should satisfy the rule");

const originalSuite = engine.discover("creditFirst");
const missedSuite = engine.discover("markerFirst");
const fixedSuite = engine.discover("atomic");
assert(originalSuite.passed === 12 && originalSuite.failed === 3, "original suite 12 passed, 3 failed");
assert(missedSuite.passed === 12 && missedSuite.failed === 3, "receipt-first suite 12 passed, 3 failed");
assert(fixedSuite.passed === 15 && fixedSuite.failed === 0, "corrected suite 15 passed, 0 failed");
assert(originalSuite.groups.length === 1, "credit-first grouping should find one defect, got " + originalSuite.groups.length);
assert(missedSuite.groups.length === 1, "marker-first grouping should find one defect, got " + missedSuite.groups.length);
assert(fixedSuite.groups.length === 0, "corrected grouping should find no defects");
assert(originalSuite.failures.every(function (c) { return c.scenarioId === "interrupt_between" && c.kind === "duplicate-credit"; }),
  "original failures should be duplicate credits at the between-write checkpoint");
assert(missedSuite.failures.every(function (c) { return c.scenarioId === "interrupt_between" && c.kind === "missing-credit"; }),
  "receipt-first failures should be missing credits at the between-write checkpoint");

amounts.forEach(function (amount) {
  const oneAmount = engine.matrixRows([amount]);
  assert(oneAmount.filter(function (row) { return row.pass; }).length === 13, amount + " all versions should pass 13 of 15");
  assert(oneAmount.filter(function (row) { return !row.pass; }).length === 2, amount + " all versions should fail 2 of 15");

  const credit = engine.runCase("creditFirst", amount, "interrupt_between");
  const marker = engine.runCase("markerFirst", amount, "interrupt_between");
  const atomic = engine.runCase("atomic", amount, "interrupt_between");
  assert(credit.signedDifference === amount, amount + " duplicate signed difference");
  assert(marker.signedDifference === -amount, amount + " missed signed difference");
  assert(atomic.signedDifference === 0, amount + " corrected signed difference");

  const creditReq = engine.fixRequest(credit);
  const markerReq = engine.fixRequest(marker);
  assert(creditReq.handlerId === "atomic" && creditReq.amountCents === amount && creditReq.scenarioId === "interrupt_between" && creditReq.orderId === "A-1042",
    amount + " duplicate fix request keeps the selected run");
  assert(markerReq.handlerId === "atomic" && markerReq.amountCents === amount && markerReq.scenarioId === "interrupt_between",
    amount + " missed fix request keeps the selected run");
  assert(engine.fixRequest(atomic) === null, amount + " a passing run should not request a fix");

  const creditFix = engine.runCase(creditReq.handlerId, creditReq.amountCents, creditReq.scenarioId);
  const markerFix = engine.runCase(markerReq.handlerId, markerReq.amountCents, markerReq.scenarioId);
  assert(engine.inputsMatch(credit, creditFix) && creditFix.final.balanceCents === amount && creditFix.final.creditCount === 1,
    amount + " duplicate fix pays once");
  assert(engine.inputsMatch(marker, markerFix) && markerFix.final.balanceCents === amount && markerFix.final.creditCount === 1,
    amount + " missed fix pays once");

  assert(atomic.afterCrash.after.creditCount === 0 && atomic.afterCrash.after.completed === false && atomic.afterCrash.after.balanceCents === 0,
    amount + " corrected first attempt left no partial write");
  assert(atomic.final.creditCount === 1 && atomic.final.completed === true, amount + " corrected retry pays once and saves a receipt");
  assert(credit.final.creditCount === 2 && credit.final.completed === true, amount + " original duplicate retry has two credits and a completion record");
  assert(marker.final.creditCount === 0 && marker.afterCrash.after.completed === true && engine.evidenceRecord(marker).retryDecision === "skipped",
    amount + " original missed retry skipped after a surviving receipt");

  const again = engine.runCase("creditFirst", amount, "interrupt_between");
  assert(JSON.stringify(again.history) === JSON.stringify(credit.history) && again.final.balanceCents === credit.final.balanceCents,
    amount + " rerunning the selected case keeps the same ordered events");
  assert(again.observations !== credit.observations, amount + " rerun uses independent state");

  const frozen = JSON.stringify(credit.final);
  engine.replaySteps(credit);
  engine.buildComparison(credit, atomic);
  assert(JSON.stringify(credit.final) === frozen, amount + " viewing frames does not change the stored final result");

  const duplicateCmp = engine.buildComparison(credit, atomic);
  const missedCmp = engine.buildComparison(marker, atomic);
  const dCrash = duplicateCmp.frames[duplicateCmp.marks.crash];
  const mCrash = missedCmp.frames[missedCmp.marks.crash];
  const dEnd = duplicateCmp.frames[duplicateCmp.frames.length - 1];
  const mEnd = missedCmp.frames[missedCmp.frames.length - 1];
  assert(dCrash.before.balanceCents === amount && dCrash.before.completed === false, amount + " duplicate comparison crash keeps the first credit");
  assert(dCrash.after.balanceCents === 0 && dCrash.after.completed === false, amount + " duplicate comparison crash leaves the fix empty");
  assert(dEnd.before.balanceCents === amount * 2 && dEnd.after.balanceCents === amount, amount + " duplicate comparison ends 2x vs 1x");
  assert(mCrash.before.balanceCents === 0 && mCrash.before.completed === true, amount + " missed comparison crash keeps the receipt and no credit");
  assert(mEnd.before.balanceCents === 0 && mEnd.after.balanceCents === amount, amount + " missed comparison ends 0 vs 1x");
  assert(engine.replaySteps(credit).steps.length !== engine.replaySteps(atomic).steps.length,
    amount + " comparison must align traces with different step counts");

  const crashStep = engine.replaySteps(credit).steps[engine.replaySteps(credit).crashIndex];
  const story = engine.frameStory(credit, crashStep);
  assert(story.headline === "Payment sent. Receipt missing.", amount + " credit-first crash headline");
  const missedCrash = engine.replaySteps(marker).steps[engine.replaySteps(marker).crashIndex];
  assert(engine.frameStory(marker, missedCrash).headline === "Receipt saved. Seller unpaid.", amount + " marker-first crash headline");
  const endStory = engine.frameStory(credit, engine.replaySteps(credit).steps.slice(-1)[0]);
  assert(endStory.headline === "One sale. Two payouts.", amount + " duplicate result headline");
  assert(engine.frameStory(marker, engine.replaySteps(marker).steps.slice(-1)[0]).headline === "One sale. No payout.", amount + " missed result headline");

  const dupEvidence = engine.evidenceRecord(credit, atomic);
  const missEvidence = engine.evidenceRecord(marker, atomic);
  const fixEvidence = engine.evidenceRecord(atomic, null);
  const repeatEvidence = engine.evidenceRecord(engine.runCase("creditFirst", amount, "redelivery"), null);
  assert(dupEvidence.finding === "duplicate-credit" && dupEvidence.explanation.indexOf("receipt") >= 0, amount + " duplicate evidence");
  assert(missEvidence.finding === "missing-credit" && missEvidence.signedDifference < 0, amount + " missing evidence");
  assert(fixEvidence.finding === "corrected", amount + " corrected evidence");
  assert(repeatEvidence.finding === "safe-repeat", amount + " safe repeat evidence");
  const incomplete = engine.evidenceRecord({ amountCents: amount, expectedBalance: amount, final: { balanceCents: 0, creditCount: 0, completed: false }, history: [], observations: [], pass: false }, null);
  assert(incomplete.finding === "incomplete", amount + " incomplete evidence");

  const validAi = {
    cause: "The seller was credited and the receipt was missing.",
    effect: "The retry treated the same order as unpaid.",
    nextCheck: "Replay the same crash after both saves happen together.",
    evidenceIds: [dupEvidence.jumpEventId]
  };
  assert(engine.validateAiExplanation(dupEvidence, validAi).ok, amount + " valid AI explanation");
  assert(!engine.validateAiExplanation(dupEvidence, { cause: "x" }).ok, amount + " malformed AI explanation");
  assert(!engine.validateAiExplanation(dupEvidence, Object.assign({}, validAi, { evidenceIds: ["e999"] })).ok, amount + " unknown evidence id");
  assert(!engine.validateAiExplanation(dupEvidence, Object.assign({}, validAi, { cause: "The seller received $500." })).ok, amount + " AI must not invent numbers");
  assert(!engine.validateAiExplanation(missEvidence, Object.assign({}, validAi, {
    cause: "The seller was paid twice.",
    effect: "The retry created a duplicate payout.",
    evidenceIds: [missEvidence.jumpEventId]
  })).ok, amount + " AI contradiction is rejected");
});

const injected = fixedSuite.cases.map(function (c) { return Object.assign({}, c); });
injected[0] = Object.assign({}, injected[0], { pass: false });
const injectedVerdict = engine.releaseDecision(injected);
assert(injectedVerdict.blocked === true && injectedVerdict.passed === 14, "a selected passing case cannot unblock a failing suite");
assert(engine.releaseDecision([], { status: "incomplete" }).blocked === true, "an incomplete suite cannot look like success");
assert(engine.releaseDecision(fixedSuite.cases).blocked === false, "a complete corrected suite can be verified");

const client = engine.createExplainClient(function (req) {
  return Promise.resolve({
    cause: "The seller was credited and the receipt was missing.",
    effect: "The retry treated the same order as unpaid.",
    nextCheck: "Replay the same crash after both saves happen together.",
    evidenceIds: ["e1"]
  });
});
assert(client.configured() === false, "AI stays disabled until configured");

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

#!/usr/bin/env node
"use strict";

const fs = require("fs");
const path = require("path");
const { parseArgs } = require("util");
const { ALL_SCENARIOS, AGENTS, replay } = require("./harness");
const { runSuite, writeReport, headline } = require("./suite");
const { money } = require("./check");

const hasPlayground = fs.existsSync(path.join(__dirname, "server.js"));
const HELP = [
  hasPlayground && "node crashtest/cli.js serve [--port 4310]        open the demo with a human approval step",
  "node crashtest/cli.js run [--runs 100]           crash-test an agent and write a report",
  "    --agent naive|safe   --brain rules|claude   --model haiku   --cmd \"your agent command\"",
  "    --scenarios none,crash_before_save,crash_before_pay",
  "node crashtest/cli.js replay <run.json> [--agent safe] [--cmd ...]"
].filter(Boolean).join("\n");

async function main() {
  const { values, positionals } = parseArgs({
    allowPositionals: true,
    options: {
      runs: { type: "string", default: "100" }, agent: { type: "string" }, brain: { type: "string", default: "rules" },
      model: { type: "string", default: "haiku" }, cmd: { type: "string" }, scenarios: { type: "string" }, out: { type: "string" }, port: { type: "string", default: process.env.PORT || "4310" }
    }
  });
  const command = positionals[0];
  if (values.agent && !AGENTS.some(function (a) { return a.id === values.agent; })) throw new Error("--agent must be naive or safe");
  if (["rules", "claude"].indexOf(values.brain) < 0) throw new Error("--brain must be rules or claude");
  if (values.cmd !== undefined && !values.cmd.trim()) throw new Error("--cmd must name the agent to run");

  if (command === "serve") {
    if (!hasPlayground) throw new Error("This SDK kit includes run and replay. Use the full Rewind repository for the web playground.");
    const port = Number(values.port);
    const server = await require("./server").start(port);
    console.log("Rewind crash test: http://" + server.address().address + ":" + server.address().port);
    return;
  }
  if (command === "run") {
    const runs = Number(values.runs);
    if (!Number.isInteger(runs) || runs < 1 || runs > 10000) throw new Error("--runs must be between 1 and 10000");
    const agent = values.agent || "naive";
    const scenarios = values.scenarios ? values.scenarios.split(",") : undefined;
    const known = ALL_SCENARIOS.map(function (s) { return s.id; });
    if (scenarios && !scenarios.every(function (s) { return known.indexOf(s) >= 0; })) throw new Error("--scenarios must be from: " + known.join(", "));
    const live = values.brain === "claude";
    const results = await runSuite({
      runs: runs, agent: agent, brain: values.brain, model: values.model, command: values.cmd, scenarios: scenarios,
      timeoutMs: live ? 240000 : values.cmd ? 60000 : 15000, parallel: live ? 4 : 6
    });
    const dir = path.resolve(values.out || path.join("rewind-reports", (values.cmd ? "custom" : agent + "-" + values.brain)));
    // Clear run files from an earlier report so old failures cannot be mistaken for new ones.
    if (fs.existsSync(dir)) fs.readdirSync(dir).filter(function (f) { return /^run-\d+\.json$/.test(f); }).forEach(function (f) { fs.rmSync(path.join(dir, f)); });
    const summary = writeReport(dir, results);
    console.table(summary.scenarios.map(function (s) {
      return { scenario: s.label, runs: s.runs, passed: s.passed, failed: s.failed, inconclusive: s.inconclusive, excess: money(s.wrongCents) };
    }));
    console.log(headline(summary));
    const controls = summary.control.runs;
    const faults = summary.faults.runs;
    console.log(controls + " control " + (controls === 1 ? "run" : "runs") + ", " +
      faults + (faults === 1 ? " run" : " runs") + " with a planned fault.");
    console.log(summary.total.failed + " failed, " + summary.total.inconclusive + " inconclusive, " +
      summary.total.passed + " passed. Excess or unauthorized payments: " + money(summary.total.wrongCents));
    if (live) console.log("Model cost: $" + summary.costUsd.toFixed(4));
    console.log("Report: " + path.join(dir, "report.html"));
    process.exitCode = summary.total.passed === runs ? 0 : 1;
    return;
  }
  if (command === "replay" && positionals[1]) {
    const saved = JSON.parse(fs.readFileSync(positionals[1], "utf8"));
    const out = await replay(saved, { agent: values.agent, command: values.cmd });
    console.log(ALL_SCENARIOS.find(function (s) { return s.id === saved.case.scenario; }).label);
    out.run.events.forEach(function (e) {
      console.log("  " + e.n + ". " + e.type.replace(/_/g, " ") + (e.amountCents ? "  " + e.customer + "  " + money(e.amountCents) : "") + (e.key ? "  (" + e.key + ")" : ""));
    });
    console.log((out.run.verdict.pass ? "PASS: " : "FAIL: ") + out.run.verdict.reason);
    console.log(out.identical ? "Same steps and result as the saved run." : "Different from the saved run.");
    process.exitCode = out.run.verdict.pass ? 0 : 1;
    return;
  }
  console.log(HELP);
  process.exitCode = command ? 2 : 0;
}

main().catch(function (err) { console.error(err.message); process.exit(2); });

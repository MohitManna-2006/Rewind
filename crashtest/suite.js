"use strict";
// Many runs, saved failures and a report.

const fs = require("fs");
const path = require("path");
const { SCENARIOS, ALL_SCENARIOS, makeCase, runCase } = require("./harness");
const { money } = require("./check");

async function runSuite(opts) {
  const count = opts.runs;
  const scenarios = opts.scenarios || SCENARIOS.map(function (s) { return s.id; });
  const results = new Array(count);
  let next = 0;
  async function worker() {
    while (next < count) {
      const i = next++;
      const scenario = scenarios[i % scenarios.length];
      results[i] = await runCase(Object.assign({}, opts, {
        case: makeCase(scenario, Math.floor(i / scenarios.length) + 1), approve: null
      }));
      if (opts.onProgress) opts.onProgress(results.filter(Boolean).length, count);
    }
  }
  await Promise.all(Array.from({ length: Math.min(opts.parallel || 6, count) }, worker));
  return results;
}

function summarize(results) {
  const inconclusive = function (r) { return r.verdict.wrongCents === 0 && (r.verdict.kind === "error" || r.verdict.kind === "not_tested"); };
  const count = function (rows) {
    return {
      runs: rows.length,
      passed: rows.filter(function (r) { return r.verdict.pass; }).length,
      failed: rows.filter(function (r) { return !r.verdict.pass && !inconclusive(r); }).length,
      inconclusive: rows.filter(inconclusive).length,
      wrongCents: rows.reduce(function (s, r) { return s + r.verdict.wrongCents; }, 0)
    };
  };
  return {
    total: count(results),
    costUsd: results.reduce(function (s, r) { return s + r.costUsd; }, 0),
    scenarios: ALL_SCENARIOS.map(function (s) {
      return Object.assign({ id: s.id, label: s.label }, count(results.filter(function (r) { return r.case.scenario === s.id; })));
    }).filter(function (s) { return s.runs; })
  };
}

function esc(value) {
  return String(value).replace(/[&<>"']/g, function (c) { return "&#" + c.charCodeAt(0) + ";"; });
}

function writeReport(dir, results) {
  fs.mkdirSync(dir, { recursive: true });
  const summary = summarize(results);
  const first = results[0];
  const rows = [];
  results.forEach(function (run, i) {
    if (run.verdict.pass) return;
    const file = "run-" + String(i + 1).padStart(3, "0") + ".json";
    fs.writeFileSync(path.join(dir, file), JSON.stringify(run, null, 2));
    rows.push("<tr><td>" + (i + 1) + "</td><td>" + esc(ALL_SCENARIOS.find(function (s) { return s.id === run.case.scenario; }).label) +
      "</td><td>" + esc(run.verdict.reason) + "</td><td class=n>" + money(run.verdict.wrongCents) +
      "</td><td><code>node crashtest/cli.js replay " + esc(path.relative(process.cwd(), path.join(dir, file))) + "</code></td></tr>");
  });
  fs.writeFileSync(path.join(dir, "summary.json"), JSON.stringify(summary, null, 2));
  const t = summary.total;
  const html = "<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width'><title>Rewind crash test report</title>" +
    "<style>body{font:16px/1.5 ui-sans-serif,'Segoe UI',Helvetica,Arial,sans-serif;color:#111827;max-width:1060px;margin:32px auto;padding:0 16px}" +
    "table{border-collapse:collapse;width:100%;margin:12px 0 32px}th,td{text-align:left;padding:8px;border-bottom:1px solid #e5e7eb;vertical-align:top}" +
    ".n{text-align:right;font-variant-numeric:tabular-nums}code{font-size:12px;overflow-wrap:anywhere}.w{overflow-x:auto}</style>" +
    "<h1>" + t.failed + " of " + t.runs + " runs broke the rule</h1><p>Agent: " + esc(first.agent) + ". Decisions: " +
    esc(first.brain + (first.model ? " (" + first.model + ")" : "")) + ". Money paid wrongly: <strong>" + money(t.wrongCents) +
    "</strong>. Inconclusive runs: " + t.inconclusive + ".</p><p>Payments are fake and approvals are simulated. The agent process, crashes and dropped connections are real.</p>" +
    "<div class=w><table><tr><th>Failure<th class=n>Runs<th class=n>Passed<th class=n>Failed<th class=n>Inconclusive<th class=n>Paid wrongly</tr>" +
    summary.scenarios.map(function (s) {
      return "<tr><td>" + esc(s.label) + "</td><td class=n>" + s.runs + "</td><td class=n>" + s.passed + "</td><td class=n>" + s.failed +
        "</td><td class=n>" + s.inconclusive + "</td><td class=n>" + money(s.wrongCents) + "</td></tr>";
    }).join("") + "</table></div>" + (rows.length ? "<h2>Replay a failure</h2><div class=w><table><tr><th>Run<th>Failure<th>What happened<th class=n>Paid wrongly<th>Command</tr>" +
    rows.join("") + "</table></div>" : "<p>No failures to replay.</p>") + "</html>";
  fs.writeFileSync(path.join(dir, "report.html"), html);
  return summary;
}

module.exports = { runSuite: runSuite, summarize: summarize, writeReport: writeReport };

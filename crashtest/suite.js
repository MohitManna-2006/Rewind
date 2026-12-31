"use strict";
// Run a bounded set of scenarios and save failures for local replay.

const fs = require("fs");
const path = require("path");
const { runCase } = require("./harness");
const { SCENARIOS, ALL_SCENARIOS, AGENTS, makeCase, summarize } = require("./scenarios");
const { money } = require("./check");

async function runSuite(opts) {
  const count = opts.runs;
  const scenarios = opts.scenarios || SCENARIOS.map(s => s.id);
  const results = new Array(count);
  let next = 0;
  let done = 0;
  async function worker() {
    while (next < count) {
      opts.signal?.throwIfAborted();
      const i = next++;
      const scenario = scenarios[i % scenarios.length];
      results[i] = await runCase({
        ...opts,
        case: makeCase(scenario, Math.floor(i / scenarios.length) + 1, opts.amountCents),
        approve: null
      });
      done++;
      opts.onProgress?.(done, count);
    }
  }
  // Hosted callers release their reserved process slots when this settles.
  const workers = Array.from({ length: Math.min(opts.parallel || 6, count) }, worker);
  const failed = (await Promise.allSettled(workers)).find(w => w.status === "rejected");
  if (failed) throw failed.reason;
  return results;
}

function esc(value) {
  return String(value).replace(/[&<>"']/g, c => "&#" + c.charCodeAt(0) + ";");
}

function runFile(index) {
  return "run-" + String(index + 1).padStart(3, "0") + ".json";
}

function headline(summary) {
  const types = summary.faultTypes;
  if (summary.control.failed) return "The agent failed the control without an injected fault";
  if (!summary.total.failed && summary.total.inconclusive) return "Check incomplete · review inconclusive runs";
  if (!types.tested) return "Control passed · no faults selected";
  const label = types.tested === 1 ? "fault type" : "fault types";
  if (!types.failed) return "Checks passed for " + types.tested + " " + label;
  return types.failed + " of " + types.tested + " " + label + " exposed a failure";
}

// Browser reports are generated entirely in memory. CLI reports additionally
// reference the local replay files, never the customer's original command.
function renderReport(results, dir) {
  const summary = summarize(results);
  const first = results[0];
  const rows = [];
  results.forEach(function (run, i) {
    if (run.verdict.pass) return;
    const label = ALL_SCENARIOS.find(s => s.id === run.case.scenario).label;
    const events = run.events.map(e => {
      const details = [e.ticketId, e.approvalId, e.customer, e.amountCents ? money(e.amountCents) : "", e.key];
      return "<li>" + esc([e.type.replace(/_/g, " "), ...details].filter(Boolean).join(" · ")) + "</li>";
    });
    let replay = "";
    if (dir) {
      const file = path.relative(process.cwd(), path.join(dir, runFile(i)));
      const quoted = file.replaceAll("'", "'\\''");
      const cmd = "node crashtest/cli.js replay '" + quoted + "'" + (run.agent === "custom" ? ' --cmd "$REWIND_COMMAND"' : "");
      replay = '<code>' + esc(cmd) + '</code>';
    }
    rows.push('<details><summary>Run ' + (i + 1) + ' · ' + esc(label) + '</summary><p>' +
      esc(run.verdict.reason) + '</p><ol>' + events.join("") + '</ol>' + replay + '</details>');
  });
  const t = summary.total;
  const decision = first.brain + (first.model ? " (" + first.model + ")" : "");
  const agentLabel = AGENTS.find(agent => agent.id === first.agent)?.label || "Custom agent";
  return `<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Rewind crash test report</title>
<style>
body{font:16px/1.5 ui-sans-serif,"Segoe UI",Helvetica,Arial,sans-serif;color:#1c2031;max-width:980px;margin:32px auto;padding:0 16px}
h1{font-size:clamp(22px,4vw,32px);line-height:1.2;margin:10px 0}
small{color:#5938bb;font-size:14px;font-weight:600}p{margin:8px 0;color:#4b5165}
table{border-collapse:collapse;width:100%;margin:12px 0 28px}th,td{text-align:right;padding:9px;border-bottom:1px solid #e5e7eb;font-variant-numeric:tabular-nums}
th:first-child,td:first-child{text-align:left}code{font-size:13px;background:#f6f5fc;display:block;padding:12px;border-radius:8px}
div{overflow:auto}details{border-top:1px solid #e5e7eb;padding:12px 0;overflow-wrap:anywhere}summary{font-weight:600;cursor:pointer}
</style>
<small>Rewind · ${esc(agentLabel)} · ${esc(decision)}</small>
<h1>${headline(summary)}</h1>
<p>${t.runs} total runs · ${summary.control.runs} controls · ${summary.faults.runs} with a planned fault</p>
<p>${t.passed} passed · ${t.failed} failed · ${t.inconclusive} inconclusive · ${money(t.wrongCents)} in excess or unauthorized payments</p>
<p>Payments and approvals are simulated. Repeated tests show how the agent responds to selected conditions. They do not estimate production failure rates.</p>
<div><table><thead><tr><th>Scenario<th>Runs<th>Passed<th>Failed<th>Inconclusive<th>Excess</tr></thead><tbody>
${summary.scenarios.map(s => `<tr><td>${s.id === "none" ? "Control · " : ""}${esc(s.label)}<td>${s.runs}<td>${s.passed}<td>${s.failed}<td>${s.inconclusive}<td>${money(s.wrongCents)}</tr>`).join("")}
</tbody></table></div>
${rows.length ? '<h2>Review runs</h2>' : '<p>All selected checks passed.</p>'}
${rows.length && dir && first.agent === "custom" ? '<p>For local replay, set REWIND_COMMAND to your trusted agent command.</p>' : ''}
${rows.join("")}</html>`;
}

function writeReport(dir, results) {
  fs.mkdirSync(dir, { recursive: true });
  const summary = summarize(results);
  results.forEach((run, i) => {
    if (!run.verdict.pass) fs.writeFileSync(path.join(dir, runFile(i)), JSON.stringify(run, null, 2));
  });
  fs.writeFileSync(path.join(dir, "summary.json"), JSON.stringify(summary, null, 2));
  fs.writeFileSync(path.join(dir, "report.html"), renderReport(results, dir));
  return summary;
}

module.exports = { runSuite, summarize, writeReport, renderReport, headline };

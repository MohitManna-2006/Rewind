"use strict";
// Local demo server. A person approves the refund in the browser.

const fs = require("fs");
const http = require("http");
const path = require("path");
const { SCENARIOS, AGENTS, makeCase, runCase, replay, readJson } = require("./harness");
const { runSuite, writeReport } = require("./suite");

const REPORTS = path.join(__dirname, "..", "rewind-reports");

function createServer() {
  let session = { id: 0, status: "idle" };
  let suite = { status: "idle" };
  let answer = null;
  let abort = null;

  function begin(info, job) {
    if (abort) abort.abort();
    abort = new AbortController();
    answer = null;
    const mine = Object.assign({ id: session.id + 1, status: "running", events: [], pending: null, run: null }, info);
    session = mine;
    job(mine, abort.signal).then(function (out) {
      mine.run = out.run || out;
      mine.identical = out.identical;
      mine.status = "done";
    }, function (err) { mine.status = "failed"; mine.error = err.message; });
    return mine;
  }

  async function handle(req, res) {
    const send = function (code, body) {
      res.writeHead(code, { "Content-Type": "application/json", "Cache-Control": "no-store" });
      res.end(JSON.stringify(body));
    };
    // Only this machine's own page may use the server.
    if (!/^(127\.0\.0\.1|localhost)(:\d+)?$/.test(req.headers.host || "")) return send(403, { error: "local use only" });
    const route = req.method + " " + req.url.split("?")[0];

    if (route === "GET /") {
      res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
      return res.end(fs.readFileSync(path.join(__dirname, "ui.html")));
    }
    if (route === "GET /report") {
      const file = path.join(REPORTS, "demo-" + (req.url.indexOf("agent=safe") > 0 ? "safe" : "naive"), "report.html");
      if (!fs.existsSync(file)) return send(404, { error: "no report yet" });
      res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
      return res.end(fs.readFileSync(file));
    }
    if (route === "GET /api/state") return send(200, { session: session, suite: suite, scenarios: SCENARIOS, agents: AGENTS });

    if (req.method !== "POST") return send(404, { error: "not found" });
    if ((req.headers["content-type"] || "").indexOf("application/json") !== 0) return send(415, { error: "JSON only" });
    const body = await readJson(req);
    const agent = body.agent === "safe" ? "safe" : "naive";

    if (route === "POST /api/start") {
      if (!SCENARIOS.some(function (s) { return s.id === body.scenario; })) return send(400, { error: "unknown failure" });
      const input = makeCase(body.scenario, 1);
      begin({ mode: "live", agent: agent, scenario: body.scenario }, function (mine, signal) {
        return runCase({
          case: input, agent: agent, signal: signal, timeoutMs: 30 * 60 * 1000,
          onEvent: function (e) { mine.events.push(e); },
          approve: function (approval) {
            mine.pending = approval;
            return new Promise(function (resolve) {
              answer = function (yes) { mine.pending = null; answer = null; resolve(yes); };
            });
          }
        });
      });
      return send(200, { ok: true });
    }
    if (route === "POST /api/decide") {
      if (!answer || body.id !== session.id) return send(409, { error: "nothing to approve" });
      answer(body.approve === true);
      return send(200, { ok: true });
    }
    if (route === "POST /api/replay") {
      const saved = session.run;
      if (session.status !== "done") return send(409, { error: "no finished run to replay" });
      begin({ mode: "replay", agent: agent, scenario: saved.case.scenario, original: session.original || saved }, function (mine, signal) {
        return replay(mine.original, { agent: agent, signal: signal, onEvent: function (e) { mine.events.push(e); } });
      });
      return send(200, { ok: true });
    }
    if (route === "POST /api/suite") {
      if (suite.status === "running") return send(409, { error: "already running" });
      const mine = suite = { status: "running", agent: agent, done: 0, runs: 100 };
      runSuite({ runs: 100, agent: agent, onProgress: function (n) { mine.done = n; } }).then(function (results) {
        mine.summary = writeReport(path.join(REPORTS, "demo-" + agent), results);
        mine.status = "done";
      }).catch(function (err) { mine.status = "failed"; mine.error = err.message; });
      return send(200, { ok: true });
    }
    return send(404, { error: "not found" });
  }

  const server = http.createServer(function (req, res) {
    handle(req, res).catch(function () { if (!res.headersSent) res.writeHead(400); res.end('{"error":"bad request"}'); });
  });
  server.on("close", function () { if (abort) abort.abort(); });
  return server;
}

function start(port) {
  const server = createServer();
  return new Promise(function (resolve, reject) {
    server.on("error", reject);
    server.listen(port, "127.0.0.1", function () { resolve(server); });
  });
}

module.exports = { start: start };

"use strict";
// The public playground only launches the two bundled, rules-based agents.
// Arbitrary commands and model credentials belong in the developer's local CLI.
const crypto = require("node:crypto");
const fs = require("node:fs/promises");
const http = require("node:http");
const path = require("node:path");
const { SCENARIOS, AGENTS, makeCase, runCase, replay } = require("./harness");
const { runSuite, summarize, renderReport } = require("./suite");

const ROOT = path.join(__dirname, "..");
const MINUTE = 60_000;
const SESSION_TTL = 30 * MINUTE;
const MAX_SESSIONS = 128;
const MAX_WORKERS = 5;
const MIME = {
  ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
  ".svg": "image/svg+xml", ".png": "image/png", ".webp": "image/webp", ".woff2": "font/woff2", ".zip": "application/zip"
};
const FILES = new Map([
  ["/", "playground/index.html"], ["/legacy", "crashtest/ui.html"],
  ["/classic/", "index.html"], ["/classic/index.html", "index.html"],
  ["/marketplace.js", "marketplace.js"], ["/retail-fixture.js", "retail-fixture.js"],
  ["/classic/marketplace.js", "marketplace.js"], ["/classic/retail-fixture.js", "retail-fixture.js"],
  ["/dropdowns.js", "dropdowns.js"], ["/classic/dropdowns.js", "dropdowns.js"],
  ["/playground/rewind-sdk.zip", "playground/rewind-sdk.zip"]
]);
const INPUTS = new Map([
  ["/api/start", ["scenario", "agent", "amountCents"]],
  ["/api/decide", ["id", "approve"]],
  ["/api/replay", ["agent", "index", "sourceId", "sourceAgent"]],
  ["/api/reset", ["suite"]],
  ["/api/suite", ["agent", "runs", "amountCents"]]
]);

function publicHosts(env) {
  const entries = [env.REWIND_PUBLIC_HOSTS, env.RENDER_EXTERNAL_HOSTNAME, env.RAILWAY_PUBLIC_DOMAIN]
    .filter(Boolean).join(",").split(",").map(s => s.trim().toLowerCase()).filter(Boolean);
  if (entries.some(host => !/^[a-z0-9.-]+(:\d{1,5})?$/.test(host))) {
    throw new Error("Use a comma-separated list of hostnames without protocols or paths in REWIND_PUBLIC_HOSTS.");
  }
  return new Set(entries);
}

async function asset(url) {
  // The classic simulator already exposes a standalone engine between these markers.
  // Sharing it here keeps both marketplace views on the same implementation.
  if (url === "/playground/rewind-engine.js") {
    const html = await fs.readFile(path.join(ROOT, "index.html"), "utf8");
    const engine = html.match(/\/\* REWIND_ENGINE_START \*\/([\s\S]*?)\/\* REWIND_ENGINE_END \*\//);
    if (!engine) throw new Error("Missing simulator engine");
    return { content: engine[1], type: MIME[".js"] };
  }
  const name = FILES.get(url) || (/^\/playground\/[\w-]+\.(html|css|js|svg|png|webp|woff2)$/.test(url) && url.slice(1));
  if (!name) return null;
  return { content: await fs.readFile(path.join(ROOT, name)), type: MIME[path.extname(name)] };
}

async function readInput(req) {
  let length = 0;
  const parts = [];
  for await (const chunk of req) {
    length += chunk.length;
    if (length > 4096) return null;
    parts.push(chunk);
  }
  try { return JSON.parse(Buffer.concat(parts).toString() || "{}"); } catch { return null; }
}

function emptyRun(id) { return { id, status: "idle", events: [], pending: null, run: null }; }

function reset(visitor, clearSuite) {
  visitor.liveAbort?.abort();
  visitor.liveAbort = null;
  visitor.answer = null;
  visitor.session = emptyRun(visitor.session.id + 1);
  if (clearSuite) {
    visitor.suiteAbort?.abort();
    visitor.suiteAbort = null;
    visitor.suite = { status: "idle" };
    visitor.checks.clear();
  }
}

function createServer(hosts = publicHosts(process.env)) {
  // Single-process, bounded in-memory storage. No browser data goes to disk.
  const visitors = new Map();
  const hosted = hosts.size > 0;
  let active = 0;
  let budget = 0;
  let budgetStart = Date.now();

  function expire() {
    for (const [key, visitor] of visitors) {
      if (Date.now() - visitor.seen > SESSION_TTL) {
        reset(visitor, true);
        visitors.delete(key);
      }
    }
  }
  const gc = setInterval(expire, MINUTE).unref();

  function visitorFor(req, res, local) {
    const cookie = local ? "rewind" : "__Host-rewind";
    const token = (req.headers.cookie || "").split(/;\s*/).find(s => s.startsWith(cookie + "="))?.slice(cookie.length + 1);
    const now = Date.now();
    let visitor = visitors.get(token);
    if (!visitor || now - visitor.seen > SESSION_TTL) {
      if (visitors.size >= MAX_SESSIONS) expire();
      if (visitors.size >= MAX_SESSIONS) {
        // Prefer reclaiming an inactive browser over interrupting any run.
        const available = [...visitors.entries()].filter(([,v]) =>
          v.session.status !== "running" && v.suite.status !== "running" && now - v.seen > MINUTE
        ).sort((a, b) => a[1].seen - b[1].seen);
        if (!available.length) return null;
        visitors.delete(available[0][0]);
      }
      const key = crypto.randomBytes(32).toString("hex");
      visitor = { session: emptyRun(0), suite: { status: "idle" }, checks: new Map(), started: now, jobs: 0, lastLargeBatch: 0 };
      visitors.set(key, visitor);
      res.setHeader("Set-Cookie", cookie + "=" + key + "; Path=/; HttpOnly; SameSite=Strict" + (local ? "" : "; Secure"));
    }
    visitor.seen = now;
    return visitor;
  }

  // Reserve worker slots before launching. Return them only when processes exit,
  // even on reset, timeout or a disconnect. A suite has at most two workers.
  function reserve(visitor, runs) {
    const slots = runs > 1 ? 2 : 1;
    if (active + slots > MAX_WORKERS) return false;
    const now = Date.now();
    if (now - budgetStart > MINUTE) { budgetStart = now; budget = 0; }
    if (now - visitor.started > MINUTE) { visitor.started = now; visitor.jobs = 0; }
    if (hosted && (visitor.jobs >= 36 || budget + runs > 450 ||
        (runs === 100 && now - visitor.lastLargeBatch < MINUTE))) return false;
    active += slots;
    budget += runs;
    visitor.jobs++;
    if (runs === 100) visitor.lastLargeBatch = now;
    return true;
  }

  async function begin(visitor, agent, input, original) {
    reset(visitor, false);
    const mine = visitor.session;
    const abort = visitor.liveAbort = new AbortController();
    Object.assign(mine, { mode: original ? "replay" : "live", agent, scenario: input.scenario,
      amountCents: input.ticket.amountCents, status: "running", original });
    const options = { agent, signal: abort.signal, onEvent: event => mine.events.push(event) };
    try {
      if (original) {
        const result = await replay(original, options);
        mine.run = result.run;
        mine.identical = result.identical;
      } else {
        mine.run = await runCase({ ...options, case: input, timeoutMs: 5 * MINUTE, approve(approval) {
          if (abort.signal.aborted) return false;
          mine.pending = approval;
          return new Promise(resolve => {
            visitor.answer = yes => { mine.pending = null; visitor.answer = null; resolve(yes); };
          });
        } });
      }
      mine.status = "done";
    } catch {
      mine.status = "failed";
      mine.error = "Could not run this agent. Please try again.";
    } finally {
      mine.pending = null;
      if (visitor.session === mine) { visitor.answer = null; visitor.liveAbort = null; }
      active--;
    }
  }

  async function batch(visitor, agent, runs, amountCents) {
    const mine = visitor.suite = { status: "running", agent, done: 0, runs };
    const abort = visitor.suiteAbort = new AbortController();
    try {
      const results = await runSuite({ agent, runs, amountCents, parallel: 2, signal: abort.signal,
        onProgress: n => { mine.done = n; } });
      mine.summary = summarize(results);
      mine.results = results;
      mine.status = "done";
      // Retain the last five dashboard checks for each agent. A separate
      // 100-run report must never replace the small set used for inspection.
      if (visitor.suite === mine && runs === 5) visitor.checks.set(agent, results);
    } catch {
      mine.status = "failed";
      mine.error = "Could not complete the checks. Please try again.";
    } finally {
      if (visitor.suite === mine) visitor.suiteAbort = null;
      active -= 2;
    }
  }

  async function handle(req, res) {
    const url = req.url.split("?")[0];
    const read = req.method === "GET" || req.method === "HEAD";
    const send = (status, data, type = "application/json") => {
      res.writeHead(status, { "Content-Type": type });
      res.end(req.method === "HEAD" ? "" : type === "application/json" ? JSON.stringify(data) : data);
    };
    const fail = (code, error) => send(code, { error });
    const busy = () => {
      res.setHeader("Retry-After", "60");
      return fail(429, "The playground is busy. Please try again in a minute.");
    };
    const host = (req.headers.host || "").toLowerCase();
    const local = /^(127\.0\.0\.1|localhost|\[::1\])(:\d{1,5})?$/.test(host);
    const classic = url.startsWith("/classic/") || url === "/legacy";
    res.setHeader("X-Content-Type-Options", "nosniff");
    res.setHeader("Referrer-Policy", "same-origin");
    res.setHeader("Cache-Control", "no-store");
    res.setHeader("Content-Security-Policy", "default-src 'self'; base-uri 'none'; frame-ancestors 'self'; object-src 'none'; " +
      "img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'" + (classic ? " 'unsafe-inline'" : ""));
    if (read && url === "/healthz") return send(200, { ok: true });
    if (!local && !hosts.has(host)) return fail(403, "Host not allowed");
    if (req.method === "POST") {
      if ((req.headers.origin || !local) && req.headers.origin !== (local ? "http://" : "https://") + host) {
        return fail(403, "Origin not allowed");
      }
      if (!INPUTS.has(url)) return fail(404, "Unknown endpoint");
      if (!/^application\/json(?:\s*;|$)/i.test(req.headers["content-type"] || "")) return fail(415, "JSON only");
    } else if (read) {
      if (url === "/classic") { res.writeHead(302, { Location: "/classic/" }); return res.end(); }
      if (url !== "/api/state" && url !== "/report") {
        const file = await asset(url);
        if (!file) return fail(404, "File not found");
        // Establish the session before the page can issue concurrent API requests.
        if (req.method === "GET" && ["/", "/playground/index.html", "/legacy"].includes(url) &&
          !visitorFor(req, res, local)) return busy();
        if (file.type === MIME[".zip"]) res.setHeader("Content-Disposition", 'attachment; filename="rewind-sdk.zip"');
        return send(200, file.content, file.type);
      }
    } else return fail(405, "Method not allowed");

    const body = read ? null : await readInput(req);
    if (!read && (!body || typeof body !== "object" || Array.isArray(body) ||
        Object.keys(body).some(key => !INPUTS.get(url).includes(key)))) return fail(400, "Invalid request");
    const visitor = visitorFor(req, res, local);
    if (!visitor) return busy();
    const { session, suite } = visitor;
    if (url === "/api/state") return send(200, { session, suite, scenarios: SCENARIOS, agents: AGENTS });
    if (url === "/report") {
      if (suite.status !== "done") return fail(404, "No report yet");
      return send(200, renderReport(suite.results), MIME[".html"]);
    }

    const { agent = "naive", amountCents, runs = 5 } = body;
    if (!AGENTS.some(a => a.id === agent)) return fail(400, "Unknown agent");
    if (amountCents !== undefined && ![5000, 25000, 100000].includes(amountCents)) return fail(400, "Unknown amount");
    if (url === "/api/start") {
      if (!SCENARIOS.some(s => s.id === body.scenario)) return fail(400, "Unknown failure");
      if (!reserve(visitor, 1)) return busy();
      begin(visitor, agent, makeCase(body.scenario, 1, amountCents));
      return send(200, { ok: true, id: visitor.session.id });
    } else if (url === "/api/decide") {
      if (typeof body.approve !== "boolean") return fail(400, "Select approve or decline");
      if (!visitor.answer || body.id !== session.id) return fail(409, "Nothing to approve");
      visitor.answer(body.approve);
    } else if (url === "/api/reset") {
      reset(visitor, body.suite === true);
    } else if (url === "/api/replay") {
      let original;
      if (body.index !== undefined) {
        const results = body.sourceAgent === undefined ? suite.results : visitor.checks.get(body.sourceAgent);
        if (body.sourceAgent !== undefined && !results) return fail(409, "These checks have expired. Run the suite again.");
        if (!Number.isInteger(body.index) || !results?.[body.index]) return fail(400, "Unknown check");
        original = results[body.index];
      } else {
        if (body.sourceId !== undefined && body.sourceId !== session.id) return fail(409, "This run has changed. Start the refund again.");
        if (session.status !== "done") return fail(409, "No finished run to replay");
        original = session.original || session.run;
      }
      if (!reserve(visitor, 1)) return busy();
      begin(visitor, agent, original.case, original);
      return send(200, { ok: true, id: visitor.session.id });
    } else if (url === "/api/suite") {
      if (suite.status === "running") return fail(409, "Checks already running");
      if (![5, 100].includes(runs)) return fail(400, "Choose 5 or 100 checks");
      if (!reserve(visitor, runs)) return busy();
      batch(visitor, agent, runs, amountCents);
    }
    return send(200, { ok: true });
  }

  const server = http.createServer({ requestTimeout: 15_000, headersTimeout: 10_000 }, (req, res) => {
    handle(req, res).catch(err => {
      if (res.headersSent) return res.end();
      res.writeHead(err.code === "ENOENT" ? 404 : 500, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ error: err.code === "ENOENT" ? "File not found" : "Request failed" }));
    });
  });
  server.on("close", () => {
    clearInterval(gc);
    for (const visitor of visitors.values()) reset(visitor, true);
    visitors.clear();
  });
  return server;
}

function start(port = Number(process.env.PORT || 4310)) {
  const hosts = publicHosts(process.env);
  const server = createServer(hosts);
  return new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(port, hosts.size ? "0.0.0.0" : "127.0.0.1", () => resolve(server));
  });
}

module.exports = { start, createServer };

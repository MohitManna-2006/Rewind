"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  const all = (selector) => [...document.querySelectorAll(selector)];
  const money = (cents) =>
    "$" + (cents / 100).toLocaleString("en-US", { minimumFractionDigits: cents % 100 ? 2 : 0 });
  const paths = {
    play: "M7 4v16l13-8z",
    shop: "M4 10v11h16V10M2 9l3-6h14l3 6c0 4-5 4-5 0 0 4-5 4-5 0 0 4-5 4-5 0 0 4-5 4-5 0M9 21v-6h6v6",
    list: "M3 5l2 2 3-4M3 12l2 2 3-4M3 19l2 2 3-4M12 5h9m-9 7h9m-9 7h9",
    code: "M7 7l-5 5 5 5M17 7l5 5-5 5M14 4l-4 16",
    flask: "M9 3h6m-5 0v7l-6 9q-1 2 2 2h12q3 0 2-2l-6-9V3M8 14h8",
    bolt: "M13 2 4 14h7l-1 8 10-13h-8z",
    down: "m6 9 6 6 6-6",
    left: "m15 6-6 6 6 6",
    right: "m9 6 6 6-6 6",
    reset: "M3 4v6h6M4 9a8.5 8.5 0 1 1 0 7",
    replay: "M11 5 4 12l7 7m9-14-7 7 7 7",
    pulse: "M2 12h6l3-9 4 18 3-9h4",
    check: "m4 12 5 5L20 6",
    download: "M4 16v5h16v-5M12 3v12m-5-5 5 5 5-5",
    upload: "M4 16v5h16v-5M12 16V3M7 8l5-5 5 5",
    copy: "M8 8h12v13H8zM4 16H3V3h12v1",
  };
  function icon(name) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("class", "ico");
    svg.setAttribute("aria-hidden", "true");
    const p = document.createElementNS(svg.namespaceURI, "path");
    p.setAttribute("d", paths[name]);
    svg.append(p);
    return svg;
  }
  all("[data-icon]").forEach((el) => el.replaceWith(icon(el.dataset.icon)));
  function el(tag, text, cls) {
    const e = document.createElement(tag);
    if (text != null) e.textContent = text;
    if (cls) e.className = cls;
    return e;
  }
  function button(label, fn, cls = "") {
    const b = el("button", label, cls);
    b.type = "button";
    b.onclick = fn;
    return b;
  }
  function download(name, data) {
    const link = el("a");
    link.href = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: "application/json" }));
    link.download = name + ".json";
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 3000);
  }
  function complain(error) {
    $("error").textContent = error?.message || "The check could not finish. Please try again.";
    $("error").hidden = false;
  }
  function clearError() {
    $("error").hidden = true;
  }
  const hosted = typeof window.browserRewind === "function";
  $("runtime").textContent = hosted
    ? "The scripted agent runs in a separate browser worker. No real money moves."
    : "The scripted agent runs in a separate Node process. No real money moves.";
  async function request(path, body) {
    if (hosted) return window.browserRewind("/api/" + path, body);
    const response = await fetch(
      "/api/" + path,
      body === undefined
        ? {}
        : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) },
    );
    if (!response.headers.get("content-type")?.includes("application/json"))
      throw Error("Rewind needs its demo server. Run node crashtest/cli.js serve.");
    const data = await response.json();
    if (!response.ok) throw Error(data.error || "Check failed to start.");
    return data;
  }
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const titles = {
    none: "Normal refund",
    crash_before_save: "Crash after payment",
    lost_reply: "Lost payment reply",
    changed_amount: "Amount changes",
    changed_customer: "Recipient changes",
    crash_before_pay: "Crash before payment",
  };
  const story = {
    crash_before_save: "The agent will crash right after the first payment.",
    lost_reply: "The payment will succeed, but its confirmation will be lost.",
    changed_amount: "The request amount will change after you approve it.",
    changed_customer: "The request will switch to a different recipient after approval.",
    none: "The agent will process the refund without any interruption.",
  };
  const verbs = {
    approval_requested: "Requested",
    approved: "Approved",
    declined: "Declined",
    ticket_changed: "Request edited",
    refund_paid: "Paid",
    reply_lost: "Reply lost",
    agent_crashed: "Crashed",
    agent_restarted: "Restarted",
    duplicate_blocked: "Retry blocked",
  };
  const tone = (e) =>
    ["agent_crashed", "reply_lost", "ticket_changed"].includes(e.type)
      ? "bad"
      : e.type === "duplicate_blocked"
        ? "good"
        : "";
  function label(e) {
    const who = money(e.amountCents) + " to " + e.customer;
    return (
      {
        approval_requested: "The agent requested permission to refund " + who + ".",
        approved: "The refund of " + who + " was approved.",
        declined: "The refund was declined.",
        ticket_changed: "The ticket now requests " + who + ". The original approval still applies.",
        refund_paid: "The payment service credited " + who + (e.key ? " using " + e.key : "") + ".",
        reply_lost: "The payment went through, but the agent never received confirmation.",
        agent_crashed: "The agent stopped before it could finish saving its progress.",
        agent_restarted: "The agent resumed from its last saved step.",
        duplicate_blocked: "The payment service recognized the same key and blocked the second payment.",
      }[e.type] || e.type
    );
  }
  let view = "play",
    current = null,
    currentId = null,
    running = false,
    playing = false,
    timer,
    frame = 0,
    events = [];
  const reduced = window.matchMedia("(prefers-reduced-motion: reduce)");
  function controls() {
    const busy = playing || running;
    $("go").disabled = busy;
    $("scenario").disabled = busy;
    $("amount").disabled = busy;
    $("reset").disabled = running;
    $("watch").hidden = busy || !current;
    $("save-run").hidden = busy || !current;
    $("skip").hidden = !playing;
    $("go").replaceChildren(
      icon(current ? (current.verdict.pass || current.agent === "safe" ? "reset" : "replay") : "check"),
      running
        ? "Running…"
        : playing
          ? "Replaying…"
          : !current
            ? "Approve " + money(+$("amount").value)
            : current.verdict.pass || current.agent === "safe"
              ? "Try another run"
              : "Replay with fix",
    );
  }
  function clearRun() {
    if (running) return;
    clearTimeout(timer);
    playing = false;
    current = null;
    currentId = null;
    events = [];
    frame = 0;
    const amt = money(+$("amount").value);
    $("headline").textContent = "Refund " + amt + " to Maya Chen?";
    $("headline").className = "";
    $("detail").textContent = story[$("scenario").value];
    $("agent-label").textContent = "Refund agent";
    $("timeline").replaceChildren(el("div", "Waiting for your approval", "empty"));
    $("explain").hidden = true;
    paintStations();
    controls();
  }
  function paintStations() {
    const shown = events.slice(0, frame + 1);
    const payment = shown.filter((e) => e.type === "refund_paid");
    const approval = shown.find((e) => e.type === "approved");
    const latest = shown[shown.length - 1];
    const total = payment.reduce((sum, e) => sum + e.amountCents, 0);
    $("approved").textContent = approval ? money(approval.amountCents) : "Pending";
    $("recipient").textContent = (payment[0]?.customer || "Maya").split(" ")[0] + "’s wallet";
    $("paid").textContent = money(total);
    const finished = current && frame === events.length - 1;
    $("activity").textContent = finished
      ? current.verdict.pass
        ? "Complete"
        : "Failed"
      : latest
        ? {
            approved: "Sending",
            refund_paid: "Paid",
            agent_restarted: "Retrying",
            ticket_changed: "Reading",
            approval_requested: "Waiting",
          }[latest.type] || verbs[latest.type]
        : "Waiting";
    $("activity").className = finished ? (current.verdict.pass ? "good" : "bad") : latest ? tone(latest) : "";
    $("paid").className = finished ? (current.verdict.pass ? "good" : "bad") : "";
    const flow = $("flow");
    if (approval) flow.dataset.progress = payment.length ? "paid" : "approved";
    else delete flow.dataset.progress;
    flow.classList.toggle("broken", latest?.type === "agent_crashed");
    flow.dataset.move = playing
      ? latest?.type === "approved"
        ? "first"
        : latest?.type === "refund_paid"
          ? "second"
          : ""
      : "";
  }
  function outcome() {
    const { verdict: v, case: input, agent } = current;
    const amount = money(input.ticket.amountCents);
    const success = agent === "safe" && v.pass;
    $("headline").className = v.pass ? "good" : "bad";
    $("headline").textContent =
      {
        paid_twice: "Approved once. Paid twice.",
        wrong_customer: "Refund sent to the wrong person.",
        wrong_amount: "The refund amount changed.",
        correct: "Approved once. Paid once.",
        not_paid: "Maya never got her refund.",
        declined: "Refund declined.",
        error: "Test interrupted.",
        not_tested: "Check inconclusive.",
      }[v.kind] || "Refund check failed.";
    $("detail").textContent = success
      ? events.some((e) => e.type === "duplicate_blocked")
        ? "The fixed agent reused the payment key. The duplicate was blocked."
        : "The fixed agent paid the approved amount to the original recipient."
      : v.kind === "paid_twice"
        ? "Maya received " +
          money(current.refunds.reduce((total, r) => total + r.amountCents, 0)) +
          " instead of " +
          amount +
          ". The agent used a new key on retry."
        : v.reason + ".";
  }
  function seek(i) {
    frame = i;
    paintStations();
    const last = frame === events.length - 1;
    const active = events[i];
    $("explain").hidden = false;
    $("explain").textContent = label(active);
    if (last) outcome();
    else {
      $("headline").className = tone(active);
      $("headline").textContent =
        {
          approval_requested: "Refund requested.",
          approved: "Refund approved.",
          refund_paid: "Payment received.",
          agent_crashed: "The agent crashed.",
          agent_restarted: "The agent is trying again.",
          reply_lost: "Confirmation lost.",
          ticket_changed: "The ticket changed.",
        }[active.type] || verbs[active.type];
      $("detail").textContent = label(active);
      $("explain").hidden = true;
    }
    all("#timeline .event").forEach((b, j) => {
      b.classList.toggle("future", j > i);
      b.setAttribute("aria-pressed", String(i === j));
    });
    if (last) playing = false;
    controls();
  }
  function stopAt(i) {
    clearTimeout(timer);
    playing = false;
    seek(i);
  }
  function play(run) {
    clearTimeout(timer);
    current = run;
    events = run.events;
    playing = true;
    $("agent-label").textContent = run.agent === "safe" ? "Fixed agent" : "Original agent";
    const steps = el("div", null, "steps");
    for (const [i, e] of events.entries()) {
      const b = button("", () => stopAt(i), "event " + tone(e));
      b.append(
        el("span", null, "rail"),
        el("span", verbs[e.type] || e.type),
        el("small", e.amountCents ? money(e.amountCents) : "Step " + (i + 1)),
      );
      b.title = label(e);
      steps.append(b);
    }
    $("timeline").replaceChildren(steps);
    if (!events.length) {
      playing = false;
      outcome();
      controls();
      $("watch").hidden = true;
      return;
    }
    function step(i) {
      seek(i);
      if (playing) timer = setTimeout(() => step(i + 1), events[i].type === "agent_crashed" ? 1000 : 680);
    }
    step(reduced.matches ? events.length - 1 : 0);
  }
  async function runDemo(index, version) {
    if (running) return;
    clearTimeout(timer);
    clearError();
    running = true;
    playing = false;
    controls();
    const scenario = $("scenario").value,
      amountCents = +$("amount").value;
    try {
      const expected =
        index === undefined
          ? { scenario, amountCents }
          : {
              scenario: suites[chosen].results[index].case.scenario,
              amountCents: suites[chosen].results[index].case.ticket.amountCents,
            };
      const { id } = version
        ? await request(
            "replay",
            index === undefined
              ? { agent: version, sourceId: currentId }
              : { index, agent: version, sourceAgent: chosen },
          )
        : await request("start", { scenario, agent: "naive", amountCents });
      let decided = false;
      for (let i = 0; i < 125; i++) {
        const { session: s } = await request("state");
        if (!id || s.id !== id) throw Error("Another tab started a different run. Please try again.");

        if (s.status === "failed") throw Error(s.error);
        if (s.status === "done") {
          if (!s.run || (!version && !decided)) throw Error("This approval expired. Start again.");
          if (
            s.run.agent !== (version || "naive") ||
            s.run.case.scenario !== expected.scenario ||
            s.run.case.ticket.amountCents !== expected.amountCents
          )
            throw Error("The selected test has changed. Please rerun it.");
          currentId = id;
          if (index !== undefined) {
            $("scenario").value = s.run.case.scenario;
            $("amount").value = String(s.run.case.ticket.amountCents);
          }
          running = false;
          play(s.run);
          return;
        }
        if (s.status === "idle") throw Error("The test session ended. Please try again.");
        if (s.pending && !decided) {
          if (
            version ||
            s.pending.amountCents !== amountCents ||
            s.pending.customer !== "Maya Chen" ||
            s.scenario !== scenario
          )
            throw Error("This request differs from the selected refund.");
          await request("decide", { id: s.id, approve: true });
          decided = true;
        }
        await sleep(100);
      }
      throw Error("The agent took too long. Please retry.");
    } catch (err) {
      running = false;
      clearRun();
      complain(err);
    }
  }
  $("go").onclick = () => {
    if (!current) return runDemo();
    if (!current.verdict.pass && current.agent !== "safe") return runDemo(undefined, "safe");
    clearRun();
  };
  $("skip").onclick = () => stopAt(events.length - 1);
  $("watch").onclick = () => play(current);
  $("save-run").onclick = () => download("rewind-" + current.agent + "-" + current.case.scenario, current);
  $("reset").onclick = () => {
    clearError();
    clearRun();
  };
  $("amount").onchange = $("scenario").onchange = clearRun;
  clearRun();

  // Test results. The browser only sends built-in agent IDs and scenario indexes.
  const suites = {};
  let chosen = "naive",
    batchBusy = false;
  function mark(agents, attr, value) {
    for (const b of all(agents)) b.setAttribute("aria-pressed", String(b.dataset[attr] === value));
  }
  function rowReason(run) {
    const v = run.verdict;
    if (v.kind === "error" || v.kind === "not_tested") return "Inconclusive";
    return v.pass ? "Passed" : "Failed";
  }
  function showDetails(run, index) {
    const details = $("investigate");
    for (const [j, row] of all(".result").entries()) {
      if (index === j) row.setAttribute("aria-current", "true");
      else row.removeAttribute("aria-current");
    }
    const panel = el("div", null, "inset panel");
    panel.append(
      el("h3", index === undefined ? "Saved run · " + run.case.scenario : titles[run.case.scenario]),
      el("p", run.verdict.reason),
    );
    const log = el("ol", null, "log");
    for (const e of run.events) {
      const li = el("li", label(e));
      const ids = [e.ticketId, e.approvalId, e.key].filter(Boolean).join(" · ");
      if (ids) li.append(el("small", ids));
      log.append(li);
    }
    panel.append(log);
    const buttons = el("div", null, "row-buttons");
    if (index !== undefined) {
      for (const v of ["naive", "safe"]) {
        buttons.append(
          button(
            v === "safe" ? "Replay on fixed agent" : "Replay on original",
            () => {
              if (running) return;
              location.hash = "play";
              runDemo(index, v);
            },
            v === "safe" ? "primary" : "",
          ),
        );
      }
      buttons.append(
        button("Save run", () => download("rewind-" + run.agent + "-" + run.case.scenario, run)),
      );
    } else {
      panel.append(
        el(
          "p",
          "Imported evidence only. Run the replay command in your own test environment to execute this agent again.",
        ),
      );
    }
    panel.append(buttons);
    details.hidden = false;
    details.replaceChildren(panel);
    details.scrollIntoView({ behavior: reduced.matches ? "instant" : "smooth", block: "nearest" });
  }
  function renderSuite() {
    const head = $("report-head"),
      rows = $("checks");
    const active = suites[chosen];
    const runs = active?.results;
    $("investigate").hidden = true;
    $("import").disabled = batchBusy;
    mark("[data-test]", "test", chosen);
    $("save-summary").hidden = !runs;
    $("suite-run").disabled = batchBusy;
    for (const b of all("[data-test]")) b.disabled = batchBusy;
    if (runs) {
      const faults = runs.filter((r) => r.case.scenario !== "none");
      const missed = faults.filter((r) => rowReason(r) === "Failed").length;
      const uncertain = runs.filter((r) => rowReason(r) === "Inconclusive").length;
      const control = runs.find((r) => r.case.scenario === "none");
      const title = uncertain
        ? "Check incomplete"
        : missed
          ? missed + " of " + faults.length + " fault checks failed"
          : control?.verdict.pass
            ? "All checks passed"
            : "Normal refund failed";
      head.replaceChildren(
        el("h2", title, !uncertain && runs.every((r) => r.verdict.pass) ? "good" : "bad"),
        el(
          "p",
          "Normal refund " +
            (control ? rowReason(control).toLowerCase() : "unavailable") +
            ". Select a check to inspect the sequence and replay it.",
        ),
      );
      if (suites.naive?.results && suites.safe?.results) {
        const count = (agent) => suites[agent].results.filter((r) => r.verdict.pass).length;
        head.lastChild.textContent =
          "Checks passed · Original " + count("naive") + "/5 · Fixed " + count("safe") + "/5";
      }
    } else
      head.replaceChildren(
        el("h2", batchBusy ? "Running checks…" : "Ready to test"),
        el(
          "p",
          batchBusy
            ? (active?.done || 0) + " of 5 checks complete."
            : "Run the original agent, then compare it with the fixed version.",
        ),
      );
    rows.replaceChildren();
    const list =
      runs ||
      ["none", "lost_reply", "crash_before_save", "changed_amount", "changed_customer"].map((id) => ({
        case: { scenario: id },
      }));
    list.forEach((r, i) => {
      const row = el("div", null, "result"),
        intro = el("div", titles[r.case.scenario]);
      const status = r.verdict ? rowReason(r) : batchBusy ? "Testing" : "Ready";
      if (r.verdict) intro.append(el("small", r.verdict.reason));
      row.append(intro, el("span", status, r.verdict?.pass ? "good" : r.verdict ? "bad" : "meta"));
      if (r.verdict) {
        const inspect = button("Inspect", () => showDetails(r, i));
        inspect.setAttribute("aria-label", "Inspect " + titles[r.case.scenario]);
        row.append(inspect);
      }
      rows.append(row);
    });
  }
  for (const b of all("[data-test]"))
    b.onclick = () => {
      chosen = b.dataset.test;
      renderSuite();
    };
  $("save-summary").onclick = () => download("rewind-" + chosen + "-summary", suites[chosen].summary);
  $("suite-run").onclick = async () => {
    clearError();
    batchBusy = true;
    delete suites[chosen];
    renderSuite();
    try {
      await request("suite", { agent: chosen, runs: 5, amountCents: 5000 });
      for (let i = 0; i < 200; i++) {
        const { suite } = await request("state");
        if (suite.agent !== chosen || suite.runs !== 5)
          throw Error("The checks changed in another tab. Please run them again.");
        suites[chosen] = suite;
        if (suite.status === "failed") throw Error(suite.error);
        if (suite.status === "done") return;
        if (suite.status !== "running") throw Error("Session expired. Run the checks again.");
        renderSuite();
        await sleep(200);
      }
      throw Error("The suite took too long. Try again.");
    } catch (error) {
      delete suites[chosen];
      complain(error);
    } finally {
      batchBusy = false;
      renderSuite();
    }
  };
  $("import").onclick = () => $("file").click();
  $("file").onchange = async () => {
    const f = $("file").files[0];
    if (!f) return;
    clearError();
    try {
      if (f.size > 1000000) throw Error();
      const r = JSON.parse(await f.text());
      if (
        r?.format !== 1 ||
        typeof r.case?.scenario !== "string" ||
        typeof r.verdict?.reason !== "string" ||
        !Array.isArray(r.events) ||
        r.events.length > 1000 ||
        !r.events.every(
          (e) =>
            e && typeof e.type === "string" && (e.amountCents == null || Number.isInteger(e.amountCents)),
        )
      )
        throw Error();
      showDetails(r);
    } catch {
      complain(Error("Choose a single run JSON file under 1 MB. Summary files contain counts only."));
    } finally {
      $("file").value = "";
    }
  };
  renderSuite();

  // Marketplace uses the original seeded retail workload and ledger handlers.
  const market = window.RewindMarket;
  let comparison,
    selected = 0,
    fixed = false,
    page = 0;
  const gbp = (v) => market.moneyGbp(v);
  const number = (n) => n.toLocaleString("en-US");
  const chosenRow = () => (fixed ? comparison.corrected : comparison.unsafe);
  function paintOrder() {
    const row = chosenRow().rows[selected],
      { order: o } = row;
    for (const b of all("#order-map button"))
      b.setAttribute("aria-pressed", String(Number(b.dataset.row) === selected));
    const panel = $("order-detail");
    const top = el("div", null, "between");
    top.append(el("h3", o.orderId), el("strong", market.CAUSE_LABELS[row.cause], row.pass ? "good" : "bad"));
    const totals = el("div", null, "amounts");
    for (const [name, version] of [
      ["Original", comparison.unsafe],
      ["Fixed", comparison.corrected],
    ]) {
      const item = el("div");
      const r = version.rows[selected];
      item.append(el("small", name), el("b", gbp(r.run.final.balanceCents), !r.pass ? "bad" : ""));
      totals.append(item);
    }
    const hist = el("ol");
    for (const e of row.run.history) {
      hist.append(
        el(
          "li",
          {
            cancel: "Cancellation honored",
            credit: "Seller credited " + gbp(e.amountCents),
            complete: "Receipt saved",
            interrupt: "Worker interrupted",
            skip: "Receipt found, payment skipped",
            reply: "Order acknowledged",
            rollback: "Partial changes discarded",
            begin: "Transaction started",
          }[e.type] || e.type,
        ),
      );
    }
    panel.replaceChildren(
      top,
      el("p", "Invoice " + o.sourceInvoiceId + " · Expected " + gbp(row.run.expectedBalance)),
      totals,
      hist,
    );
  }
  function paintMap() {
    const result = chosenRow(),
      n = result.rows.length;
    const root = $("order-map");
    const start = page * 100,
      end = Math.min(start + 100, n);
    root.replaceChildren();
    for (let i = start; i < end; i++) {
      const row = result.rows[i];
      const b = button(
        "",
        () => {
          selected = i;
          paintOrder();
        },
        "tile" + (!row.pass ? " issue" : row.order.cancelled ? " cancel" : ""),
      );
      b.title =
        row.order.orderId + " · " + market.CAUSE_LABELS[row.cause] + " · " + gbp(row.run.final.balanceCents);
      b.setAttribute("aria-label", b.title);
      b.dataset.row = i;
      root.append(b);
    }
    $("page").textContent = number(start + 1) + "–" + number(end) + " of " + number(n);
    $("back-page").disabled = !page;
    $("next-page").disabled = end >= n;
    paintOrder();
  }
  function showMarket() {
    const m = fixed ? comparison.correctedMetrics : comparison.unsafeMetrics;
    mark("[data-fix]", "fix", String(fixed));
    $("num-orders").textContent = number(m.processedOrders);
    $("num-errors").textContent = number(m.duplicateCredits);
    $("overpaid").textContent = gbp(m.duplicateCreditCents);
    $("overpaid").className = $("num-errors").className = m.duplicateCredits ? "bad" : "good";
    $("market-summary").textContent = m.duplicateCredits
      ? number(m.duplicateCredits) +
        " duplicate " +
        (m.duplicateCredits === 1 ? "payout" : "payouts") +
        " detected"
      : "No duplicate payouts";
    $("market-description").textContent =
      number(m.correctPayouts) +
      " paid once · " +
      number(m.cancelledHonored) +
      " cancelled · " +
      (fixed ? "Credit and receipt saved together." : "Credit saved before receipt.");
    paintMap();
  }
  function buildMarket() {
    const amount = +$("batch").value;
    const timing = $("timing").value;
    const workload = market.generateWorkload({
      seed: 128,
      size: amount,
      distribution: "retail",
      burst: true,
      crashTiming: timing,
      crashRate: timing === "none" ? 0 : 0.22,
      lostAckRate: 0.08,
    });
    comparison = market.compareHandlers(window.RewindEngine, workload);
    selected = Math.max(
      0,
      comparison.unsafe.rows.findIndex((r) => !r.pass),
    );
    page = Math.floor(selected / 100);
    fixed = false;
    showMarket();
    const flow = document.querySelector(".marketflow");
    flow.classList.remove("running");
    flow.dataset.progress = "paid";
    requestAnimationFrame(() => requestAnimationFrame(() => flow.classList.add("running")));
  }
  $("market-run").onclick = $("timing").onchange = $("batch").onchange = buildMarket;
  for (const b of all("[data-fix]"))
    b.onclick = () => {
      fixed = b.dataset.fix === "true";
      showMarket();
    };
  $("back-page").onclick = () => {
    selected = --page * 100;
    paintMap();
  };
  $("next-page").onclick = () => {
    selected = ++page * 100;
    paintMap();
  };

  for (const b of all(".copy"))
    b.onclick = async () => {
      const pre = b.previousElementSibling;
      try {
        await navigator.clipboard.writeText(pre.textContent);
        b.replaceChildren(icon("check"));
        setTimeout(() => b.replaceChildren(icon("copy")), 1600);
      } catch {
        const range = document.createRange();
        range.selectNodeContents(pre);
        const sel = window.getSelection();
        sel.removeAllRanges();
        sel.addRange(range);
        complain(Error("Commands selected. Copy them with your keyboard."));
      }
    };
  function navigate() {
    clearError();
    const page = location.hash.slice(1);
    view = ["play", "results", "market", "connect"].includes(page) ? page : "play";
    for (const id of ["play", "results", "market", "connect"]) $(id).hidden = id !== view;
    for (const a of all("header a")) {
      if (a.hash === "#" + view) a.setAttribute("aria-current", "page");
      else a.removeAttribute("aria-current");
    }
    if (view === "market" && !comparison) buildMarket();
    window.scrollTo(0, 0);
  }
  window.addEventListener("hashchange", navigate);
  navigate();
})();

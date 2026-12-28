(function (root) {
  "use strict";

  const SIZES = [10, 100, 1000, 10000];
  const CAUSE_LABELS = {
    "duplicate-credit": "Duplicate credit",
    "missing-credit": "Missing credit",
    "cancelled-paid": "Cancelled order paid",
    "correct": "Correct payout",
    "cancelled-skipped": "Cancellation honored"
  };

  function moneyGbp(cents) {
    const sign = cents < 0 ? "-" : "";
    const abs = Math.abs(cents);
    const pounds = Math.floor(abs / 100);
    const rem = abs % 100;
    const grouped = String(pounds).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
    return rem === 0 ? sign + "£" + grouped : sign + "£" + grouped + "." + String(rem).padStart(2, "0");
  }

  function mulberry32(seed) {
    let t = seed >>> 0;
    return function () {
      t += 0x6D2B79F5;
      let r = Math.imul(t ^ (t >>> 15), 1 | t);
      r ^= r + Math.imul(r ^ (r >>> 7), 61 | r);
      return ((r ^ (r >>> 14)) >>> 0) / 4294967296;
    };
  }

  function pick(rng, items) {
    return items[Math.floor(rng() * items.length)];
  }

  function clamp(value, min, max) {
    return Math.max(min, Math.min(max, value));
  }

  function fixtureOrEmpty(fixture) {
    return fixture || root.REWIND_RETAIL_FIXTURE || { invoices: [], distributions: {}, provenance: {} };
  }

  function retailPool(fixture) {
    return (fixture.invoices || []).filter(function (row) {
      return row && (row.cancelled || row.amountCents > 0);
    });
  }

  function scaledAmount(base, options, rng) {
    const minCents = options.minCents || 500;
    const maxCents = options.maxCents || 250000;
    const jitter = 0.85 + rng() * 0.3;
    return clamp(Math.round(base * jitter), minCents, maxCents);
  }

  function generateWorkload(options, fixture) {
    const opts = Object.assign({
      seed: 128,
      size: 10,
      distribution: "retail",
      minCents: 500,
      maxCents: 250000,
      burst: false,
      duplicateRate: 0.18,
      cancellationRate: null,
      retryDelayMs: 400,
      crashTiming: "between",
      crashRate: 0.22,
      lostAckRate: 0.08
    }, options || {});
    if (SIZES.indexOf(opts.size) < 0) opts.size = 10;
    const data = fixtureOrEmpty(fixture);
    const pool = retailPool(data);
    const rng = mulberry32(opts.seed);
    const cancelRate = opts.cancellationRate == null
      ? (opts.distribution === "retail" ? (data.distributions && data.distributions.cancellationRate) || 0.12 : 0.08)
      : opts.cancellationRate;
    const orders = [];
    for (let i = 0; i < opts.size; i++) {
      const source = opts.distribution === "retail" && pool.length ? pool[Math.floor(rng() * pool.length)] : null;
      const rawAmount = source ? Math.abs(source.amountCents) : Math.round(opts.minCents + rng() * (opts.maxCents - opts.minCents));
      const amountCents = opts.distribution === "retail"
        ? clamp(rawAmount, opts.minCents, Math.max(opts.maxCents, rawAmount))
        : scaledAmount(rawAmount, opts, rng);
      const cancelled = source ? Boolean(source.cancelled) : rng() < cancelRate;
      let crashAt = null;
      if (!cancelled && opts.crashTiming !== "none" && rng() < opts.crashRate) {
        crashAt = opts.crashTiming === "mixed" ? pick(rng, ["before", "between", "after"]) : opts.crashTiming;
      }
      const lostAck = !cancelled && !crashAt && rng() < opts.lostAckRate;
      const duplicateDelivery = !cancelled && rng() < opts.duplicateRate;
      const burstSlot = opts.burst ? Math.floor(i / Math.max(1, Math.round(opts.size / 8))) : i;
      orders.push({
        orderId: "RW-" + String(i + 1).padStart(5, "0"),
        amountCents: amountCents,
        quantity: source ? Math.abs(source.quantity) : 1 + Math.floor(rng() * 8),
        timestamp: source ? source.timestamp : null,
        country: source ? source.country : null,
        sourceInvoiceId: source ? source.invoiceId : null,
        sourceKind: source ? "retail" : "synthetic",
        cancelled: cancelled,
        crashAt: crashAt,
        lostAck: lostAck,
        duplicateDelivery: duplicateDelivery,
        retryDelayMs: opts.retryDelayMs,
        burstSlot: burstSlot,
        sellerId: "S" + (1 + (i % 4))
      });
    }
    return {
      seed: opts.seed,
      size: opts.size,
      options: opts,
      provenance: {
        workload: opts.distribution === "retail" && pool.length ? "Real retail source" : "Synthetic workload",
        payouts: "Simulated payout results",
        retailNote: data.provenance && data.provenance.note
      },
      orders: orders
    };
  }

  function scenarioFor(order) {
    if (order.cancelled) return "cancelled";
    if (order.crashAt === "before") return "interrupt_before";
    if (order.crashAt === "between") return "interrupt_between";
    if (order.crashAt === "after" || order.lostAck) return "interrupt_after";
    if (order.duplicateDelivery) return "redelivery";
    return "success";
  }

  function classifyOutcome(order, run) {
    if (order.cancelled) {
      if (run.final.creditCount > 0 || run.final.balanceCents > 0) return "cancelled-paid";
      return "cancelled-skipped";
    }
    if (run.final.creditCount > 1 || run.signedDifference > 0) return "duplicate-credit";
    if (run.final.creditCount === 0 || run.signedDifference < 0) return "missing-credit";
    if (run.pass) return "correct";
    return "missing-credit";
  }

  function simulateCancelled(handlerId, order) {
    return {
      handlerId: handlerId,
      scenarioId: "cancelled",
      orderId: order.orderId,
      amountCents: order.amountCents,
      expectedBalance: 0,
      interruptAt: null,
      observations: [],
      history: [{ type: "cancel", orderId: order.orderId }],
      afterCrash: null,
      final: { balanceCents: 0, creditCount: 0, completed: false, credits: [] },
      pass: true,
      excessCents: 0,
      signedDifference: 0
    };
  }

  function runOrder(engine, handlerId, order) {
    if (order.cancelled) return simulateCancelled(handlerId, order);
    return engine.runCase(handlerId, order.amountCents, scenarioFor(order), order.orderId);
  }

  function runWorkload(engine, workload, handlerId) {
    const started = Date.now();
    const rows = workload.orders.map(function (order) {
      const run = runOrder(engine, handlerId, order);
      const cause = classifyOutcome(order, run);
      return {
        order: order,
        run: run,
        cause: cause,
        pass: cause === "correct" || cause === "cancelled-skipped"
      };
    });
    return {
      handlerId: handlerId,
      seed: workload.seed,
      size: workload.size,
      rows: rows,
      elapsedMs: Date.now() - started
    };
  }

  function analyticsFrom(result) {
    const metrics = {
      processedOrders: result.rows.length,
      duplicateCredits: 0,
      missingCredits: 0,
      correctPayouts: 0,
      cancelledHonored: 0,
      incorrectCreditCents: 0,
      duplicateCreditCents: 0,
      missingCreditCents: 0
    };
    result.rows.forEach(function (row) {
      if (row.cause === "duplicate-credit") {
        metrics.duplicateCredits += 1;
        metrics.duplicateCreditCents += Math.max(0, row.run.signedDifference);
        metrics.incorrectCreditCents += Math.abs(row.run.signedDifference);
      } else if (row.cause === "missing-credit") {
        metrics.missingCredits += 1;
        metrics.missingCreditCents += Math.abs(row.run.signedDifference);
        metrics.incorrectCreditCents += Math.abs(row.run.signedDifference);
      } else if (row.cause === "cancelled-paid") {
        metrics.incorrectCreditCents += Math.abs(row.run.final.balanceCents);
      } else if (row.cause === "cancelled-skipped") {
        metrics.cancelledHonored += 1;
      } else if (row.cause === "correct") {
        metrics.correctPayouts += 1;
      }
    });
    return metrics;
  }

  function heatmapFrom(result) {
    const groups = {};
    result.rows.forEach(function (row) {
      if (row.pass) return;
      if (!groups[row.cause]) groups[row.cause] = [];
      groups[row.cause].push(row);
    });
    return Object.keys(groups).map(function (cause) {
      return {
        cause: cause,
        label: CAUSE_LABELS[cause] || cause,
        count: groups[cause].length,
        incorrectCreditCents: groups[cause].reduce(function (sum, row) {
          return sum + Math.abs(row.run.signedDifference || row.run.final.balanceCents);
        }, 0),
        orders: groups[cause]
      };
    });
  }

  function sampleVisual(result, limit) {
    const cap = limit || 48;
    if (result.rows.length <= cap) return result.rows.slice();
    const failures = result.rows.filter(function (row) { return !row.pass; });
    const passes = result.rows.filter(function (row) { return row.pass; });
    const picked = [];
    const failTake = Math.min(failures.length, Math.ceil(cap * 0.6));
    const passTake = Math.min(passes.length, cap - failTake);
    const stepFail = failures.length / Math.max(1, failTake);
    const stepPass = passes.length / Math.max(1, passTake);
    for (let i = 0; i < failTake; i++) picked.push(failures[Math.min(failures.length - 1, Math.floor(i * stepFail))]);
    for (let j = 0; j < passTake; j++) picked.push(passes[Math.min(passes.length - 1, Math.floor(j * stepPass))]);
    return picked;
  }

  function compareHandlers(engine, workload) {
    const unsafe = runWorkload(engine, workload, "creditFirst");
    const corrected = runWorkload(engine, workload, "atomic");
    return {
      workload: workload,
      unsafe: unsafe,
      corrected: corrected,
      unsafeMetrics: analyticsFrom(unsafe),
      correctedMetrics: analyticsFrom(corrected)
    };
  }

  const api = {
    SIZES: SIZES,
    CAUSE_LABELS: CAUSE_LABELS,
    moneyGbp: moneyGbp,
    mulberry32: mulberry32,
    generateWorkload: generateWorkload,
    scenarioFor: scenarioFor,
    runOrder: runOrder,
    runWorkload: runWorkload,
    analyticsFrom: analyticsFrom,
    heatmapFrom: heatmapFrom,
    sampleVisual: sampleVisual,
    compareHandlers: compareHandlers
  };
  root.RewindMarket = api;

  if (typeof document === "undefined") return;

  const engine = root.RewindEngine;
  const fixture = root.REWIND_RETAIL_FIXTURE;
  const state = {
    mode: "classic",
    experience: "guided",
    scene: 0,
    seed: 128,
    size: 100,
    distribution: "retail",
    crashTiming: "between",
    duplicateRate: 0.18,
    retryDelayMs: 400,
    lostAckRate: 0.08,
    minCents: 500,
    maxCents: 250000,
    burst: true,
    workload: null,
    comparison: null,
    selected: null,
    playing: false,
    paused: false,
    token: 0,
    frame: 0,
    inspectFrame: 0,
    raf: 0
  };

  const GUIDED = [
    {
      kicker: "Real retail source",
      title: "These invoices are real. The payouts are not.",
      body: "Rewind starts from UCI Online Retail II invoice amounts, quantities, timestamps and cancellations. Customer identifiers are excluded. Public retail data does not contain seller payout failures.",
      action: "Build a retail workload"
    },
    {
      kicker: "Real retail source",
      title: "One seed. One hundred marketplace orders.",
      body: "The same seed rebuilds the same orders, crashes and duplicate deliveries. Amounts follow the imported retail distribution.",
      action: "Run unsafe payouts"
    },
    {
      kicker: "Simulated payout results",
      title: "The unsafe handler pays some sellers twice.",
      body: "Every metric comes from the simulated ledger. Incorrect credit is a sandbox measurement, not recovered money.",
      action: "Open the failure map"
    },
    {
      kicker: "Investigation",
      title: "Each failure keeps its exact event history.",
      body: "Select a duplicate or missed credit. The timeline and ledger stay tied to that order ID.",
      action: "Replay the selected failure"
    },
    {
      kicker: "Same seed, corrected handler",
      title: "Replay the same workload after the fix.",
      body: "The corrected handler saves the credit and receipt together. The seed, order IDs and interruptions stay the same.",
      action: "Compare both handlers"
    },
    {
      kicker: "Investor close",
      title: "Rewind measures payout reliability before release.",
      body: "Unsafe and corrected results stay labeled as simulated payout results. Open the sandbox to change crash timing, duplicates and workload size.",
      action: "Open the sandbox"
    }
  ];

  function $(id) { return document.getElementById(id); }

  function setMode(mode) {
    state.mode = mode;
    document.body.classList.toggle("market-mode", mode === "market");
    $("classic-app").hidden = mode !== "classic";
    $("market-app").hidden = mode !== "market";
    $("btn-classic").setAttribute("aria-pressed", mode === "classic" ? "true" : "false");
    $("btn-market").setAttribute("aria-pressed", mode === "market" ? "true" : "false");
    if (mode === "market") {
      if (!state.workload) buildWorkload();
      paintMarket();
      drawCanvas();
    }
  }

  function currentOptions() {
    return {
      seed: state.seed,
      size: state.size,
      distribution: state.distribution,
      burst: state.burst,
      duplicateRate: state.duplicateRate,
      retryDelayMs: state.retryDelayMs,
      crashTiming: state.crashTiming,
      lostAckRate: state.lostAckRate,
      minCents: state.minCents,
      maxCents: state.maxCents,
      crashRate: state.crashTiming === "none" ? 0 : 0.22
    };
  }

  function buildWorkload() {
    state.token += 1;
    state.workload = api.generateWorkload(currentOptions(), fixture);
    state.comparison = null;
    state.selected = null;
    state.playing = false;
    state.paused = false;
    state.frame = 0;
  }

  function runComparison() {
    const token = ++state.token;
    const workload = state.workload || api.generateWorkload(currentOptions(), fixture);
    state.workload = workload;
    const comparison = api.compareHandlers(engine, workload);
    if (token !== state.token) return;
    state.comparison = comparison;
    state.selected = firstFailure(comparison.unsafe);
    state.playing = true;
    state.paused = false;
    state.frame = 0;
    animate();
  }

  function firstFailure(result) {
    return result.rows.filter(function (row) { return !row.pass; })[0] || result.rows[0] || null;
  }

  function paintMarket() {
    const guided = state.experience === "guided";
    $("market-guided").hidden = !guided;
    $("market-sandbox").hidden = guided;
    $("market-kicker").textContent = guided ? GUIDED[state.scene].kicker : "Sandbox";
    $("market-title").textContent = guided ? GUIDED[state.scene].title : "Marketplace reliability sandbox";
    $("market-body").textContent = guided ? GUIDED[state.scene].body : "Change the seed, workload and failure controls. Every result is recomputed from the ledger.";
    $("market-primary").textContent = guided ? GUIDED[state.scene].action : (state.comparison ? "Run again" : "Run both handlers");
    $("badge-workload").textContent = state.workload ? state.workload.provenance.workload : (state.distribution === "retail" ? "Real retail source" : "Synthetic workload");
    $("badge-payout").textContent = "Simulated payout results";
    $("market-seed").value = String(state.seed);
    $("market-size").value = String(state.size);
    $("market-dist").value = state.distribution;
    $("market-crash").value = state.crashTiming;
    $("market-dup").value = String(Math.round(state.duplicateRate * 100));
    $("market-retry").value = String(state.retryDelayMs);
    $("market-ack").value = String(Math.round(state.lostAckRate * 100));
    if ($("market-min")) $("market-min").value = String(Math.round(state.minCents / 100));
    if ($("market-max")) $("market-max").value = String(Math.round(state.maxCents / 100));
    $("market-burst").checked = state.burst;
    paintAnalytics();
    paintHeatmap();
    paintInspect();
  }

  function paintAnalytics() {
    const box = $("market-metrics");
    if (!state.comparison) {
      box.innerHTML = "<p class=\"note\">Run a workload to measure simulated payout results from the ledger.</p>";
      return;
    }
    const unsafe = state.comparison.unsafeMetrics;
    const fixed = state.comparison.correctedMetrics;
    box.innerHTML =
      metricCard("Processed orders", unsafe.processedOrders, fixed.processedOrders, "neutral") +
      metricCard("Duplicate credits", unsafe.duplicateCredits, fixed.duplicateCredits, "risk") +
      metricCard("Missing credits", unsafe.missingCredits, fixed.missingCredits, "risk") +
      metricCard("Correct payouts", unsafe.correctPayouts, fixed.correctPayouts, "good") +
      metricCard("Incorrect credit", api.moneyGbp(unsafe.incorrectCreditCents), api.moneyGbp(fixed.incorrectCreditCents), "risk");
  }

  function metricCard(label, unsafe, fixed, tone) {
    const left = tone === "good" ? "good" : tone === "neutral" ? "" : "bad";
    const right = tone === "risk" ? "good" : tone === "neutral" ? "" : "good";
    return '<div class="metric-card"><div class="k">' + label + '</div><div class="pair"><span class="' + left + '">' + unsafe +
      '</span><span class="' + right + '">' + fixed + '</span></div><div class="sub">Unsafe · Corrected · simulated</div></div>';
  }

  function paintHeatmap() {
    const box = $("market-heatmap");
    if (!state.comparison) {
      box.innerHTML = "<p class=\"note\">Failures appear here after a run.</p>";
      return;
    }
    const groups = api.heatmapFrom(state.comparison.unsafe);
    if (!groups.length) {
      box.innerHTML = "<p class=\"note\">The unsafe handler produced no payout failures on this seed.</p>";
      return;
    }
    const map = state.comparison.unsafe.rows.slice(0, 200).map(function (row) {
      const active = state.selected && state.selected.order.orderId === row.order.orderId ? " active" : "";
      const fail = row.pass ? "" : " fail-" + row.cause;
      return '<button type="button" class="heat-dot' + fail + active + '" data-order="' + row.order.orderId +
        '" title="' + row.order.orderId + " · " + (api.CAUSE_LABELS[row.cause] || row.cause) + '"></button>';
    }).join("");
    box.innerHTML = '<div class="heat-map" aria-label="Failure heatmap">' + map + "</div>" + groups.map(function (group) {
      const cells = group.orders.slice(0, 48).map(function (row) {
        const active = state.selected && state.selected.order.orderId === row.order.orderId ? " active" : "";
        const extra = row.cause === "missing-credit" ? " missing" : row.cause === "cancelled-paid" ? " cancelled" : "";
        return '<button type="button" class="heat-cell' + extra + active + '" data-order="' + row.order.orderId + '" title="' +
          row.order.orderId + " · " + group.label + '">' + row.order.orderId.slice(-2) + "</button>";
      }).join("");
      return '<div class="heat-group"><div class="heat-label">' + group.label + " · " + group.count +
        " · " + api.moneyGbp(group.incorrectCreditCents) + " incorrect credit</div><div class=\"heat-cells\">" + cells + "</div></div>";
    }).join("");
  }

  function paintInspect() {
    const box = $("market-inspect");
    if (!state.selected || !state.comparison) {
      box.innerHTML = "<p class=\"note\">Click an order or heatmap cell to inspect its timeline and ledger.</p>";
      return;
    }
    const unsafe = state.selected;
    const corrected = state.comparison.corrected.rows.filter(function (row) {
      return row.order.orderId === unsafe.order.orderId;
    })[0];
    const events = unsafe.run.history || [];
    const frame = clamp(state.inspectFrame, 0, Math.max(0, events.length - 1));
    const shown = events.slice(0, frame + 1);
    box.innerHTML =
      '<div class="inspect-head"><strong>' + unsafe.order.orderId + "</strong><span>" +
      (api.CAUSE_LABELS[unsafe.cause] || unsafe.cause) + "</span></div>" +
      '<p class="note">Source invoice ' + (unsafe.order.sourceInvoiceId || "synthetic") +
      " · Simulated payout " + api.moneyGbp(unsafe.order.amountCents) +
      " · Retry delay " + unsafe.order.retryDelayMs + " ms</p>" +
      '<div class="inspect-actions">' +
      '<button type="button" class="ghost" id="inspect-prev">Previous event</button>' +
      '<button type="button" class="ghost" id="inspect-next">Next event</button>' +
      '<button type="button" class="ghost" id="inspect-compare">Compare handlers</button>' +
      "</div>" +
      '<ol class="event-list">' + shown.map(function (event, index) {
        return "<li" + (index === frame ? " class=\"current\"" : "") + ">" + event.type +
          (event.amountCents != null ? " · " + api.moneyGbp(event.amountCents) : "") +
          (event.at ? " · " + event.at : "") + "</li>";
      }).join("") + "</ol>" +
      '<input id="market-scrub" type="range" min="0" max="' + Math.max(0, events.length - 1) + '" value="' + frame + '" aria-label="Replay event">' +
      '<div class="inspect-ledger"><div><span>Unsafe ledger</span><strong>' + api.moneyGbp(unsafe.run.final.balanceCents) +
      "</strong><em>" + unsafe.run.final.creditCount + " credits</em></div>" +
      "<div><span>Corrected ledger</span><strong>" + api.moneyGbp(corrected ? corrected.run.final.balanceCents : 0) +
      "</strong><em>" + (corrected ? corrected.run.final.creditCount : 0) + " credits</em></div></div>";
    $("inspect-prev").onclick = function () { state.inspectFrame = Math.max(0, state.inspectFrame - 1); paintInspect(); };
    $("inspect-next").onclick = function () { state.inspectFrame = Math.min(events.length - 1, state.inspectFrame + 1); paintInspect(); };
    $("inspect-compare").onclick = function () { showComparison(unsafe, corrected); };
    $("market-scrub").oninput = function () {
      state.inspectFrame = parseInt($("market-scrub").value, 10) || 0;
      paintInspect();
    };
  }

  function showComparison(unsafe, corrected) {
    if (!corrected) return;
    const comparison = engine.buildComparison(unsafe.run, corrected.run);
    const last = comparison.frames[comparison.frames.length - 1];
    $("market-compare").hidden = false;
    $("market-compare").innerHTML =
      "<strong>Same order. Same interruption.</strong>" +
      "<div>Before fix " + api.moneyGbp(last.before.balanceCents) +
      " · After fix " + api.moneyGbp(last.after.balanceCents) + "</div>" +
      "<p class=\"note\">These are independent simulated payout runs for " + unsafe.order.orderId + ".</p>";
  }

  function selectOrder(orderId) {
    if (!state.comparison) return;
    const row = state.comparison.unsafe.rows.filter(function (item) { return item.order.orderId === orderId; })[0];
    if (!row) return;
    state.selected = row;
    state.inspectFrame = Math.max(0, (row.run.history || []).length - 1);
    paintHeatmap();
    paintInspect();
    drawCanvas();
  }

  function canvasSize() {
    const canvas = $("market-canvas");
    const rect = canvas.getBoundingClientRect();
    const width = rect.width || canvas.clientWidth || 960;
    const height = rect.height || canvas.clientHeight || 320;
    const ratio = root.devicePixelRatio || 1;
    const pixelWidth = Math.round(width * ratio);
    const pixelHeight = Math.round(height * ratio);
    if (canvas.width !== pixelWidth) canvas.width = pixelWidth;
    if (canvas.height !== pixelHeight) canvas.height = pixelHeight;
    return { canvas: canvas, width: width, height: height };
  }

  function layoutPoints(width, height) {
    return {
      customers: { x: width * 0.12, y: height * 0.5 },
      market: { x: width * 0.38, y: height * 0.5 },
      service: { x: width * 0.64, y: height * 0.5 },
      wallets: { x: width * 0.88, y: height * 0.5 }
    };
  }

  function drawCanvas() {
    const size = canvasSize();
    const ctx = size.canvas.getContext("2d");
    const pts = layoutPoints(size.width, size.height);
    ctx.setTransform(size.canvas.width / size.width, 0, 0, size.canvas.height / size.height, 0, 0);
    ctx.clearRect(0, 0, size.width, size.height);
    ctx.fillStyle = "#f8f7ff";
    roundRect(ctx, 16, 16, size.width - 32, size.height - 32, 18);
    ctx.fill();

    const interrupted = Boolean(state.comparison && state.playing && !state.paused && (state.frame % 90) > 62);
    const compact = size.width < 560;
    ctx.strokeStyle = "#ddd6fe";
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(pts.customers.x + 42, pts.customers.y);
    ctx.lineTo(pts.wallets.x - 42, pts.wallets.y);
    ctx.stroke();

    drawStation(ctx, pts.customers, compact ? "Customers" : "Customers", "#6d4aff", "people");
    drawStation(ctx, pts.market, compact ? "Orders" : "Marketplace orders", "#5b3ee0", "orders");
    drawStation(ctx, pts.service, state.paused ? (compact ? "Paused" : "Service paused") : interrupted ? (compact ? "Interrupted" : "Service interrupted") : (compact ? "Payments" : "Payment processing"), interrupted ? "#e11d48" : "#6d4aff", "service");
    drawStation(ctx, pts.wallets, compact ? "Wallets" : "Seller wallets", "#059669", "wallets");

    if (interrupted) {
      ctx.fillStyle = "rgba(225, 29, 72, 0.12)";
      ctx.beginPath();
      ctx.arc(pts.service.x, pts.service.y, 46, 0, Math.PI * 2);
      ctx.fill();
    }

    ctx.fillStyle = "#6b7280";
    ctx.font = "600 11px ui-sans-serif, Segoe UI, sans-serif";
    ctx.textAlign = "left";
    const sampleNote = state.comparison
      ? "Showing " + Math.min(48, state.comparison.unsafe.rows.length) + " sampled tokens · " +
        state.comparison.unsafe.rows.length + " simulated payouts calculated"
      : (state.workload ? state.workload.orders.length + " orders ready" : "Build a workload to start");
    ctx.fillText(sampleNote, 28, size.height - 28);

    if (!state.comparison) {
      if (state.workload) {
        const preview = state.workload.orders.slice(0, 18);
        preview.forEach(function (order, index) {
          const x = pts.market.x - 28 + (index % 6) * 10;
          const y = pts.market.y - 58 + Math.floor(index / 6) * 12;
          ctx.beginPath();
          ctx.fillStyle = order.cancelled ? "#a78bfa" : "#c4b5fd";
          ctx.arc(x, y, 4, 0, Math.PI * 2);
          ctx.fill();
        });
      }
      return;
    }

    const visual = api.sampleVisual(state.comparison.unsafe, 48);
    visual.forEach(function (row, index) {
      const burst = state.workload && state.workload.options.burst ? (row.order.burstSlot % 4) * 0.04 : 0;
      const delay = (row.order.retryDelayMs || 0) / 8000;
      let t = ((state.frame / 110) + index / visual.length + burst) % 1;
      if (row.order.crashAt && t > 0.58 && t < 0.7) t = 0.58;
      if (row.order.lostAck && t > 0.82) t = 0.82 + Math.sin(state.frame / 8) * 0.02;
      const x = pts.customers.x + (pts.wallets.x - pts.customers.x) * Math.min(1, t + delay * 0.02);
      const y = pts.customers.y + Math.sin((index + state.frame) * 0.35) * 26;
      ctx.beginPath();
      ctx.fillStyle = row.order.cancelled ? "#a78bfa" : row.pass ? "#6d4aff" : "#e11d48";
      ctx.arc(x, y, state.selected && state.selected.order.orderId === row.order.orderId ? 7 : 4.5, 0, Math.PI * 2);
      ctx.fill();
      if (row.order.duplicateDelivery) {
        ctx.beginPath();
        ctx.globalAlpha = 0.45;
        ctx.arc(x - 8, y + 6, 3.5, 0, Math.PI * 2);
        ctx.fill();
        ctx.globalAlpha = 1;
      }
      row._vx = x;
      row._vy = y;
    });
    state.visual = visual;
  }

  function drawStation(ctx, point, label, color, kind) {
    ctx.beginPath();
    ctx.fillStyle = "#fff";
    ctx.strokeStyle = color;
    ctx.lineWidth = 2;
    roundRect(ctx, point.x - 34, point.y - 28, 68, 56, 14);
    ctx.fill();
    ctx.stroke();
    ctx.fillStyle = color;
    if (kind === "people") {
      ctx.beginPath(); ctx.arc(point.x - 8, point.y - 6, 5, 0, Math.PI * 2); ctx.fill();
      ctx.beginPath(); ctx.arc(point.x + 8, point.y - 6, 5, 0, Math.PI * 2); ctx.fill();
      ctx.fillRect(point.x - 16, point.y + 4, 14, 8);
      ctx.fillRect(point.x + 2, point.y + 4, 14, 8);
    } else if (kind === "orders") {
      ctx.fillRect(point.x - 12, point.y - 10, 24, 18);
      ctx.fillStyle = "#fff";
      ctx.fillRect(point.x - 8, point.y - 6, 16, 2);
      ctx.fillRect(point.x - 8, point.y - 1, 12, 2);
    } else if (kind === "service") {
      ctx.beginPath(); ctx.arc(point.x, point.y, 10, 0, Math.PI * 2); ctx.fill();
      ctx.fillStyle = "#fff";
      ctx.fillRect(point.x - 2, point.y - 6, 4, 12);
    } else {
      ctx.fillRect(point.x - 14, point.y - 8, 28, 18);
      ctx.fillStyle = "#fff";
      ctx.fillRect(point.x - 8, point.y - 2, 16, 3);
    }
    ctx.fillStyle = "#111827";
    ctx.font = "650 12px ui-sans-serif, Segoe UI, sans-serif";
    ctx.textAlign = "center";
    ctx.fillText(label, point.x, point.y + 46);
  }

  function roundRect(ctx, x, y, w, h, r) {
    ctx.beginPath();
    ctx.moveTo(x + r, y);
    ctx.arcTo(x + w, y, x + w, y + h, r);
    ctx.arcTo(x + w, y + h, x, y + h, r);
    ctx.arcTo(x, y + h, x, y, r);
    ctx.arcTo(x, y, x + w, y, r);
    ctx.closePath();
  }

  function animate() {
    if (state.raf) cancelAnimationFrame(state.raf);
    function tick() {
      if (state.mode !== "market") return;
      if (state.playing && !state.paused) state.frame += 1;
      drawCanvas();
      if (state.playing) state.raf = requestAnimationFrame(tick);
    }
    state.raf = requestAnimationFrame(tick);
  }

  function onCanvasClick(event) {
    if (!state.visual) return;
    const canvas = $("market-canvas");
    const rect = canvas.getBoundingClientRect();
    const x = event.clientX - rect.left;
    const y = event.clientY - rect.top;
    let best = null;
    let bestDist = 14;
    state.visual.forEach(function (row) {
      const dx = row._vx - x;
      const dy = row._vy - y;
      const dist = Math.sqrt(dx * dx + dy * dy);
      if (dist < bestDist) {
        best = row;
        bestDist = dist;
      }
    });
    if (best) selectOrder(best.order.orderId);
  }

  function readSandboxFromState() {
    $("market-seed").value = String(state.seed);
    $("market-size").value = String(state.size);
    $("market-dist").value = state.distribution;
    $("market-crash").value = state.crashTiming;
    $("market-dup").value = String(Math.round(state.duplicateRate * 100));
    $("market-retry").value = String(state.retryDelayMs);
    $("market-ack").value = String(Math.round(state.lostAckRate * 100));
    if ($("market-min")) $("market-min").value = String(Math.round(state.minCents / 100));
    if ($("market-max")) $("market-max").value = String(Math.round(state.maxCents / 100));
    $("market-burst").checked = state.burst;
  }

  function readSandbox() {
    state.seed = parseInt($("market-seed").value, 10) || 128;
    state.size = parseInt($("market-size").value, 10) || 10;
    state.distribution = $("market-dist").value;
    state.crashTiming = $("market-crash").value;
    state.duplicateRate = clamp(parseInt($("market-dup").value, 10) || 0, 0, 100) / 100;
    state.retryDelayMs = clamp(parseInt($("market-retry").value, 10) || 0, 0, 5000);
    state.lostAckRate = clamp(parseInt($("market-ack").value, 10) || 0, 0, 100) / 100;
    state.minCents = clamp(Math.round((parseFloat($("market-min") && $("market-min").value) || 5) * 100), 100, 500000);
    state.maxCents = clamp(Math.round((parseFloat($("market-max") && $("market-max").value) || 2500) * 100), state.minCents, 2000000);
    state.burst = $("market-burst").checked;
  }

  function advanceGuided() {
    if (state.scene === 0) {
      state.size = 100;
      state.distribution = "retail";
      buildWorkload();
      state.scene = 1;
    } else if (state.scene === 1) {
      runComparison();
      state.scene = 2;
    } else if (state.scene === 2) {
      const heat = $("market-heatmap");
      if (heat && heat.scrollIntoView) heat.scrollIntoView({ block: "nearest" });
      if (state.selected) selectOrder(state.selected.order.orderId);
      state.scene = 3;
    } else if (state.scene === 3) {
      if (state.selected) {
        state.inspectFrame = 0;
        const events = (state.selected.run.history || []).length;
        state.inspectFrame = Math.max(0, events - 1);
      }
      state.scene = 4;
    } else if (state.scene === 4) {
      if (state.selected && state.comparison) {
        const corrected = state.comparison.corrected.rows.filter(function (row) {
          return row.order.orderId === state.selected.order.orderId;
        })[0];
        showComparison(state.selected, corrected);
      }
      state.scene = 5;
    } else {
      state.experience = "sandbox";
    }
    paintMarket();
    drawCanvas();
  }

  function bind() {
    $("btn-classic").addEventListener("click", function () { setMode("classic"); });
    $("btn-market").addEventListener("click", function () { setMode("market"); });
    $("market-primary").addEventListener("click", function () {
      if (state.experience === "guided") advanceGuided();
      else {
        readSandbox();
        buildWorkload();
        runComparison();
        paintMarket();
      }
    });
    $("market-pause").addEventListener("click", function () {
      state.paused = !state.paused;
      $("market-pause").textContent = state.paused ? "Resume" : "Pause";
      if (!state.paused) animate();
      drawCanvas();
    });
    $("market-restart").addEventListener("click", function () {
      state.token += 1;
      state.comparison = null;
      state.selected = null;
      state.playing = false;
      state.frame = 0;
      buildWorkload();
      paintMarket();
      drawCanvas();
    });
    $("market-canvas").addEventListener("click", onCanvasClick);
    $("market-heatmap").addEventListener("click", function (event) {
      const btn = event.target.closest("[data-order]");
      if (btn) selectOrder(btn.getAttribute("data-order"));
    });
    $("market-to-sandbox").addEventListener("click", function () {
      state.experience = "sandbox";
      paintMarket();
    });
    $("market-to-guided").addEventListener("click", function () {
      state.experience = "guided";
      state.scene = 0;
      paintMarket();
    });
    ["market-seed", "market-size", "market-dist", "market-crash", "market-dup", "market-retry", "market-ack", "market-min", "market-max", "market-burst"].forEach(function (id) {
      if (!$(id)) return;
      $(id).addEventListener("change", function () {
        if (state.experience !== "sandbox") return;
        readSandbox();
        if (state.raf) cancelAnimationFrame(state.raf);
        buildWorkload();
        paintMarket();
        drawCanvas();
      });
    });
    $("btn-restart").addEventListener("click", function (event) {
      if (state.mode !== "market") return;
      event.stopImmediatePropagation();
      $("market-restart").click();
    }, true);
    const redraw = function () { if (state.mode === "market") drawCanvas(); };
    window.addEventListener("resize", redraw);
    if (root.ResizeObserver) new root.ResizeObserver(redraw).observe($("market-canvas"));
    if (root.matchMedia) {
      const watchResolution = function () {
        const query = root.matchMedia("(resolution: " + (root.devicePixelRatio || 1) + "dppx)");
        const changed = function () {
          redraw();
          watchResolution();
        };
        if (query.addEventListener) query.addEventListener("change", changed, { once: true });
      };
      watchResolution();
    }
  }

  function bootMarket() {
    if (!$("market-app")) return;
    bind();
    const params = new URLSearchParams(location.search);
    if (params.get("mode") === "market") setMode("market");
    root.RewindMarketApp = {
      state: state,
      setMode: setMode,
      buildWorkload: buildWorkload,
      runComparison: runComparison,
      selectOrder: selectOrder,
      pause: function () { state.paused = true; $("market-pause").textContent = "Resume"; },
      resume: function () { state.paused = false; $("market-pause").textContent = "Pause"; animate(); },
      restart: function () { $("market-restart").click(); },
      setSandbox: function (next) {
        state.experience = "sandbox";
        Object.assign(state, next || {});
        readSandboxFromState();
        buildWorkload();
        paintMarket();
      },
      scrub: function (frame) {
        state.inspectFrame = frame;
        paintInspect();
      }
    };
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", bootMarket);
  else bootMarket();
})(typeof window !== "undefined" ? window : globalThis);

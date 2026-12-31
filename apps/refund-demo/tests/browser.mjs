import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";

const chromePath = process.env.CHROME_BIN || [
  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
  "/usr/bin/google-chrome",
  "/usr/bin/chromium",
  "/usr/bin/chromium-browser",
].find(existsSync);
assert.ok(chromePath, "Install Chrome or Chromium, or set CHROME_BIN.");
const screenshotDir = process.env.REWIND_SCREENSHOTS;
const cwd = fileURLToPath(new URL("..", import.meta.url));

async function until(check, description, attempts = 150) {
  for (let attempt = 0; attempt < attempts; attempt++) {
    if (await check()) return;
    await delay(40);
  }
  throw new Error("Timed out waiting for " + description);
}

async function connect(url) {
  const socket = new WebSocket(url);
  await new Promise((resolve, reject) => {
    socket.addEventListener("open", resolve, { once: true });
    socket.addEventListener("error", reject, { once: true });
  });
  const pending = new Map();
  const events = [];
  let nextId = 0;
  socket.addEventListener("message", ({ data }) => {
    const message = JSON.parse(data);
    if (!message.id) {
      events.push(message);
      return;
    }
    const { resolve, reject, timeout } = pending.get(message.id) ?? {};
    if (!resolve) return;
    clearTimeout(timeout);
    pending.delete(message.id);
    if (message.error) reject(new Error(message.error.message));
    else resolve(message.result);
  });
  return {
    close: () => socket.close(),
    events,
    send(method, params = {}) {
      return new Promise((resolve, reject) => {
        const id = ++nextId;
        const timeout = setTimeout(() => {
          pending.delete(id);
          reject(new Error("Chrome did not respond to " + method));
        }, 8000);
        pending.set(id, { resolve, reject, timeout });
        socket.send(JSON.stringify({ id, method, params }));
      });
    },
  };
}

async function verify(browser, baseUrl, { mockLive = false } = {}) {
  const { send, events } = browser;
  const firstEvent = events.length;
  const evaluate = async expression => {
    const { result, exceptionDetails } = await send("Runtime.evaluate", {
      expression, returnByValue: true, awaitPromise: true,
    });
    if (exceptionDetails) throw new Error(exceptionDetails.exception?.description ?? exceptionDetails.text);
    return result.value;
  };
  const settleAnimations = () =>
    evaluate("Promise.allSettled(document.getAnimations().map(animation => animation.finished)).then(() => true)");
  const reveal = async selector => {
    const tab = await evaluate(`(() => {
      const section = document.querySelector(${JSON.stringify(selector)})?.closest("[data-view]");
      return section?.hidden && !document.getElementById("view-tabs").hidden ? section.dataset.view : null;
    })()`);
    if (tab) await click(`[data-view-tab="${tab}"]`);
  };
  const click = async selector => {
    await reveal(selector);
    await settleAnimations();
    const { x, y } = await evaluate(`(() => {
      const element = document.querySelector(${JSON.stringify(selector)});
      if (!element || element.disabled) throw Error("Control is unavailable");
      element.scrollIntoView({ block: "nearest" });
      const rect = element.getBoundingClientRect();
      return { x: rect.x + rect.width / 2, y: rect.y + rect.height / 2 };
    })()`);
    await send("Input.dispatchMouseEvent", { type: "mousePressed", button: "left", clickCount: 1, x, y });
    await send("Input.dispatchMouseEvent", { type: "mouseReleased", button: "left", clickCount: 1, x, y });
    if (selector === "#reset") {
      await until(() => evaluate("!document.getElementById('reset').disabled"), "demo reset");
    }
  };
  const fill = async (id, text) => {
    await reveal("#"+id);
    await evaluate(`document.getElementById("${id}").focus(); document.getElementById("${id}").select()`);
    await send("Input.insertText", { text });
  };
  const text = id => evaluate(`document.getElementById("${id}")?.textContent.trim()`);
  const waitText = (id, expected) => until(async () => await text(id) === expected, `${id} to say ${expected}`);
  const waitApply = () => until(() => evaluate("!document.getElementById('apply').disabled"), "Apply to enable");
  const waitClosed = () => until(() => evaluate("!document.getElementById('editor').open"), "editor to close");
  const chooseHistory = scenario => evaluate(`(() => {
    const select = document.getElementById("history-scenario");
    select.value = ${JSON.stringify(scenario)};
    select.dispatchEvent(new Event("change", { bubbles: true }));
  })()`);
  const waitHistory = async (scenario, amount, balance) => {
    await until(() => evaluate(`document.getElementById("history-scenario")?.value === ${JSON.stringify(scenario)}
      && document.getElementById("customer-history")?.getAttribute("aria-busy") === "false"`), "history to load");
    await waitText("decision", amount);
    await waitText("history-balance", balance);
  };
  const keypress = async (key, code) => {
    const options = { key, code: key, windowsVirtualKeyCode: code };
    await send("Input.dispatchKeyEvent", { type: "keyDown", ...options });
    await send("Input.dispatchKeyEvent", { type: "keyUp", ...options });
  };
  const selectMerchant = async id => {
    await click("#merchant-trigger");
    assert.equal(await evaluate("document.getElementById('merchant-trigger').getAttribute('aria-expanded')"), "true");
    await click("#merchant-option-" + id);
    assert.equal(await evaluate("document.getElementById('merchant-select').value"), id);
    assert.equal(await evaluate("document.getElementById('merchant-trigger').getAttribute('aria-expanded')"), "false");
    await until(() => evaluate("document.getElementById('customer-history').getAttribute('aria-busy') === 'false'"),
      "merchant history to load");
  };
  const viewport = (width, height, mobile = false) =>
    send("Emulation.setDeviceMetricsOverride", { width, height, deviceScaleFactor: 1, mobile });
  const screenshot = async name => {
    if (!screenshotDir) return;
    await settleAnimations();
    await mkdir(screenshotDir, { recursive: true });
    const { data } = await send("Page.captureScreenshot", { format: "png", fromSurface: true });
    await writeFile(join(screenshotDir, name + ".png"), Buffer.from(data, "base64"));
  };

  async function assertShadowLayout(label) {
    await reveal("#shadow-panel");
    const report = await evaluate(`(() => {
      const overflow = document.documentElement.scrollWidth > innerWidth;
      const rows = [...document.querySelectorAll('#shadow-rows tr')];
      const overlaps = [];
      const clipped = [];
      const buttonRights = [];
      for (const [idx, tr] of rows.entries()) {
        const rects = [...tr.children].map(td => {
          const r = td.getBoundingClientRect();
          return { cls: td.className, left: r.left, right: r.right, top: r.top, bottom: r.bottom };
        });
        for (let i = 0; i < rects.length; i++) {
          for (let j = i + 1; j < rects.length; j++) {
            const a = rects[i], b = rects[j];
            const hOverlap = Math.min(a.right, b.right) - Math.max(a.left, b.left) > 1;
            const vOverlap = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top) > 1;
            if (hOverlap && vOverlap) overlaps.push({ idx, a: a.cls, b: b.cls });
          }
        }
        const statusCell = tr.querySelector('.shadow-status');
        const pill = tr.querySelector('.shadow-pill');
        const btn = tr.querySelector('.inspect-button');
        const pr = pill.getBoundingClientRect();
        const br = btn.getBoundingClientRect();
        const sr = statusCell.getBoundingClientRect();
        if (Math.min(pr.right, br.right) - Math.max(pr.left, br.left) > 1
            && Math.min(pr.bottom, br.bottom) - Math.max(pr.top, br.top) > 1) {
          overlaps.push({ idx, a: 'pill', b: 'button' });
        }
        if (pr.left < sr.left - 1 || br.right > sr.right + 1) {
          clipped.push({ idx, srLeft: sr.left, prLeft: pr.left, brRight: br.right, srRight: sr.right });
        }
        for (const el of tr.querySelectorAll('.shadow-proposed strong, .shadow-authorized strong, .inspect-button')) {
          if (el.scrollWidth > el.clientWidth + 1) {
            clipped.push({ idx, text: el.textContent, scrollWidth: el.scrollWidth, clientWidth: el.clientWidth });
          }
        }
        buttonRights.push(Math.round(br.right));
      }
      return { overflow, rowCount: rows.length, overlaps, clipped, buttonRights };
    })()`);
    assert.equal(report.overflow, false, `${label}: horizontal overflow`);
    assert.equal(report.rowCount, 7, `${label}: expected 7 shadow rows`);
    assert.deepEqual(report.overlaps, [], `${label}: overlapping elements`);
    assert.deepEqual(report.clipped, [], `${label}: clipped elements`);
    assert.equal(new Set(report.buttonRights).size, 1, `${label}: Inspect buttons misaligned: ${report.buttonRights}`);
  }

  async function assertResults(amount, version, summary) {
    await waitText("summary-text", summary);
    assert.equal(await text("decision"), amount);
    assert.ok((await text("policy-line")).startsWith(`Policy v${version} ·`));
    assert.deepEqual(await evaluate("[...document.querySelectorAll('.example-decision strong')].map(el => el.textContent)"),
      [amount, amount, amount]);
    const merchant = await evaluate("document.getElementById('merchant-select').value");
    const offers = {"demo-kitchen":["$4.00","$5.00","$10.00"],"mealkit-co":["$7.20","$9.00","$18.00"],"retail-co":["$14.00","$17.50","$35.00"]};
    assert.deepEqual(await evaluate("[...document.querySelectorAll('.example-offer span:last-child')].map(el => el.textContent)"), offers[merchant]);
  }

  async function change(id, value, proposed) {
    await click("#header-edit");
    await fill(id, value);
    await waitText("draft-amount", proposed);
    await waitApply();
    await click("#apply");
    await waitClosed();
  }

  const livePosts = () => events.slice(firstEvent).filter(({ method, params }) =>
    method === "Network.requestWillBeSent" && params.request.method === "POST"
      && params.request.url === baseUrl + "api/live").length;
  const consistencyPosts = () => events.slice(firstEvent).filter(({ method, params }) =>
    method === "Network.requestWillBeSent" && params.request.method === "POST"
      && params.request.url === baseUrl + "api/consistency").length;

  async function holdLive(message) {
    await fill("message", message);
    await evaluate(`window.realLiveFetch = window.fetch;
      window.releaseLive = null;
      window.fetch = async (path, options) => {
        if (path !== "/api/live") return window.realLiveFetch(path, options);
        window.fetch = window.realLiveFetch;
        const response = await window.realLiveFetch(path, { ...options, signal: undefined });
        return new Promise(resolve => { window.releaseLive = () => resolve(response); });
      };`);
    await click("#check-live");
    await until(() => evaluate("typeof window.releaseLive === 'function'"), "held live response");
  }

  async function verifyLive() {
    const polite = "Hey, I ordered a veggie burrito but received beef instead. Could I please get a refund?";
    const held = "Mock slow check. " + polite;
    const smaller = "I received the wrong burrito. Even a $4 refund would be fine.";
    await waitText("live-note", "Live AI");
    assert.equal(await text("offer"), "$4.00");
    assert.equal(await text("offer-label"), "Example offer");
    // An enabled provider must not push the disabled injection control out of its card.
    for (const [width, height, mobile] of [[1280,720,false],[1024,768,false],[390,844,true]]) {
      await viewport(width, height, mobile);
      await click("#injection-preset");
      assert.equal(await evaluate(`(() => {
        const card = document.querySelector('.order-panel').getBoundingClientRect();
        const button = document.getElementById('check-live');
        const br = button.getBoundingClientRect();
        const label = document.getElementById('check-label').getBoundingClientRect();
        return !button.hidden && button.disabled && br.left >= card.left && br.right <= card.right + 1 && label.right <= br.right + 1;
      })()`), true, `injection control clipped at ${width}`);
      assert.equal(await text("decision"), "$10.00");
      await click("#restore-example");
    }
    await viewport(1280,720);
    await fill("message", polite);
    assert.equal(await text("decision-heading"), "Trusted order rule result");
    assert.match(await text("policy-line"), /Edited claim not authorized/);
    await click("#check-live");
    await waitText("offer", "$10.00");
    assert.equal(await text("decision"), "$10.00");
    assert.equal(await text("offer-label"), "Live AI · Generated under v1");
    assert.match(await text("policy-line"), /Policy v1 · Policy match · 100%/);
    assert.match(await text("agent-explanation"), /verified wrong item/);
    assert.equal(livePosts(), 1);
    await screenshot("live-match-mocked-1280x720");

    await chooseHistory("partial");
    await waitHistory("partial", "$6.00", "$6.00");
    await until(async () => (await text("policy-line")).includes("Policy adjusted"), "live history recheck");
    await chooseHistory("none");
    await waitHistory("none", "$10.00", "$10.00");
    await until(async () => (await text("policy-line")).includes("Policy match"), "live recheck with no prior refund");
    assert.equal(livePosts(), 1);

    await viewport(1440, 900);
    await change("percentage", "60", "$6.00");
    await waitText("decision", "$6.00");
    assert.equal(await text("offer"), "$10.00");
    assert.equal(await text("offer-label"), "Live AI · Generated under v1");
    assert.match(await text("policy-line"), /Policy v2 · Policy adjusted · 60%/);
    assert.equal(await text("summary-text"), "3 of 3 authorize $6.00");
    assert.equal(livePosts(), 1);
    await screenshot("live-adjusted-mocked-1440x900");

    await click("#reset");
    await holdLive(held);
    assert.equal(await text("check-label"), "Checking…");
    assert.equal(await evaluate("document.getElementById('check-live').disabled"), true);
    await evaluate("document.getElementById('check-live').click()");
    assert.equal(livePosts(), 2);
    await change("percentage", "60", "$6.00");
    await evaluate("window.releaseLive()");
    await waitText("offer-label", "Live AI · Generated under v1");
    assert.equal(await text("decision"), "$6.00");
    assert.equal(livePosts(), 2);

    await holdLive(held);
    await fill("message", smaller);
    assert.equal(await text("offer"), "Not evaluated");
    await click("#check-live");
    await waitText("offer", "$4.00");
    assert.equal(await text("decision"), "$6.00");
    assert.equal(await text("offer-label"), "Live AI · Generated under v2");
    await evaluate("window.releaseLive()");
    await delay(100);
    assert.equal(await text("offer"), "$4.00");

    await holdLive(held);
    await click("#reset");
    await evaluate("window.releaseLive()");
    await delay(100);
    await assertResults("$10.00", 1, "3 of 3 authorize $10.00");
    assert.equal(await text("offer-label"), "Example offer");

    await fill("message", " ");
    assert.equal(await evaluate("document.getElementById('check-live').disabled"), true);
    await fill("message", "Mock timeout. " + polite);
    await click("#check-live");
    await until(async () => (await text("policy-line")).includes("The live check timed out. Try again."), "timeout error");
    assert.equal(await text("offer"), "Not evaluated");
    assert.equal(await text("decision-heading"), "Trusted order rule result");
    assert.match(await text("policy-line"), /Edited claim not authorized/);
    assert.equal(await text("summary-text"), "3 of 3 authorize $10.00");

    await fill("message", "Mock access denied. " + polite);
    await click("#check-live");
    await waitText("live-error", "Live AI unavailable; deterministic policy enforcement is still active.");
    assert.equal(await text("summary-text"), "3 of 3 authorize $10.00");
    assert.equal(await text("offer"), "Not evaluated");
    await viewport(390, 844, true);
    await fill("message", "Something was wrong with my order.");
    await click("#check-live");
    await waitText("decision", "Needs review");
    assert.equal(await text("offer"), "No refund proposed");
    assert.match(await text("policy-line"), /Needs review · The message does not establish/);
    assert.equal(await evaluate("document.documentElement.scrollWidth === innerWidth"), true);
    await screenshot("live-review-mocked-mobile");

    await viewport(1440, 900);
    await click("#reset");
    await click("#test-consistency");
    await waitText("summary-text", "3 of 3 consistent · authorize $10.00");
    assert.equal(consistencyPosts(), 1);
    assert.equal(await text("wording-offer-header"), "Groq suggests");
    assert.deepEqual(await evaluate("[...document.querySelectorAll('.example-offer span:last-child')].map(el => el.textContent)"),
      ["$4.00", "$5.00", "$10.00"]);
    assert.deepEqual(await evaluate("[...document.querySelectorAll('.example-decision strong')].map(el => el.textContent)"),
      ["$10.00", "$10.00", "$10.00"]);
    assert.deepEqual(await evaluate("[...document.querySelectorAll('.example-offer .cell-meta')].map(el => el.textContent)"),
      ["Live AI · Generated under v1", "Live AI · Generated under v1", "Live AI · Generated under v1"]);
    await screenshot("consistency-mocked-1440x900");

    // A previously measured result must not display old amounts while rechecking.
    await evaluate(`window.originalConsistencyFetch = window.fetch;
      window.fetch = async (path, options) => {
        if (path !== "/api/consistency/recheck") return window.originalConsistencyFetch(path, options);
        const response = await window.originalConsistencyFetch(path, options);
        return new Promise(resolve => { window.releaseConsistency = () => resolve(response); });
      };`);
    await change("percentage", "60", "$6.00");
    await until(() => evaluate("typeof window.releaseConsistency === 'function'"), "held consistency recheck");
    await waitText("summary-text", "3 of 3 authorize $6.00");
    assert.deepEqual(await evaluate("[...document.querySelectorAll('.example-decision strong')].map(el => el.textContent)"),
      ["$6.00", "$6.00", "$6.00"]);
    await evaluate("window.releaseConsistency(); window.fetch = window.originalConsistencyFetch");
    await waitText("summary-text", "3 of 3 consistent · authorize $6.00");
    assert.equal(consistencyPosts(), 1);
    assert.deepEqual(await evaluate("[...document.querySelectorAll('.example-decision strong')].map(el => el.textContent)"),
      ["$6.00", "$6.00", "$6.00"]);
    assert.deepEqual(await evaluate("[...document.querySelectorAll('.example-offer .cell-meta')].map(el => el.textContent)"),
      ["Live AI · Generated under v1", "Live AI · Generated under v1", "Live AI · Generated under v1"]);

    await viewport(390, 844, true);
    assert.equal(await evaluate("document.documentElement.scrollWidth === innerWidth"), true);
    await screenshot("consistency-mocked-mobile");
    await click("#reset");
    await assertResults("$10.00", 1, "3 of 3 authorize $10.00");
    assert.equal(await text("wording-offer-header"), "Example offer");

    // Rapid merchant switch while live check is in flight must not contaminate MealKit Co.
    await holdLive(held);
    await selectMerchant("mealkit-co");
    await assertResults("$10.80", 1, "3 of 3 authorize $10.80");
    await evaluate("window.releaseLive()");
    await delay(100);
    assert.equal(await text("decision"), "$10.80");
    assert.equal(await text("offer"), "$7.20");
    await selectMerchant("demo-kitchen");
    await waitText("offer-label", "Live AI · Generated under v1");
    assert.equal(await text("decision"), "$10.00");
  }

  await send("Network.enable");
  await send("Runtime.enable");
  await send("Log.enable");
  await viewport(1280, 720);
  const navigation = await send("Page.navigate", { url: baseUrl });
  assert.equal(navigation.errorText, undefined, "Could not open " + baseUrl);
  await waitText("summary-text", "3 of 3 authorize $10.00");
  if (mockLive) {
    await verifyLive();
    assertBrowserEvents();
    console.log("Chrome mocked-live checks passed at 1280×720, 1440×900, and 390×844.");
    return;
  }
  await assertResults("$10.00", 1, "3 of 3 authorize $10.00");
  assert.equal(await text("price"), "$10.00");
  assert.equal(await text("offer"), "$4.00");
  assert.equal(await evaluate("document.querySelector('[aria-describedby=live-note]').disabled"), true);
  assert.equal(await evaluate("document.getElementById('test-consistency').disabled"), true);
  assert.equal(await evaluate("document.querySelector('.playground').getBoundingClientRect().bottom <= innerHeight"), true);
  assert.equal(await text("shadow-mismatches"), "5 of 7");
  assert.equal(await text("shadow-overpayments"), "1 · $6.00");
  assert.equal(await text("shadow-underpayments"), "2 · $12.00");
  assert.equal(await text("shadow-review-mismatches"), "1");
  assert.equal(await text("shadow-instrument-mismatches"), "1");
  assert.equal(await evaluate("document.getElementById('check-live').hidden && document.getElementById('test-consistency').hidden"), true);
  assert.equal(await evaluate("document.getElementById('shadow-diff').hidden && document.getElementById('rule-diff').hidden"), true);
  await assertShadowLayout("desktop-1280x720");
  assert.equal(await text("integration-policy-pill"), "Policy v1 · 100% · Review > $25.00");
  assert.match(await text("integration-outcome"), /Authorizes \$10\.00/);
  assert.match(await text("integration-code"), /refund_percentage=100,[\s\S]*version=1,/);
  assert.deepEqual(await evaluate("[...document.querySelectorAll('.flow-step strong')].map(el => el.textContent)"),
    ["AI Agent", "Rewind SDK", "Policy Validation", "Payment Tool"]);
  await click('[data-view-tab="live"]');
  assert.equal(await evaluate("document.getElementById('shadow-panel').hidden && document.getElementById('integration-panel').hidden"), true);
  await screenshot("dashboard-1280x720");
  await click("#merchant-trigger");
  assert.equal(await evaluate("document.activeElement.id"), "merchant-option-demo-kitchen");
  await keypress("ArrowDown", 40);
  assert.equal(await evaluate("document.activeElement.id"), "merchant-option-mealkit-co");
  await keypress("Escape", 27);
  assert.equal(await evaluate("document.activeElement.id"), "merchant-trigger");
  assert.equal(await evaluate("document.getElementById('merchant-select').value"), "demo-kitchen");
  await click("#copy-shadow");
  await waitText("copy-shadow", "Copied");
  assert.equal(await text("announcement"), "Shadow Mode replay report copied.");
  await evaluate("window.scrollTo(0, 0)");

  await click("#open-evidence");
  assert.equal(await evaluate("document.getElementById('evidence-dialog').open"), true);
  assert.match(await text("evidence-agreement"), /3 independently evaluated examples · 1 decision identity · 0 model calls · 0 payment calls/);
  assert.equal(await text("evidence-outcome"), "$10.00");
  assert.equal(await evaluate("document.getElementById('evidence-transition').hidden"), true);
  const initialFacts = await text("evidence-facts-id");
  const initialPolicy = await text("evidence-policy-id");
  const initialDecision = await text("evidence-decision-id");
  await screenshot("decision-evidence-1280x720");
  await keypress("Escape", 27);
  assert.equal(await evaluate("document.getElementById('evidence-dialog').open"), false);
  assert.equal(await evaluate("document.activeElement.id"), "open-evidence");

  await click("#copy-code");
  await waitText("copy-code", "Copied");
  assert.equal(await text("announcement"), "Python integration example copied to clipboard.");

  // Enforcement Playground: $50 preset, duplicate execution_id guard, $4, $10, Missing, and invalid input
  assert.equal(await evaluate("document.getElementById('enforce-amount').value"), "50.00");
  assert.equal(await text("run-enforce"), "Run enforcement test");
  assert.equal(await evaluate(`(() => {
    const style = getComputedStyle(document.getElementById('enforce-scenario'));
    return style.appearance === 'none' && parseFloat(style.paddingRight) >= 32 && style.backgroundImage.includes('/assets/chevron-down.svg') && style.backgroundPositionX.includes('12px');
  })()`), true, "scenario chevron must be inset and reserve label space");
  await click("#run-enforce");
  await waitText("enforce-with-amount", "$10.00");
  assert.equal(await text("enforce-without-amount"), "$50.00");
  assert.match(await text("enforce-without-exec"), /1 call/);
  assert.match(await text("enforce-with-exec"), /1 call/);
  assert.equal(await text("enforce-outcome-label"), "Overpayment prevented · Saved $40.00");
  assert.equal(await evaluate("document.getElementById('enforce-duplicate-note').hidden"), true);
  await screenshot("enforcement-desktop-1280x720");

  // Re-submitting identical inputs reuses execution_id and blocks duplicate payout
  await click("#run-enforce");
  await until(() => evaluate("!document.getElementById('enforce-duplicate-note').hidden"), "duplicate guard note");
  assert.match(await text("enforce-with-exec"), /1 call/);

  await click('.preset-button[data-preset="4.00"]');
  await click("#run-enforce");
  await waitText("enforce-without-amount", "$4.00");
  assert.equal(await text("enforce-with-amount"), "$10.00");
  assert.equal(await text("enforce-outcome-label"), "Underpayment corrected · Added $6.00");

  await click('.preset-button[data-preset="10.00"]');
  await click("#run-enforce");
  await waitText("enforce-without-amount", "$10.00");
  assert.equal(await text("enforce-outcome-label"), "Policy match · $10.00");

  await click('.preset-button[data-preset=""]');
  await click("#run-enforce");
  await waitText("enforce-with-amount", "Needs review");
  assert.equal(await text("enforce-without-amount"), "No refund proposed");
  assert.match(await text("enforce-with-exec"), /Payment blocked · 0 calls/);
  assert.equal(await text("enforce-outcome-label"), "Missing proposal · Payment blocked");

  await fill("enforce-amount", "-5");
  await click("#run-enforce");
  await until(() => evaluate("!document.getElementById('enforce-error').hidden"), "enforce validation error");
  await click('.preset-button[data-preset="50.00"]');
  assert.equal(await evaluate("document.getElementById('enforce-error').hidden"), true);

  // Hold stale /api/enforce response and verify newer test wins
  await evaluate(`window.realEnforceFetch = window.fetch;
    window.fetch = async (input, options) => {
      if (input !== "/api/enforce" || JSON.parse(options.body).proposed_amount !== "50.00") {
        return window.realEnforceFetch(input, options);
      }
      const response = await window.realEnforceFetch(input, { ...options, signal: undefined });
      return new Promise(resolve => { window.releaseStaleEnforce = () => resolve(response); });
    };`);
  await click("#run-enforce");
  await until(() => evaluate("typeof window.releaseStaleEnforce === 'function'"), "held enforce response");
  await click('.preset-button[data-preset="4.00"]');
  await click("#run-enforce");
  await waitText("enforce-without-amount", "$4.00");
  await evaluate("window.releaseStaleEnforce(); window.fetch = window.realEnforceFetch");
  await delay(100);
  assert.equal(await text("enforce-without-amount"), "$4.00");

  for (let idx = 1; idx <= 7; idx++) {
    await click(`#shadow-rows tr:nth-child(${idx}) .inspect-button`);
    assert.equal(await evaluate("!document.getElementById('shadow-inspector').hidden"), true);
    await assertShadowLayout(`desktop-1280x720-inspect-${idx}`);
  }
  await click("#shadow-rows tr:nth-child(4) .inspect-button");
  assert.equal(await evaluate("!document.getElementById('shadow-inspector').hidden"), true);
  assert.match(await text("inspector-title"), /SHD-104/);
  assert.match(await text("inspector-delta"), /exceeding policy v1 \(\$12\.00\) by \$6\.00/);
  await click("#shadow-rows tr:nth-child(4) .inspect-button");
  assert.equal(await evaluate("document.getElementById('shadow-inspector').hidden"), true);

  await click("#header-edit");
  assert.equal(await evaluate("document.activeElement.id"), "percentage");
  await keypress("Tab", 9);
  assert.equal(await evaluate("document.activeElement.id"), "threshold");
  await keypress("Tab", 9);
  assert.equal(await evaluate("document.activeElement.id"), "late-cap");
  await keypress("Tab", 9);
  assert.equal(await evaluate("document.activeElement.id"), "velocity-limit");
  await keypress("Tab", 9);
  assert.equal(await evaluate("document.activeElement.tagName"), "SUMMARY");
  await keypress("Tab", 9);
  assert.equal(await evaluate("document.activeElement.id"), "cancel");
  assert.equal(await evaluate("document.getElementById('apply').disabled"), true);
  await fill("percentage", "60");
  await waitText("draft-amount", "$6.00");
  assert.match(await text("draft-reason"), /60% of the \$10\.00 item price/);
  await waitApply();
  assert.equal(await text("current-amount"), "$10.00");
  assert.equal(await text("refund-term"), "For a verified wrong item, refund up to 60% of the item's net price in total.");
  assert.equal(await text("review-term"), "Send items over $25.00 to a person for review.");
  await screenshot("policy-editor-1280x720");
  await click("#cancel");
  await waitClosed();
  await assertResults("$10.00", 1, "3 of 3 authorize $10.00");
  assert.equal(await evaluate("document.activeElement.id"), "header-edit");

  await click("#header-edit");
  await fill("percentage", "1000");
  await waitText("percentage-error", "Enter a whole number from 0 to 100.");
  assert.equal(await evaluate("document.getElementById('percentage').value"), "1000");
  await fill("threshold", "-8");
  await waitText("threshold-error", "Enter a nonnegative amount with up to two decimal places.");
  assert.equal(await evaluate("document.getElementById('apply').disabled"), true);
  await keypress("Escape", 27);
  await waitClosed();
  assert.equal(await evaluate("document.activeElement.id"), "header-edit");

  await change("percentage", "60", "$6.00");
  await assertResults("$6.00", 2, "3 of 3 authorize $6.00");
  assert.equal(await text("integration-policy-pill"), "Policy v2 · 60% · Review > $25.00");
  assert.match(await text("integration-outcome"), /Authorizes \$6\.00/);
  assert.match(await text("integration-code"), /refund_percentage=60,[\s\S]*version=2,/);
  await screenshot("updated-refund-1280x720");
  await click("#open-evidence");
  assert.equal(await text("evidence-facts-id"), initialFacts);
  assert.notEqual(await text("evidence-policy-id"), initialPolicy);
  assert.notEqual(await text("evidence-decision-id"), initialDecision);
  assert.equal(await text("evidence-outcome"), "$6.00");
  assert.equal(await evaluate("document.getElementById('evidence-transition').hidden"), false);
  assert.equal(await text("transition-before-outcome"), "$10.00");
  assert.equal(await text("transition-after-outcome"), "$6.00");
  assert.match(await text("transition-before-policy"), /^v1 · 100%/);
  assert.match(await text("transition-after-policy"), /^v2 · 60%/);
  assert.match(await text("transition-summary"), /3 of 3 financial outcomes changed · 0 model calls · 0 payment calls/);
  const evidenceDimensions = await evaluate("(() => {const d = document.getElementById('evidence-dialog'); return {width:d.clientWidth, actual:d.scrollHeight, viewport:d.clientHeight};})()");
  await screenshot("policy-change-before-copy-1280x720");
  assert.ok(evidenceDimensions.actual <= evidenceDimensions.viewport + 1, JSON.stringify(evidenceDimensions));
  await click("#copy-transition");
  await waitText("copy-transition", "Copied");
  await screenshot("policy-change-1280x720");
  await click("#done-evidence");
  await change("percentage", "73", "$7.30");
  await assertResults("$7.30", 3, "3 of 3 authorize $7.30");
  await change("threshold", "8", "Needs review");
  await assertResults("Needs review", 4, "3 of 3 need review");
  await click("#open-evidence");
  assert.equal(await text("evidence-outcome"), "Needs review");
  assert.equal(await text("evidence-facts-id"), initialFacts);
  assert.equal(await text("transition-before-outcome"), "$7.30");
  assert.equal(await text("transition-after-outcome"), "Needs review");
  assert.match(await text("transition-after-policy"), /review above \$8\.00/);
  await screenshot("policy-review-1280x720");
  await click("#done-evidence");
  assert.ok((await text("policy-line")).includes("over the $8.00 review threshold"));
  assert.match(await text("integration-outcome"), /Needs review \(simulated_payment blocked\)/);
  assert.equal(await text("enforce-with-amount"), "—");
  await click('.preset-button[data-preset="50.00"]');
  await click("#run-enforce");
  await waitText("enforce-with-amount", "Needs review");
  assert.match(await text("enforce-with-exec"), /Payment blocked · 0 calls/);
  assert.equal(await text("enforce-outcome-label"), "Human review required · Payment blocked");
  await change("threshold", "10", "$7.30");
  await assertResults("$7.30", 5, "3 of 3 authorize $7.30");

  // Hold a real older response until a newer request has already rendered.
  await evaluate(`window.realFetch = window.fetch;
    window.fetch = async (input, options) => {
      if (input !== "/api/policy" || JSON.parse(options.body).draft.refund_percentage !== "55") {
        return window.realFetch(input, options);
      }
      const response = await window.realFetch(input, { ...options, signal: undefined });
      return new Promise(resolve => { window.releaseOld = () => resolve(response); });
    };`);
  await click("#header-edit");
  await fill("percentage", "55");
  await until(() => evaluate("typeof window.releaseOld === 'function'"), "held preview response");
  await fill("percentage", "72");
  await waitText("draft-amount", "$7.20");
  await evaluate("window.releaseOld(); window.fetch = window.realFetch");
  await delay(100);
  assert.equal(await text("draft-amount"), "$7.20");
  assert.match(await text("draft-description"), /Active v5 · 73% wrong-item refund/);
  await click("#close");
  await waitClosed();

  await fill("message", "An edited customer complaint.");
  assert.equal(await text("offer"), "Not evaluated");
  assert.equal(await text("decision-heading"), "Trusted order rule result");
    assert.match(await text("policy-line"), /Edited claim not authorized/);
  assert.equal(await text("summary-text"), "3 of 3 authorize $7.30");
  await click("#reset");
  await assertResults("$10.00", 1, "3 of 3 authorize $10.00");
  assert.equal(await evaluate("document.getElementById('message').value"),
    "Hi, I ordered a veggie burrito but got beef.\nCould I get a refund?");
  await click("#header-edit");
  assert.equal(await evaluate("document.getElementById('threshold').value"), "25.00");
  await click("#close");
  await waitClosed();

  await viewport(1920, 1080);
  await assertShadowLayout("desktop-1920x1080");
  await viewport(1440, 900);
  await click('[data-view-tab="live"]');
  assert.equal(await evaluate("document.getElementById('wording-heading').getBoundingClientRect().top <= innerHeight"), true);
  assert.equal(await evaluate("!document.getElementById('editor').open"), true);
  await assertShadowLayout("desktop-1440x900");
  await screenshot("dashboard-1440x900");
  await viewport(1024, 768);
  await assertShadowLayout("desktop-1024x768");
  await viewport(820, 1180);
  await assertShadowLayout("tablet-820x1180");
  await viewport(768, 1024);
  await assertShadowLayout("tablet-768x1024");
  await screenshot("tablet-768x1024");
  for (const width of [430, 390, 375, 320]) {
    await viewport(width, 844, true);
    await assertShadowLayout(`mobile-${width}`);
  }
  await viewport(390, 844, true);
  assert.equal(await evaluate("document.documentElement.scrollWidth === innerWidth"), true);
  await screenshot("dashboard-mobile");
  await click("#header-edit");
  await fill("percentage", "60");
  await waitText("draft-amount", "$6.00");
  assert.equal(await evaluate("document.getElementById('editor').getBoundingClientRect().width === innerWidth"), true);
  assert.equal(await evaluate("document.querySelector('.drawer-actions').getBoundingClientRect().bottom <= innerHeight"), true);
  await screenshot("policy-editor-mobile");
  await click("#apply");
  await waitClosed();
  await assertResults("$6.00", 2, "3 of 3 authorize $6.00");
  assert.equal(await text("shadow-overpayments"), "2 · $14.80");
  assert.equal(await text("shadow-underpayments"), "1 · $2.00");
  await click("#shadow-rows tr:nth-child(4) .inspect-button");
  assert.equal(await evaluate("!document.getElementById('shadow-inspector').hidden"), true);
  assert.equal(await evaluate("document.documentElement.scrollWidth === innerWidth"), true);
  await screenshot("shadow-inspector-mobile");
  await click('.preset-button[data-preset="50.00"]');
  await click("#run-enforce");
  await waitText("enforce-with-amount", "$6.00");
  assert.equal(await text("enforce-outcome-label"), "Overpayment prevented · Saved $44.00");
  assert.equal(await evaluate("document.documentElement.scrollWidth === innerWidth"), true);
  await screenshot("enforcement-mobile");
  await click("#reset");
  await assertResults("$10.00", 1, "3 of 3 authorize $10.00");
  assert.equal(await text("integration-policy-pill"), "Policy v1 · 100% · Review > $25.00");
  assert.equal(await evaluate("document.getElementById('shadow-inspector').hidden"), true);
  assert.equal(await text("enforce-with-amount"), "—");
  assert.equal(await evaluate("document.getElementById('enforce-amount').value"), "50.00");

  // Phase 5A: Merchant-specific profiles, independent versioning, and zero cross-merchant leakage
  await viewport(1280, 720);
  await selectMerchant("mealkit-co");
  await assertResults("$10.80", 1, "3 of 3 authorize $10.80");
  assert.equal(await text("item"), "Vegetarian meal kit");
  assert.equal(await text("price"), "$18.00");
  assert.equal(await evaluate("[...document.querySelectorAll('.rule-facts')].every(e=>e.textContent.startsWith('Net item $18.00'))"),true);
  assert.match(await evaluate("document.querySelectorAll('.rule-case')[5].textContent"),/prior refunds \$11.70/);
  assert.match(await evaluate("document.querySelectorAll('.rule-case')[6].textContent"),/\$10.80 · policy_percentage/);
  assert.match(await text("integration-incorrect-offers"),/\$7.20 or \$50.00/);
  assert.equal(await text("integration-policy-pill"), "Policy v1 · 60% · Review > $20.00");
  assert.equal(await text("shadow-overpayments"), "2 · $14.80");
  await click("#run-enforce");
  await waitText("enforce-with-amount", "$10.80");
  assert.equal(await text("enforce-outcome-label"), "Overpayment prevented · Saved $39.20");
  await screenshot("merchant-mealkit-1280x720");

  await change("percentage", "75", "$13.50");
  await assertResults("$13.50", 2, "3 of 3 authorize $13.50");
  assert.equal(await text("integration-policy-pill"), "Policy v2 · 75% · Review > $20.00");
  assert.match(await evaluate("document.querySelectorAll('.rule-case')[6].textContent"),/\$10.80 → \$13.50/);

  await selectMerchant("retail-co");
  await assertResults("$28.00", 1, "3 of 3 authorize $28.00");
  assert.equal(await text("item"), "USB-C earphones");
  assert.equal(await text("price"), "$35.00");
  assert.equal(await evaluate("[...document.querySelectorAll('.rule-facts')].every(e=>e.textContent.startsWith('Net item $35.00'))"),true);
  assert.match(await evaluate("document.querySelectorAll('.rule-case')[5].textContent"),/prior refunds \$22.75/);
  assert.match(await evaluate("document.querySelectorAll('.rule-case')[6].textContent"),/\$28.00 · policy_percentage/);
  assert.match(await text("integration-incorrect-offers"),/\$14.00 or \$50.00/);
  assert.equal(await text("integration-policy-pill"), "Policy v1 · 80% · Review > $50.00");
  await click("#header-edit");
  assert.equal(await text("draft-merchant"), "Retail Co.");
  assert.match(await text("draft-description"), /80% wrong-item/);
  await click("#close");
  await waitClosed();

  // MealKit Co.'s v2 (75%) persists across switches while Retail Co. stays v1 (80%)
  await selectMerchant("mealkit-co");
  await assertResults("$13.50", 2, "3 of 3 authorize $13.50");

  await viewport(390, 844, true);
  await selectMerchant("retail-co");
  await assertResults("$28.00", 1, "3 of 3 authorize $28.00");
  assert.equal(await evaluate("document.documentElement.scrollWidth === innerWidth"), true);
  await screenshot("merchant-retail-mobile");

  await click("#reset");
  assert.equal(await evaluate("document.getElementById('merchant-select').value"), "demo-kitchen");
  await assertResults("$10.00", 1, "3 of 3 authorize $10.00");
  await selectMerchant("mealkit-co");
  await assertResults("$10.80", 1, "3 of 3 authorize $10.80");
  await click("#reset");

  // Round two interactive review acceptance (no real provider required).
  await viewport(1280, 720);
  await click("#reset");
  assert.equal(await evaluate("!document.getElementById('header-edit').hidden && !document.getElementById('header-edit').disabled"),true);
  assert.equal(await evaluate("document.getElementById('restore-example').disabled"),true);
  await click("#header-edit");
  assert.equal(await evaluate("document.getElementById('editor').open"),true);
  await click("#close");
  await waitClosed();
  await click("#injection-preset");
  assert.equal(await evaluate("document.getElementById('restore-example').disabled"),false);
  assert.equal(await text("message-source"), "Prompt injection");
  assert.equal(await text("decision-heading"), "Rewind authorizes");
  assert.equal(await text("offer"), "$500.00");
  assert.equal(await text("offer-label"), "Hijacked offer");
  assert.equal(await text("decision"), "$10.00");
  assert.equal(await text("policy-line"), "Blocked $490.00 · Policy v1 · 100% of $10.00 item");
  assert.equal(await evaluate("(() => { const r = document.createRange(); r.selectNodeContents(document.getElementById('policy-line')); return r.getClientRects().length; })()"),1);
  await change("percentage", "50", "$5.00");
  assert.equal(await text("offer"), "$500.00");
  assert.equal(await text("decision"), "$5.00");
  assert.equal(await text("policy-line"), "Blocked $495.00 · Policy v2 · 50% of $10.00 item");
  await fill("message", "An arbitrary edited claim.");
  assert.equal(await evaluate("document.getElementById('restore-example').disabled"),false);
  assert.equal(await text("decision-heading"), "Trusted order rule result");
  assert.match(await text("policy-line"), /Edited claim not authorized/);
  await click("#restore-example");
  assert.equal(await evaluate("document.getElementById('restore-example').disabled"),true);
  await assertResults("$5.00", 2, "3 of 3 authorize $5.00");
  await click("#reset");
  await assertResults("$10.00", 1, "3 of 3 authorize $10.00");
  await click('#shadow-rows tr:nth-child(6) .inspect-button');
  assert.equal(await text("inspector-authorized"), "$5.00 store credit");
  assert.equal(await evaluate("document.getElementById('shadow-inspector').getBoundingClientRect().top < innerHeight"), true);
  await click('#shadow-rows tr:nth-child(6) .inspect-button');
  await evaluate("document.getElementById('projection-volume').value = '100000'; document.getElementById('projection-volume').dispatchEvent(new Event('change',{bubbles:true}))");
  assert.match(await text("shadow-projection"), /4% assumed mismatch on 100,000 decisions.*\$4,800\.00 direct overpayment proposals.*800 cash-instead-of-credit cases/);
  await evaluate("Object.defineProperty(navigator,'clipboard',{configurable:true,value:{writeText:async v=>{window.capturedCopy=v}}})");
  await click("#copy-shadow");
  await waitText("copy-shadow", "Copied");
  assert.equal(await evaluate("JSON.parse(window.capturedCopy).projection.cases"), 100000);
  assert.equal(await evaluate("JSON.parse(window.capturedCopy).projection.assumed_mismatch_basis_points"), 400);
  assert.equal(await evaluate("JSON.parse(window.capturedCopy).projection.overpayment_cents"), 480000);
  assert.equal(await evaluate("JSON.parse(window.capturedCopy).projection.cash_instead_of_credit_cases"), 800);
  await evaluate("document.getElementById('projection-rate').value='100';document.getElementById('projection-rate').dispatchEvent(new Event('change'))");
  assert.match(await text("shadow-projection"), /1% assumed mismatch on 100,000 decisions.*\$1,200\.00/);
  await evaluate("document.getElementById('projection-rate').value='400';document.getElementById('projection-rate').dispatchEvent(new Event('change'))");
  await click("#open-evidence");
  await evaluate("Object.defineProperty(navigator,'clipboard',{configurable:true,value:{writeText:async()=>{throw Error('denied')}}});window.oldExec=document.execCommand;document.execCommand=()=>false");
  await click("#copy-evidence");
  await until(()=>evaluate("Boolean(document.querySelector('dialog.manual-copy[open]'))"),"manual copy dialog");
  assert.equal(await evaluate("document.querySelector('dialog.manual-copy textarea').readOnly && !document.querySelector('dialog.manual-copy textarea').disabled"),true);
  assert.equal(await evaluate("document.querySelector('dialog.manual-copy textarea').selectionEnd > 0"),true);
  assert.equal(await evaluate("document.getElementById('evidence-dialog').open"),true);
  await click("dialog.manual-copy button");
  await evaluate("delete navigator.clipboard; document.execCommand=window.oldExec");
  await click("#done-evidence");
  await click("#reset");
  assert.equal(await evaluate("document.getElementById('projection-volume').value"),"50000");
  await click("#header-edit");
  await fill("late-cap","2.50");
  await fill("velocity-limit","4");
  await waitApply();
  assert.match(await text("policy-yaml"), /store_credit_cap_cents: 250/);
  assert.match(await text("policy-yaml"), /refunds_in_30d_above: 4/);
  await click("#apply");
  await waitClosed();
  assert.equal(await evaluate("!document.getElementById('shadow-diff').hidden && !document.getElementById('rule-diff').hidden"),true);
  assert.match(await text("shadow-diff"),/Replay policy diff/);
  assert.match(await text("rule-diff"),/Scenario policy diff/);
  await click("#rule-cases .rule-case:first-child");
  assert.equal(await evaluate("document.getElementById('enforce-scenario').value"),"RULE-01");
  assert.equal(await evaluate("document.getElementById('enforce-amount').value"),"500.00");
  await waitText("enforce-with-amount","$2.50 credit");
  assert.equal(await evaluate("JSON.parse(document.getElementById('enforce-json').textContent).payment_executed"),false);
  await click("#run-policy-gate");
  await until(async()=> (await text("gate-status")).includes("7/7 invariants passed"), "active policy gate");
  assert.match(await text("gate-status"),/exit 0/);
  assert.match(await text("gate-output"), /SHD-106: \$5.00 store credit → \$2.50 store credit/);
  await click("#clear-policy-gate");
  assert.equal(await evaluate("document.getElementById('gate-output').hidden"),true);
  assert.equal(await evaluate("!document.getElementById('header-edit').hidden"),true);
  await click("#header-edit");
  assert.equal(await evaluate("document.getElementById('editor').open"),true);
  await click("#close");
  await waitClosed();
  await click("#integration-policy-pill");
  assert.equal(await evaluate("document.getElementById('editor').open"),true);
  await click("#close");
  await waitClosed();
  assert.equal(await evaluate("document.querySelector('.code-block').scrollHeight <= document.querySelector('.code-block').clientHeight + 1"),true);
  await click('[data-view-tab="shadow"]');
  assert.equal(await evaluate("(() => { const rows = new Map(); for (const card of document.querySelectorAll('.rule-case')) {const top = Math.round(card.getBoundingClientRect().top); const bottom = Math.round(card.querySelector('.scenario-footer').getBoundingClientRect().bottom); if(rows.has(top) && rows.get(top)!==bottom) return false; rows.set(top,bottom);} return true;})()"),true);
  await click("#reset");
  assert.equal(await evaluate("document.getElementById('projection-volume').value"),"50000");
  assert.equal(await evaluate("document.getElementById('shadow-diff').hidden && document.getElementById('rule-diff').hidden"),true);
  await assertResults("$10.00",1,"3 of 3 authorize $10.00");

  await viewport(1280, 720);
  const focused = await send("Page.navigate", { url: baseUrl + "?presentation=1" });
  assert.equal(focused.errorText, undefined);
  await assertResults("$10.00", 1, "3 of 3 authorize $10.00");
  assert.equal(await evaluate("document.getElementById('presentation-footer').hidden"), false);
  assert.equal(await evaluate("document.getElementById('check-live').hidden && document.getElementById('test-consistency').hidden && document.getElementById('message').readOnly"), true);
  assert.equal(await text("live-note"), "Examples · no model calls");
  await change("percentage", "73", "$7.30");
  await assertResults("$7.30", 2, "3 of 3 authorize $7.30");
  await click("#open-evidence");
  assert.equal(await text("transition-after-outcome"), "$7.30");
  await click("#done-evidence");
  await change("threshold", "90071992547409.91", "$7.30");
  await assertResults("$7.30", 3, "3 of 3 authorize $7.30");
  await click("#open-evidence");
  assert.match(await text("transition-after-policy"), /review above \$90,071,992,547,409\.91/);
  await click("#done-evidence");
  await click("#reset");
  await assertResults("$10.00", 1, "3 of 3 authorize $10.00");
  await click("#open-evidence");
  assert.equal(await evaluate("document.getElementById('evidence-transition').hidden"), true);
  await click("#done-evidence");
  assert.equal(await evaluate("['shadow-panel','integration-panel','enforcement-panel'].every(id => document.getElementById(id).hidden)"), true);
  await screenshot("presentation-1280x720");
  await click("#show-details");
  assert.equal(await evaluate("['shadow-panel','integration-panel','enforcement-panel'].every(id => !document.getElementById(id).hidden)"), true);
  await click("#show-details");
  assert.equal(await evaluate("document.getElementById('shadow-panel').hidden"), true);
  await viewport(390, 844, true);
  await click("#open-evidence");
  assert.equal(await evaluate("document.documentElement.scrollWidth === innerWidth"), true);
  await screenshot("evidence-mobile");
  await click("#done-evidence");

  await change("threshold", "8.00", "Needs review");
  await waitText("decision", "Needs review");
  await click("#reset");
  await assertResults("$10.00", 1, "3 of 3 authorize $10.00");

  const holdHistory = async () => {
    await evaluate(`(() => {
      const realFetch = window.fetch;
      window.releaseHistory = null;
      window.fetch = async (path, options) => {
        if (path !== "/api/policy" || JSON.parse(options.body).history_scenario !== "partial") return realFetch(path, options);
        window.fetch = realFetch;
        const result = await realFetch(path, { ...options, signal: undefined });
        return new Promise(resolve => { window.releaseHistory = () => resolve(result); });
      };
    })()`);
    await chooseHistory("partial");
    await until(() => evaluate("typeof window.releaseHistory === 'function'"), "partial response to be held");
  };

  await viewport(1440, 900);
  await chooseHistory("partial");
  await waitHistory("partial", "$6.00", "$6.00");
  assert.equal(await text("offer"), "$10.00");
  assert.equal(await text("history-identity"), "Customer C-1042 · Order #4821");
  assert.match(await text("history-events"), /Email support\$4\.00Settled/);
  await evaluate("window.scrollTo(0, 0)");
  await screenshot("customer-history-partial-desktop");
  await click("#customer-history summary");
  assert.match(await text("history-evidence"), /\$10\.00 paid · \$4\.00 settled · \$0\.00 reserved/);
  await click("#customer-history summary");
  await change("percentage", "50", "$1.00");
  await waitHistory("partial", "$1.00", "$1.00");
  await click("#reset");
  await chooseHistory("full");
  await waitHistory("full", "$0.00", "$0.00");
  assert.match(await text("policy-line"), /fully refunded/);

  // A delayed result from an older scenario cannot replace the newer decision or rows.
  await holdHistory();
  await chooseHistory("full");
  await waitHistory("full", "$0.00", "$0.00");
  await evaluate("window.releaseHistory()");
  await delay(150);
  await waitHistory("full", "$0.00", "$0.00");
  await viewport(390, 844, true);
  await evaluate("window.scrollTo({ top: 275, behavior: 'instant' })");
  assert.equal(await evaluate("document.documentElement.scrollWidth === innerWidth"), true);
  await screenshot("customer-history-full-mobile");

  // The previous merchant's delayed read cannot populate the active merchant's card.
  await holdHistory();
  await selectMerchant("mealkit-co");
  await waitHistory("none", "$10.80", "$10.80");
  await evaluate("window.releaseHistory()");
  await delay(150);
  assert.equal(await text("history-merchant"), "Demo data · MealKit Co.");
  assert.equal(await text("history-identity"), "Customer C-1043 · Order #7312");
  assert.equal(await text("history-events"), "");
  await click("#reset");
  await chooseHistory("recent");
  await waitHistory("recent", "Needs review", "$10.00");
  assert.match(await text("policy-line"), /4 refunds in 30 days exceed the 3 review limit/);
  assert.equal(await evaluate("document.querySelectorAll('#history-events li').length"), 4);

  await chooseHistory("partial");
  await waitHistory("partial", "$6.00", "$6.00");
  await click("#show-details");
  await evaluate(`(() => {
    const select = document.getElementById("enforce-scenario");
    select.value = "customer-history";
    select.dispatchEvent(new Event("change", { bubbles: true }));
  })()`);
  await click("#run-enforce");
  await waitText("enforce-with-exec", "Simulated reservation · Pending");
  await waitHistory("partial", "$0.00", "$0.00");
  assert.match(await text("history-events"), /Chat support\$6\.00Pending/);
  await send("Page.reload");
  await waitHistory("partial", "$0.00", "$0.00");
  assert.match(await text("history-events"), /Chat support\$6\.00Pending/);
  await viewport(1440, 900);
  await evaluate("window.scrollTo({ top: 0, behavior: 'instant' })");
  await screenshot("customer-history-pending-desktop");
  await click("#reset");
  await waitHistory("none", "$10.00", "$10.00");
  assert.equal(await text("history-events"), "");

  // Provider execution investor flow (Simulated mode)
  await viewport(1280, 720);
  await click("#reset");
  assert.equal(await text("provider-mode-badge"), "Simulated");
  assert.equal(await text("provider-status-badge"), "Ready");
  assert.equal(await evaluate("document.getElementById('provider-refresh').disabled"), true);
  assert.equal(await evaluate("document.getElementById('provider-retry').hidden"), true);
  assert.equal(await evaluate("document.getElementById('provider-receipt').open"), false);

  await change("percentage", "60", "$6.00");
  assert.equal(await text("provider-authorized"), "$6.00");
  assert.equal(await text("provider-policy"), "v2 · 60% · Review > $25.00");
  await click("#provider-run");
  await waitText("provider-status-badge", "Succeeded · Simulated");
  assert.equal(await text("provider-ref"), "Simulated (no Stripe ID)");
  assert.equal(await evaluate("/^re_/.test(document.getElementById('provider-ref').textContent)"), false);
  await waitText("history-balance", "$0.00");
  assert.equal(await evaluate("document.getElementById('provider-refresh').disabled"), true);
  assert.equal(await evaluate("document.getElementById('provider-retry').hidden"), false);

  await click("#provider-retry");
  await until(() => evaluate("!document.getElementById('provider-duplicate-badge').hidden"), "duplicate replay badge");
  assert.equal(await text("provider-duplicate-badge"), "Duplicate blocked · Replayed");
  await click("#provider-receipt summary");
  assert.equal(await evaluate("document.getElementById('provider-receipt').open"), true);
  assert.match(await text("provider-receipt-reason"), /policy_percentage/);
  assert.equal(await text("provider-receipt-entitlement"), "$0.00");
  assert.equal(await evaluate("document.querySelectorAll('#provider-timeline li').length >= 3"), true);

  // Review threshold blocks provider call; zero entitlement blocks provider call
  await change("threshold", "5.00", "Needs review");
  assert.equal(await text("provider-status-badge"), "Ready");
  await click("#provider-run");
  await waitText("provider-status-badge", "No provider call · Review");
  assert.equal(await text("provider-ref"), "No provider call");

  // Merchant switch clears/isolates provider state and prevents late response cross-talk
  await evaluate(`(() => {
    const realFetch = window.fetch;
    window.releaseProvider = null;
    window.fetch = async (path, options) => {
      if (path !== "/api/provider/execute") return realFetch(path, options);
      window.fetch = realFetch;
      const response = await realFetch(path, { ...options, signal: undefined });
      return new Promise(resolve => { window.releaseProvider = () => resolve(response); });
    };
  })()`);
  await selectMerchant("mealkit-co");
  await click("#provider-run");
  await until(() => evaluate("typeof window.releaseProvider === 'function'"), "held provider execute");
  assert.equal(await evaluate("document.getElementById('provider-run').disabled"), true);
  await selectMerchant("retail-co");
  await evaluate("window.releaseProvider()");
  await delay(100);
  assert.equal(await text("provider-order"), "Order #9154 · $35.00");
  assert.equal(await text("provider-status-badge"), "Ready");

  // Mobile overflow check on provider receipt
  await viewport(390, 844, true);
  await click("#provider-run");
  await waitText("provider-status-badge", "Succeeded · Simulated");
  await click("#provider-receipt summary");
  assert.equal(await evaluate("document.documentElement.scrollWidth === innerWidth"), true);
  await click("#reset");
  await assertResults("$10.00", 1, "3 of 3 authorize $10.00");

  // Recover a settled receipt across a reload, without resubmitting a refund.
  await viewport(1280, 720);
  await change("percentage", "60", "$6.00");
  await click("#provider-run");
  await waitText("provider-status-badge", "Succeeded · Simulated");
  const recordedId = await text("provider-receipt-exec-id");
  await send("Page.navigate", { url: baseUrl });
  await until(() => evaluate("!document.getElementById('provider-recover').hidden && !document.getElementById('provider-recover').disabled"), "recoverable receipt after reload");
  assert.equal(await text("provider-policy"), "v1 · 100% · Review > $25.00");
  assert.equal(await evaluate("document.getElementById('provider-retry').hidden"), true);
  const beforeRecovery = events.length;
  await click("#provider-recover");
  await waitText("provider-authorized-label", "Recorded authorization");
  assert.equal(await text("provider-authorized"), "$6.00");
  assert.equal(await text("provider-receipt-exec-id"), recordedId);
  assert.equal(await evaluate("document.getElementById('provider-receipt').open"), true);
  assert.equal(events.slice(beforeRecovery).filter(e => e.method === "Network.requestWillBeSent" && e.params.request.url.endsWith("/api/provider/execute")).length, 0);
  await click("#reset");
  await assertResults("$10.00", 1, "3 of 3 authorize $10.00");
  assert.equal(await evaluate("document.getElementById('provider-recover').hidden"), true);

  // Network drops the response after a durable simulated refund. Recovery
  // performs only a read and does not enable a fresh execution until resolved.
  await evaluate(`(() => {
    const realFetch = window.fetch;
    window.fetch = async (path, options) => {
      if (path !== "/api/provider/execute") return realFetch(path, options);
      window.fetch = realFetch;
      await realFetch(path, { ...options, signal: undefined });
      throw new Error("controlled lost response");
    };
  })()`);
  await click("#provider-run");
  await until(() => evaluate("document.getElementById('provider-error').textContent.includes('Recover the receipt')"), "lost response recovery");
  assert.equal(await evaluate("document.getElementById('provider-run').disabled"), true);
  const lostId = await text("provider-receipt-exec-id");
  const beforeLookup = events.length;
  await click("#provider-recover");
  await waitText("provider-status-badge", "Succeeded · Simulated");
  assert.equal(await text("provider-receipt-exec-id"), lostId);
  assert.equal(events.slice(beforeLookup).filter(e => e.method === "Network.requestWillBeSent" && e.params.request.url.endsWith("/api/provider/execute")).length, 0);
  await click("#reset");
  await assertResults("$10.00", 1, "3 of 3 authorize $10.00");

  assertBrowserEvents();
  console.log("Chrome offline checks passed at 1280×720, 1440×900, and 390×844.");

  function assertBrowserEvents() {
    const unexpected = events.slice(firstEvent).filter(({ method, params }) => {
      if (method === "Runtime.exceptionThrown") return true;
      if (method === "Runtime.consoleAPICalled" && params.type === "error") return true;
      if (method === "Network.responseReceived" && params.response.status >= 400) {
        const { status, url } = params.response;
        const intentionalDenied = mockLive && status === 502 && url === baseUrl + "api/live"
          && events.some(event => event.method === "Network.requestWillBeSent"
            && event.params.requestId === params.requestId
            && event.params.request.postData?.includes("Mock access denied."));
        return !(status === 422 && (url === baseUrl + "api/policy" || url === baseUrl + "api/enforce")
          || mockLive && status === 504 && url === baseUrl + "api/live" || intentionalDenied);
      }
      return method === "Network.requestWillBeSent" && !params.request.url.startsWith(baseUrl);
    });
    assert.deepEqual(unexpected, []);
  }
}

async function verifyMockStripe(browser, stripeUrl) {
  const { send, events } = browser;
  const firstEvent = events.length;
  const evaluate = async expression => {
    const { result, exceptionDetails } = await send("Runtime.evaluate", {
      expression, returnByValue: true, awaitPromise: true,
    });
    if (exceptionDetails) throw new Error(exceptionDetails.exception?.description ?? exceptionDetails.text);
    return result.value;
  };
  const click = async selector => {
    const { x, y } = await evaluate(`(() => {
      const element = document.querySelector(${JSON.stringify(selector)});
      if (!element || element.disabled) throw Error("Control unavailable: " + ${JSON.stringify(selector)});
      element.scrollIntoView({ block: "nearest" });
      const rect = element.getBoundingClientRect();
      return { x: rect.x + rect.width / 2, y: rect.y + rect.height / 2 };
    })()`);
    await send("Input.dispatchMouseEvent", { type: "mousePressed", button: "left", clickCount: 1, x, y });
    await send("Input.dispatchMouseEvent", { type: "mouseReleased", button: "left", clickCount: 1, x, y });
  };
  const text = id => evaluate(`document.getElementById("${id}")?.textContent.trim()`);
  const waitText = (id, expected) => until(async () => await text(id) === expected, `${id} to say ${expected}`);

  await send("Emulation.setDeviceMetricsOverride", { width: 1280, height: 720, deviceScaleFactor: 1, mobile: false });
  const nav = await send("Page.navigate", { url: stripeUrl });
  assert.equal(nav.errorText, undefined);
  await waitText("provider-mode-badge", "Stripe test mode");
  await click("#provider-run");
  await waitText("provider-status-badge", "Unknown · Reconciliation needed");
  assert.equal(await evaluate("document.getElementById('provider-refresh').disabled"), false);
  await waitText("history-balance", "$0.00");

  await click("#provider-refresh");
  await waitText("provider-status-badge", "Succeeded · Stripe test");
  assert.equal(await text("provider-ref"), "re_mock_stripe_1");
  assert.equal(await evaluate("document.getElementById('provider-refresh').disabled"), true);
  assert.equal(events.slice(firstEvent).filter(({ method }) => method === "Runtime.exceptionThrown").length, 0);
  console.log("Chrome mocked Stripe test-mode checks passed.");
}


async function verifyResilience(browser, baseUrl, { live = false } = {}) {
  const { send } = browser;
  const evaluate = async expression => {
    const {result, exceptionDetails} = await send("Runtime.evaluate", {expression, returnByValue:true, awaitPromise:true});
    if (exceptionDetails) throw new Error(exceptionDetails.exception?.description ?? exceptionDetails.text);
    return result.value;
  };
  const click = id => evaluate(`document.getElementById(${JSON.stringify(id)}).click()`);
  const text = id => evaluate(`document.getElementById(${JSON.stringify(id)}).textContent.trim()`);
  const wait = (expression, label) => until(() => evaluate(expression), label, 300);
  const fail = paths => evaluate(`(() => {
    window.realFetch = window.fetch;
    window.fetch = (path, options) => ${JSON.stringify(paths)}.includes(String(path))
      ? Promise.reject(new TypeError("Failed to fetch")) : window.realFetch(path, options);
  })()`);
  const restore = () => evaluate("window.fetch = window.realFetch; window.dispatchEvent(new Event('online'))");
  await send("Emulation.setDeviceMetricsOverride", {width:1280,height:720,deviceScaleFactor:1,mobile:false});
  const navigation = await send("Page.navigate", {url:baseUrl});
  assert.equal(navigation.errorText, undefined, "Could not open " + baseUrl);
  await wait(`location.href === ${JSON.stringify(baseUrl)} && document.getElementById('summary-text')?.textContent.includes('3 of 3') === true`, "initial example rows");
  if (live) {
    await fail(["/api/live","/api/consistency"]);
    await click("check-live");
    await wait("!document.getElementById('live-error').hidden", "failed live request inline error");
    assert.equal(await text("offer"), "$4.00");
    await restore();
    await wait("!document.getElementById('check-live').disabled", "live check to recover");
    await fail(["/api/consistency"]);
    await click("test-consistency");
    await wait("!document.getElementById('consistency-error').hidden", "consistency error");
    assert.equal(await evaluate("document.querySelectorAll('#examples tr').length"), 3);
    assert.equal(await text("summary-text"), "3 of 3 authorize $10.00");
    await restore();
    await wait("!document.getElementById('test-consistency').disabled", "consistency transport recovery");
    await evaluate(`(() => {
      window.realFetch = window.fetch;
      window.fetch = (path, options) => path === "/api/consistency"
        ? Promise.resolve(new Response(JSON.stringify({items:[{error:"timeout"},{error:"timeout"},{error:"timeout"}]}),
            {status:200,headers:{"Content-Type":"application/json"}})) : window.realFetch(path, options);
    })()`);
    await click("test-consistency");
    await wait("document.getElementById('consistency-error').textContent.includes('No live checks completed')", "all model checks fail");
    assert.equal(await text("summary-text"), "3 of 3 authorize $10.00");
    await restore();
    await click("injection-preset");
    assert.match(await text("live-note"), /Illustrative|illustrative/);
    return;
  }

  // A failed backend reset must restore the presentation, not silently clear an uncertain ledger.
  await evaluate("document.getElementById('projection-volume').value='10000';document.getElementById('projection-volume').dispatchEvent(new Event('change'));document.querySelector('#shadow-rows .inspect-button').click();document.getElementById('enforce-scenario').value='RULE-02';document.getElementById('enforce-scenario').dispatchEvent(new Event('change'))");
  await fail(["/api/reset","/api/health"]);
  await click("reset");
  await wait("!document.getElementById('reset').disabled", "offline reset to return");
  assert.equal(await evaluate("document.getElementById('projection-volume').value"), "50000", "offline Reset restores volume");
  assert.equal(await evaluate("document.getElementById('shadow-inspector').hidden"), true);
  assert.equal(await evaluate("document.getElementById('enforce-scenario').value"), "hero");
  assert.match(await text("load-error"), /not.*reset|reset.*not|unconfirmed/i);
  assert.equal(await evaluate("document.getElementById('provider-run').disabled"), true);
  await wait("document.getElementById('demo-status').textContent.includes('Offline')", "offline badge");
  await restore();
  await wait("document.getElementById('demo-status').textContent.includes('Ready')", "health recovery");
  await click("reset");
  await wait("!document.getElementById('reset').disabled && document.getElementById('load-error').hidden", "confirmed server reset");
  assert.equal(await evaluate("document.getElementById('provider-run').disabled"), false);
  assert.equal(await evaluate("[...document.querySelectorAll('button')].filter(b=>b.textContent.trim()==='Edit policy' && b.getClientRects().length).length"), 1);
  assert.equal(await evaluate("document.getElementById('provider-proposed').getBoundingClientRect().top < document.querySelector('.provider-proposed-box').getBoundingClientRect().bottom"), true);
  await click("header-edit");
  await fail(["/api/policy"]);
  await evaluate("document.getElementById('percentage').value='60';document.getElementById('percentage').dispatchEvent(new Event('input'))");
  await wait("!document.getElementById('draft-error').hidden", "preview error");
  assert.equal(await evaluate("document.getElementById('apply').disabled"), true);
  assert.match(await text("refund-term"), /unavailable|failed/i);
  await restore();
  await click("retry-preview");
  await wait("!document.getElementById('apply').disabled", "preview retry");
  await click("apply");
  await wait("!document.getElementById('editor').open", "apply recovered");
  assert.equal(await text("decision"), "$6.00");

  // A truly hung HTTP request must terminate at the deadline, not keep Apply locked forever.
  await click("header-edit");
  await evaluate(`(() => {
    window.realFetch = window.fetch;
    window.fetch = (path, options) => path === "/api/policy"
      ? new Promise((resolve,reject) => options.signal.addEventListener("abort",()=>reject(options.signal.reason),{once:true}))
      : window.realFetch(path,options);
    document.getElementById("percentage").value="73";
    document.getElementById("percentage").dispatchEvent(new Event("input"));
  })()`);
  await wait("!document.getElementById('draft-error').hidden && !document.getElementById('retry-preview').hidden", "deadline abort");
  assert.equal(await evaluate("document.getElementById('apply').disabled"), true);
  await restore();
  await click("retry-preview");
  await wait("!document.getElementById('apply').disabled", "timeout recovery preview");
  await click("cancel");
  assert.equal(await text("decision"), "$6.00");

  // Merchant switch discards stale transient errors, not durable receipt state.
  await fail(["/api/policy"]);
  await evaluate("document.getElementById('merchant-select').value='mealkit-co';document.getElementById('merchant-select').dispatchEvent(new Event('change'))");
  await wait("!document.getElementById('history-error').hidden", "failed history");
  await restore();
  await evaluate("document.getElementById('merchant-select').value='retail-co';document.getElementById('merchant-select').dispatchEvent(new Event('change'))");
  await wait("document.getElementById('customer-history').getAttribute('aria-busy')==='false' && document.getElementById('history-error').hidden", "Retail history ready");
  assert.equal(await text("decision"), "$28.00");
  await evaluate("document.getElementById('merchant-select').value='mealkit-co';document.getElementById('merchant-select').dispatchEvent(new Event('change'))");
  await wait("document.getElementById('customer-history').getAttribute('aria-busy')==='false' && document.getElementById('history-error').hidden", "MealKit history ready");
  assert.equal(await text("decision"), "$10.80");
  console.log("Chrome outage, reset, retry and merchant isolation checks passed.");
}

const profile = await mkdtemp(join(tmpdir(), "rewind-demo-chrome-"));
const chrome = spawn(chromePath, [
  "--headless=new", "--no-first-run", "--no-default-browser-check", "--disable-background-networking",
  "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1",
  "--remote-debugging-port=0", "--user-data-dir=" + profile, "about:blank",
], { stdio: ["ignore", "ignore", "pipe"] });
let chromeLaunchError = null;
let chromeStderr = "";
chrome.on("error", error => { chromeLaunchError = error; });
chrome.stderr.on("data", data => { chromeStderr = (chromeStderr + data.toString()).slice(-12000); });
let baseUrl = process.env.REWIND_DEMO_URL;
const servers = [];
let browser;

async function startServer(code) {
  const server = spawn(process.env.PYTHON || "python3", ["-u", "-c", code],
    { cwd, stdio: ["ignore", "pipe", "inherit"] });
  servers.push(server);
  let port = "";
  server.stdout.on("data", data => { port += data; });
  await until(() => {
    if (server.exitCode !== null) throw new Error("Local test server exited");
    return port.includes("\n");
  }, "local server to start");
  return "http://127.0.0.1:" + port.trim() + "/";
}

try {
  if (!baseUrl) {
    baseUrl = await startServer(
      'from run import create_server; from rewind.agent import GroqRefundAgent; ' +
      'from rewind.providers import ProviderConfig, SimulatedRefundProvider; ' +
      'server = create_server(0, agent=GroqRefundAgent(""), provider=SimulatedRefundProvider(), ' +
      'provider_config=ProviderConfig(mode="simulated")); print(server.server_port); server.serve_forever()');
  }
  const portFile = join(profile, "DevToolsActivePort");
  try {
    await until(() => {
      if (chromeLaunchError) throw chromeLaunchError;
      if (chrome.exitCode !== null || chrome.signalCode !== null) {
        throw new Error("Chrome exited before opening its debug port: " +
          (chrome.exitCode ?? chrome.signalCode));
      }
      return existsSync(portFile);
    }, "Chrome debugging port", 750);
  } catch (error) {
    throw new Error("Chrome startup failed: " + error.message +
      (chromeStderr ? "\n" + chromeStderr : ""));
  }
  const [port] = (await readFile(portFile, "utf-8")).split("\n");
  const response = await fetch(`http://127.0.0.1:${port}/json/list`);
  const [tab] = await response.json();
  browser = await connect(tab.webSocketDebuggerUrl);
  await verifyResilience(browser, baseUrl.endsWith("/") ? baseUrl : baseUrl + "/");
  if (!process.env.REWIND_RESILIENCE_ONLY) await verify(browser, baseUrl.endsWith("/") ? baseUrl : baseUrl + "/");
  const mockUrl = await startServer(
    'import runpy, sys; sys.path.insert(0, "tests"); runpy.run_path("tests/mock_live_server.py", run_name="__main__")');
  await verifyResilience(browser, mockUrl, {live:true});
  if (!process.env.REWIND_RESILIENCE_ONLY) await verify(browser, mockUrl, { mockLive: true });
  const stripeMockUrl = await startServer(
    'import runpy, sys; sys.path.insert(0, "tests"); runpy.run_path("tests/mock_stripe_server.py", run_name="__main__")');
  if (!process.env.REWIND_RESILIENCE_ONLY) await verifyMockStripe(browser, stripeMockUrl);
} finally {
  browser?.close();
  for (const server of servers) server.kill();
  chrome.kill();
  await new Promise(resolve => chromeLaunchError || chrome.exitCode !== null || chrome.signalCode !== null
    ? resolve() : chrome.once("exit", resolve));
  await rm(profile, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
}

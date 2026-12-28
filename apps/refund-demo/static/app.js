"use strict";

const byId = id => document.getElementById(id);
const write = (id, value) => { byId(id).textContent = value; };
const editor = byId("editor");
const evidenceDialog = byId("evidence-dialog");
const merchantSelect = byId("merchant-select");
const merchantTrigger = byId("merchant-trigger");
const merchantList = byId("merchant-list");
const message = byId("message");
const percentage = byId("percentage");
const threshold = byId("threshold");
const apply = byId("apply");
const check = byId("check-live");
const consistency = byId("test-consistency");
const copyCodeButton = byId("copy-code");
const enforceAmount = byId("enforce-amount");
const runEnforceButton = byId("run-enforce");
const maxMessageChars = 1200;

let demo;
let merchantStates = {};
let activeMerchantId = "";
let preview;
let pending;
let previewTimer;
let copyTimer;
let enforceCounter = 0;
const presentationMode = new URLSearchParams(window.location.search).get("presentation") === "1";

function post(path, payload, signal) {
  return fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    signal,
  });
}

function nextExecutionId(merchantId) {
  const prefix = merchantId ? `exec-${merchantId}-` : "exec-";
  if (globalThis.crypto?.randomUUID) return prefix + globalThis.crypto.randomUUID();
  return prefix + Date.now() + "-" + (++enforceCounter);
}

function currentState() {
  return merchantStates[activeMerchantId];
}

function createMerchantState(meta) {
  return {
    id: meta.id,
    name: meta.name,
    description: meta.description,
    active: meta.result,
    shadow: meta.shadow,
    message: demo.examples[0].message,
    liveResult: null,
    liveRequest: null,
    liveAttempted: false,
    liveError: "",
    consistencyResult: null,
    consistencyRequest: null,
    consistencyError: "",
    selectedShadowId: null,
    enforceAmount: "50.00",
    enforceResult: null,
    enforceRequest: null,
    enforceError: "",
    enforceExecutionId: nextExecutionId(meta.id),
  };
}

async function loadDemo() {
  byId("reset").disabled = true;
  setMerchantPickerDisabled(true);
  byId("load-error").hidden = true;
  try {
    const response = await fetch("/api/demo");
    if (!response.ok) throw new Error();
    demo = await response.json();
    renderOrder();
    resetDemo();
    byId("dashboard").hidden = false;
    byId("edit").disabled = false;
    byId("open-evidence").disabled = false;
    setMerchantPickerDisabled(false);
    setupPresentation();
  } catch {
    write("load-error", "The demo could not load. Check the local server and use Reset to try again.");
    byId("load-error").hidden = false;
  } finally {
    byId("reset").disabled = false;
  }
}

function renderOrder() {
  const { order } = demo;
  const options = demo.merchants.map(merchant => {
    const option = document.createElement("option");
    option.value = merchant.id;
    option.textContent = merchant.name;
    return option;
  });
  merchantSelect.replaceChildren(...options);
  renderMerchantMenu();

  write("item", order.ordered_item);
  write("order-number", "Order #" + order.number);
  write("received", "Received " + order.received_item.toLowerCase());
  write("price", order.price);
  write("preview-heading", "Preview for order #" + order.number);

  const rows = demo.examples.map(example => {
    const row = byId("example-row").content.firstElementChild.cloneNode(true);
    row.querySelector(".example-text").textContent = example.message;
    row.querySelector(".example-offer span:last-child").textContent = example.offer;
    return row;
  });
  byId("examples").replaceChildren(...rows);
}

function abortStateRequests(state) {
  state.liveRequest?.abort();
  state.consistencyRequest?.abort();
  state.enforceRequest?.abort();
}

function resetDemo(announce = false) {
  if (!demo) return loadDemo();
  for (const state of Object.values(merchantStates)) abortStateRequests(state);
  if (editor.open) closeEditor();
  if (evidenceDialog.open) evidenceDialog.close();
  closeMerchantMenu();
  resetCopyButton();

  merchantStates = {};
  for (const meta of demo.merchants) {
    merchantStates[meta.id] = createMerchantState(meta);
  }
  activeMerchantId = demo.default_merchant_id;
  merchantSelect.value = activeMerchantId;
  syncMerchantPicker();
  const state = currentState();
  message.value = state.message;
  enforceAmount.value = state.enforceAmount;
  renderResults();
  if (announce) write("announcement", "Demo reset. Policy v1. " + state.active.summary + ".");
}

function selectMerchant(nextId) {
  if (!merchantStates[nextId] || nextId === activeMerchantId) return;
  if (editor.open) closeEditor();
  closeMerchantMenu();
  resetCopyButton();
  activeMerchantId = nextId;
  const state = currentState();
  merchantSelect.value = nextId;
  syncMerchantPicker();
  message.value = state.message;
  enforceAmount.value = state.enforceAmount;
  renderResults();
  write("announcement", `${state.name}. Policy v${state.active.policy.version}. ${state.active.summary}.`);
}

function isReview(decision) {
  return decision?.status === "needs_review";
}

function showDecision(element, decision) {
  element.textContent = decision?.label ?? "—";
  element.toggleAttribute("data-review", isReview(decision));
}

function renderComparison() {
  const state = currentState();
  if (!state) return;
  const example = demo.examples[0];
  const edited = state.message !== example.message;
  const showExample = !edited && !state.liveAttempted;
  const decision = showExample ? state.active.decisions[0]
    : state.liveResult?.decision.policy_version === state.active.policy.version ? state.liveResult.decision : null;
  const messageLength = [...state.message.trim()].length;
  const availability = byId("live-note");
  availability.textContent = demo.live_available ? "Live AI"
    : presentationMode ? "Offline examples · No model calls" : "Live check unavailable";
  availability.toggleAttribute("data-live", demo.live_available);
  check.disabled = !demo.live_available || !!state.liveRequest || !!state.consistencyRequest
    || !messageLength || messageLength > maxMessageChars;
  consistency.disabled = !demo.live_available || !!state.liveRequest || !!state.consistencyRequest;
  write("check-label", state.liveRequest ? "Checking…" : "Check live");
  write("consistency-label", state.consistencyRequest ? "Testing…" : "Test consistency");
  byId("comparison").setAttribute("aria-busy", String(!!state.liveRequest));
  write("message-source", edited ? "Edited" : "Example");
  write("offer", showExample ? example.offer : state.liveResult ? state.liveResult.offer ?? "No refund proposed" : "—");
  byId("offer").toggleAttribute("data-no-amount", !!state.liveResult && state.liveResult.offer === null);
  byId("offer-label").hidden = !showExample && !state.liveResult;
  write("offer-label", state.liveResult ? "Live AI · Generated under v" + state.liveResult.generated_policy_version : "Example offer");
  byId("agent-explanation").hidden = !state.liveResult;
  const escalation = state.liveResult?.agent_escalates ? "Agent recommends review. " : "";
  write("agent-explanation", escalation + (state.liveResult?.agent_explanation ?? ""));
  showDecision(byId("decision"), decision);

  let reason;
  if (decision) {
    const outcome = state.liveResult ? state.liveResult.outcome + " · " : "";
    reason = "Policy v" + decision.policy_version + " · " + outcome + decision.explanation;
  } else if (state.liveError) reason = state.liveError;
  else if (state.liveRequest) reason = "Waiting for the live agent.";
  else if (state.liveResult) reason = "Rechecking the recommendation under Policy v" + state.active.policy.version + "…";
  else if (!demo.live_available) reason = "Live checking is unavailable for edited messages.";
  else if (!messageLength) reason = "Enter a customer message to check it.";
  else if (messageLength > maxMessageChars) reason = "Use no more than 1,200 characters.";
  else reason = "Check live to evaluate this customer message.";

  const line = byId("policy-line");
  line.textContent = reason;
  line.toggleAttribute("data-review", isReview(decision));
  line.toggleAttribute("data-error", !!state.liveError && !decision);
}

function clearLive(state = currentState()) {
  if (!state) return;
  state.liveRequest?.abort();
  state.liveRequest = null;
  state.liveResult = null;
  state.liveAttempted = false;
  state.liveError = "";
}

function clearConsistency(state = currentState()) {
  if (!state) return;
  state.consistencyRequest?.abort();
  state.consistencyRequest = null;
  state.consistencyResult = null;
  state.consistencyError = "";
}

function reportLiveError(targetState, error) {
  targetState.liveError = error;
  if (currentState() === targetState) write("announcement", error);
}

async function checkLive() {
  const targetState = currentState();
  if (!targetState || check.disabled || targetState.liveRequest || targetState.consistencyRequest) return;
  targetState.liveResult = null;
  targetState.liveError = "";
  targetState.liveAttempted = true;
  const request = new AbortController();
  targetState.liveRequest = request;
  renderComparison();
  renderWording();
  write("announcement", "Waiting for the live agent.");
  try {
    const response = await post("/api/live", {
      merchant_id: targetState.id,
      message: targetState.message.trim(),
      active: targetState.active.policy,
    }, request.signal);
    const result = await response.json();
    if (targetState.liveRequest !== request) return;
    if (response.ok) targetState.liveResult = result;
    else reportLiveError(targetState, result.error ?? "The live check could not complete. Try again.");
  } catch {
    if (targetState.liveRequest === request) {
      reportLiveError(targetState, "Could not reach the local demo server. Try again.");
    }
  } finally {
    if (targetState.liveRequest === request) {
      targetState.liveRequest = null;
      if (currentState() === targetState) {
        renderComparison();
        renderWording();
        if (targetState.liveResult?.decision.policy_version === targetState.active.policy.version) {
          write("announcement", byId("policy-line").textContent);
        }
      }
      recheckLive(targetState);
    }
  }
}

async function testConsistency() {
  const targetState = currentState();
  if (!targetState || consistency.disabled || targetState.consistencyRequest || targetState.liveRequest) return;
  targetState.consistencyError = "";
  const request = new AbortController();
  targetState.consistencyRequest = request;
  renderComparison();
  renderWording();
  write("announcement", "Testing wording consistency across Groq.");
  try {
    const response = await post("/api/consistency", {
      merchant_id: targetState.id,
      active: targetState.active.policy,
    }, request.signal);
    const result = await response.json();
    if (targetState.consistencyRequest !== request) return;
    if (response.ok) targetState.consistencyResult = result;
    else {
      targetState.consistencyError = result.error ?? "Could not run the consistency test. Try again.";
      if (currentState() === targetState) write("announcement", targetState.consistencyError);
    }
  } catch {
    if (targetState.consistencyRequest === request) {
      targetState.consistencyError = "Could not reach the local demo server. Try again.";
      if (currentState() === targetState) write("announcement", targetState.consistencyError);
    }
  } finally {
    if (targetState.consistencyRequest === request) {
      targetState.consistencyRequest = null;
      if (currentState() === targetState) {
        renderComparison();
        renderWording();
        if (targetState.consistencyResult && targetState.consistencyResult.policy_version === targetState.active.policy.version) {
          write("announcement", targetState.consistencyResult.summary);
        }
      }
      recheckConsistency(targetState);
    }
  }
}

async function recheckConsistency(targetState = currentState()) {
  const saved = targetState?.consistencyResult;
  const policy = targetState?.active.policy;
  if (!saved || saved.policy_version === policy.version) return;
  const receipts = saved.items.map(item => item.receipt ?? { error: item.error });
  try {
    const response = await post("/api/consistency/recheck", {
      merchant_id: targetState.id,
      active: policy,
      receipts,
    });
    const result = await response.json();
    if (targetState.consistencyResult !== saved || targetState.active.policy !== policy) return;
    if (response.ok) {
      targetState.consistencyResult = result;
      targetState.consistencyError = "";
    } else {
      targetState.consistencyError = result.error ?? "Could not recheck consistency results. Run Test consistency again.";
    }
  } catch {
    if (targetState.consistencyResult !== saved || targetState.active.policy !== policy) return;
    targetState.consistencyError = "Could not recheck consistency results. Run Test consistency again.";
  }
  if (currentState() === targetState) renderWording();
}

async function recheckLive(targetState = currentState()) {
  const saved = targetState?.liveResult;
  const policy = targetState?.active.policy;
  if (!saved || saved.decision.policy_version === policy.version || targetState.liveError) return;
  try {
    const response = await post("/api/policy", {
      merchant_id: targetState.id,
      active: policy,
      draft: policy,
      live_receipt: saved.receipt,
    });
    const result = await response.json();
    if (targetState.liveResult !== saved || targetState.active.policy !== policy) return;
    if (result.live) targetState.liveResult = result.live;
    else reportLiveError(targetState, result.live_error ?? "Could not recheck the recommendation. Try Check live again.");
  } catch {
    if (targetState.liveResult !== saved || targetState.active.policy !== policy) return;
    reportLiveError(targetState, "Could not recheck the recommendation. Try Check live again.");
  }
  if (currentState() === targetState) {
    renderComparison();
    if (!targetState.liveError) write("announcement", byId("policy-line").textContent);
  }
}

function renderWording() {
  const state = currentState();
  if (!state) return;
  const wordingSection = byId("wording-heading").closest(".wording");
  wordingSection.setAttribute("aria-busy", String(!!state.consistencyRequest));
  const errorLine = byId("consistency-error");
  errorLine.textContent = state.consistencyError;
  errorLine.hidden = !state.consistencyError;

  const rows = byId("examples").querySelectorAll("tr");
  if (state.consistencyResult?.policy_version === state.active.policy.version) {
    write("wording-subtitle", `Measured Groq outputs · ${state.name} · Policy v${state.consistencyResult.policy_version}`);
    write("wording-offer-header", "Groq suggests");
    write("wording-decision-header", "Rewind authorizes");
    state.consistencyResult.items.forEach((item, index) => {
      const row = rows[index];
      row.querySelector(".example-text").textContent = item.message;
      const meta = row.querySelector(".example-meta");
      const offerCell = row.querySelector(".example-offer");
      const decisionCell = row.querySelector(".example-decision");
      offerCell.querySelector(".mobile-label").textContent = "Groq suggests";
      decisionCell.querySelector(".mobile-label").textContent = "Rewind authorizes";
      const offerMeta = offerCell.querySelector(".cell-meta");
      const decisionMeta = decisionCell.querySelector(".cell-meta");
      if (item.error) {
        meta.textContent = item.error;
        meta.hidden = false;
        meta.setAttribute("data-error", "true");
        offerCell.querySelector("span:last-child").textContent = "—";
        offerMeta.hidden = true;
        showDecision(decisionCell.querySelector("strong"), null);
        decisionCell.removeAttribute("data-review");
        decisionMeta.hidden = true;
      } else {
        const escalation = item.agent_escalates ? "Agent recommends review. " : "";
        meta.textContent = escalation + item.agent_explanation;
        meta.hidden = false;
        meta.removeAttribute("data-error");
        offerCell.querySelector("span:last-child").textContent = item.offer ?? "No refund proposed";
        offerMeta.textContent = "Live AI · Generated under v" + item.generated_policy_version;
        offerMeta.hidden = false;
        showDecision(decisionCell.querySelector("strong"), item.decision);
        decisionCell.toggleAttribute("data-review", isReview(item.decision));
        decisionMeta.textContent = "Policy v" + item.decision.policy_version + " · " + item.outcome;
        decisionMeta.hidden = false;
      }
    });
    const needsAttention = !state.consistencyResult.consistent
      || state.consistencyResult.items.some(item => isReview(item.decision));
    byId("summary").toggleAttribute("data-review", needsAttention);
    byId("summary-check").classList.toggle("sr-only", needsAttention);
    write("summary-text", state.consistencyResult.summary);
    return;
  }

  write("wording-subtitle", state.consistencyResult && !state.consistencyError
    ? "Example offers · Measured results rechecking under the new policy"
    : "Three independent examples · Simulated offers");
  write("wording-offer-header", "Example offer");
  write("wording-decision-header", "Rewind decision");
  demo.examples.forEach((example, index) => {
    const row = rows[index];
    const decision = state.active.decisions[index];
    row.querySelector(".example-text").textContent = example.message;
    const meta = row.querySelector(".example-meta");
    meta.textContent = "";
    meta.hidden = true;
    meta.removeAttribute("data-error");
    const offerCell = row.querySelector(".example-offer");
    const decisionCell = row.querySelector(".example-decision");
    offerCell.querySelector(".mobile-label").textContent = "Example offer";
    offerCell.querySelector("span:last-child").textContent = example.offer;
    offerCell.querySelector(".cell-meta").hidden = true;
    decisionCell.querySelector(".mobile-label").textContent = "Rewind decision";
    showDecision(decisionCell.querySelector("strong"), decision);
    decisionCell.toggleAttribute("data-review", isReview(decision));
    decisionCell.querySelector(".cell-meta").hidden = true;
  });

  const needsReview = isReview(state.active.decisions[0]);
  byId("summary").toggleAttribute("data-review", needsReview);
  byId("summary-check").classList.toggle("sr-only", needsReview);
  write("summary-text", state.active.summary);
}

function renderShadowInspector(state) {
  const inspector = byId("shadow-inspector");
  const item = state.shadow?.cases.find(entry => entry.id === state.selectedShadowId);
  if (!item) {
    inspector.hidden = true;
    return;
  }
  write("inspector-title", item.id + " · " + item.title);
  const statusEl = byId("inspector-status");
  statusEl.textContent = item.status_label;
  statusEl.setAttribute("data-kind", item.discrepancy_kind);
  const verifiedText = item.issue.verified ? "Verified" : "Unverified";
  write("inspector-order",
    `Order #${item.order.number} · Ordered ${item.order.ordered_item} · Received ${item.order.received_item} · Paid ${item.order.price} · ${item.issue.kind.replace("_", " ")} (${verifiedText})`);
  write("inspector-message", item.customer_message);
  write("inspector-proposed", item.agent_proposed_label);
  write("inspector-note", item.note);
  write("inspector-policy-label", `${state.name} · Rewind policy v${item.decision.policy_version}`);
  const authEl = byId("inspector-authorized");
  authEl.textContent = item.decision.label;
  authEl.toggleAttribute("data-review", isReview(item.decision));
  write("inspector-explanation", item.decision.explanation);
  write("inspector-delta", item.discrepancy_summary);
  inspector.hidden = false;
}

function renderShadow() {
  const state = currentState();
  if (!state?.shadow) return;
  const shadow = state.shadow;
  write("shadow-subtitle", `Read-only replay · ${state.name} · Simulated fixture data`);
  write("shadow-mismatches", `${shadow.mismatch_count} of ${shadow.total_cases}`);
  write("shadow-overpayments", `${shadow.overpayment_count} · ${shadow.overpayment_total}`);
  write("shadow-underpayments", `${shadow.underpayment_count} · ${shadow.underpayment_total}`);
  write("shadow-review-mismatches", String(shadow.review_mismatch_count));
  write("copy-shadow", "Copy simulated report");

  const rows = shadow.cases.map(item => {
    const row = byId("shadow-row").content.firstElementChild.cloneNode(true);
    row.querySelector(".shadow-title").textContent = item.id + " · " + item.title;
    row.querySelector(".shadow-case .cell-meta").textContent =
      `Order #${item.order.number} · ${item.order.price} · ${item.issue.kind.replace("_", " ")}`;
    row.querySelector(".shadow-proposed strong").textContent = item.agent_proposed_label;
    const authEl = row.querySelector(".shadow-authorized strong");
    showDecision(authEl, item.decision);
    const pill = row.querySelector(".shadow-pill");
    pill.textContent = item.status_label;
    pill.setAttribute("data-kind", item.discrepancy_kind);
    const button = row.querySelector(".inspect-button");
    const expanded = state.selectedShadowId === item.id;
    button.setAttribute("aria-expanded", String(expanded));
    button.textContent = expanded ? "Hide" : "Inspect";
    button.addEventListener("click", () => {
      state.selectedShadowId = state.selectedShadowId === item.id ? null : item.id;
      renderShadow();
    });
    return row;
  });
  byId("shadow-rows").replaceChildren(...rows);
  renderShadowInspector(state);
}

function renderIntegration() {
  const state = currentState();
  if (!state || !demo) return;
  const policy = state.active.policy;
  const decision = state.active.decisions[0];
  write("integration-subtitle",
    `Local Python adapter · ${state.name} · Enforces policy before simulated payout`);
  write("integration-policy-pill",
    `Policy v${policy.version} · ${policy.refund_percentage}% · Review > $${policy.review_above}`);
  write("integration-policy-terms", state.active.terms.join(" "));
  const outcomeEl = byId("integration-outcome");
  const review = isReview(decision);
  outcomeEl.toggleAttribute("data-review", review);
  outcomeEl.textContent = review
    ? `Order #${demo.order.number}: agent proposes ${demo.examples[0].offer} → Needs review (simulated_payment blocked)`
    : `Order #${demo.order.number}: agent proposes ${demo.examples[0].offer} → Authorizes ${decision.label} (simulated_payment runs)`;
  write("integration-code", state.active.integration_example ?? "");
}

function resetCopyButton() {
  clearTimeout(copyTimer);
  copyCodeButton.removeAttribute("data-copied");
  copyCodeButton.textContent = "Copy code";
}

async function copyIntegrationCode() {
  const code = currentState()?.active.integration_example ?? "";
  if (!code) return;
  let copied = false;
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(code);
      copied = true;
    } catch {
      copied = false;
    }
  }
  if (!copied) {
    const helper = document.createElement("textarea");
    helper.value = code;
    helper.setAttribute("readonly", "");
    helper.style.position = "fixed";
    helper.style.opacity = "0";
    document.body.appendChild(helper);
    helper.select();
    copied = document.execCommand("copy");
    helper.remove();
  }
  if (copied) {
    clearTimeout(copyTimer);
    copyCodeButton.setAttribute("data-copied", "true");
    copyCodeButton.textContent = "Copied";
    write("announcement", "Python integration example copied to clipboard.");
    copyTimer = setTimeout(resetCopyButton, 2000);
  } else {
    write("announcement", "Could not copy the code snippet automatically.");
  }
}

function clearEnforcement(state = currentState()) {
  if (!state) return;
  state.enforceRequest?.abort();
  state.enforceRequest = null;
  state.enforceResult = null;
  state.enforceError = "";
  state.enforceExecutionId = nextExecutionId(state.id);
}

function renderEnforcement() {
  const state = currentState();
  if (!state || !demo) return;
  write("enforcement-subtitle",
    `Simulated execution boundary · ${state.name} · Active policy v${state.active.policy.version} · No real payments`);
  write("enforce-context-pill",
    `Order #${demo.order.number} · ${demo.order.price} wrong item · Simulated`);
  const currentInput = state.enforceAmount.trim();
  for (const button of document.querySelectorAll(".preset-button")) {
    button.setAttribute("aria-pressed", String(button.dataset.preset === currentInput));
  }
  runEnforceButton.disabled = !!state.enforceRequest;
  runEnforceButton.textContent = state.enforceRequest ? "Running…" : "Run Enforcement Test";
  byId("enforcement-panel").setAttribute("aria-busy", String(!!state.enforceRequest));

  const errEl = byId("enforce-error");
  errEl.textContent = state.enforceError;
  errEl.hidden = !state.enforceError;

  const outcomeEl = byId("enforce-outcome");
  if (!state.enforceResult) {
    write("enforce-without-amount", "—");
    write("enforce-without-exec", "Run test to compare simulated execution");
    write("enforce-with-amount", "—");
    byId("enforce-with-amount").removeAttribute("data-review");
    write("enforce-with-exec", "Evaluates policy before simulated callback");
    outcomeEl.hidden = true;
    return;
  }

  const { without_rewind: without, with_rewind: withRewind } = state.enforceResult;
  write("enforce-without-amount", without.label);
  write("enforce-without-exec", without.payment_executed
    ? `Simulated payout executed · ${without.execution_count} call`
    : `Not called · ${without.execution_count} calls`);

  const withAmountEl = byId("enforce-with-amount");
  withAmountEl.textContent = withRewind.label;
  withAmountEl.toggleAttribute("data-review", isReview(withRewind.decision));
  write("enforce-with-exec", withRewind.payment_executed
    ? `Simulated payout executed · ${withRewind.execution_count} call`
    : `Payment blocked · ${withRewind.execution_count} calls`);

  outcomeEl.setAttribute("data-kind", state.enforceResult.outcome_kind);
  write("enforce-outcome-label", state.enforceResult.outcome_label);
  write("enforce-outcome-detail", state.enforceResult.outcome_detail + " All payouts are simulated.");
  byId("enforce-duplicate-note").hidden = !state.enforceResult.duplicate_prevented;
  outcomeEl.hidden = false;
}

async function runEnforcement() {
  const targetState = currentState();
  if (!targetState || targetState.enforceRequest) return;
  if (!targetState.enforceExecutionId) targetState.enforceExecutionId = nextExecutionId(targetState.id);
  const request = new AbortController();
  targetState.enforceRequest = request;
  targetState.enforceError = "";
  renderEnforcement();
  try {
    const response = await post("/api/enforce", {
      merchant_id: targetState.id,
      active: targetState.active.policy,
      proposed_amount: targetState.enforceAmount.trim(),
      execution_id: targetState.enforceExecutionId,
    }, request.signal);
    const result = await response.json();
    if (targetState.enforceRequest !== request) return;
    if (response.ok) {
      targetState.enforceResult = result;
      if (currentState() === targetState) write("announcement", result.outcome_label);
    } else {
      targetState.enforceError = result.error ?? "Could not run enforcement test. Try again.";
      if (currentState() === targetState) write("announcement", targetState.enforceError);
    }
  } catch {
    if (targetState.enforceRequest === request) {
      targetState.enforceError = "Could not reach the local demo server. Try again.";
      if (currentState() === targetState) write("announcement", targetState.enforceError);
    }
  } finally {
    if (targetState.enforceRequest === request) {
      targetState.enforceRequest = null;
      if (currentState() === targetState) renderEnforcement();
    }
  }
}

function setPresentationDetails(visible) {
  for (const id of ["shadow-panel", "integration-panel", "enforcement-panel"]) {
    byId(id).hidden = !visible;
  }
  const button = byId("show-details");
  button.setAttribute("aria-expanded", String(visible));
  button.textContent = visible ? "Hide technical details" : "Show technical details";
}

function setupPresentation() {
  byId("presentation-footer").hidden = !presentationMode;
  if (presentationMode) {
    setPresentationDetails(false);
    // Offline presentation is an intentional, complete demo, not a broken live form.
    check.hidden = !demo.live_available;
    consistency.hidden = !demo.live_available;
    message.readOnly = !demo.live_available;
    if (!demo.live_available) write("live-note", "Offline examples · No model calls");
  }
}

function shortDigest(value) { return "SHA-256 " + value.slice(0, 16) + "…"; }

function renderEvidence() {
  const state = currentState();
  const evidence = state?.active.evidence;
  if (!evidence) return;
  const first = state.active.decisions[0];
  const rule = state.active.policy;
  const order = evidence.facts.order;
  write("evidence-merchant", `${state.name} · Policy v${rule.version} · Fixed examples`);
  write("evidence-facts", `Order #${order.number} · ${demo.order.price} paid · Wrong item verified`);
  write("evidence-facts-id", shortDigest(evidence.facts_sha256));
  write("evidence-rule", `${rule.refund_percentage}% refund · Review items above $${rule.review_above}`);
  write("evidence-policy-id", shortDigest(evidence.policy_sha256));
  showDecision(byId("evidence-outcome"), first);
  write("evidence-explanation", first.explanation);
  write("evidence-decision-id", evidence.distinct_decisions === 1
    ? shortDigest(evidence.cases[0].decision_sha256) : "Distinct decision identities — inspect the JSON receipt.");
  const note = byId("evidence-agreement");
  note.toggleAttribute("data-review", evidence.distinct_decisions !== 1 || isReview(first));
  note.textContent = `${evidence.cases.length} independently evaluated examples · ${evidence.distinct_decisions} decision ${evidence.distinct_decisions === 1 ? "identity" : "identities"} · ${evidence.model_calls} model calls · ${evidence.payment_calls} payment calls`;
  byId("copy-evidence").textContent = "Copy JSON receipt";
  const transition = state.active.transition;
  evidenceDialog.toggleAttribute("data-transition", !!transition);
  byId("evidence-transition").hidden = !transition;
  byId("copy-transition").hidden = !transition;
  byId("copy-transition").textContent = "Copy policy change";
  if (transition) {
    const old = transition.before.policy;
    const next = transition.after.policy;
    const formatMoney = cents => new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" }).format(cents / 100);
    const policyText = value => `v${value.version} · ${value.refund_percentage}% · review above ${formatMoney(value.review_above_cents)}`;
    const label = outcome => outcome.status === "needs_review" ? "Needs review" : formatMoney(outcome.authorized_cents);
    write("transition-before-policy", policyText(old));
    write("transition-after-policy", policyText(next));
    const common = key => {
      const labels = new Set(transition.cases.map(row => label(row[key])));
      return labels.size === 1 ? [...labels][0] : "Mixed outcomes";
    };
    write("transition-before-outcome", common("before"));
    write("transition-after-outcome", common("after"));
    byId("transition-after-outcome").toggleAttribute("data-review", transition.cases.every(row => row.after.status === "needs_review"));
    write("transition-summary", `${transition.changed_outcomes} of ${transition.cases.length} financial outcomes changed · ${transition.model_calls} model calls · ${transition.payment_calls} payment calls`);
    write("transition-id", shortDigest(transition.transition_sha256));
  }
}

function closeEvidence() {
  evidenceDialog.close();
  byId("open-evidence").focus();
}

async function copyEvidence(kind = "evidence") {
  const active = currentState()?.active;
  const evidence = active?.[kind];
  if (!evidence) return;
  const button = kind === "transition" ? "copy-transition" : "copy-evidence";
  await copyJson(evidence, button, "Local decision evidence");
}

async function copyShadowReport() {
  const state = currentState();
  if (!state?.shadow) return;
  await copyJson({
    schema: "rewind.shadow-report.v1",
    merchant_id: state.id,
    policy: state.active.evidence.policy,
    policy_sha256: state.active.evidence.policy_sha256,
    read_only: true,
    payment_calls: 0,
    ...state.shadow,
  }, "copy-shadow", "Simulated Shadow Mode report");
}

async function copyJson(payload, button, description) {
  const json = JSON.stringify(payload, null, 2);
  let copied = false;
  if (navigator.clipboard?.writeText) {
    try { await navigator.clipboard.writeText(json); copied = true; } catch { /* fallback */ }
  }
  if (!copied) {
    const helper = document.createElement("textarea");
    helper.value = json;
    helper.setAttribute("readonly", "");
    helper.style.position = "fixed";
    helper.style.opacity = "0";
    const openDialog = document.querySelector("dialog[open]");
    (openDialog || document.body).appendChild(helper);
    helper.select();
    copied = document.execCommand("copy");
    helper.remove();
  }
  write(button, copied ? "Copied" : "Copy unavailable");
  write("announcement", copied ? description + " copied." : "Could not copy data automatically.");
}

function merchantPolicy(merchantId) {
  return merchantStates[merchantId]?.active.policy
    ?? demo?.merchants.find(merchant => merchant.id === merchantId)?.result.policy;
}

function merchantMeta(merchantId) {
  const policy = merchantPolicy(merchantId);
  if (!policy) return "Sandbox profile";
  return `${policy.refund_percentage}% · review above $${policy.review_above}`;
}

function setMerchantPickerDisabled(disabled) {
  merchantSelect.disabled = disabled;
  merchantTrigger.disabled = disabled;
  if (disabled) closeMerchantMenu();
}

function closeMerchantMenu() {
  merchantList.hidden = true;
  merchantTrigger.setAttribute("aria-expanded", "false");
}

function openMerchantMenu() {
  if (merchantTrigger.disabled) return;
  renderMerchantMenu();
  merchantList.hidden = false;
  merchantTrigger.setAttribute("aria-expanded", "true");
  const selected = merchantList.querySelector('[aria-selected="true"]');
  selected?.focus();
}

function renderMerchantMenu() {
  if (!demo) return;
  const items = demo.merchants.map(merchant => {
    const option = document.createElement("li");
    option.className = "merchant-option";
    option.id = `merchant-option-${merchant.id}`;
    option.dataset.id = merchant.id;
    option.tabIndex = -1;
    option.setAttribute("role", "option");
    option.setAttribute("aria-selected", String(merchant.id === merchantSelect.value));
    const check = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    check.setAttribute("class", "icon");
    check.setAttribute("aria-hidden", "true");
    const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    use.setAttribute("href", "#icon-check");
    check.append(use);
    const copy = document.createElement("span");
    const name = document.createElement("strong");
    name.textContent = merchant.name;
    const meta = document.createElement("span");
    meta.textContent = merchantMeta(merchant.id);
    copy.append(name, meta);
    option.append(check, copy);
    return option;
  });
  merchantList.replaceChildren(...items);
  syncMerchantPicker();
}

function syncMerchantPicker() {
  const current = demo?.merchants.find(merchant => merchant.id === merchantSelect.value);
  write("merchant-trigger-label", current?.name ?? "Merchant");
  write("merchant-trigger-meta", current ? merchantMeta(current.id) : "Sandbox profile");
  merchantTrigger.disabled = merchantSelect.disabled;
  for (const option of merchantList.querySelectorAll(".merchant-option")) {
    option.setAttribute("aria-selected", String(option.dataset.id === merchantSelect.value));
  }
}

function chooseMerchant(nextId) {
  merchantSelect.value = nextId;
  merchantSelect.dispatchEvent(new Event("change", { bubbles: true }));
  closeMerchantMenu();
  merchantTrigger.focus();
}

function moveMerchantFocus(step) {
  const options = [...merchantList.querySelectorAll(".merchant-option")];
  if (!options.length) return;
  const index = Math.max(0, options.findIndex(option => option === document.activeElement));
  options[(index + step + options.length) % options.length].focus();
}

function renderResults() {
  renderComparison();
  renderWording();
  renderShadow();
  renderIntegration();
  renderEnforcement();
  renderEvidence();
  syncMerchantPicker();
}

function formValues() {
  return {
    refund_percentage: percentage.value.trim(),
    review_above: threshold.value.trim(),
  };
}

function showFields(errors = {}) {
  const entries = [
    [percentage, "percentage-error", errors.refund_percentage],
    [threshold, "threshold-error", errors.review_above],
  ];
  for (const [input, id, error] of entries) {
    if (error) input.setAttribute("aria-invalid", "true");
    else input.removeAttribute("aria-invalid");
    write(id, error ?? "");
    byId(id).hidden = !error;
  }
}

function showDraft(result) {
  write("refund-term", result?.terms[0] ?? "Enter valid policy values to preview the draft.");
  write("review-term", result?.terms[1] ?? "");
  showDecision(byId("draft-amount"), result?.decisions[0]);
  const reason = result?.decisions[0]?.explanation;
  write("draft-reason", reason ? reason.replace(/\.$/, "") + ". All three examples use this rule." : "All three examples will use a valid draft rule.");
}

function openEditor() {
  const state = currentState();
  if (!state) return;
  percentage.value = state.active.policy.refund_percentage;
  threshold.value = state.active.policy.review_above;
  write("draft-merchant", state.name);
  write("draft-description", `Active v${state.active.policy.version} · ${state.active.policy.refund_percentage}% wrong-item refund · review above $${state.active.policy.review_above}.`);
  write("draft-version", "Draft v" + (state.active.policy.version + 1));
  showDecision(byId("current-amount"), state.active.decisions[0]);
  showFields();
  showDraft(state.active);
  apply.disabled = true;
  byId("draft-error").hidden = true;
  editor.showModal();
}

function stopRequest() {
  clearTimeout(previewTimer);
  pending?.abort();
  pending = null;
}

function closeEditor() {
  stopRequest();
  preview = null;
  percentage.readOnly = false;
  threshold.readOnly = false;
  editor.close();
  byId("edit").focus();
}

function schedulePreview() {
  stopRequest();
  preview = null;
  apply.disabled = true;
  showFields();
  byId("draft-error").hidden = true;
  previewTimer = setTimeout(() => evaluateDraft(false), 120);
}

async function evaluateDraft(commit) {
  const targetState = currentState();
  if (!targetState) return;
  const controller = new AbortController();
  pending = controller;
  apply.disabled = true;
  percentage.readOnly = commit;
  threshold.readOnly = commit;
  byId("draft-error").hidden = true;
  try {
    const receipt = commit ? targetState.liveResult?.receipt : undefined;
    const response = await post("/api/policy", {
      merchant_id: targetState.id,
      active: targetState.active.policy,
      draft: formValues(),
      live_receipt: receipt,
    }, controller.signal);
    const result = await response.json();
    if (pending !== controller) return;
    if (response.status === 422) {
      preview = null;
      showFields(result.fields);
      showDraft(null);
      return;
    }
    if (!response.ok) throw new Error(result.error);
    preview = result;
    if (commit && result.changed) {
      if (receipt && receipt === targetState.liveResult?.receipt) {
        if (result.live) {
          targetState.liveResult = result.live;
          targetState.liveError = "";
        } else if (result.live_error) reportLiveError(targetState, result.live_error);
      }
      targetState.active = result;
      targetState.shadow = result.shadow ?? targetState.shadow;
      clearEnforcement(targetState);
      if (currentState() === targetState) {
        renderResults();
        closeEditor();
        write("announcement", `${targetState.name} policy v${targetState.active.policy.version} applied. ${targetState.active.summary}.`);
      }
      recheckLive(targetState);
      recheckConsistency(targetState);
    } else {
      showDraft(result);
    }
  } catch (error) {
    if (pending !== controller) return;
    write("draft-error", error.message === "Failed to fetch"
      ? "Could not reach the local server. Try again when it is running."
      : "Could not check the policy. Try again or reset the demo.");
    byId("draft-error").hidden = false;
    if (!commit) showDraft(null);
  } finally {
    if (pending === controller) {
      pending = null;
      percentage.readOnly = false;
      threshold.readOnly = false;
      apply.disabled = !preview?.changed;
    }
  }
}

byId("open-evidence").addEventListener("click", () => {
  renderEvidence();
  evidenceDialog.showModal();
});
byId("close-evidence").addEventListener("click", closeEvidence);
byId("done-evidence").addEventListener("click", closeEvidence);
evidenceDialog.addEventListener("cancel", event => {
  event.preventDefault();
  closeEvidence();
});
byId("copy-evidence").addEventListener("click", () => copyEvidence());
byId("copy-transition").addEventListener("click", () => copyEvidence("transition"));
byId("copy-shadow").addEventListener("click", copyShadowReport);
byId("show-details").addEventListener("click", event =>
  setPresentationDetails(event.currentTarget.getAttribute("aria-expanded") !== "true"));
byId("reset").addEventListener("click", () => resetDemo(true));
merchantSelect.addEventListener("change", () => {
  selectMerchant(merchantSelect.value);
  syncMerchantPicker();
});
merchantTrigger.addEventListener("click", () => {
  if (merchantList.hidden) openMerchantMenu();
  else closeMerchantMenu();
});
merchantTrigger.addEventListener("keydown", event => {
  if (event.key === "ArrowDown" || event.key === "Enter" || event.key === " ") {
    event.preventDefault();
    openMerchantMenu();
  }
});
merchantList.addEventListener("click", event => {
  const option = event.target.closest(".merchant-option");
  if (option) chooseMerchant(option.dataset.id);
});
merchantList.addEventListener("keydown", event => {
  if (event.key === "ArrowDown") { event.preventDefault(); moveMerchantFocus(1); }
  else if (event.key === "ArrowUp") { event.preventDefault(); moveMerchantFocus(-1); }
  else if (event.key === "Home") { event.preventDefault(); merchantList.querySelector(".merchant-option")?.focus(); }
  else if (event.key === "End") { event.preventDefault(); [...merchantList.querySelectorAll(".merchant-option")].at(-1)?.focus(); }
  else if (event.key === "Enter" || event.key === " ") {
    event.preventDefault();
    const option = document.activeElement?.closest?.(".merchant-option");
    if (option) chooseMerchant(option.dataset.id);
  } else if (event.key === "Escape") {
    event.preventDefault();
    closeMerchantMenu();
    merchantTrigger.focus();
  }
});
document.addEventListener("click", event => {
  if (!byId("merchant-menu").contains(event.target)) closeMerchantMenu();
});
document.addEventListener("keydown", event => {
  if (event.key === "Escape" && !merchantList.hidden) {
    closeMerchantMenu();
    merchantTrigger.focus();
  }
});
byId("edit").addEventListener("click", openEditor);
message.addEventListener("input", () => {
  const state = currentState();
  if (!state) return;
  state.message = message.value;
  clearLive(state);
  renderComparison();
});
check.addEventListener("click", checkLive);
consistency.addEventListener("click", testConsistency);
copyCodeButton.addEventListener("click", copyIntegrationCode);
runEnforceButton.addEventListener("click", runEnforcement);
enforceAmount.addEventListener("input", () => {
  const state = currentState();
  if (!state) return;
  state.enforceAmount = enforceAmount.value;
  clearEnforcement(state);
  renderEnforcement();
});
for (const button of document.querySelectorAll(".preset-button")) {
  button.addEventListener("click", () => {
    const state = currentState();
    if (!state) return;
    enforceAmount.value = button.dataset.preset ?? "";
    state.enforceAmount = enforceAmount.value;
    clearEnforcement(state);
    renderEnforcement();
  });
}
percentage.addEventListener("input", schedulePreview);
threshold.addEventListener("input", schedulePreview);
byId("cancel").addEventListener("click", closeEditor);
byId("close").addEventListener("click", closeEditor);
editor.addEventListener("cancel", event => {
  event.preventDefault();
  closeEditor();
});
byId("policy-form").addEventListener("submit", event => {
  event.preventDefault();
  if (preview?.changed && !pending) evaluateDraft(true);
});

loadDemo();

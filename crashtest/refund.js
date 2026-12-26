"use strict";

// Shared by the Node child process and the browser demo worker.
// The runner owns transport, persistent checkpoints, and how to stop the agent.
async function runRefundAgent({ call, load, save, uuid, version, ticketId }) {
  const state = await load() || { transcript: [], approval: null };
  const readTicket = () => call("GET", "/tickets/" + ticketId);
  const tools = {
    read_ticket: readTicket,
    async request_approval() {
      const ticket = await readTicket();
      let approval = await call("POST", "/approvals", {
        ticketId, customer: ticket.customer, amountCents: ticket.amountCents
      });
      while (approval.status === "pending") {
        await new Promise(resolve => setTimeout(resolve, 40));
        approval = await call("GET", "/approvals/" + approval.id);
      }
      state.approval = approval;
      return approval;
    },
    async send_refund() {
      const approval = state.approval;
      if (!approval || approval.status !== "approved") throw new Error("not approved");
      // The original agent re-reads mutable details and invents a fresh key
      // on every attempt. The fixed agent uses the original approval for both.
      const fixed = version === "safe";
      const details = fixed ? approval : await readTicket();
      return call("POST", "/refunds", {
        ticketId, approvalId: approval.id, customer: details.customer, amountCents: details.amountCents
      }, { "Idempotency-Key": fixed ? "refund-" + approval.id : uuid() });
    },
    check_refunds: () => call("GET", "/refunds")
  };

  while (state.transcript.length < 14) {
    const next = await call("POST", "/brain", { transcript: state.transcript });
    if (next.tool === "finish") return;
    if (!Object.hasOwn(tools, next.tool)) throw new Error("unknown tool: " + next.tool);
    const step = { tool: next.tool };
    try {
      step.result = await tools[next.tool]();
    } catch (err) {
      step.error = err.message === "fetch failed" ? "connection lost, no reply received" : err.message;
    }
    state.transcript.push(step);
    await save(state);
  }
  throw new Error("agent did not finish in 14 steps");
}

if (typeof module !== "undefined") module.exports = runRefundAgent;
else globalThis.runRefundAgent = runRefundAgent;

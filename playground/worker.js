"use strict";

// This worker runs the same decision policy and agent as the Node process.
// Neither the checkout ledger nor the latest checkpoint lives in the worker.
importScripts("./rules.js", "./refund.js");

let nextId = 0;
const pending = new Map();

function request(data) {
  return new Promise((resolve, reject) => {
    const id = ++nextId;
    pending.set(id, { resolve, reject });
    self.postMessage({ ...data, id });
  });
}

async function run({ agent, ticketId, checkpoint }) {
  await self.runRefundAgent({
    version: agent,
    ticketId,
    load: () => checkpoint,
    save: state => request({ type: "save", state }),
    uuid: () => self.crypto.randomUUID(),
    async call(method, route, body, headers) {
      if (route === "/brain") {
        const decision = await self.rules(body.transcript);
        self.postMessage({ type: "decision", tool: decision.tool });
        return decision;
      }
      return request({ type: "call", method, route, body, headers });
    }
  });
}

self.onmessage = function ({ data }) {
  if (data.type === "start") {
    run(data).then(
      () => self.postMessage({ type: "done" }),
      err => self.postMessage({ type: "error", message: err.message })
    );
    return;
  }
  const call = pending.get(data.id);
  if (!call) return;
  pending.delete(data.id);
  if (data.error) call.reject(new Error(data.error));
  else call.resolve(data.result);
};

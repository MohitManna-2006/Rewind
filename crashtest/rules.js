"use strict";

function rules(transcript) {
  const did = function (tool) { return transcript.filter(function (s) { return s.tool === tool; }); };
  if (!did("read_ticket").length) return { tool: "read_ticket" };
  const approval = did("request_approval").pop();
  if (!approval) return { tool: "request_approval" };
  if (!approval.result || approval.result.status !== "approved") return { tool: "finish" };
  const refunds = did("send_refund");
  if (refunds.some(function (s) { return s.result; }) || refunds.length >= 3) return { tool: "finish" };
  return { tool: "send_refund" };
}

if (typeof module !== "undefined") module.exports = rules;
else globalThis.rules = rules;

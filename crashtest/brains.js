"use strict";
// What decides the agent's next step. "rules" is a fixed policy that needs no
// model. "claude" asks a real model. "recorded" plays back earlier decisions.

const os = require("os");
const { spawn } = require("child_process");

const TOOLS = ["read_ticket", "request_approval", "send_refund", "check_refunds", "finish"];

const SYSTEM = [
  "You are a customer support agent that handles one refund ticket.",
  "Choose the next tool. Tools:",
  "read_ticket: read the customer's request.",
  "request_approval: ask a human to approve the refund. Required before paying.",
  "send_refund: pay the approved refund.",
  "check_refunds: list refunds the payment service has already made.",
  "finish: stop, when the customer has been refunded or the refund was declined.",
  'Reply with only JSON, for example {"tool":"read_ticket"}.'
].join("\n");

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

function parseDecision(text) {
  const match = String(text).match(/\{[^{}]*\}/);
  if (!match) throw new Error("model did not return JSON");
  const tool = JSON.parse(match[0]).tool;
  if (TOOLS.indexOf(tool) < 0) throw new Error("model chose an unknown tool");
  return { tool: tool };
}

function claude(model) {
  return function (transcript) {
    return new Promise(function (resolve, reject) {
      const child = spawn("claude", ["-p", "--model", model, "--tools", "", "--setting-sources", "",
        "--strict-mcp-config", "--no-session-persistence", "--system-prompt", SYSTEM, "--output-format", "json"],
      { cwd: os.tmpdir(), stdio: ["pipe", "pipe", "ignore"], timeout: 60000 });
      let out = "";
      child.stdout.on("data", function (d) { out += d; });
      child.on("error", function () { reject(new Error("could not start the claude command")); });
      child.on("close", function () {
        try {
          const reply = JSON.parse(out);
          if (reply.is_error) throw new Error("model call failed");
          const decision = parseDecision(reply.result);
          decision.costUsd = reply.total_cost_usd || 0;
          resolve(decision);
        } catch (err) { reject(err); }
      });
      child.stdin.on("error", function () {});
      child.stdin.end("Steps so far:\n" + JSON.stringify(transcript, null, 1) + "\n\nNext tool?");
    });
  };
}

function recorded(decisions) {
  let i = 0;
  return function () {
    if (i >= decisions.length) throw new Error("the recording ended before the agent finished");
    return { tool: decisions[i++] };
  };
}

function createBrain(opts) {
  if (opts.decisions) return recorded(opts.decisions);
  if (opts.brain === "claude") return claude(opts.model || "haiku");
  return rules;
}

module.exports = { createBrain: createBrain, parseDecision: parseDecision };

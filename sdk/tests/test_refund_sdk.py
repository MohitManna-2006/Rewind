"""Run with python -m unittest discover -s sdk/tests -v after installing ./sdk."""

from http.client import RemoteDisconnected
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch, call

from rewind_sdk import LostReply, Sandbox


ROOT = Path(__file__).resolve().parents[2]
AGENT = shlex.join([sys.executable, "sdk/examples/refund_agent.py"])
SCENARIOS = "none,lost_reply,crash_before_save,changed_amount,changed_customer,crash_before_pay"


class ToolsTest(unittest.TestCase):
    def sandbox(self):
        env = {"REWIND_URL": "http://127.0.0.1:1234", "REWIND_TICKET": "T-1", "REWIND_STATE_DIR": str(ROOT)}
        with patch.dict(os.environ, env):
            return Sandbox()

    def test_requires_local_runner(self):
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(RuntimeError):
            Sandbox()
        for url in ("https://other.example", "http://127.0.0.1:9@other.example", "http://127.0.0.1:99999"):
            with patch.dict(os.environ, REWIND_URL=url, REWIND_TICKET="T-1", REWIND_STATE_DIR=str(ROOT)):
                with self.assertRaises(ValueError):
                    Sandbox()

    def test_waits_for_decline(self):
        tools = self.sandbox()
        decision = dict(id="A-1", ticketId="T-1", customer="Example", amountCents=4200)
        with patch.object(tools, "_request", side_effect=[
            dict(decision, status="pending"), dict(decision, status="declined"),
        ]) as request:
            self.assertEqual(tools.request_approval("Example", 4200).status, "declined")
            self.assertEqual(request.call_args_list[-1], call("/approvals/A-1"))

    def test_lost_reply_is_reported_to_agent_without_hidden_retries(self):
        tools = self.sandbox()
        with patch.object(tools, "_request", side_effect=[{}, RemoteDisconnected()]) as request:
            with self.assertRaises(LostReply):
                tools.send_refund("Example", 4200, approval_id="A-1", idempotency_key="key")
            self.assertEqual(request.call_args_list, [
                call("/before-refund", {}),
                call("/refunds", {"ticketId": "T-1", "approvalId": "A-1",
                                  "customer": "Example", "amountCents": 4200}, key="key"),
            ])


class RunnerTest(unittest.TestCase):
    def cli(self, *args, code=0):
        result = subprocess.run(
            ["node", "crashtest/cli.js", *args], cwd=ROOT,
            capture_output=True, text=True, timeout=45,
        )
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout

    def test_all_scenarios_and_replay(self):
        with tempfile.TemporaryDirectory() as temp:
            good, bad = Path(temp) / "fixed", Path(temp) / "buggy"
            suite = ["run", "--runs", "6", "--scenarios", SCENARIOS]
            self.cli(*suite, "--cmd", AGENT, "--out", good)
            self.assertEqual(json.loads((good / "summary.json").read_text())["total"]["passed"], 6)

            self.cli(*suite, "--cmd", AGENT + " --buggy", "--out", bad, code=1)
            kinds = [json.loads(f.read_text())["verdict"]["kind"] for f in sorted(bad.glob("run-*.json"))]
            self.assertEqual(kinds, ["paid_twice", "paid_twice", "wrong_amount", "wrong_customer"])

            crash = bad / "run-003.json"
            saved = json.loads(crash.read_text())
            self.assertEqual(len(saved["approvals"]), 1)
            self.assertIn("agent_restarted", [e["type"] for e in saved["events"]])
            self.assertEqual([r["approvalId"] for r in saved["refunds"]], ["A-1", "A-1"])
            self.cli("replay", crash, "--cmd", AGENT + " --buggy", code=1)
            replay = self.cli("replay", crash, "--cmd", AGENT)
            self.assertIn("duplicate blocked", replay)

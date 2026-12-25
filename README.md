# Rewind

**A human approves one refund. The agent pays it twice.**

Rewind crash-tests AI agents that move money. It runs an agent against a fake payment service, breaks things at the worst moment, and checks one rule: what was approved is what gets paid, exactly once.

![Approved once, paid twice](screenshots/06-approved-once-paid-twice-1280x800.png)

## Run it

Needs Node 22 on macOS or Linux. There is nothing to install.

```sh
node crashtest/cli.js serve                     # demo at http://127.0.0.1:4310, you approve the refund
node crashtest/cli.js run                       # 100 runs and a report
node crashtest/cli.js run --agent safe          # the same runs on the fixed agent
node crashtest/cli.js run --brain claude        # a real AI model decides each step
node crashtest/cli.js replay rewind-reports/naive-rules/run-002.json
node crashtest/cli.js replay rewind-reports/naive-rules/run-002.json --agent safe
```

`--brain claude` uses the `claude` command and your own account, so it costs a little. `run` and `replay` exit with 1 when a check fails, so they can be used in CI.

## Failures it causes

| Failure | What Rewind does |
|---|---|
| Lost reply | Records the payment, then drops the connection |
| Crash before saving | Records the payment, kills the agent process, then restarts it |
| Amount changes | Edits the request right after approval |
| Customer changes | Swaps the customer right after approval |
| Crash before paying | Kills the agent after approval but before it pays. Optional, see below |

## What is real

| Real | Not real |
|---|---|
| The agent is a separate process that is really killed | Payments, customers and requests |
| Connections are really dropped | Approvals during `run` (they are automatic) |
| With `--brain claude`, a real model picks each step | The default agent, which follows fixed rules |

The original agent contains two deliberate mistakes: it makes a new payment key for each attempt, and it re-reads the request after approval. Its failure count shows that Rewind catches those mistakes. It does not show how often real companies' agents fail.

## Test your own agent

```sh
node crashtest/cli.js run --cmd "python my_agent.py"
```

Your agent gets `REWIND_URL`, `REWIND_TICKET` and `REWIND_STATE_DIR` (a folder that survives the crash), and uses:

| Request | Purpose |
|---|---|
| `GET /tickets/<id>` | Read the refund request |
| `POST /approvals` with `customer`, `amountCents` | Ask for approval |
| `GET /approvals/<id>` | Wait until `status` is `approved` or `declined` |
| `POST /refunds` with `customer`, `amountCents`, optional `Idempotency-Key` header | Pay |
| `GET /refunds` | List payments already made |

It should exit with 0 when finished. Give `--cmd` a single command, not several joined with `&&`.

To also test a crash before paying, have the agent send `POST /before-refund` just before it pays, then add `--scenarios none,crash_before_save,crash_before_pay`.

## Agents we did not write

`crashtest/adapters/open_source.py` runs four open-source refund agents under Rewind. Results and limits are in `LOGS.md`. To repeat them:

```sh
mkdir agents && cd agents
git clone https://github.com/Amar7784/langgraph-support-agent Amar7784_langgraph-support-agent
git clone https://github.com/harsha3547/support-refund-agent harsha3547_support-refund-agent
git clone https://github.com/Kushan1001/Refund-Agent Kushan1001_Refund-Agent
git clone https://github.com/mlbala/agentic-refund-automation-hitl mlbala_agentic-refund-automation-hitl
cd .. && python3 -m venv agentenv
agentenv/bin/pip install langgraph langchain langgraph-checkpoint-sqlite sqlalchemy
node crashtest/cli.js run --runs 60 --scenarios none,crash_before_save,crash_before_pay \
  --cmd "agentenv/bin/python crashtest/adapters/open_source.py amar7784 agents"
```

Other names: `harsha3547-full`, `harsha3547-partial`, `kushan1001`, `mlbala`. This runs other people's code, so read it first.

## Files

- `crashtest/`: agent, failure harness, checker, report and approval screen
- `test_crashtest.js`: tests for all of the above. Run with `node test_crashtest.js`
- `index.html`, `marketplace.js`: the earlier seller-payout demo, unchanged. It is a simulation in the browser
- `LOGS.md`: what changed, results and next steps

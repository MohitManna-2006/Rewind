# Rewind · Agent playground

**A person approves a $50 refund. A crash turns it into two payments.**

Rewind tests how a refund agent recovers before release. It checks which customer got paid, how much they received and whether each ticket and approval was used only once. All payments are simulated.

## Start the demo

Use Node.js 22+ and Python 3.10+ on macOS or Linux. No payment keys or AI account are needed for the demo.

```sh
python3 scripts/package_sdk.py
node crashtest/cli.js serve
```

Open [the playground](http://127.0.0.1:4310/). Leave **Crash after payment** selected. Choose **Approve $50** and then **Replay with Rewind**. Each run launches a separate Node process. Rewind terminates it after the simulated payment, restarts it and displays the recorded events. Select a timeline step to expand its simulated approval and payment evidence.

- **Marketplace** compares the original and corrected seller payout handlers using Mohit's seeded retail simulation. Switch versions to compare the same orders. Public invoices contain no evidence of payout failures. The [original simulator](http://127.0.0.1:4310/classic/) and [earlier refund demo](http://127.0.0.1:4310/legacy) remain available.
- **Test results** runs one control and four fault cases on a scripted agent. Select **Inspect** to replay a case on either version. Save a run and open it again to inspect its history in your browser. A summary only contains counts. Each browser session keeps its latest test sets in memory.
- **Connect agent** provides copyable commands for the [Python SDK and CLI](sdk/README.md) example and a browser preview for saved single-run reports. Write a local test entry point to replace your approval and payment tools and keep your agent's own recovery logic. Run trusted code in an isolated test environment without production credentials. The CLI inherits the caller's environment. It does not sandbox arbitrary programs.
- **Release checks** use the [GitHub Action](action.yml). The [sample workflow](.github/workflows/rewind.yml) exercises the Python example and the tests. A failed or inconclusive check stops the optional deployment job. Configure your own command and branch rules as described in the [SDK guide](sdk/README.md#gate-a-release-with-github-actions). Rewind does not authorize production payments.

## Host a demo

### GitHub Pages

In **Settings → Pages → Build and deployment**, choose **GitHub Actions** as the source. A repository owner or maintainer needs to do this once. Check [GitHub's plan requirements](https://docs.github.com/en/pages/getting-started-with-github-pages/configuring-a-publishing-source-for-your-github-pages-site) for private repositories. Treat the deployed site and all its browser files as public.

The [Rewind workflow](.github/workflows/rewind.yml) builds and validates the browser demo after the refund checks. Only a passing push to the current `main` commit or a manual run on `main` can publish. Other branches and pull requests can test the build without changing the site. If Pages is unavailable or set to branch publishing, the run summary explains why publication was skipped.

If Pages was enabled after the last push, choose **Actions → Rewind → Run workflow** on `main`. On success, open the URL from **Publish to GitHub Pages**. For this repository the default path is `/Rewind/`. No Render hook or personal access token is needed.

The public build includes the playground, Marketplace, classic simulator and test results. The SDK archive, Node server and saved reports stay out of the published files. To preview the same build locally, run these commands and open [the project path](http://127.0.0.1:8000/Rewind/).

```sh
preview="$(mktemp -d)"
python3 scripts/build_static.py --demo-only "$preview/Rewind"
python3 scripts/check_static.py "$preview/Rewind"
python3 -m http.server 8000 --bind 127.0.0.1 --directory "$preview"
```

### Other hosting options

To try the standalone browser demo, run `python3 scripts/build_static.py` and serve the generated `dist/` folder. To preview it locally, run `python3 -m http.server 8000 --bind 127.0.0.1 --directory dist`. This version includes the downloadable test kit and runs the same scripted agent and checker in the browser. It terminates and restarts a worker, simulates reply loss and keeps the ledger in the current tab. The Node version kills a process and drops an HTTP connection. Neither demo calls a live model.

For a Node service use `python3 scripts/package_sdk.py` as the build command and `node crashtest/cli.js serve` as the start command. Set `REWIND_PUBLIC_HOSTS` to the public hostnames separated by commas, serve over HTTPS and preserve the Host and Origin headers. Render's default external hostname and PORT are detected automatically. Use one instance because sessions and reports are in memory. The browser API only offers the bundled agents. It never accepts visitor-supplied commands. Health checks can use `/healthz`. Sessions expire after 30 minutes of inactivity.

## Run the command-line checks

```sh
node crashtest/cli.js run                       # 100 runs and a report
node crashtest/cli.js run --agent safe          # the same runs on Agent with Rewind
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
| `POST /approvals` with `ticketId`, `customer`, `amountCents` | Ask for approval and retain its ID |
| `GET /approvals/<id>` | Wait until `status` is `approved` or `declined` |
| `POST /refunds` with `ticketId`, `approvalId`, `customer`, `amountCents`, optional `Idempotency-Key` header | Pay |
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

## Verification

```sh
node test_crashtest.js
node test_server.js
node test_playground.js
node test_engine.js
node test_marketplace.js
node test_ai.js
python3 -m unittest discover -s sdk/tests -v
```

Install the SDK in a virtual environment first as described in [the integration guide](sdk/README.md). The browser worker tests compare all five scenarios on two versions against the Node process. The classic browser tests expect the old static site at port 5173.

## Files

- `playground/` contains the new interface and browser worker transport.

- `crashtest/`: agent, failure harness, checker, report and approval screen
- `test_crashtest.js`: tests for all of the above. Run with `node test_crashtest.js`
- `index.html`, `marketplace.js`: the earlier seller-payout demo, unchanged. It is a simulation in the browser
- `LOGS.md`: what changed, results and next steps

# Test a Python refund agent with Rewind

Run a test copy of your agent in a separate process. Rewind supplies one synthetic refund request, an approval decision and a local payment service. Your agent chooses how to retry and resume. Rewind can interrupt the process on either side of payment and check the resulting ledger.

Use Python 3.10+ and Node.js 22+ on macOS or Linux. The SDK uses the Python standard library at runtime. The examples run without payment credentials, a model API key or an account. Start in the directory containing `sdk/` and `crashtest/`.

## Try the example

```sh
python3 -m venv sdk/.venv
. sdk/.venv/bin/activate
python -m pip install ./sdk
node crashtest/cli.js run --cmd "python sdk/examples/refund_agent.py" \
  --runs 6 --scenarios none,lost_reply,crash_before_save,changed_amount,changed_customer,crash_before_pay \
  --out rewind-reports/fixed
```

Expect six passes. The first case is a normal refund. The others lose a reply, crash after payment, change the amount or customer after approval, and crash before payment. The HTML report lives in `rewind-reports/fixed/report.html`.

Now introduce a deliberate bug. This command should exit with code 1. It uses a new payment key after every restart.

```sh
node crashtest/cli.js run --cmd "python sdk/examples/refund_agent.py --buggy" \
  --runs 1 --scenarios crash_before_save --out rewind-reports/buggy
```

Look for one $50 approval, two payments and a saved failure. Replay the same crash with the corrected agent.

```sh
node crashtest/cli.js replay rewind-reports/buggy/run-001.json \
  --cmd "python sdk/examples/refund_agent.py"
```

The agent reuses its checkpoint and payment key. The local payment service blocks the second credit. Compare the branches in [the example](examples/refund_agent.py) to see where the logic differs. Replaying custom agents runs their code again, so any external model decisions can vary.

## Connect an existing agent

Create a small test entry point that passes Rewind's tools into your existing workflow. For example, if your function accepts callbacks, this could be `tests/refund_agent.py`.

```python
from my_app.refunds import handle_refund
from rewind_sdk import Sandbox

tools = Sandbox()
handle_refund(
    read_ticket=tools.get_ticket,
    approve=tools.request_approval,
    pay=tools.send_refund,
    list_payments=tools.list_refunds,
    state_dir=tools.state_dir,
)
```

Adapt the function name and arguments to your application. With an agent framework, register these functions where you define the agent's test tools. Keep your own approval, retry and restart behavior under test. If your framework uses a checkpoint store, configure an isolated test store for each run. Invoke the workflow once and exit when it finishes.

| Python interface | Contract |
| --- | --- |
| `tools.get_ticket()` | Read a `Ticket` with `id`, `customer`, `amount_cents` and `message`. A later read might return changed details. |
| `tools.request_approval(customer, amount_cents)` | Wait for an `Approval` with `id`, `ticket_id`, `customer`, `amount_cents` and `status`. Check for `"approved"` or `"declined"`. The batch runner automatically approves requests. |
| `tools.send_refund(customer, amount_cents, approval_id=approval.id, idempotency_key=key)` | Attempt one simulated payment. Supply the key your application would use, or omit it if the application sends none. `LostReply` means the payment might have succeeded. The SDK leaves retry decisions to your agent. |
| `tools.list_refunds()` | Read payment records as dictionaries with `id`, `customer`, `amountCents`, `ticketId` and `approvalId` for SDK payments. |
| `tools.state_dir` | A `pathlib.Path` for this run. Files survive the forced restart and are deleted when the runner finishes the case. |

Amounts use integer cents. The current policy allows one refund per ticket. The harness launches a new local process each time, so use a single command that directly starts the agent. A remote endpoint alone cannot exercise the process restart. A skipped fault or an inconclusive run also makes the CLI exit nonzero.

```sh
node crashtest/cli.js run --cmd "python tests/refund_agent.py" \
  --runs 6 --scenarios none,lost_reply,crash_before_save,changed_amount,changed_customer,crash_before_pay
```

**Isolation matters.** The SDK routes only calls made through its test tools. It provides no process sandbox or network isolation for your code. Use a trusted test command in an isolated environment without production secrets. Replace all real payment and approval clients. Use synthetic data and review reports before sharing. Saved runs may contain event details and error text.

## Gate a release with GitHub Actions

The included [composite action](../action.yml) sets up Node, puts the local SDK on the Python path and runs the six cases. It displays the results in the job summary. In a company repository, put a reviewed copy of `action.yml`, `sdk/` and `crashtest/` under `rewind/`. After checkout, Python setup and installation of your app's test dependencies, add this step to your existing test job.

```yaml
- name: Check refund recovery
  uses: ./rewind
  with:
    command: python tests/refund_agent.py
```

Use a fixed command you control. Keep user input such as pull request titles out of the command. Reports are written to `rewind-reports/check/` on the runner. Keep the test job free of deployment credentials. Make your deployment job [depend on the test job](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-jobs) with `needs`. Require the test status check in your branch rules if merges should also wait for Rewind.

### This repository's optional demo deployment

The [example workflow](../.github/workflows/rewind.yml) uses the full Rewind repository, including the Node test files. It tests the bundled Python example, installs and tests the SDK and runs the Node checks. It saves sample reports as a workflow artifact. A failed check stops the downstream deploy job. For a standalone test kit, use the composite action above. To deploy the full demo from `main`, follow these steps.

1. Connect a Render service to the repository and [disable Auto-Deploy](https://render.com/docs/deploys#configuring-auto-deploys) so direct pushes cannot bypass this check.
2. Copy the service's [deploy hook](https://render.com/docs/deploy-hooks) into the GitHub Actions repository secret `RENDER_DEPLOY_HOOK_URL`. Set the repository variable `REWIND_DEPLOY_ENABLED` to `true`.
3. Require **Rewind refund check** in the branch rules for `main`. The workflow requests a deploy of the tested commit only on a successful push build of the current `main` head. Check Render for the final deployment status.

The example checks the bundled agent. Change the command to check your own implementation. The gate runs before a release, and has no role in authorizing live transactions.

## Verify the SDK

```sh
python -m unittest discover -s sdk/tests -v
```

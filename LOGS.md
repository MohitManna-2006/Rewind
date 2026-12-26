# Logs

Newest entry first. For each change: what we did, what it fixes, the result, and what is next.

## 2026-12-26 — GitHub Pages deployment

The Rewind workflow now builds the browser demo after the refund checks. It verifies the files and links under `/Rewind/` and leaves the SDK archive, server and saved reports out of the site. Publishing requires GitHub Actions as the Pages source and a successful run on the current `main` commit.

We checked all 19 files locally and ran the crash scenario in a browser. One $50 approval produced two payments. Replaying the fix paid $50 once. The Marketplace comparison also loaded under the project path.

The first live deployment still needs verification. If publication was skipped, check **Settings → Pages** and run **Rewind** on `main` again.

## 2026-12-26 — Agent playground, failure replay, Python SDK and CI checks

### What we did

- Added an interactive refund timeline. Approve a payment, watch the agent recover from a failure, then replay the same case with the fix. **Test results** keeps both versions available for comparison.
- Brought the existing Marketplace simulation into the playground. Select an order to compare the original and fixed payout histories.
- Added a [Python SDK and example agent](sdk/README.md) so developers can use simulated approval and payment tools while testing their own retry logic.
- Added a [GitHub Actions workflow](.github/workflows/rewind.yml) that tests the Python example. A failed or inconclusive check blocks the optional deployment job.

### What it fixes

The checker now tracks ticket and approval IDs. A second approval for the same ticket after a restart cannot excuse a duplicate payment. An agent that exits without a decision or skips the planned fault gets an inconclusive result.

### Local results

We approved one simulated $50 refund per case. The original sample agent passed 1 of 5 checks. The fixed agent passed all 5.

| Case | Original agent | Fixed agent |
|---|---|---|
| Normal refund | Paid $50 once | Paid $50 once |
| Payment reply lost | Paid $100 in two payments | Paid $50 once |
| Crash after payment | Paid $100 in two payments | Paid $50 once |
| Amount changed after approval | Paid $250 | Paid $50 |
| Recipient changed after approval | Paid the new recipient | Paid the approved recipient |

The browser worker and Node runner agreed on all 10 results. The fixed Python example also passed all 6 SDK cases, including a crash after approval but before payment.

### Limits and next step

These tests used scripted examples and simulated payments. The checks run before deployment and do not authorize live payments. Next, try the SDK with a pilot team's refund agent and record how much integration work it takes.

## 2026-12-25: Tested four refund agents we did not write

### What we did

- Read six open-source refund agents and ran four of them under Rewind, with their own approval, policy and refund code.
- Added a failure: the agent crashes after approval but before paying.
- Ran each failure 20 times per test, 300 runs in total. Every repeat gave the same answer.

### Results

| Agent (version) | Crash after paying | Crash before paying |
|---|---|---|
| Amar7784/langgraph-support-agent (3c21929) | **Paid twice** | OK |
| harsha3547/support-refund-agent (ac945b0), full refund | OK | OK |
| Same agent, partial refund | **Paid twice** | OK |
| Kushan1001/Refund-Agent (7ab23e4) | OK | OK |
| mlbala/agentic-refund-automation-hitl (85beea4) | OK | **Never paid** |

Three of the four agents had a problem in at least one test. All four passed with no failure injected.

### Why

- **Amar7784:** nothing checks whether an order was already refunded. This also happens with no crash and no changes: two tickets for one $89 order can both be approved, paying $178, and the reviewer sees no warning.
- **harsha3547:** it blocks refunds above the item price. A repeated full refund is blocked, but a repeated $30 refund on a $90 item is not.
- **mlbala:** a crash just after approval leaves the refund marked "deciding". It cannot be approved again, is not listed as pending, and blocks any new request for that invoice. We confirmed this directly against its own code too.
- **Kushan1001:** it allows one refund per order and checks again after approval. That is why it passes.

### What it fixed in Rewind

- Rewind dropped the connection as it killed the agent, so the agent sometimes saw an error before dying. It now only kills the process.
- Our adapter trusted LangGraph when it reported a run as finished. After a crash mid-save that can be wrong, so the adapter now always asks it to continue. Before these two fixes, some results varied and were wrong.

### Limits

- These are small public projects, not products known to handle real money. Their refunds are database or in-memory records. This does not show that companies have the problem.
- **Amar7784 and harsha3547 keep paused runs in memory as shipped**, so they lose the run in a crash instead of repeating it. We used saved state, which Amar7784's README recommends as a next step.
- mlbala was tested on SQLite instead of Postgres. Kushan1001 does not include its order data, so we made up one order.
- All four used a scripted model so runs would repeat. The problems are in the code around the model.
- Two more were read but not run: Ansumanbhujabal/Polly_Harness and OT75/shop-support-agent. Both appear to guard against repeats.
- We have not contacted any of the authors.

### Next steps

1. Test one agent used by a real company, with their permission.
2. Report the problems to the three authors, if we agree to.
3. Reduce setup: each agent needed its own adapter code, which is too much work for a customer.

## 2026-12-25: Crash tests for AI agents that move money

### What we did

1. **Refund agent:** reads a request, asks for approval, then pays through a fake payment service.
2. **Approval step:** a person approves or declines in the browser. Nothing is paid before that.
3. **Failures:** lost reply, crash before saving, and the amount or customer changing after approval.
4. **One check:** what was approved must be what was paid, once, and approval must come first.
5. **Replay:** every failed run is saved and can be rerun on the original or fixed agent.
6. **Report:** runs, failures, money paid wrongly and a replay command for each failure.

We also rewrote the README and added `test_crashtest.js`. The earlier seller-payout demo is unchanged.

### What it fixes

- The earlier demo only tested its own simulation. This one runs a separate agent process, really kills it and really drops connections.
- It answers "wouldn't a human catch it?" The human approves one refund correctly, and the second payment happens after that.

The fixed agent has two changes: it reuses one payment key per approval, and it pays the approved details instead of re-reading the request.

### Results

Runs that paid wrongly, 20 per row:

| Failure | Original, fixed rules | Original, AI model | Fixed agent, either |
|---|---|---|---|
| No failure | 0 | 0 | 0 |
| Lost reply | 20 | **0** | 0 |
| Crash before saving | 20 | 20 | 0 |
| Amount changes after approval | 20 | 20 | 0 |
| Customer changes after approval | 20 | 20 | 0 |
| **Total out of 100** | **80** | **60** | **0** |

The AI model was Claude Haiku. The two final AI batches cost about $0.04 together.

### What we learned

- **The AI handled lost replies by itself.** It checked for an existing payment before trying again. Lead the pitch with the crash, not the lost reply.
- **It did not handle crashes.** After a restart it had no record of trying to pay, so it paid again.
- **It sometimes asked for approval after paying the wrong person or amount.** Our first checker wrongly accepted that. We fixed the checker, added a test and reran everything.

### Limits

- We wrote the agent and put the mistakes in on purpose. These numbers show Rewind catches known mistakes, not how often real agents fail.
- One small agent, one model and one prompt were tested.
- Payments are fake, and approvals in the 100-run batches are automatic.
- Both fixes are standard practice. We still need to show that teams get them wrong and would pay to find out.

### Next steps

1. ~~Test one agent we did not build.~~ Done, see the entry above.
2. Ask 10 teams whether their agents can pay without approval, up to what amount, and whether one has ever paid twice.
3. Add partial refunds, two agents on one request, and slow payments that finish later.
4. Try more models and prompts.
5. Only after a team wants it: Stripe test mode and a GitHub check.

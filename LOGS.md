# Logs

Newest entry first. For each change: what we did, what it fixes, the result, and what is next.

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

1. Test one agent we did not build, using `--cmd`.
2. Ask 10 teams whether their agents can pay without approval, up to what amount, and whether one has ever paid twice.
3. Add partial refunds, two agents on one request, and slow payments that finish later.
4. Try more models and prompts.
5. Only after a team wants it: Stripe test mode and a GitHub check.

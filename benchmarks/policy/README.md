# Rewind policy evaluation benchmark

From the worktree root, run with Python 3.10+.

```sh
python3 benchmarks/policy/run.py --seed 4821 --cases 12000 --fail-on-mismatch
python3 benchmarks/policy/run.py --seed 1337 --cases 12000 --output-dir benchmarks/policy/reports/seed-1337 --fail-on-mismatch
python3 benchmarks/policy/run.py --seed 90721 --cases 12000 --output-dir benchmarks/policy/reports/seed-90721 --fail-on-mismatch
python3 benchmarks/policy/run.py --case mock-negated-wrong-item
python3 benchmarks/policy/run.py --case random-00009 --seed 4821
```

The default run scores 42 hand-labeled fixtures and 12,000 seeded cases (1,000 in each of 12 groups). Each random case has an independent seed derived from the seed and case index, so its ID can be replayed directly. The generator samples cents, cents-level boundaries, policy versions, verification facts, proposal amounts, and retry behavior. By default the runner writes local Markdown and JSON reports to `benchmarks/policy/reports/`. Git ignores this directory. A single-case replay prints the complete inputs, expected decision, observed decision and callback trace. Add `--fail-on-mismatch` to make either command exit 1 when it finds a policy, execution, or repeatability mismatch.

The benchmark runs in-process with the Python standard library. It passes synthetic cash proposals to the engine through `RewindClient`. For complaint cases it also passes scripted structured recommendations through the existing parser and evidence review function. Only a local list records simulated payout calls. The benchmark uses no provider credentials, live inference, HTTP server or dashboard.

## Independent contract

The JSON fixtures specify expected outcomes explicitly. The runner checks those labels against a separate oracle before evaluating the engine. The oracle does not import Rewind. It uses this contract, based on the demo's documented policy rules and the SDK boundary.

- Only verified incidents qualify. A wrong-item claim requires two distinct trusted item descriptions after trimming and case folding. The mocked complaint also needs to corroborate that particular incident. A contradiction, explicit negation, later correction, fabricated quote, ambiguous complaint, mock escalation or missing recommendation requires review. A stated total paid can match the trusted order total when it differs from the net item subtotal.
- The net item price must be at or below the review threshold. With advanced rules enabled, the number of refunds in the previous 30 days must be at or below the configured velocity limit. The legacy policy only supports wrong items and does not apply the advanced velocity rule.
- A wrong item's cumulative entitlement is the configured percentage of the net item price, rounded half up to cents. Prior refunds for that issue reduce the entitlement. A missing item requires verified merchant fault. A damaged item requires verified photo evidence. For missing and damaged items, add allocated tax and eligible fees when merchant fault is verified. Late delivery qualifies for store credit up to the configured cap and net item price.
- For all applicable rules, authorization is capped by the remaining net-paid balance after prior refunds. If no explicit net payment is supplied, the benchmark uses the item subtotal plus allocated tax and eligible fees as the balance base.
- Review, zero-cent authorizations and store credit invoke no cash callback. Positive cash authorizations invoke it once for the trusted order and exact authorized amount. With an explicit shared `ExecutionStore`, an identical execution ID and payload return the saved receipt without invoking the callback again. Reuse with a changed proposal raises the SDK's conflict. Tests use a fresh store per case and cover sequential retries.

## Interpreting the report

Exact decision accuracy compares status, cents and instrument to the oracle. A false authorization is any authorization where review was required, or authorization of a different instrument or an amount above the oracle. An authorized zero remains a decision and must never move cash. Review rates use all cases as their denominator. Execution conformance compares the decision version, receipt fields and actual callback traces. It separately identifies cash paid on the wrong order, extra callbacks, or cash paid above the allowance. Duplicate handling compares the retry against the original receipt and callback count or checks for the expected conflict.

The mock column scores the proposed cash amount as-is, with a missing amount or explicit escalation treated as a review. The engine column scores the decision after Rewind applies policy. The gap reflects the deliberately constructed test mix. The report makes no estimate of live model accuracy, customer incident rates or production financial exposure.

Exact replay compares full decisions and evidence restrictions for identical inputs. The proposal amount check compares the same case with two different non-null amounts. For latency, a short untimed warm-up precedes a single measurement per case. Timing covers local SDK authorization and, for complaint cases, mock parsing and corroboration. It excludes case generation, object setup, callbacks, transport and file I/O. Wall-clock samples vary by machine and run. Corpus and outcome digests exclude timings.

Duplicate tests exercise a retained ID, the documented in-memory idempotency scope. Fresh IDs, store eviction, process restarts, multi-process storage, and real payment gateways are outside this benchmark. Browser and presentation flows are outside its scope.

## Findings on baseline ce3f68b

- Wrong-item corroboration accepted a negated claim, an explicitly corrected claim, and a claim that reversed the ordered and received products. The mocked recommendation classified all three as wrong items. The corroborator accepted the quoted phrase or product names and the case reached cash authorization. Replay `mock-negated-wrong-item`, `mock-corrected-wrong-item`, and `mock-reversed-ordered-and-received`. [Corroboration code](../../apps/refund-demo/rewind/live.py)
- The price check held a verified wrong item for review when the customer correctly stated a $10.80 tax-inclusive total on a $10.00 item. It compared the reported total to the item subtotal. This fixture supplies a trusted net-paid amount and allocated tax. Replay `mock-price-is-tax-inclusive-order-total`. [Price check](../../apps/refund-demo/rewind/live.py)

On the same seed 4821 corpus, the corroboration fix reduced false authorizations from 247 to 0 and unnecessary reviews from 95 to 0. Exact decision accuracy rose from 97.16% to 100%. The independent corpus digest was unchanged. Seeds 1337 and 90721 also had zero mismatches on 12,000 randomized cases and the same 41 fixtures per seed. These results use the benchmark's synthetic case mix.

# Rewind refund playground

## Start locally

From the repository root:

```sh
python3 apps/refund-demo/run.py
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000). The app uses Python 3.10+ and the standard library. The wording tests and policy editor work offline.

To run with live AI disabled even when `.env` contains a key, start the server with `GROQ_API_KEY= python3 apps/refund-demo/run.py`.

## Customer history

In **Customer history**, choose **Partial refund** to see Demo Kitchen's $4.00 settled email refund and $6.00 authorization. **Fully refunded** authorizes $0.00. **Recent refunds** starts with four settled refunds on the customer's other orders and requires review under the default limit of three. **No prior refund** starts with the full paid balance. Each merchant and scenario has its own fictional dataset, and changing either recalculates the decision locally. Open **Decision evidence** to see the paid, settled and reserved amounts, the 30-day count and the active policy.

The server creates and seeds the ignored `apps/refund-demo/data/customer-history.sqlite3` on first launch. Use `--history-db /path/to/demo.sqlite3` for a separate sandbox database. Order facts, refund events, pending reservations and execution IDs survive a restart. Policy edits remain in the current tab. The tab remembers the selected scenario across reloads. **Reset** restores the seeded orders and clears their simulated activity and the tab's policy edits. It leaves unrelated orders and their records intact.

For a persistence walkthrough, choose **Partial refund**, then select **Customer history · simulated reservation** in **Enforcement playground** and click **Simulate refund reservation**. The $6.00 chat event is marked **Pending** and the available balance drops to $0.00. Restart the server using the same database and reload the tab to see the same event and balance. In the UI, reservations stay pending until **Reset**. All events are fictional and no money moves.

Settlement, failure, and cancellation are storage-layer operations. `POST /api/reset` always restores all demo merchants, including when the request contains a merchant ID. Tests verify that unrelated orders and their records survive Reset.

SQLite reads the order's verified issue and refund events before policy evaluation. Each stored demo order has one verified issue. For a wrong item, the active percentage sets the maximum total refund for that issue, rounded half up from the net item price. Settled refunds and pending reservations for the same merchant, scenario, and order consume that entitlement and the net-paid balance. For example, a $10 order at 60% has a $6 entitlement. After $4 settles, it can receive up to $2 more. Failed and canceled reservations release their holds. The 30-day review rule counts settled events across the customer's orders within the merchant and scenario.

Applying a policy version recalculates the ceiling for new execution IDs against all applicable settled and pending amounts, including those recorded under earlier versions. Increasing 60% to 80% after $6 was paid or reserved leaves up to $2 more. Lowering it to 50% authorizes $0 more and leaves the original payment or reservation intact. Identical execution IDs replay their original decisions, and reusing an ID with a different policy conflicts. Review rules still apply before the amount is calculated. The history card displays the remaining entitlement and the evidence disclosure includes the remaining net-paid balance.

The reservation path uses a single SQLite write transaction for the idempotency lookup, policy evaluation, and reservation. Identical merchant-scoped execution IDs replay their original result, and changed inputs return a conflict. A demo generation invalidates requests from before Reset. The other SDK playground options are repeatable what-if comparisons. Wording examples, policy previews, and live recommendations only evaluate decisions.

The independent harness covers restart, merchant isolation, concurrent requests, and duplicate execution. [Customer history QA coverage and commands](../../benchmarks/customer-history/README.md)

## Investor screen-share (90 seconds)

Open [the presentation view](http://127.0.0.1:8000/?presentation=1). It opens the same application with Shadow Mode, integration, and enforcement details collapsed; **Show technical details** reveals them without leaving the page. For an offline rehearsal, launch with `GROQ_API_KEY= python3 apps/refund-demo/run.py`.

- **0–20s:** Show the verified $10 wrong-item order and three clearly labeled example offers ($4, $5, $10). All authorize $10 under the merchant's v1 policy.
- **20–60s:** Let the investor choose any whole refund percentage, e.g. 73. Edit policy, show the preview, and apply. All three authorize $7.30 under v2 while the original offers remain unchanged. No model call, code edit, or restart.
- **60–80s:** Open **Evidence**. The independently evaluated rows share one decision identity. Verified facts retain the same content identity while the approved policy and resulting decision change. The JSON receipt is copyable.
- **80–90s:** If asked about exceptions, set the review threshold below $10 to show the review hold, then reset. No actual money moves.

After applying an edit, **Evidence** also displays a before/after comparison of the two evaluated versions. **Copy policy change** returns both scoped receipts, each unchanged example offer, each prior and current outcome, the number of financial outcomes that changed, and a SHA-256 identity for the complete comparison. A threshold edit that does not alter the decision is reported as zero changed outcomes; a review hold is never counted as a $0 payment. The offline presentation deliberately hides unavailable live buttons and makes the fixture complaint read-only, so the demonstration is fully functional rather than a screen full of disabled controls.

A copied local JSON receipt can be verified independently using the importable Python functions `rewind.evidence.verify_policy_evidence(receipt)` or `rewind.evidence.verify_policy_transition(receipt)`. They re-evaluate the stated facts and both policies, not merely recompute the submitted digest. A rehashed but incorrect monetary decision fails replay. This is reproducibility evidence, not external authentication or proof of actual merchant ground truth.

New evidence uses the v2 receipt schema for cumulative percentage entitlement. Previously exported v1 receipts still replay under the rules in effect when they were issued.

In technical details, **Shadow mode** shows money mismatches separately from review mismatches. **Copy simulated report** exports the selected merchant, active policy identity, synthetic cases and computed aggregate totals. Nothing is paid, and review cases are not assigned fictitious dollar losses.

The demo bounds editable monetary inputs to $90,071,992,547,409.91, the largest whole number of cents representable exactly as a JavaScript JSON integer. The UI formats cents by integer quotient/remainder rather than floating-point dollars, so copyable receipts and displayed policy thresholds preserve the exact cent. This is a sandbox interoperability bound, not a merchant policy.

The fixed examples demonstrate the deterministic financial rule, not observed model accuracy or production leakage. The receipt's SHA-256 identities bind the sandbox facts, merchant policy and outcome; they are not signatures or claims of production-grade audit integrity. A live classification can conservatively require review, but it cannot set the authorized amount. Keep optional live inference for questions rather than making the rehearsed flow depend on it.

## Enable live AI

Create the local configuration from the template:

```sh
cp -n apps/refund-demo/.env.example apps/refund-demo/.env
```

Open `apps/refund-demo/.env` and set `GROQ_API_KEY` to your Groq API key. `REWIND_MODEL` defaults to `openai/gpt-oss-20b`. An override must be available to your Groq project and support strict Structured Outputs through the Responses API. The credential file is Git-ignored. [Groq GPT-OSS 20B](https://console.groq.com/docs/model/openai/gpt-oss-20b) · [Groq Structured Outputs](https://console.groq.com/docs/structured-outputs)

Launch from the repository root. The server reads the local `.env` automatically:

```sh
python3 apps/refund-demo/run.py
```

Exported variables take precedence over `.env`. An explicitly empty `GROQ_API_KEY` leaves live checking disabled. When a key is configured, **Live AI** appears beside **Check live** and **Test consistency** is enabled. Each live check sends one request to Groq (with one bounded retry on transient failures or invalid structured responses) containing the complaint, sandbox order, verification status and active policy. Live checks require network access. Provider failures leave the wording tests, Shadow Mode, and policy editor available.

## Demonstrate policy enforcement

1. Select between the three sandbox merchant profiles in the header (**Demo Kitchen**: 100%, $25 review threshold; **MealKit Co.**: 60%, $20 review threshold; **Retail Co.**: 80%, $50 review threshold). Their distinct verified wrong-item fixtures cost $10.00 (burrito), $18.00 (meal kit), and $35.00 (earphones), authorizing $10.00, $10.80, and $28.00 respectively under v1. The separate Shadow replay suite keeps its controlled fixture mix comparable across merchants.
2. Enter a complaint describing the verified incident, such as “Hey, I ordered a veggie burrito but received beef instead. Could I please get a refund?” Select **Check live** to see the recommendation and Rewind's decision. Or select **Test consistency** to run all three customer phrasings through Groq and verify Rewind authorizes the same policy-compliant amount across phrasings.
3. Open **Edit policy** and enter **60**. The example preview shows $6.00. Select **Apply & recheck**. The selected merchant's policy advances independently (v2), updating its example decisions, Shadow Mode metrics, Developer Integration snippet, and any authorization for that merchant's prior live or consistency recommendations while preserving recommendations across merchant switches. Prior model recommendations stay visible and labeled with the policy version used to generate them. The edit makes zero model calls.
4. Lower **Review items above** to **$8.00** to send the $10.00 item to review. A threshold of exactly **$10.00** allows the percentage rule to apply. Inspect any discrepancy row in **Shadow mode** or test simulated payout interception in **Enforcement playground**. Select **Reset** to restore Demo Kitchen, the original message, all merchants' v1 policies, and clean session state.

A request for $4.00 or $50.00 tied to the verified wrong item follows the same merchant rule. A demand for $50.00 that omits what went wrong goes to review. So do ambiguous requests, conflicting claims, and attempts to bypass policy. The live complaint must contain corroborating wording for this sandbox's wrong-item case. Less explicit wording can require review.

The order and the three example offers are fixtures. Editing the message clears its live result. Recommendations and policy edits last for the current tab session. Rewind authorizes decisions in the sandbox and performs no payments.

## Implementation

- `rewind/policy.py` owns the financial decision. The engine uses integer cents, trusted order facts, and the approved merchant policy.
- `rewind/history.py` owns the SQLite schema, demo seed, merchant-scoped snapshots, and durable simulated reservations through the SDK adapter.
- `rewind/agent.py` calls Groq's `POST https://api.groq.com/openai/v1/responses` with strict JSON Schema, low reasoning effort for GPT-OSS, a 15-second socket timeout, and one bounded retry on transient errors or invalid structured responses. It validates the completed recommendation before evaluation. [Groq Responses API](https://console.groq.com/docs/responses-api)
- `rewind/live.py` checks the model's quoted evidence against the complaint and applies additional review restrictions. A signed, process-local receipt carries the recommendation and those restrictions across policy edits. A server restart invalidates prior receipts.
- `rewind/shadow.py` and `data/shadow_fixtures.json` run read-only Shadow Mode over local synthetic fixtures using `rewind/policy.py` to compute policy mismatches, overpayments, and underpayments.
- `rewind/sdk_adapter.py` exposes `RewindClient`, `ExecutionStore`, and `ExecutionResult`, a minimal local Python adapter wrapping `rewind/policy.py` with idempotent execution IDs and a simulated payout callback (not a production payment integration) for the Developer integration and Enforcement playground sections.
- `run.py` binds to loopback and serves an explicit set of static files. `GET /api/demo` returns the starting fixture state, Shadow Mode evaluation, integration example, and live availability. `POST /api/live` obtains and evaluates a recommendation. `POST /api/consistency` evaluates multiple customer phrasings via Groq, and `POST /api/consistency/recheck` re-evaluates signed consistency receipts locally. `POST /api/policy` evaluates a policy against the selected `history_scenario`, including Shadow Mode, the integration example, and prior live results when supplied. `POST /api/enforce` runs the simulated SDK comparison. Supplying `history_scenario`, `history_generation`, and `execution_id` opts into a durable reservation on the verified order. `POST /api/reset` restores the seeded demo dataset.
- `static/` contains the vanilla frontend and the four copied Rewind SVG assets.

## Checks

```sh
sh apps/refund-demo/check.sh
```

This runs JavaScript syntax checks, Python unit and loopback HTTP tests, and Chrome end-to-end tests for offline and mocked-live flows. The tests use a mocked Groq transport and do not need a key. For a genuine inference check, start the demo with a configured key and use the burrito complaint above. Browser checks require Node 22+ and Chrome or Chromium. Set `CHROME_BIN` if the executable is installed elsewhere. `PYTHON` and `NODE` can select interpreters. The browser harness starts temporary loopback servers on free ports. Set `REWIND_DEMO_URL=http://127.0.0.1:8000` to run the offline checks against an already running demo with live checking disabled. Set `REWIND_SCREENSHOTS` to save captures.


## Investor review improvements

The three merchant profiles now use distinct trusted orders and corresponding messages. The
policy editor accepts 0–100% and exposes the resolved versioned YAML. The engine also evaluates
verified late delivery (credit only, capped), missing-item allocated tax/eligible fees when
merchant fault is verified, damaged goods with verified photos, refund velocity, and remaining
net-paid caps. Zero-dollar decisions and store credits never invoke the cash callback.
The scenario selector in Enforcement calls the same SDK boundary on each trusted fixture;
the structured response shows the outcome, instrument, reason, execution identity and content hash.
Shadow mode compares two versions on the same fixtures, shows raw synthetic tool proposals and
trace hashes, and projects the fixture mix at selectable hypothetical monthly volumes.
These are not observed production rates or real funds. The three fixed examples, policy preview,
shadow evaluation and SDK use the local Python server and do not depend on a model provider.

Run the standalone policy regression gate (also suitable for a CI job):

```sh
python3 apps/refund-demo/policy_gate.py
```

Launch on another free port if needed: `python3 apps/refund-demo/run.py --port 8001`.
Check `http://127.0.0.1:8000/api/health` before the presentation. Keep the terminal/server
running; reload the page if the server was restarted. A provider key only enables the optional
live controls; test a genuine request before the meeting. With no key or internet access,
use the fully working examples and SDK scenarios; live-only buttons are hidden rather than disabled.


### Interactive policy review

The Shadow table and merchant scenarios evaluate the same active policy; a
verified late delivery authorizes capped store credit, not cash. Inspect opens
immediately following the table. Select any scenario card to load that trusted
case and an illustrative $500 agent proposal into the SDK boundary. Monthly
volume projections round for display, retain exact cents in the exported report,
and explicitly use the replay mix, not observed production exposure. Reset
restores the original volume and policy. The prompt-injection example is a
synthetic complaint; edited text is never considered verified authorization.

**Run policy gate** evaluates seven bounded, independent expectations against the
active policy, including the exact review threshold, verification, credit-only
execution, the refund velocity limit, remaining net-paid balance and receipt
replay. It reports actual outcomes and an exit code, without a shell command,
network call or payment. The same active-policy gate runs from the CLI with
`python3 apps/refund-demo/policy_gate.py --active-policy policy.json`, where the
JSON contains `merchant_id`, `active` (the policy fields from /api/demo or the
policy response) and optionally `previous` (its immediately preceding policy).
Without arguments, the CLI runs the full regression suite as before.

Round-three presentation details: the fixed prompt-injection illustration explicitly labels its $500 example offer as simulated; the server evaluates it against verified facts and the active policy, without model or payment calls. Arbitrary edited claims are still unclassified until checked. Scenario cards run the local simulated SDK boundary directly. Shadow projections report direct overpayment amounts and cash-instead-of-credit case counts separately, and the policy gate lists changed replay outcomes.

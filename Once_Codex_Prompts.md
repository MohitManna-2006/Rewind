# Once | One sale. Two payouts.

A visual pitch demo for a founder meeting. The first prompt is a complete build request. Paste it into Codex in an empty project or a checkout of the demo. Run the other prompts in the same session to improve and verify the result. The existing Python example is optional. No accounts, payments or credentials are needed.

## Prompt 1 | Build the working demo

```text
You are the product engineer and designer. Build the working demo now. Inspect the repo and follow its local instructions. Preserve unrelated files and any existing working version. Make reasonable choices and implement, run and verify the result in this turn. A plan alone is insufficient.

Call the prototype Once. The investor demo is titled “One sale. Two payouts.” The buyer is an engineering lead at a marketplace that keeps a seller ledger. Our hypothesis is that a small team will pay to catch incorrect seller credits before a software change reaches customers. The viewer is a nontechnical investor. Make the problem understandable from the screen in 10 seconds. Make the full story take under 45 seconds with two primary clicks and pauses for the presenter.

Use a standalone HTML document with inline CSS, original SVG and ordinary JavaScript. Retain a repo’s existing framework if a rewrite would be disruptive, and still provide a self-contained offline build. The demo must run without a backend, API key, installation, live GitHub connection or internet request. No real money moves. Keep visible text in plain English. Do not put founder names, investor notes, fundraising targets or customer logos in the demo.

Build one centered stage with a simple top bar. Show a custom Once mark, a visible sandbox label, a test report, restart and fullscreen. Below, use a short headline, one sentence of context, an order amount selector and one clear visual path from a marketplace storefront through a payment service to a seller wallet. Use custom illustrated objects and precise connections. Show the order amount and seller balance in large numbers under their respective objects. Animate small payment tokens along the path and update the balance from the underlying test results. Provide one dominant next action at each stop.

1. Load directly into “One sale. One payout.” A $50 order has completed. Sending the same event again after success leaves the seller at $50. Show that the ordinary check passes. The first action is “Simulate crash”.
2. Start a fresh isolated run. Replay the same $50 event. The sample service credits the seller, crashes before recording completion and retries the same event. Show the first $50 arrive, briefly stop and highlight the crash, then animate the second $50 entering the same wallet. Keep the left amount at $50 throughout. Finish at “One sale. Two payouts.” Show $100 in the wallet, $50 of excess credit, and “Release blocked” as a simulated pre-release decision. Pause here until clicked. The second action is “Test the fix”.
3. Start a fresh run with the same event, amount and crash point. Save the payment record and credit together. Interrupt this operation so the incomplete change rolls back. Retry and show only one $50 credit. Stop at “Same crash. One payout.” Show before and after amounts, the check result and a way to view the report. Explicitly describe this as a sample fix the developer supplied. Once tests the fix. It does not automatically rewrite the customer's application.
4. Let the presenter replay a result, start over, change the amount to $250 or $1,000 and run the story again. Changing the amount must recompute everything. Keep the current amount on replay. Reset to the $50 opening scene on a full restart. Support Space to advance, R to restart and Escape to close overlays. Ignore shortcuts while using text or selection controls.

Build a real, deterministic in-browser experiment. Do not swap hard-coded screenshots or hard-code a dollar outcome. Keep the order ID constant across retry attempts. Use integer cents and a fresh isolated ledger and processed-order set for each test. Model three handlers. Credit-first commits a credit, then records completion. Marker-first records completion, then commits the credit. Atomic commits both together or neither. On delivery, skip the credit if the order is already marked complete. At a controlled failure point interrupt the original attempt, discard incomplete work and retry from only the committed state. Derive the visible amounts, balance difference, pass/fail and ordered replay history from the recorded observations. If using IndexedDB, abort the actual transaction at the controlled checkpoint and provide an equivalent in-memory fallback.

Run five cases for each handler. Use one successful delivery, redelivery after success, interruption before any write, interruption between writes, and interruption after committing before replying. A passing case requires one credit, the exact expected balance and a completion record. For a $50 order all cases should pass except two intentionally failing cases between writes. Credit-first yields $100, marker-first yields $0 and atomic yields $50. Keep all three in a secondary “Test report” view. If retry_demo.py is present, leave it intact, run python3 retry_demo.py --json, and use those results as a cross-check. The browser demo must work without that script.

Keep this a simulator. The release decision is an illustration. Do not claim to have blocked an actual GitHub change or recovered real revenue. Minimize visible jargon and keep the primary story free of code, logs, engineering configuration and sales claims. Verify it runs, provide the launch path and state exactly what is simulated.
```

## Prompt 2 | Make it look polished on a video call

```text
Work in the existing Once project. Preserve the tested payment engine. Give the visual presentation a focused design pass for screen sharing at 1280 × 720 and 1440 × 900. Open the actual app, review screenshots and implement fixes.

Use a light, very slightly cool backdrop, deep ink text, saturated violet for the main action, coral for a failed check and emerald for a verified result. Use a strong geometric heading, readable body type and tabular numbers. Use space to make the order amount and wallet the visual anchors. Keep everything needed to advance visible at laptop height, even when browser controls are present. Reflow for a phone. Skip marketing sections, excessive panels, explanatory footers, distracting decorative motion and unused navigation.

Draw a coherent original illustration of a small storefront, a payment service and a wallet. Give them matching perspective, highlights, grounded shadows and intentional proportions. Make the money visibly move between them. During the second attempt leave the original order untouched. Make it obvious the extra credit came from a retry. Swap the payment service’s state when it is interrupted. Let viewers read the failed balance for as long as they want. At the fix, keep a compact before/after comparison so the difference remains visible.

Animate each test in roughly 4 to 6 seconds. Allow a skip-to-result action and respect reduced motion. Keep buttons in the same place across scenes. Support keyboard operation, visible focus, text labels alongside status colors, and live announcements of final results. Handle repeat clicks, resets mid-animation and closing dialogs. Avoid overlapping animations or a stale callback writing into the next run. Recheck the opening, crash, fixed and report states in a browser. Return the working build, not a design proposal.
```

## Prompt 3 | Prove the demo actually works

```text
Act as a skeptical QA engineer. Exercise the existing Once app and fix defects. Keep the visual story intact. Save an automated regression test or runnable test script in the repo. Test the engine independently from the animation.

At $50, $250 and $1,000, verify 3 handlers × 5 scenarios × 3 amounts = 45 outcomes. For each amount, 13 of 15 checks must pass. The only two expected failures are credit-first and marker-first when interrupted between writes. Verify the actual after-crash record, the credit count and the final balance. The three between-write outcomes after retry must equal 2×, 0× and 1× the order. For the atomic case specifically, ensure neither partial change survives the interruption. If retry_demo.py exists, compare its JSON results with the browser engine at $50. Report any mismatch and fix the cause.

Run an end-to-end browser check. Start fresh, simulate a crash, test the fix, open the report and restart. Change the amount and repeat. Also test a double-click, a restart midway through the retry, rapid keyboard inputs, a hard refresh, report open/close, reduced motion and loss of network. Check that the wallet never retains credits from a previous run. Inspect the screen at 1280 × 720, 1440 × 900 and 390 × 844. The main call-to-action must remain visible on a laptop. Record actual results and disclose anything you could not verify. Do not pass off a screenshot, fixture, or successful build as an interaction test.
```

## Prompt 4 | Package a fail-safe copy and rehearse

```text
Freeze the working Once demo. Produce an offline single-file version named Once_Offline.html with all necessary scripts, styles, illustrations and fonts embedded or using system fallbacks. Preserve the normal web app. Verify the offline file opens directly in a browser, starts at $50, runs both actions and restarts with network disabled. Ensure there are no third-party requests, analytics, personal notes, credentials, private URLs or missing assets. If file-based storage is unavailable, use the tested in-memory implementation. Keep the investor demo private. Do not publish or send it externally.

Give me a 30-second spoken walkthrough tied to the exact buttons. Include a one-sentence answer to “What is working today?” and another to “What would you build next?” Keep it honest about the local ledger, synthetic event, controlled crash, sample fix and proposed GitHub integration. Give me a fallback in case fullscreen is unavailable. Stop adding features once the presentation and tests pass.
```

## Suggested narration

**Opening**   “A customer paid $50. Even if the order arrives twice, our normal test passes.”

**Simulate crash**   “Now the system crashes just after crediting the seller. It tries again. One sale just became $100 in seller credit. This is the change we want to catch before it ships.”

**Test the fix**   “The developer saves the credit and its receipt together. We run the same failure again. The seller gets exactly $50. The team can keep that test for every future change.”

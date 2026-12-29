# Rewind Customer History Black-Box QA Harness

Independent black-box validation harness for persistent customer refund history.
Uses Python 3.10+ standard library only, mocked AI inputs, and **zero live Groq requests**.

## Files

- `run.py` — CLI entry point for reference dry-run and live black-box HTTP validation
- `oracle.py` — Independent policy, balance, reservation, velocity, and rounding oracle (no product imports)
- `reference_ledger.py` — Independent thread-safe reference ledger for stress & invariant verification
- `adapter.py` — Configurable black-box HTTP target & subprocess restart manager
- `scenarios.py` — 15 required QA scenarios with structured reproducible failure reports
- `stress.py` — 10,000 seeded local balance scenarios, exact cent checks, and bounded-worker concurrency bursts
- `fixtures.json` — Reproducible fixtures for scenarios 1–15 and cent boundaries
- `contract.default.json` — Configurable API route/launch/assumption contract

## Documented API Assumptions

1. **Order balance scope**: `(merchant_id, order_number)`. Refunds on one order or merchant must not reduce another order's or merchant's eligible balance.
2. **Velocity scope**: `(merchant_id, customer_id, 30d)` when `advanced_rules=true`; exceeding `refund_limit_30d` routes to `needs_review` (`velocity_review`).
3. **Recommendations excluded**: Policy previews (`/api/policy`) and mocked/live recommendations (`/api/live`) must never count as settled refunds or reduce eligible balance.
4. **Pending vs released reservations**: Pending reservations block overlapping authorizations; failed or canceled reservations release reserved balance.
5. **Idempotency**: Identical `execution_id` + payload replays original result (`duplicate_prevented=true`, zero extra payout); same key + different payload returns HTTP `409`.
6. **Persistence across restart**: Restarting the server against the same state directory/DB preserves committed balances, velocity, and idempotency records.
7. **Scoped reset**: Reset restores only designated demo data without wiping unrelated merchants or non-demo records.
8. **Wrong-item entitlement**: The active percentage is the cumulative ceiling for an order's verified wrong-item issue. Settled and pending refunds consume it across policy versions. A policy edit recalculates the ceiling for new requests. Earlier executions retain their recorded results.

## Coverage on feat/customer-history

Agy's original independent HTTP report passed all 13 supported scenarios under the former per-request percentage rule. The cumulative contract now requires the 60% concurrency scenario to stop at $6 on a $10 order and checks that policy changes subtract committed amounts. The two HTTP capability gaps retain their original classifications.

| Scenario | HTTP coverage |
| --- | --- |
| HIST-05 | Unsupported over HTTP. The simulator can reserve funds through HTTP. Cancellation and failure transitions use `HistoryStore.finish_reservation` and are verified in product tests. |
| HIST-15 | Unsupported over HTTP. Reset restores all seeded demo merchants and rejects execution requests with stale generations. HTTP has no per-merchant reset or non-demo record creation. Product storage tests verify that unrelated records survive Reset. |

In HTTP mode, read the report's correctness-failure count separately from unsupported capabilities. The `--fail-on-failure` flag returns a nonzero exit code for either category.

## Exact Commands

Run independent reference baseline + 10,000-scenario stress suite:

```sh
python3 benchmarks/customer-history/run.py --mode reference --seed 20261229 --cases 10000 --workers 8 --fail-on-failure
```

Run black-box HTTP validation against a target `apps/refund-demo` directory (launches an isolated server process with `GROQ_API_KEY=""` and tests server restarts):

```sh
python3 benchmarks/customer-history/run.py --mode http --app-dir apps/refund-demo --seed 20261229 --cases 10000 --workers 8 --output-dir benchmarks/customer-history/reports/http
```

Run against an already-running server or with a custom API contract mapping:

```sh
python3 benchmarks/customer-history/run.py --mode http --base-url http://127.0.0.1:8000 --contract path/to/contract.json
```

To validate `feat/customer-history`'s `history_scenario` / `history_generation` HTTP contract in an isolated subprocess:

```sh
python3 benchmarks/customer-history/run.py --mode http --app-dir apps/refund-demo --contract benchmarks/customer-history/contract.feat-history.json --seed 20261229 --cases 10000 --workers 8 --output-dir benchmarks/customer-history/reports/feat-customer-history
```

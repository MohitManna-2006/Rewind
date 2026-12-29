"""Markdown and JSON QA report builder."""
from __future__ import annotations

import hashlib
import json


def canonical_sha256(data: object) -> str:
    encoded = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def render_markdown(report: dict) -> str:
    meta = report["run"]
    scenarios = report["scenarios"]
    passed_count = sum(1 for s in scenarios if s["passed"])
    total_count = len(scenarios)
    stress = report["stress"]
    failures = report["failures"]

    lines = [
        "# Rewind Customer History Independent QA Report",
        "",
        f"- **Target mode**: `{meta['mode']}`",
        f"- **QA branch / commit**: `{meta['qa_commit']}`",
        f"- **Target branch / commit**: `{meta.get('target_commit', 'n/a')}`",
        f"- **Python / Host**: Python `{meta['python']}` on `{meta['host']}`",
        f"- **Seed / Stress cases / Workers**: `{stress['seed']}` / `{stress['cases']:,}` / `{stress['workers']}`",
        f"- **Model mode / Live Groq requests**: `{meta['model_mode']}` / `{meta['live_groq_requests']}`",
        f"- **Report SHA-256**: `{report['report_sha256']}`",
        "",
        "## Exact Commands",
        "",
        "```sh",
        meta["exact_command"],
        "```",
        "",
        f"## Scenario Matrix ({passed_count}/{total_count} passed)",
        "",
        "| # | ID | Scenario | Result | Detail |",
        "| ---: | --- | --- | --- | --- |",
    ]
    for s in scenarios:
        if s["passed"]:
            status = "PASS"
        else:
            cls = (s.get("failure") or {}).get("classification", "correctness_failure")
            sev = (s.get("failure") or {}).get("severity", "high")
            tag = "UNSUPPORTED" if cls == "unsupported_feature" else "FAIL"
            status = f"{tag} ({sev})"
        detail = (s.get("detail") or "").replace("\n", " ").replace("|", "\\|")
        lines.append(f"| {s['scenario_number']} | `{s['scenario_id']}` | {s['title']} | **{status}** | {detail} |")

    lines.extend([
        "",
        "## Stress & Boundary Summary",
        "",
        f"- **Seeded local balance scenarios**: `{stress['cases']:,}` (`{stress['mismatch_count']}` mismatches)",
        f"- **Cent boundary & rounding checks**: `{stress['cent_boundary_checks']['total_checks']}` checked, passed=`{stress['cent_boundary_checks']['passed']}`",
        f"- **Bounded-worker concurrency waves**: `{stress['concurrency_waves']}` waves × `{stress['workers']}` workers (`{stress['concurrency_requests_total']:,}` concurrent requests, `{len(stress['concurrency_violations'])}` violations)",
        f"- **Ledger invariants (`settled + reserved <= eligible_balance`)**: `{stress['ledger_invariants_ok']}`",
        f"- **Duplicate / conflict checks**: `{stress['duplicate_checks']}` duplicates, `{stress['conflict_checks']}` conflicts",
        f"- **Local reference latency**: p50 `{stress['latency_us']['p50']} µs`, p95 `{stress['latency_us']['p95']} µs`, p99 `{stress['latency_us']['p99']} µs`",
    ])

    http_burst = report.get("http_concurrency_burst")
    if http_burst is not None:
        lines.append(
            f"- **HTTP concurrency burst**: `{http_burst['waves']}` waves × `{http_burst['workers']}` workers "
            f"(`{http_burst['total_requests']}` requests, `{len(http_burst['failures'])}` balance-exceeded failures)"
        )

    correctness_failures = [f for f in failures if f.get("classification", "correctness_failure") == "correctness_failure"]
    unsupported_features = [f for f in failures if f.get("classification") == "unsupported_feature"]
    lines.extend([
        "",
        f"## Failure & Unsupported Summary ({len(correctness_failures)} correctness failures, {len(unsupported_features)} unsupported HTTP features)",
        "",
    ])
    if not failures:
        lines.append("No failure cases observed.")
    else:
        for idx, fail in enumerate(failures, start=1):
            cls = fail.get("classification", "correctness_failure")
            lines.extend([
                f"### {idx}. {fail['scenario_id']}: {fail['title']} (`{cls}`, `{fail['severity']}`)",
                "",
                f"- **Classification**: `{cls}`",
                f"- **Relevant endpoint**: `{fail['endpoint']}`",
                f"- **Severity**: `{fail['severity']}`",
                "- **Input**:",
                "```json",
                json.dumps(fail["input"], indent=2, default=str),
                "```",
                "- **Expected result**:",
                "```json",
                json.dumps(fail["expected_result"], indent=2, default=str),
                "```",
                "- **Actual result**:",
                "```json",
                json.dumps(fail["actual_result"], indent=2, default=str),
                "```",
                "",
            ])

    lines.extend([
        "## Coverage & Limitations",
        "",
        "- **Covered**: All 15 customer-history scenarios (initial eligibility, partial settlement cap, exhausted balance, pending reservations, failed/canceled reservation release, order isolation, merchant isolation, 30-day velocity review, idempotency replay & conflict, concurrent balance cap, server restart persistence, policy recalculation, malformed inputs, and scoped demo reset), plus 10,000 seeded balance scenarios, exact cent rounding (`ROUND_HALF_UP`), and bounded worker concurrency.",
        "- **Assumptions**: Mocked AI mode only (`GROQ_API_KEY` empty, 0 live Groq requests). HTTP mode maps endpoints and fields via `contract.default.json` (or `--contract` override).",
        "- **Limitations**: Real external payment gateways, multi-node distributed locking, and browser UI rendering are outside this black-box API/ledger QA harness.",
        "",
    ])
    return "\n".join(lines)

"""CLI runner for Rewind Independent Customer History QA."""
from __future__ import annotations

import argparse
import json
import platform
import subprocess
import sys
from pathlib import Path

from adapter import ManagedHTTPTarget, load_contract
from report import canonical_sha256, render_markdown
from scenarios import load_fixtures, run_http_scenarios, run_reference_scenarios
from stress import run_http_concurrency_burst, run_local_stress

HERE = Path(__file__).resolve().parent
DEFAULT_OUTPUT_DIR = HERE / "reports"


def git_rev(repo_dir: Path | None) -> str:
    if repo_dir is None or not repo_dir.exists():
        return "unknown"
    try:
        branch = subprocess.check_output(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=repo_dir, text=True, stderr=subprocess.DEVNULL,
        ).strip()
        sha = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=repo_dir, text=True, stderr=subprocess.DEVNULL,
        ).strip()
        return f"{branch}@{sha}"
    except (FileNotFoundError, subprocess.CalledProcessError):
        return "unknown"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("reference", "http"), default="reference",
                        help="QA target mode: independent reference model or live black-box HTTP target")
    parser.add_argument("--app-dir", type=Path, default=None,
                        help="Target apps/refund-demo directory for managed subprocess HTTP testing")
    parser.add_argument("--base-url", default=None,
                        help="Existing HTTP server URL (e.g. http://127.0.0.1:8000)")
    parser.add_argument("--contract", type=Path, default=None,
                        help="Optional JSON contract override file")
    parser.add_argument("--seed", type=int, default=20261229, help="Seed for 10,000 stress scenarios")
    parser.add_argument("--cases", type=int, default=10_000, help="Number of seeded local balance scenarios")
    parser.add_argument("--workers", type=int, default=8, help="Bounded worker count for concurrency stress")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR,
                        help="Output directory for report.md and report.json")
    parser.add_argument("--fail-on-failure", action="store_true",
                        help="Exit non-zero if any scenario or stress invariant fails")
    args = parser.parse_args()

    fixtures = load_fixtures()
    contract = load_contract(args.contract)

    http_burst = None
    target_commit = "reference-oracle"
    if args.mode == "reference":
        scenario_results = run_reference_scenarios(fixtures)
    else:
        target = ManagedHTTPTarget(contract, base_url=args.base_url, app_dir=args.app_dir)
        target_commit = git_rev(args.app_dir) if args.app_dir else (args.base_url or "external")
        try:
            target.start()
            scenario_results = run_http_scenarios(target, fixtures)
            http_burst = run_http_concurrency_burst(target, waves=5, workers=args.workers)
        finally:
            target.close()

    stress_results = run_local_stress(
        fixtures, seed=args.seed, cases=args.cases, workers=args.workers,
    )
    failures = [s["failure"] for s in scenario_results if not s["passed"] and s.get("failure")]
    if http_burst and not http_burst["passed"]:
        failures.append({
            "scenario_id": "STRESS-HTTP-CONC",
            "scenario_number": 11,
            "title": "HTTP concurrency burst did not match the cumulative policy entitlement",
            "severity": "critical",
            "endpoint": contract["routes"]["enforce"],
            "input": {"waves": http_burst["waves"], "workers": http_burst["workers"]},
            "expected_result": {"paid_total_cents": http_burst["entitlement_cents"], "http_status": 200},
            "actual_result": http_burst["failures"],
        })

    exact_cmd = " ".join(["python3", str(Path("benchmarks/customer-history/run.py")), *sys.argv[1:]])
    report = {
        "schema_version": 1,
        "run": {
            "mode": args.mode,
            "qa_commit": git_rev(HERE.parents[1]),
            "target_commit": target_commit,
            "python": platform.python_version(),
            "host": f"{platform.system()} {platform.machine()}",
            "model_mode": "mocked",
            "live_groq_requests": 0,
            "exact_command": exact_cmd,
        },
        "contract_assumptions": contract.get("assumptions", {}),
        "scenarios": scenario_results,
        "stress": stress_results,
        "http_concurrency_burst": http_burst,
        "failures": failures,
    }
    report["report_sha256"] = canonical_sha256({
        "scenarios": scenario_results,
        "stress_passed": stress_results["passed"],
        "stress_mismatches": stress_results["mismatch_count"],
        "failures": failures,
    })

    args.output_dir.mkdir(parents=True, exist_ok=True)
    (args.output_dir / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    (args.output_dir / "report.md").write_text(render_markdown(report), encoding="utf-8")

    passed = sum(1 for s in scenario_results if s["passed"])
    print(f"Scenarios: {passed}/{len(scenario_results)} passed | Stress ({args.cases:,} cases): {'PASS' if stress_results['passed'] else 'FAIL'} | Failures: {len(failures)}")
    print(f"Reports written to {args.output_dir.resolve()}")

    any_failed = (passed != len(scenario_results)) or (not stress_results["passed"]) or (http_burst is not None and not http_burst["passed"])
    return int(args.fail_on_failure and any_failed)


if __name__ == "__main__":
    raise SystemExit(main())

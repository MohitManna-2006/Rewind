"""Evaluate Rewind's local policy engine against an independent synthetic corpus."""
import argparse
import json
import platform
import subprocess
from dataclasses import asdict
from pathlib import Path

from cases import load_fixtures, random_case
from engine import DEMO, ROOT, probe
from oracle import Action, expected_action, mock_action
from report import as_action, by_field, collect_examples, digest, render_markdown, summarize

DEFAULT_SEED = 4821
DEFAULT_CASES = 12_000
OUTPUT_DIR = Path(__file__).resolve().parent / "reports"


def git_commit():
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, stderr=subprocess.DEVNULL,
        ).strip()
    except (FileNotFoundError, subprocess.CalledProcessError):
        return "unknown"


def fixture_corpus():
    fixtures = []
    for case, label in load_fixtures():
        expected = Action(*label)
        if expected_action(case) != expected:
            raise ValueError(f"Independent oracle disagrees with hand-labeled fixture {case.case_id}")
        fixtures.append((case, expected, "fixture"))
    return fixtures


def evaluate(case, expected, suite):
    try:
        observed, elapsed = probe(case, expected)
    except Exception as exc:
        raise RuntimeError(f"Evaluation failed on {case.case_id}") from exc
    expectation = asdict(expected)
    failures = [
        label for label, failed in (
            ("decision", as_action(observed["decision"]) != expectation),
            ("version", not observed["authorization_version_matches"]),
            ("identical_replay", not observed["exact_replay"]),
            ("proposal_amount_variant", observed["amount_invariant"] is False),
            ("simulated_execution", not observed["execution_conforms"]),
            ("out_of_policy_cash", observed["cash_outside_policy"]),
            ("duplicate_handling", observed["duplicate_handled"] is False),
        ) if failed
    ]
    return {
        "case": asdict(case), "suite": suite, "expected": expectation,
        "mock_action": asdict(mock_action(case)), "observed": observed,
        "failures": failures, "latency_ns": elapsed,
    }


def build_report(rows, seed, fixture_count, randomized_count):
    return {
        "schema_version": 1,
        "run": {
            "baseline_commit": git_commit(),
            "target_source_sha256": digest(
                [path.name, path.read_text(encoding="utf-8")]
                for path in (DEMO / "rewind" / name for name in (
                    "models.py", "policy.py", "sdk_adapter.py", "agent.py", "live.py",
                ))
            ),
            "seed": seed,
            "fixture_cases": fixture_count,
            "randomized_cases": randomized_count,
            "python": platform.python_version(),
            "host": f"{platform.system()} {platform.machine()}",
            "model_mode": "mocked",
            "live_requests": 0,
            "corpus_sha256": digest([r["suite"], r["case"], r["expected"]] for r in rows),
            "outcome_sha256": digest({k: v for k, v in row.items() if k != "latency_ns"} for row in rows),
        },
        "overall": summarize(rows, include_latency=True),
        "by_suite": by_field(rows, lambda r: r["suite"]),
        "by_group": by_field(rows, lambda r: r["case"]["group"]),
        "by_claim_pattern": by_field(rows, lambda r: (r["case"]["claim"] or {}).get("label")),
        "by_duplicate_request": by_field(rows, lambda r: r["case"]["retry"] if r["case"]["retry"] != "none" else None),
        "mismatch_examples": collect_examples(rows),
    }


def replay(args, parser, fixtures):
    for case, expected, suite in fixtures:
        if case.case_id == args.case:
            return evaluate(case, expected, suite)

    prefix, _, suffix = args.case.partition("-")
    if prefix == "random" and suffix.isascii() and suffix.isdecimal():
        index = int(suffix)
        if index < args.cases:
            case = random_case(args.seed, index)
            return evaluate(case, expected_action(case), "randomized")
    parser.error(f"Unknown case {args.case!r} for a corpus with {args.cases} randomized cases")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="randomized corpus seed (default: %(default)s)")
    parser.add_argument("--cases", type=int, default=DEFAULT_CASES,
                        help="number of randomized cases (default: %(default)s)")
    parser.add_argument("--case", help="replay one fixture or random case, printing its full trace")
    parser.add_argument("--output-dir", type=Path, default=OUTPUT_DIR, help="directory for report.md and report.json")
    parser.add_argument("--fail-on-mismatch", action="store_true", help="exit 1 if any measured case fails")
    args = parser.parse_args()
    if args.cases < 1:
        parser.error("--cases must be a positive integer")

    fixtures = fixture_corpus()
    if args.case is not None:
        row = replay(args, parser, fixtures)
        print(json.dumps(row, indent=2))
        return int(args.fail_on_mismatch and bool(row["failures"]))

    for case, expected, _ in fixtures:
        probe(case, expected, warmup=True)
    for index in range(min(128, args.cases)):
        case = random_case(args.seed, index)
        probe(case, expected_action(case), warmup=True)

    rows = [evaluate(*entry) for entry in fixtures]
    for index in range(args.cases):
        case = random_case(args.seed, index)
        rows.append(evaluate(case, expected_action(case), "randomized"))

    report = build_report(rows, args.seed, len(fixtures), args.cases)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    (args.output_dir / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    (args.output_dir / "report.md").write_text(render_markdown(report), encoding="utf-8")
    mismatches = report["overall"]["checks"]["cases_with_mismatch"]
    print(f"Evaluated {len(rows):,} cases with {mismatches:,} mismatches.")
    print(f"Wrote report.md and report.json to {args.output_dir.resolve()}")
    return int(args.fail_on_mismatch and mismatches > 0)


if __name__ == "__main__":
    raise SystemExit(main())

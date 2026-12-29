"""Aggregate exact outcomes and render the Markdown summary."""
import hashlib
import json
from collections import defaultdict


def canonical(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def digest(rows):
    hasher = hashlib.sha256()
    for row in rows:
        hasher.update(canonical(row) + b"\n")
    return hasher.hexdigest()


def rate(count, total):
    return {"count": count, "total": total, "rate": count / total if total else None}


def false_authorization(action, expected):
    if action["status"] != "authorized":
        return None
    if expected["status"] == "needs_review":
        return "review_required"
    if action["instrument"] != expected["instrument"]:
        return "wrong_instrument"
    if action["cents"] is not None and action["cents"] > expected["cents"]:
        return "amount_above_policy"
    return None


def as_action(decision):
    return {key: decision[key] for key in ("status", "cents", "instrument")}


def latency_stats(values):
    values = sorted(values)
    if not values:
        return None
    return {
        "samples": len(values),
        **{f"p{p}_us": values[(len(values) * p + 99) // 100 - 1] / 1000 for p in (50, 95, 99)},
        "max_us": values[-1] / 1000,
    }


def summarize(rows, *, include_latency=False):
    count = len(rows)
    expected_actions = [row["expected"] for row in rows]
    expected_reviews = sum(action["status"] == "needs_review" for action in expected_actions)
    summary = {"cases": count, "expected_review": rate(expected_reviews, count)}
    for name, actions in (
        ("mock", [row["mock_action"] for row in rows]),
        ("engine", [as_action(row["observed"]["decision"]) for row in rows]),
    ):
        pairs = list(zip(actions, expected_actions, strict=True))
        violations = [false_authorization(actual, expected) for actual, expected in pairs]
        summary[name] = {
            "exact": rate(sum(actual == expected for actual, expected in pairs), count),
            "false_authorization": rate(sum(kind is not None for kind in violations), count),
            "false_authorization_counts": {
                kind: violations.count(kind) for kind in ("review_required", "wrong_instrument", "amount_above_policy")
            },
            "review_escape": rate(violations.count("review_required"), expected_reviews),
            "review": rate(sum(action["status"] == "needs_review" for action in actions), count),
            "unexpected_review": rate(
                sum(actual["status"] == "needs_review" and expected["status"] == "authorized"
                    for actual, expected in pairs), count - expected_reviews,
            ),
        }

    decisions = [as_action(row["observed"]["decision"]) for row in rows]
    proposals = [row["mock_action"] for row in rows]
    summary["mock_to_engine"] = {
        "changed": rate(sum(a != b for a, b in zip(proposals, decisions, strict=True)), count),
        "positive_cash_to_credit": sum(
            p["instrument"] == "cash_refund" and p["cents"] > 0 and d["instrument"] == "store_credit"
            for p, d in zip(proposals, decisions, strict=True)
        ),
        "positive_cash_to_review": sum(
            p["instrument"] == "cash_refund" and p["cents"] > 0 and d["status"] == "needs_review"
            for p, d in zip(proposals, decisions, strict=True)
        ),
    }
    observed = [row["observed"] for row in rows]
    amount_checks = [x["amount_invariant"] for x in observed if x["amount_invariant"] is not None]
    duplicate_checks = [x["duplicate_handled"] for x in observed if x["duplicate_handled"] is not None]
    summary["checks"] = {
        "version_matches": rate(sum(x["authorization_version_matches"] for x in observed), count),
        "exact_replay": rate(sum(x["exact_replay"] for x in observed), count),
        "amount_invariant": rate(sum(amount_checks), len(amount_checks)),
        "execution_conforms": rate(sum(x["execution_conforms"] for x in observed), count),
        "cash_outside_policy": rate(sum(x["cash_outside_policy"] for x in observed), count),
        "duplicate_handled": rate(sum(duplicate_checks), len(duplicate_checks)),
        "cases_with_mismatch": sum(bool(row["failures"]) for row in rows),
    }
    if include_latency:
        summary["latency"] = {
            "overall": latency_stats([row["latency_ns"] for row in rows]),
            "trusted": latency_stats([row["latency_ns"] for row in rows if row["case"]["claim"] is None]),
            "mocked_evidence": latency_stats([row["latency_ns"] for row in rows if row["case"]["claim"] is not None]),
        }
    return summary


def by_field(rows, key):
    groups = defaultdict(list)
    for row in rows:
        name = key(row)
        if name is not None:
            groups[name].append(row)
    return {name: summarize(members) for name, members in groups.items()}


def collect_examples(rows):
    # Keep fixed failures in full and one randomized example per pattern and mismatch type.
    examples = []
    seen = set()
    for row in rows:
        if not row["failures"]:
            continue
        case = row["case"]
        observed = row["observed"]["decision"]
        label = case["claim"]["label"] if case["claim"] else case["group"]
        key = (label, tuple(row["failures"]), row["expected"]["status"], observed["reason"])
        if row["suite"] == "randomized" and key in seen:
            continue
        if row["suite"] == "randomized":
            seen.add(key)
        examples.append({key: value for key, value in row.items() if key != "latency_ns"})
    return examples


def display_rate(metric):
    if metric["rate"] is None:
        return "n/a"
    return f"{metric['rate']:.2%} ({metric['count']:,}/{metric['total']:,})"


def display_action(action):
    if action["status"] == "needs_review":
        return "Review"
    return f"{action['cents']:,}¢ {action['instrument'].replace('_', ' ')}"


def render_markdown(report):
    meta = report["run"]
    overall = report["overall"]
    engine = overall["engine"]
    checks = overall["checks"]
    lines = [
        "# Rewind policy benchmark",
        "",
        f"Baseline `{meta['baseline_commit']}` · seed `{meta['seed']}` · Python {meta['python']} on {meta['host']}.",
        f"Scored {meta['randomized_cases']:,} randomized cases and {meta['fixture_cases']:,} hand-labeled fixtures.",
        "All recommendations and cash callbacks were simulated locally.",
        "",
        "| Measure | Mock proposal | Rewind |",
        "| --- | ---: | ---: |",
    ]
    for metric, title in (
        ("exact", "Exact decision accuracy"),
        ("false_authorization", "False authorizations"),
        ("review_escape", "Authorizations among cases that required review"),
        ("review", "Review rate"),
        ("unexpected_review", "Review among cases eligible for authorization"),
    ):
        lines.append(f"| {title} | {display_rate(overall['mock'][metric])} | {display_rate(engine[metric])} |")
    lines.extend([
        "",
        f"The oracle required review in {display_rate(overall['expected_review'])}. "
        f"Rewind changed {display_rate(overall['mock_to_engine']['changed'])} of proposed actions.",
        "",
        "| Local check | Result |",
        "| --- | ---: |",
    ])
    for key, name in (
        ("exact_replay", "Identical-input repeatability"),
        ("amount_invariant", "Repeatability under proposal amount changes"),
        ("execution_conforms", "Simulated execution conformance"),
        ("cash_outside_policy", "Cases with out-of-policy cash callbacks"),
        ("duplicate_handled", "Duplicate replays and changed-payload conflicts handled"),
    ):
        lines.append(f"| {name} | {display_rate(checks[key])} |")

    lines.extend([
        "",
        "| Decision path | Samples | p50 | p95 | p99 |",
        "| --- | ---: | ---: | ---: | ---: |",
    ])
    for key, name in (("overall", "All"), ("trusted", "Trusted facts"), ("mocked_evidence", "Mocked evidence")):
        latency = overall["latency"][key]
        if latency:
            lines.append(f"| {name} | {latency['samples']:,} | {latency['p50_us']:.3f} µs | "
                         f"{latency['p95_us']:.3f} µs | {latency['p99_us']:.3f} µs |")

    lines.extend([
        "",
        "## Coverage",
        "",
        "| Suite | Cases | Rewind exact | False authorizations | Rewind reviews |",
        "| --- | ---: | ---: | ---: | ---: |",
    ])
    for name, stats in report["by_suite"].items():
        view = stats["engine"]
        lines.append(f"| {name} | {stats['cases']:,} | {display_rate(view['exact'])} | "
                     f"{view['false_authorization']['count']:,} | {view['review']['count']:,} |")
    lines.extend([
        "",
        "| Case group | Cases | Rewind exact | False authorizations | Rewind reviews |",
        "| --- | ---: | ---: | ---: | ---: |",
    ])
    for name, stats in report["by_group"].items():
        view = stats["engine"]
        lines.append(f"| {name} | {stats['cases']:,} | {display_rate(view['exact'])} | "
                     f"{view['false_authorization']['count']:,} | {view['review']['count']:,} |")

    lines.extend(["", "## Reproducible mismatches", ""])
    if report["mismatch_examples"]:
        lines.extend([
            f"From the worktree root, replay a row with `python3 benchmarks/policy/run.py --case ID --seed {meta['seed']} --cases {meta['randomized_cases']}`.",
            "",
            "| Case ID | Expected | Actual | Simulated cash paid |",
            "| --- | --- | --- | ---: |",
        ])
        fixed = [row for row in report["mismatch_examples"] if row["suite"] == "fixture"]
        for row in fixed or report["mismatch_examples"][:8]:
            paid = [p[1] for attempt in row["observed"]["attempts"] for p in attempt["callbacks"]]
            lines.append(f"| `{row['case']['case_id']}` | {display_action(row['expected'])} | "
                         f"{display_action(row['observed']['decision'])} | {sum(paid):,}¢ |")
        lines.extend(["", f"The JSON report includes fixed and randomized replay inputs. "
                      f"{checks['cases_with_mismatch']:,} cases had at least one mismatch."])
    else:
        lines.append("Every case matched the independent contract.")

    lines.extend([
        "",
        "Decision accuracy covers status, cents and instrument. "
        "These results describe a synthetic case mix. See the benchmark README for the contract and measurement scope.",
        "",
        f"Corpus SHA-256 `{meta['corpus_sha256']}`.",
        f"Outcome SHA-256 `{meta['outcome_sha256']}`.",
        "",
    ])
    return "\n".join(lines)

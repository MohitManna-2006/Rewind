"""Run deterministic policy regression tests as a local deployment gate."""
import unittest
import argparse
import json
from pathlib import Path

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--active-policy", type=Path, help="JSON object containing merchant_id, active and optional previous policy")
    args = parser.parse_args()
    if args.active_policy is not None:
        from run import resolve_merchant, parse_active, merchant_shadow_cases
        from rewind.gate import run_policy_gate
        data = json.loads(args.active_policy.read_text(encoding="utf-8"))
        merchant = resolve_merchant(data)
        active = parse_active(data["active"], merchant)
        previous = parse_active(data["previous"], merchant) if "previous" in data else active
        result = run_policy_gate(active, previous, merchant_shadow_cases(merchant), merchant["id"])
        print(json.dumps(result, indent=2))
        raise SystemExit(result["exit_code"])
    suite = unittest.defaultTestLoader.discover(str(Path(__file__).resolve().parent / "tests"))
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    raise SystemExit(not result.wasSuccessful())

#!/usr/bin/env python3
"""Fast deterministic stand-in for run_one.py, used by matrix tests."""

import argparse
import fnmatch
import json
import os
from pathlib import Path
import time

from bounds import d_cs, d_p2p


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("cs", "p2p"), required=True)
    parser.add_argument("--n", type=int, required=True)
    parser.add_argument("--run", type=int, required=True)
    parser.add_argument("--timeout", type=float)
    parser.add_argument("--keep-out", action="store_true")
    parser.add_argument("--shaper", choices=("tbf", "htb"), default="tbf")
    parser.add_argument("--no-cap-check", action="store_true")
    parser.add_argument("--results-dir", default="results")
    return parser.parse_args(argv)


def selected_outcome(mode, n, run, attempt):
    raw = os.environ.get("FAKE_PLAN", "{}")
    try:
        plan = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"FAKE_PLAN must be a JSON object: {exc}") from exc
    if not isinstance(plan, dict):
        raise ValueError("FAKE_PLAN must be a JSON object")
    key = f"{mode}_N{n}_run{run}:{attempt}"
    for pattern, outcome in plan.items():
        if fnmatch.fnmatchcase(key, pattern):
            if outcome not in {"timeout", "hash_mismatch", "caps", "below_bound"}:
                raise ValueError(f"unsupported FAKE_PLAN outcome: {outcome}")
            return outcome
    return "valid"


def main(argv=None):
    args = parse_args(argv)
    time.sleep(1 if os.environ.get("FAKE_SLOW") == "1" else 0.2)
    results = Path(args.results_dir).expanduser().resolve()
    name = f"{args.mode}_N{args.n}_run{args.run}"
    run_dir = results / name
    run_dir.mkdir(parents=True, exist_ok=True)
    b = d_cs(args.n) if args.mode == "cs" else d_p2p(args.n)
    attempt = int(os.environ.get("BT_MATRIX_ATTEMPT", "1"))
    outcome = selected_outcome(args.mode, args.n, args.run, attempt)

    is_valid = outcome in ("valid", "below_bound")
    d_value = b * (0.5 if outcome == "below_bound" else 1.2) if is_valid else None
    reason = "ok" if is_valid else outcome
    meta = {
        "mode": args.mode,
        "n": args.n,
        "run": args.run,
        "valid": is_valid,
        "reason": reason,
        "D": float(d_value) if d_value is not None else None,
        "bound_s": b,
        "ratio": d_value / b if d_value is not None else None,
        "launch_spread_s": 0.1,
        "cpu_busy_pct": 10.0,
        "fingerprint": os.environ.get("BT_MATRIX_FINGERPRINT"),
        "git_commit": os.environ.get("BT_MATRIX_COMMIT"),
        "dirty": os.environ.get("BT_MATRIX_DIRTY") == "1",
    }
    (run_dir / "meta.json").write_text(
        json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return 0 if is_valid else 1


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Plan, execute, resume, and summarize the BitTorrent benchmark matrix."""

import argparse
from datetime import datetime, timezone
import fnmatch
import hashlib
import itertools
import json
import math
import os
from pathlib import Path
import random
import shutil
import signal
import statistics
import subprocess
import sys
import time

from bounds import d_cs, d_p2p


ROOT = Path(__file__).resolve().parent.parent
FINGERPRINT_FILES = (
    "bin/client",
    "bin/tracker",
    "harness/topo.py",
    "harness/run_one.py",
    "harness/verify_caps.py",
    "harness/bounds.py",
)
CHECKED_PATHS = (
    "cmd/",
    "internal/",
    "go.mod",
    "go.sum",
    "harness/topo.py",
    "harness/run_one.py",
    "harness/run_matrix.py",
    "harness/verify_caps.py",
    "harness/bounds.py",
)
ACTIVE_PROCESS = None
INTERRUPTED = False


class MatrixError(Exception):
    """A clear preflight or saved-plan error, reported with exit code 2."""


def comma_values(raw, choices, label):
    values = [item.strip() for item in raw.split(",") if item.strip()]
    if not values or len(values) != len(set(values)):
        raise argparse.ArgumentTypeError(f"{label} must be a non-empty comma-separated list without duplicates")
    invalid = [item for item in values if item not in choices]
    if invalid:
        raise argparse.ArgumentTypeError(f"invalid {label}: {', '.join(invalid)}")
    return values


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ns", default="2,4,8,16")
    parser.add_argument("--modes", default="cs,p2p")
    parser.add_argument("--reps", type=int, default=3)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--results-dir", default="results")
    parser.add_argument("--runner", default="harness/run_one.py")
    parser.add_argument("--max-retries", type=int, default=2)
    parser.add_argument("--cooldown", type=float, default=3)
    parser.add_argument("--list", action="store_true", dest="list_plan")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--allow-dirty", action="store_true")
    args = parser.parse_args(argv)
    try:
        args.ns = [int(value) for value in args.ns.split(",")]
    except ValueError:
        parser.error("--ns must be comma-separated positive integers")
    if not args.ns or any(value < 1 for value in args.ns) or len(args.ns) != len(set(args.ns)):
        parser.error("--ns must be a non-empty list of distinct positive integers")
    try:
        args.modes = comma_values(args.modes, {"cs", "p2p"}, "--modes")
    except argparse.ArgumentTypeError as exc:
        parser.error(str(exc))
    if args.reps < 1:
        parser.error("--reps must be at least 1")
    if args.max_retries < 0:
        parser.error("--max-retries cannot be negative")
    if args.cooldown < 0:
        parser.error("--cooldown cannot be negative")
    if args.list_plan and args.status:
        parser.error("--list and --status cannot be used together")
    return args


def results_path(raw):
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = ROOT / path
    return path.resolve()


def make_plan(ns, modes, reps, seed):
    runs = []
    ordinal = 0
    for rep in range(1, reps + 1):
        round_items = [
            {"rep": rep, "mode": mode, "n": n, "run": rep}
            for n, mode in itertools.product(ns, modes)
        ]
        random.Random(seed * 1000 + rep).shuffle(round_items)
        for item in round_items:
            ordinal += 1
            runs.append({"index": ordinal, **item})
    return runs


def plan_arguments(args):
    runner = Path(args.runner).expanduser()
    if not runner.is_absolute():
        runner = ROOT / runner
    return {
        "ns": args.ns,
        "modes": args.modes,
        "reps": args.reps,
        "seed": args.seed,
        "runner": str(runner.resolve()),
        "max_retries": args.max_retries,
        "cooldown": args.cooldown,
    }


def plan_document(args):
    return {
        "version": 1,
        "arguments": plan_arguments(args),
        "runs": make_plan(args.ns, args.modes, args.reps, args.seed),
    }


def bound(mode, n):
    return d_cs(n) if mode == "cs" else d_p2p(n)


def estimated_minutes(runs, cooldown):
    total_seconds = sum(bound(run["mode"], run["n"]) + cooldown for run in runs)
    return math.ceil(total_seconds / 60)


def print_plan(runs, cooldown):
    for item in runs:
        print(
            f"{item['index']:03d} rep{item['rep']} {item['mode']} "
            f"N={item['n']} run={item['run']}"
        )
    print(f"{len(runs)} runs, estimated {estimated_minutes(runs, cooldown)} min")


def run_git(*command):
    return subprocess.run(
        ["git", *command], cwd=ROOT, check=True, capture_output=True, text=True
    ).stdout


def git_identity():
    commit = run_git("rev-parse", "HEAD").strip()
    dirty = bool(run_git("status", "--porcelain").strip())
    return commit, dirty


def file_fingerprint():
    digest = hashlib.sha256()
    for relative in FINGERPRINT_FILES:
        path = ROOT / relative
        if not path.is_file():
            raise MatrixError(f"fingerprint input is missing: {relative}")
        digest.update(relative.encode("utf-8") + b"\0")
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    return digest.hexdigest()


def tracked_changes():
    changed = run_git("diff", "HEAD", "--name-only").splitlines()
    return sorted(
        path for path in changed
        if any(path == prefix or (prefix.endswith("/") and path.startswith(prefix))
               for prefix in CHECKED_PATHS)
    )


def stale_binaries():
    sources = [path for path in ROOT.rglob("*.go") if ".git" not in path.parts]
    newest_source = max((path.stat().st_mtime_ns for path in sources), default=0)
    stale = []
    for relative in ("bin/client", "bin/tracker"):
        binary = ROOT / relative
        if not binary.is_file():
            stale.append(f"{relative} is missing")
        elif binary.stat().st_mtime_ns < newest_source:
            stale.append(f"{relative} is older than a Go source file")
    return stale


def validate_source_state(allow_dirty):
    modified = tracked_changes()
    if modified and not allow_dirty:
        raise MatrixError(
            "tracked benchmark inputs are modified; commit them or pass --allow-dirty: "
            + ", ".join(modified)
        )
    stale = stale_binaries()
    if stale:
        raise MatrixError("stale or missing binaries; run make build: " + "; ".join(stale))
    return modified


def check_saved_fingerprints(results, fingerprint):
    pattern = "*_N*_run*/meta.json"
    for path in sorted(results.glob(pattern)):
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise MatrixError(f"cannot inspect existing run metadata {path}: {exc}") from exc
        if meta.get("valid") is True and meta.get("fingerprint") != fingerprint:
            raise MatrixError(
                f"valid run {path.parent.name} has a missing or different fingerprint; "
                f"move old results out of {results} before starting this matrix"
            )


def save_or_check_plan(results, expected):
    path = results / "matrix_plan.json"
    if path.exists():
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise MatrixError(f"cannot read saved matrix plan {path}: {exc}") from exc
        if saved != expected:
            raise MatrixError(
                f"saved plan in {path} does not match the requested arguments; "
                "use the original arguments or move the results directory"
            )
        return
    results.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(expected, indent=2) + "\n", encoding="utf-8")


def run_name(mode, n, run):
    return f"{mode}_N{n}_run{run}"


def load_meta(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def archive_run(run_dir, results, name, attempt):
    if not run_dir.exists():
        return None
    failed = results / "_failed"
    failed.mkdir(parents=True, exist_ok=True)
    target = failed / f"{name}_attempt{attempt}"
    if target.exists():
        suffix = datetime.now(timezone.utc).strftime("_%Y%m%dT%H%M%S%fZ")
        target = target.with_name(target.name + suffix)
    shutil.move(str(run_dir), str(target))
    return target


def append_attempt(results, record):
    results.mkdir(parents=True, exist_ok=True)
    with (results / "_attempts.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def human_duration(seconds):
    seconds = max(0, int(seconds))
    minutes, remainder = divmod(seconds, 60)
    if minutes:
        return f"{minutes}m {remainder}s"
    return f"{remainder}s"


def progress_line(index, total, item, attempt, meta, elapsed, remaining_count, avg_seconds):
    d_value = meta.get("D_s")
    b_value = bound(item["mode"], item["n"])
    if meta.get("valid") and isinstance(d_value, (int, float)):
        ratio = d_value / b_value
        state = f"valid D={d_value:.1f}s bound={b_value:.1f}s ratio={ratio:.2f}"
    else:
        state = f"invalid reason={meta.get('reason', 'missing_meta')}"
    eta = remaining_count * avg_seconds
    print(
        f"[{index}/{total}] {item['mode']} N={item['n']} run={item['run']} "
        f"attempt={attempt} {state} | elapsed {human_duration(elapsed)} "
        f"ETA {human_duration(eta)}",
        flush=True,
    )


def valid_existing_run(results, name):
    meta = load_meta(results / name / "meta.json")
    return meta is not None and meta.get("valid") is True


def signal_handler(_signum, _frame):
    global INTERRUPTED
    INTERRUPTED = True
    if ACTIVE_PROCESS is not None and ACTIVE_PROCESS.poll() is None:
        try:
            ACTIVE_PROCESS.send_signal(signal.SIGINT)
        except ProcessLookupError:
            pass


def stop_active_process(process):
    if process is None or process.poll() is not None:
        return
    try:
        process.send_signal(signal.SIGINT)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        try:
            process.terminate()
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def child_environment(fingerprint, commit, dirty, attempt):
    env = os.environ.copy()
    env["BT_MATRIX_FINGERPRINT"] = fingerprint
    env["BT_MATRIX_COMMIT"] = commit
    env["BT_MATRIX_DIRTY"] = "1" if dirty else "0"
    env["BT_MATRIX_ATTEMPT"] = str(attempt)
    return env


def status_report(args, results):
    print("mode N valid/planned       mean D ± std   mean D/bound   max cpu_busy_pct   max launch_spread")
    fingerprints = set()
    for n, mode in itertools.product(args.ns, args.modes):
        metas = []
        for run in range(1, args.reps + 1):
            path = results / run_name(mode, n, run) / "meta.json"
            meta = load_meta(path)
            if meta and meta.get("valid") is True:
                metas.append(meta)
                if meta.get("fingerprint"):
                    fingerprints.add(meta["fingerprint"])
        ds = [meta.get("D_s") for meta in metas if isinstance(meta.get("D_s"), (int, float))]
        ratios = [value / bound(mode, n) for value in ds]
        cpus = [meta.get("cpu_busy_pct") for meta in metas if isinstance(meta.get("cpu_busy_pct"), (int, float))]
        spreads = [
            meta.get("launch_spread_s", meta.get("launch_spread"))
            for meta in metas
            if isinstance(meta.get("launch_spread_s", meta.get("launch_spread")), (int, float))
        ]
        if ds:
            mean = statistics.mean(ds)
            std = statistics.stdev(ds) if len(ds) > 1 else 0.0
            d_text = f"{mean:.1f} ± {std:.1f}s"
            ratio_text = f"{statistics.mean(ratios):.2f}"
        else:
            d_text = ratio_text = "-"
        print(
            f"{mode:<4} {n:<3} {len(metas):>2}/{args.reps:<2} "
            f"{d_text:>16} {ratio_text:>14} "
            f"{max(cpus):>17.1f} {max(spreads):>19.2f}" if cpus and spreads else
            f"{mode:<4} {n:<3} {len(metas):>2}/{args.reps:<2} "
            f"{d_text:>16} {ratio_text:>14} "
            f"{(f'{max(cpus):.1f}' if cpus else '-'):>17} "
            f"{(f'{max(spreads):.2f}' if spreads else '-'):>19}"
        )
    failed_dirs = sorted((results / "_failed").glob("*")) if (results / "_failed").exists() else []
    if failed_dirs:
        print("Failed attempts:")
        for path in failed_dirs:
            print(f"  {path.name}")
    if len(fingerprints) > 1:
        print("WARNING: valid runs have more than one fingerprint")
    return 0


def read_fake_or_real_reason(meta, returncode):
    if meta is None:
        return f"runner_exit_{returncode}"
    reason = str(meta.get("reason", ""))
    if reason and reason != "ok":
        return reason
    return "ok" if meta.get("valid") is True and returncode == 0 else f"runner_exit_{returncode}"


def run_matrix(args):
    global ACTIVE_PROCESS, INTERRUPTED
    results = results_path(args.results_dir)
    expected_plan = plan_document(args)
    runs = expected_plan["runs"]
    runner = Path(args.runner).expanduser()
    if not runner.is_absolute():
        runner = ROOT / runner
    runner = runner.resolve()

    modified = validate_source_state(args.allow_dirty)
    fingerprint = file_fingerprint()
    commit, tree_dirty = git_identity()
    dirty = tree_dirty or bool(modified)
    check_saved_fingerprints(results, fingerprint)
    save_or_check_plan(results, expected_plan)

    original_int = signal.getsignal(signal.SIGINT)
    original_term = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)
    started = time.monotonic()
    completed_attempts = 0
    wall_total = 0.0
    consecutive_invalid = 0
    any_failed = False
    try:
        for item in runs:
            if INTERRUPTED:
                return 130
            name = run_name(item["mode"], item["n"], item["run"])
            run_dir = results / name
            if valid_existing_run(results, name):
                print(f"[{item['index']}/{len(runs)}] {name} skip (valid)", flush=True)
                continue

            exhausted = True
            for attempt in range(1, args.max_retries + 2):
                if INTERRUPTED:
                    archive_run(run_dir, results, name, attempt)
                    return 130
                timeout = (
                    1.5 * d_cs(item["n"]) + 60
                    if item["mode"] == "cs"
                    else 4 * d_p2p(item["n"]) + 60
                )
                command = [
                    sys.executable,
                    str(runner),
                    "--mode", item["mode"],
                    "--n", str(item["n"]),
                    "--run", str(item["run"]),
                    "--timeout", f"{timeout:.3f}",
                    "--results-dir", str(results),
                ]
                env = child_environment(fingerprint, commit, dirty, attempt)
                wall_start = time.monotonic()
                try:
                    ACTIVE_PROCESS = subprocess.Popen(
                        command, cwd=ROOT, env=env, start_new_session=True
                    )
                    returncode = ACTIVE_PROCESS.wait()
                except KeyboardInterrupt:
                    INTERRUPTED = True
                    returncode = 130
                finally:
                    process = ACTIVE_PROCESS
                    ACTIVE_PROCESS = None
                    if INTERRUPTED:
                        stop_active_process(process)
                wall_seconds = time.monotonic() - wall_start
                wall_total += wall_seconds

                if INTERRUPTED or returncode in (130, -signal.SIGINT, -signal.SIGTERM):
                    archive_run(run_dir, results, name, attempt)
                    return 130

                meta_path = run_dir / "meta.json"
                meta = load_meta(meta_path)
                if meta is None:
                    meta = {
                        "mode": item["mode"], "n": item["n"], "run": item["run"],
                        "valid": False, "reason": f"runner_exit_{returncode}", "D_s": None,
                    }
                    run_dir.mkdir(parents=True, exist_ok=True)
                else:
                    meta["fingerprint"] = fingerprint
                    meta["git_commit"] = commit
                    meta["commit"] = commit
                    meta["dirty"] = dirty
                reason = read_fake_or_real_reason(meta, returncode)
                if reason == "interrupted" or meta.get("reason") == "interrupted":
                    archive_run(run_dir, results, name, attempt)
                    return 130
                if reason == "hash_mismatch" or "hash_mismatch" in reason:
                    meta["valid"] = False
                d_value = meta.get("D_s")
                is_valid = meta.get("valid") is True and returncode == 0
                if is_valid and isinstance(d_value, (int, float)) and d_value < 0.99 * bound(item["mode"], item["n"]):
                    reason = "below_bound"
                    meta["valid"] = False
                    is_valid = False
                elif is_valid:
                    reason = "ok"
                else:
                    meta["valid"] = False
                    if reason == "ok":
                        reason = f"runner_exit_{returncode}"
                meta["reason"] = reason
                meta["fingerprint"] = fingerprint
                meta["git_commit"] = commit
                meta["commit"] = commit
                meta["dirty"] = dirty
                if meta_path.parent.exists():
                    meta_path.write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8")

                record = {
                    "name": name,
                    "attempt": attempt,
                    "valid": is_valid,
                    "reason": reason,
                    "D": d_value,
                    "wall_seconds": wall_seconds,
                    "fingerprint": fingerprint,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
                append_attempt(results, record)
                completed_attempts += 1
                remaining = len(runs) - item["index"]
                avg = wall_total / completed_attempts if completed_attempts else 0
                progress_line(item["index"], len(runs), item, attempt, meta,
                              time.monotonic() - started, remaining, avg)

                if reason == "hash_mismatch" or "hash_mismatch" in reason:
                    archive_run(run_dir, results, name, attempt)
                    return 3
                if reason == "below_bound":
                    archive_run(run_dir, results, name, attempt)
                    return 4
                if is_valid:
                    consecutive_invalid = 0
                    exhausted = False
                    break

                archive_run(run_dir, results, name, attempt)
                consecutive_invalid += 1
                if consecutive_invalid >= args.max_retries + 2:
                    return 5
                if attempt == args.max_retries + 1:
                    any_failed = True
                    break
                if args.cooldown and not INTERRUPTED:
                    time.sleep(args.cooldown)
            if exhausted and not any_failed:
                any_failed = True
            if args.cooldown and not INTERRUPTED:
                time.sleep(args.cooldown)
        return 130 if INTERRUPTED else (1 if any_failed else 0)
    finally:
        if ACTIVE_PROCESS is not None:
            stop_active_process(ACTIVE_PROCESS)
            ACTIVE_PROCESS = None
        signal.signal(signal.SIGINT, original_int)
        signal.signal(signal.SIGTERM, original_term)


def main(argv=None):
    args = parse_args(argv)
    results = results_path(args.results_dir)
    if args.list_plan:
        runs = make_plan(args.ns, args.modes, args.reps, args.seed)
        print_plan(runs, args.cooldown)
        return 0
    if args.status:
        return status_report(args, results)
    try:
        return run_matrix(args)
    except MatrixError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

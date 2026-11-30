#!/usr/bin/env python3
"""Plan, execute, resume, and summarize the BitTorrent benchmark matrix."""

import argparse
from datetime import datetime, timezone
import fnmatch
import hashlib
import importlib.util
import itertools
import json
import math
import os
from pathlib import Path
import platform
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


def check_existing_plan(results, expected):
    path = results / "matrix_plan.json"
    if not path.exists():
        return
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise MatrixError(f"cannot read saved matrix plan {path}: {exc}") from exc
    if saved != expected:
        raise MatrixError(
            f"saved plan in {path} does not match the requested arguments; "
            "use the original arguments or move the results directory"
        )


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


def valid_meta(meta):
    """A completed run must be valid and have a finite float distribution time."""
    if not isinstance(meta, dict):
        return False
    value = meta.get("D")
    return (
        meta.get("valid") is True
        and type(value) is float
        and math.isfinite(value)
    )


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


def nearest_existing(path):
    path = Path(path)
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


def command_text(command, timeout=5):
    try:
        completed = subprocess.run(
            command, cwd=ROOT, check=True, capture_output=True, text=True,
            timeout=timeout,
        )
        return (completed.stdout or completed.stderr).strip()
    except (OSError, subprocess.SubprocessError):
        return None


def read_cpu_model():
    try:
        for line in (Path("/proc/cpuinfo")).read_text(errors="replace").splitlines():
            if line.lower().startswith(("model name", "hardware")):
                return line.split(":", 1)[-1].strip()
    except OSError:
        pass
    return platform.processor() or "unknown"


def total_ram_bytes():
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def ac_power_status():
    online_files = list(Path("/sys/class/power_supply").glob("*/online"))
    if not online_files:
        return "unknown"
    values = []
    for path in online_files:
        try:
            values.append(path.read_text().strip() == "1")
        except OSError:
            continue
    if any(values):
        return "on_ac"
    return "off_ac" if values else "unknown"


def power_profile():
    if shutil.which("powerprofilesctl") is None:
        return None
    return command_text(["powerprofilesctl", "get"])


def installed_mininet_version():
    if importlib.util.find_spec("mininet") is None:
        return None
    try:
        from mininet.version import VERSION

        return VERSION
    except (ImportError, AttributeError):
        return command_text(["mn", "--version"]) or "installed (version unavailable)"


def load_average_wait():
    start = os.getloadavg()[0]
    deadline = time.monotonic() + 60
    current = start
    while current >= 1.0 and time.monotonic() < deadline and not INTERRUPTED:
        time.sleep(min(5, max(0, deadline - time.monotonic())))
        current = os.getloadavg()[0]
    return start, current


def write_environment(results, commit, dirty):
    import hashlib as _hashlib

    def sha256(path):
        digest = _hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    try:
        distro = platform.freedesktop_os_release()
    except (AttributeError, OSError):
        distro = {}
    ovs_version = command_text(["ovs-vsctl", "--version"])
    iperf_version = command_text(["iperf3", "--version"])
    go_version = command_text(["go", "version"])
    mininet_version = installed_mininet_version()
    files = (
        "bin/client", "bin/tracker", "testdata/payload.bin", "payload.torrent",
    )
    document = {
        "date": datetime.now(timezone.utc).isoformat(),
        "kernel": platform.release(),
        "distro": distro,
        "cpu_model": read_cpu_model(),
        "cpu_threads": os.cpu_count(),
        "ram_bytes": total_ram_bytes(),
        "mininet": mininet_version,
        "ovs": ovs_version.splitlines()[0] if ovs_version else None,
        "iperf3": iperf_version.splitlines()[0] if iperf_version else None,
        "go": go_version,
        "python": platform.python_version(),
        "git_commit": commit,
        "dirty": dirty,
        "sha256": {relative: sha256(ROOT / relative) for relative in files},
        "ac_power": ac_power_status(),
        "power_profile": power_profile(),
    }
    (results / "env.json").write_text(
        json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def real_preflight(results, allow_dirty):
    """Check real Mininet prerequisites, print a table, and capture env.json."""
    checks = []

    def add(name, passed, detail, warning=False):
        checks.append({"name": name, "passed": passed, "detail": detail, "warning": warning})

    try:
        modified = validate_source_state(allow_dirty)
    except MatrixError as exc:
        modified = []
        add("source state", False, str(exc))
    commit, dirty = git_identity()
    if modified:
        state_detail = "dirty allowed: " + ", ".join(modified)
    else:
        state_detail = "working tree dirty" if dirty else "clean"
    if not any(check["name"] == "source state" for check in checks):
        add("source state", True, state_detail)

    is_root = os.geteuid() == 0
    add("root", is_root, "effective UID 0" if is_root else "run with sudo")
    owner_ok = os.environ.get("SUDO_UID") is not None and os.environ.get("SUDO_GID") is not None
    add("sudo owner", owner_ok, "SUDO_UID/SUDO_GID available" if owner_ok else "SUDO_UID/SUDO_GID missing")

    disk_root = nearest_existing(results)
    free_bytes = shutil.disk_usage(disk_root).free
    disk_ok = free_bytes >= 2 * 1024**3
    add("free disk", disk_ok, f"{free_bytes / 1024**3:.2f} GiB free; need 2.00 GiB")

    ovs = command_text(["ovs-vsctl", "show"])
    add("Open vSwitch", ovs is not None, "ovs-vsctl connected" if ovs is not None else "ovs-vsctl show failed")
    iperf = shutil.which("iperf3")
    add("iperf3", iperf is not None, iperf or "iperf3 not found")
    mininet_ok = importlib.util.find_spec("mininet") is not None and shutil.which("mn") is not None
    add("Mininet", mininet_ok, "Python module and mn command available" if mininet_ok else "Mininet module or mn command not found")

    payload = ROOT / "testdata" / "payload.bin"
    payload_ok = payload.is_file() and payload.stat().st_size == 52_428_800
    payload_size = payload.stat().st_size if payload.is_file() else 0
    add("payload", payload_ok, f"{payload_size} bytes; need 52428800")
    torrent_ok = (ROOT / "payload.torrent").is_file()
    add("torrent", torrent_ok, "payload.torrent present" if torrent_ok else "payload.torrent missing")

    ac = ac_power_status()
    add("AC power", ac == "on_ac", ac, warning=True)
    load_start, load_end = load_average_wait()
    add(
        "1-minute load",
        load_start < 1.0 or load_end < 1.0,
        f"started {load_start:.2f}, after wait {load_end:.2f}",
        warning=True,
    )

    print("PREFLIGHT")
    print(f"{'CHECK':<20} {'RESULT':<8} DETAIL")
    failures = []
    for check in checks:
        if check["warning"] and not check["passed"]:
            status = "WARN"
        else:
            status = "PASS" if check["passed"] else "FAIL"
        print(f"{check['name']:<20} {status:<8} {check['detail']}")
        if not check["passed"] and not check["warning"]:
            failures.append(check["detail"])
    if failures:
        raise MatrixError("preflight failed: " + "; ".join(failures))

    results.mkdir(parents=True, exist_ok=True)
    write_environment(results, commit, dirty)
    return modified, dirty, commit


def check_saved_fingerprints(results, fingerprint):
    pattern = "*_N*_run*/meta.json"
    for path in sorted(results.glob(pattern)):
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise MatrixError(f"cannot inspect existing run metadata {path}: {exc}") from exc
        if valid_meta(meta) and meta.get("fingerprint") != fingerprint:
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


def chown_results(results):
    """Chown the full results tree to the user who invoked sudo."""
    uid = os.environ.get("SUDO_UID")
    gid = os.environ.get("SUDO_GID")
    if uid is None or gid is None or not results.exists():
        return
    uid, gid = int(uid), int(gid)
    for root, directories, files in os.walk(results, followlinks=False):
        for name in ["", *directories, *files]:
            path = Path(root) if not name else Path(root) / name
            os.chown(path, uid, gid, follow_symlinks=False)


def run_name(mode, n, run):
    return f"{mode}_N{n}_run{run}"


def load_meta(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def archive_run(run_dir, results, name, attempt, label=""):
    if not run_dir.exists():
        return None
    failed = results / "_failed"
    failed.mkdir(parents=True, exist_ok=True)
    target = failed / f"{name}_attempt{attempt}{label}"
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


def attempt_history(results):
    counts = {}
    trailing_invalid = 0
    path = results / "_attempts.jsonl"
    if not path.is_file():
        return counts, trailing_invalid
    try:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                if not line.strip():
                    continue
                record = json.loads(line)
                name = record.get("name")
                if not isinstance(name, str):
                    continue
                counts[name] = counts.get(name, 0) + 1
                if record.get("valid") is True:
                    trailing_invalid = 0
                else:
                    trailing_invalid += 1
    except (OSError, json.JSONDecodeError) as exc:
        raise MatrixError(f"cannot read attempt history {path}: {exc}") from exc
    return counts, trailing_invalid


def human_duration(seconds):
    seconds = max(0, int(seconds))
    minutes, remainder = divmod(seconds, 60)
    if minutes:
        return f"{minutes}m {remainder}s"
    return f"{remainder}s"


def progress_line(index, total, item, attempt, meta, elapsed, remaining_count, avg_seconds):
    d_value = meta.get("D")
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
    return meta is not None and valid_meta(meta)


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


def cleanup_mininet():
    """Clean stale Mininet state between real benchmark invocations."""
    try:
        completed = subprocess.run(
            ["mn", "-c"], cwd=ROOT, capture_output=True, text=True, check=False
        )
    except OSError as exc:
        return False, str(exc)
    detail = (completed.stderr or completed.stdout).strip()
    return completed.returncode == 0, detail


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
            if meta and valid_meta(meta):
                metas.append(meta)
                if meta.get("fingerprint"):
                    fingerprints.add(meta["fingerprint"])
        ds = [meta["D"] for meta in metas]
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


def _run_matrix(args, results):
    global ACTIVE_PROCESS, INTERRUPTED
    expected_plan = plan_document(args)
    runs = expected_plan["runs"]
    runner = Path(args.runner).expanduser()
    if not runner.is_absolute():
        runner = ROOT / runner
    runner = runner.resolve()

    check_existing_plan(results, expected_plan)
    real_runner = runner == (ROOT / "harness" / "run_one.py").resolve()
    if real_runner:
        modified, dirty, commit = real_preflight(results, args.allow_dirty)
    else:
        modified = validate_source_state(args.allow_dirty)
        commit, tree_dirty = git_identity()
        dirty = tree_dirty or bool(modified)
    if INTERRUPTED:
        return 130
    fingerprint = file_fingerprint()
    check_saved_fingerprints(results, fingerprint)
    save_or_check_plan(results, expected_plan)

    original_int = signal.getsignal(signal.SIGINT)
    original_term = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)
    started = time.monotonic()
    completed_attempts = 0
    wall_total = 0.0
    attempt_counts, consecutive_invalid = attempt_history(results)
    if consecutive_invalid >= args.max_retries + 2:
        return 5
    any_failed = False
    try:
        for item in runs:
            if INTERRUPTED:
                return 130
            name = run_name(item["mode"], item["n"], item["run"])
            run_dir = results / name
            if valid_existing_run(results, name):
                print(f"[{item['index']}/{len(runs)}] {name} skip (valid)", flush=True)
                consecutive_invalid = 0
                continue

            previous_attempts = attempt_counts.get(name, 0)
            max_attempts = args.max_retries + 1
            if run_dir.exists():
                # Preserve leftovers from a killed runner before run_one can replace them.
                archive_run(run_dir, results, name, previous_attempts + 1, "_partial")
            if previous_attempts >= max_attempts:
                print(f"[{item['index']}/{len(runs)}] {name} failed (attempt limit already used)", flush=True)
                any_failed = True
                continue
            exhausted = True
            for attempt in range(previous_attempts + 1, max_attempts + 1):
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
                cleanup_ok = True
                cleanup_detail = ""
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
                    if real_runner and process is not None:
                        cleanup_ok, cleanup_detail = cleanup_mininet()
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
                        "valid": False, "reason": f"runner_exit_{returncode}", "D": None,
                        "fingerprint": fingerprint, "git_commit": commit,
                        "commit": commit, "dirty": dirty,
                        "cpu_busy_pct": None, "loadavg_start": None,
                        "loadavg_end": None, "cap_seed_mbps": None,
                        "cap_leech_mbps": None,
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
                elif not cleanup_ok:
                    meta["valid"] = False
                    reason = "cleanup_failed" + (f":{cleanup_detail}" if cleanup_detail else "")
                d_value = meta.get("D")
                is_valid = meta.get("valid") is True and returncode == 0
                if is_valid and not (type(d_value) is float and math.isfinite(d_value)):
                    reason = "missing_D" if "D" not in meta else "invalid_D"
                    meta["valid"] = False
                    is_valid = False
                if is_valid and d_value < 0.99 * bound(item["mode"], item["n"]):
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
                attempt_counts[name] = attempt_counts.get(name, 0) + 1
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


def run_matrix(args):
    global INTERRUPTED
    results = results_path(args.results_dir)
    original_int = signal.getsignal(signal.SIGINT)
    original_term = signal.getsignal(signal.SIGTERM)
    INTERRUPTED = False
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)
    try:
        return _run_matrix(args, results)
    except MatrixError:
        if INTERRUPTED:
            return 130
        raise
    except KeyboardInterrupt:
        return 130
    finally:
        if ACTIVE_PROCESS is not None:
            stop_active_process(ACTIVE_PROCESS)
        chown_results(results)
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

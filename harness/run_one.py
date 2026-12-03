#!/usr/bin/env python3
"""Run one Mininet BitTorrent benchmark and save its artifacts."""

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time

from topo import build
from verify_caps import run_single, stop_process, within_band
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
TRACKER_IP = "10.0.0.1"
SEED_IP = "10.0.0.2"
TRACKER_PORT = 8000
SEED_PORT = 6881


class CapsFailure(RuntimeError):
    """Raised when the short pre-run upload-cap check fails."""


def theoretical_bound(mode, n):
    return d_cs(n) if mode == "cs" else d_p2p(n)


def default_timeout(n):
    return math.ceil(max(120, 3 * d_cs(n)))


def git_metadata():
    commit = subprocess.run(
        ["git", "-c", f"safe.directory={ROOT}", "rev-parse", "HEAD"], cwd=ROOT, check=True,
        capture_output=True, text=True,
    ).stdout.strip()
    status = subprocess.run(
        ["git", "-c", f"safe.directory={ROOT}", "status", "--porcelain"], cwd=ROOT, check=True,
        capture_output=True, text=True,
    ).stdout
    return commit, bool(status.strip())


def input_fingerprint():
    digest = hashlib.sha256()
    for relative in FINGERPRINT_FILES:
        path = ROOT / relative
        digest.update(relative.encode("utf-8") + b"\0")
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    return digest.hexdigest()


def sudo_owner():
    uid = os.environ.get("SUDO_UID")
    gid = os.environ.get("SUDO_GID")
    if uid is None or gid is None:
        raise RuntimeError("run with sudo so SUDO_UID and SUDO_GID identify the invoking user")
    return int(uid), int(gid)


def chown_results(results_dir, uid, gid):
    """Restore ownership of the complete results tree to the sudo caller."""
    if not results_dir.exists():
        return
    for root, directories, files in os.walk(results_dir, followlinks=False):
        for name in ["", *directories, *files]:
            path = Path(root) if not name else Path(root) / name
            os.chown(path, uid, gid, follow_symlinks=False)


def start_process(host, args, run_dir, name, processes):
    out_path = run_dir / f"{name}.out"
    err_path = run_dir / f"{name}.err"
    out_file = out_path.open("wb")
    err_file = err_path.open("wb")
    try:
        proc = host.popen(args, stdout=out_file, stderr=err_file)
    finally:
        # The child has duplicated these descriptors; close the parent's copies.
        out_file.close()
        err_file.close()
    processes.append((name, proc))
    return proc


def stop_processes(processes):
    """SIGTERM all children, then SIGKILL survivors after two seconds."""
    for _name, proc in processes:
        if proc.poll() is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
    kill_deadline = time.monotonic() + 2
    for _name, proc in processes:
        if proc.poll() is None:
            try:
                proc.wait(timeout=max(0, kill_deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                proc.wait()
        else:
            proc.wait()


def wait_tracker_port(tracker, port, timeout=5):
    pattern = re.compile(rf":{port}(?:\s|$)")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pattern.search(tracker.cmd("ss -ltn")):
            return True
        time.sleep(0.1)
    return False


def wait_seed_announce(tracker_log, timeout=5):
    deadline = time.monotonic() + timeout
    expected = f"addr={SEED_IP}:{SEED_PORT}"
    while time.monotonic() < deadline:
        try:
            if expected in tracker_log.read_text(encoding="utf-8", errors="replace"):
                return True
        except FileNotFoundError:
            pass
        time.sleep(0.05)
    return False


def all_complete(log_paths):
    return all(
        path.is_file() and '"ev":"complete"' in path.read_text(encoding="utf-8", errors="replace")
        for path in log_paths
    )


def sha1_file(path):
    digest = hashlib.sha1()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def check_logs(log_paths):
    checker = ROOT / "harness" / "check_logs.py"
    proc = subprocess.run(
        [sys.executable, str(checker), *(str(path) for path in log_paths)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    output = (proc.stdout + proc.stderr).strip()
    if output:
        print(output)
    return proc.returncode == 0, output


def launch_spread(log_paths):
    starts = []
    for path in log_paths:
        try:
            with path.open(encoding="utf-8") as stream:
                for line in stream:
                    event = json.loads(line)
                    if event.get("ev") == "start":
                        starts.append(event["t_ns"])
                        break
        except (OSError, json.JSONDecodeError, KeyError, TypeError):
            continue
    if len(starts) != len(log_paths):
        return None
    return (max(starts) - min(starts)) / 1_000_000_000


def write_meta(run_dir, metadata):
    (run_dir / "meta.json").write_text(
        json.dumps(metadata, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def cpu_counters():
    try:
        fields = Path("/proc/stat").read_text().splitlines()[0].split()[1:]
        values = [int(value) for value in fields]
        total = sum(values)
        idle = values[3] + (values[4] if len(values) > 4 else 0)
        return total, idle
    except (OSError, ValueError, IndexError):
        return None


def cpu_busy_percent(start, end):
    if start is None or end is None:
        return None
    total_delta = end[0] - start[0]
    idle_delta = end[1] - start[1]
    if total_delta <= 0:
        return None
    return 100 * (total_delta - idle_delta) / total_delta


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("cs", "p2p"), required=True)
    parser.add_argument("--n", type=int, required=True)
    parser.add_argument("--run", type=int, required=True)
    parser.add_argument("--timeout", type=float)
    parser.add_argument("--keep-out", action="store_true")
    parser.add_argument("--shaper", choices=("tbf", "htb"), default="tbf")
    parser.add_argument("--results-dir", default="results")
    parser.add_argument(
        "--no-cap-check", action="store_true",
        help="skip the 4-second seed and l1 upload-cap check",
    )
    args = parser.parse_args()
    if args.n < 1:
        parser.error("--n must be at least 1")
    if args.run < 1:
        parser.error("--run must be at least 1")
    if args.timeout is not None and args.timeout <= 0:
        parser.error("--timeout must be positive")
    return args


def main():
    args = parse_args()
    timeout = args.timeout if args.timeout is not None else default_timeout(args.n)
    bound = theoretical_bound(args.mode, args.n)

    results_dir = Path(args.results_dir).expanduser()
    if not results_dir.is_absolute():
        results_dir = ROOT / results_dir
    results_dir = results_dir.resolve()
    run_dir = results_dir / f"{args.mode}_N{args.n}_run{args.run}"
    try:
        uid, gid = sudo_owner()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if run_dir.exists():
        shutil.rmtree(run_dir)
    (run_dir / "out").mkdir(parents=True)

    commit = os.environ.get("BT_MATRIX_COMMIT", "unknown")
    dirty = os.environ.get("BT_MATRIX_DIRTY") == "1"
    fingerprint = os.environ.get("BT_MATRIX_FINGERPRINT")
    metadata = {
        "mode": args.mode,
        "n": args.n,
        "run": args.run,
        "valid": False,
        "reason": "not_started",
        "git_commit": commit,
        "commit": commit,
        "dirty_tree": dirty,
        "dirty": dirty,
        "fingerprint": fingerprint,
        "launch_spread_s": None,
        "shaper": args.shaper,
        "timeout_s": timeout,
        "bound_s": bound,
        "D": None,
        "ratio": None,
        "cpu_busy_pct": None,
        "loadavg_start": None,
        "loadavg_end": None,
        "cap_seed_mbps": None,
        "cap_leech_mbps": None,
    }

    net = None
    processes = []
    interrupted = False
    hashes = {}
    reasons = []
    log_paths = [run_dir / "seed.jsonl"] + [
        run_dir / f"l{i}.jsonl" for i in range(1, args.n + 1)
    ]
    output_paths = {
        "seed": ROOT / "testdata" / "payload.bin",
        **{
            f"l{i}": run_dir / "out" / f"l{i}" / "payload.bin"
            for i in range(1, args.n + 1)
        },
    }
    seed = tracker = leechers = None
    start_ns = None
    swarm_cpu_start = swarm_cpu_end = None
    previous_sigterm = signal.getsignal(signal.SIGTERM)

    def handle_sigterm(_signum, _frame):
        raise KeyboardInterrupt()

    signal.signal(signal.SIGTERM, handle_sigterm)

    try:
        if commit == "unknown":
            commit, dirty = git_metadata()
            metadata["git_commit"] = metadata["commit"] = commit
            metadata["dirty_tree"] = metadata["dirty"] = dirty
        if fingerprint is None:
            fingerprint = input_fingerprint()
            metadata["fingerprint"] = fingerprint
        for i in range(1, args.n + 1):
            output_paths[f"l{i}"].parent.mkdir(parents=True, exist_ok=True)

        net, tracker, seed, leechers = build(args.n, args.shaper)
        net.start()

        tracker_out = run_dir / "tracker.out"
        (run_dir / "tracker.log").symlink_to(tracker_out.name)
        if start_process(
            tracker,
            [str(ROOT / "bin" / "tracker"), "--port", str(TRACKER_PORT), "--interval", "2"],
            run_dir,
            "tracker",
            processes,
        ) is None:
            raise RuntimeError("failed to start tracker")
        if not wait_tracker_port(tracker, TRACKER_PORT):
            raise RuntimeError("tracker did not listen on port 8000 within 5 seconds")

        if args.no_cap_check:
            metadata["cap_check"] = {"skipped": True, "pass": None}
        else:
            cap_processes = []
            cap_tests = []
            try:
                seed_cap = run_single(
                    tracker, seed, 5201, 4, cap_processes, omit=1
                )
                cap_tests.append(within_band(seed_cap, 20, low=0.85, high=1.12))
                leecher_cap = run_single(
                    tracker, leechers[0], 5202, 4, cap_processes, omit=1
                )
                cap_tests.append(within_band(leecher_cap, 5, low=0.85, high=1.12))
            finally:
                for process in cap_processes:
                    stop_process(process)
            cap_ok = all(test.get("pass", False) for test in cap_tests)
            metadata["cap_check"] = {"skipped": False, "pass": cap_ok, "tests": cap_tests}
            if len(cap_tests) == 2:
                for key, test in zip(("cap_seed_mbps", "cap_leech_mbps"), cap_tests):
                    rate = test.get("bits_per_second")
                    metadata[key] = rate / 1_000_000 if rate is not None else None
            if not cap_ok:
                print("Pre-run cap check failed:", json.dumps(cap_tests), file=sys.stderr)
                raise CapsFailure("caps")

        tracker_url = f"http://{TRACKER_IP}:{TRACKER_PORT}/announce"
        start_process(
            seed,
            [
                str(ROOT / "bin" / "client"),
                "--torrent", str(ROOT / "payload.torrent"),
                "--seed",
                "--out", str(output_paths["seed"]),
                "--port", str(SEED_PORT),
                "--name", "seed",
                "--log", str(run_dir / "seed.jsonl"),
                "--tracker", tracker_url,
            ],
            run_dir,
            "seed",
            processes,
        )
        if not wait_seed_announce(run_dir / "tracker.log", timeout=5):
            raise RuntimeError("seed announce did not appear in tracker.log within 5 seconds")

        for index, leecher in enumerate(leechers, start=1):
            name = f"l{index}"
            client_args = [
                str(ROOT / "bin" / "client"),
                "--torrent", str(ROOT / "payload.torrent"),
                "--out", str(output_paths[name]),
                "--port", str(SEED_PORT + index),
                "--name", name,
                "--log", str(run_dir / f"{name}.jsonl"),
                "--tracker", tracker_url,
            ]
            if args.mode == "cs":
                client_args.append("--no-upload")
            start_process(leecher, client_args, run_dir, name, processes)

        swarm_cpu_start = cpu_counters()
        metadata["loadavg_start"] = os.getloadavg()[0]
        start_ns = time.time_ns()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            dead = [name for name, proc in processes if proc.poll() is not None]
            if dead:
                reasons.append("process_exited_early:" + ",".join(dead))
                break
            if all_complete(log_paths[1:]):
                break
            time.sleep(0.2)
        else:
            reasons.append("timeout")

        if not reasons:
            dead = [name for name, proc in processes if proc.poll() is not None]
            if dead:
                reasons.append("process_exited_early:" + ",".join(dead))

        swarm_cpu_end = cpu_counters()
        metadata["loadavg_end"] = os.getloadavg()[0]
        metadata["cpu_busy_pct"] = cpu_busy_percent(swarm_cpu_start, swarm_cpu_end)

        # Intentional shutdown happens only after recording any early exits.
        stop_processes(processes)
        processes.clear()

        hashes["seed"] = sha1_file(output_paths["seed"])
        expected_hash = sha1_file(ROOT / "testdata" / "payload.bin")
        if hashes["seed"] != expected_hash:
            reasons.append("hash_mismatch:seed")
        for index in range(1, args.n + 1):
            name = f"l{index}"
            path = output_paths[name]
            if not path.is_file():
                reasons.append(f"missing_output:{name}")
                continue
            hashes[name] = sha1_file(path)

        (run_dir / "hashes.txt").write_text(
            "".join(f"{hashes[name]}  {name}\n" for name in hashes),
            encoding="utf-8",
        )
        for index in range(1, args.n + 1):
            name = f"l{index}"
            if hashes.get(name) != expected_hash:
                reasons.append(f"hash_mismatch:{name}")

        logs_ok, log_output = check_logs(log_paths)
        if not logs_ok:
            reasons.append("log_validation_failed")
            (run_dir / "check_logs.err").write_text(log_output + "\n", encoding="utf-8")

        start_times = []
        complete_times = []
        for path in log_paths[1:]:
            try:
                with path.open(encoding="utf-8") as stream:
                    for line in stream:
                        event = json.loads(line)
                        if event.get("ev") == "start":
                            start_times.append(event["t_ns"])
                        elif event.get("ev") == "complete":
                            complete_times.append(event["t_ns"])
            except (OSError, json.JSONDecodeError, KeyError, TypeError):
                continue
        if len(complete_times) != args.n:
            reasons.append("not_all_leechers_completed")
        if start_times:
            start_ns = min(start_times)
            metadata["launch_spread_s"] = launch_spread(log_paths[1:])
        if len(complete_times) == args.n and start_times:
            distribution_s = (max(complete_times) - min(start_times)) / 1_000_000_000
            metadata["D"] = float(distribution_s)
            metadata["ratio"] = distribution_s / bound if bound else None
        metadata["hashes"] = hashes
        metadata["logs_valid"] = logs_ok
        metadata["processes_died_early"] = any(
            reason.startswith("process_exited_early:") for reason in reasons
        )
        metadata["valid"] = not reasons
        metadata["reason"] = ";".join(dict.fromkeys(reasons)) if reasons else "ok"
    except KeyboardInterrupt:
        interrupted = True
        reasons = ["interrupted"]
    except CapsFailure:
        reasons.append("caps")
    except Exception as exc:
        reasons.append(f"error:{exc}")
        print(f"ERROR: {exc}", file=sys.stderr)
    finally:
        signal.signal(signal.SIGTERM, previous_sigterm)
        stop_processes(processes)
        if net is not None:
            try:
                net.stop()
            except Exception as exc:
                reasons.append(f"net_stop_failed:{exc}")
        if not hashes:
            for name, path in output_paths.items():
                if path.is_file():
                    try:
                        hashes[name] = sha1_file(path)
                    except OSError:
                        pass
        if hashes:
            (run_dir / "hashes.txt").write_text(
                "".join(f"{hashes[name]}  {name}\n" for name in hashes),
                encoding="utf-8",
            )
        if not args.keep_out:
            shutil.rmtree(run_dir / "out", ignore_errors=True)
        metadata["hashes"] = hashes
        metadata["valid"] = not reasons and metadata.get("valid", False) and not interrupted
        metadata["reason"] = "interrupted" if interrupted else (
            ";".join(dict.fromkeys(reasons)) if reasons else metadata.get("reason", "ok")
        )
        write_meta(run_dir, metadata)
        try:
            chown_results(results_dir, uid, gid)
        except Exception as exc:
            metadata["valid"] = False
            metadata["reason"] = f"{metadata['reason']};chown_failed:{exc}"
            write_meta(run_dir, metadata)
            try:
                chown_results(results_dir, uid, gid)
            except Exception:
                pass

    d_value = metadata.get("D")
    d_text = "N/A" if d_value is None else f"{d_value:.1f}s"
    ratio = metadata.get("ratio")
    ratio_text = "N/A" if ratio is None else f"{ratio:.2f}"
    print(
        f"{args.mode} N={args.n} run={args.run} valid={metadata['valid']} "
        f"D={d_text} bound={bound:.1f}s ratio={ratio_text}"
    )
    return 0 if metadata["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

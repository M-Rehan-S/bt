#!/usr/bin/env python3
"""Measure Mininet upload caps, uncapped downloads, and loaded latency."""

import argparse
import json
import math
import os
from pathlib import Path
import re
import statistics
import subprocess
import sys
import time

from topo import build


ROOT = Path(__file__).resolve().parent.parent
RESULT_PATH = ROOT / "results" / "verify_caps.json"
IPERF_BASE_PORT = 5201


def require_root():
    if os.geteuid() != 0:
        raise PermissionError("verify_caps.py must run as root (use sudo)")


def stop_process(proc):
    """Stop one child through its Popen handle; never search by process name."""
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        proc.wait()


def wait_for_port(host, port, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        output = host.cmd(f"ss -ltnH 'sport = :{port}'")
        if output.strip():
            return True
        time.sleep(0.1)
    return False


def parse_iperf_json(output):
    """Parse the first JSON object in iperf3 output and return its end record."""
    decoder = json.JSONDecoder()
    start = output.find("{")
    if start < 0:
        raise ValueError("iperf3 output did not contain JSON")
    document, _ = decoder.raw_decode(output[start:])
    end = document["end"]
    received = end.get("sum_received") or end.get("sum") or {}
    sent = end.get("sum_sent") or {}
    return {
        "bits_per_second": received.get("bits_per_second"),
        "retransmits": sent.get("retransmits", 0),
    }


def client_args(server_ip, port, secs, reverse=False, omit=2):
    args = [
        "iperf3",
        "-c",
        server_ip,
        "-p",
        str(port),
        "-t",
        str(secs),
        "-O",
        str(omit),
        "-J",
    ]
    if reverse:
        args.append("-R")
    return args


def run_single(tracker, client_host, port, secs, processes, reverse=False, omit=2):
    server = None
    client = None
    try:
        server = tracker.popen(
            ["iperf3", "-s", "-1", "-p", str(port)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        processes.append(server)
        if not wait_for_port(tracker, port):
            raise RuntimeError(f"iperf3 server did not listen on port {port}")

        client = client_host.popen(
            client_args(tracker.IP(), port, secs, reverse, omit),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        processes.append(client)
        output, _ = client.communicate(timeout=secs + 15)
        if client.returncode != 0:
            raise RuntimeError(f"iperf3 client exited {client.returncode}: {output[-500:]}")
        measurement = parse_iperf_json(output)
        measurement["client"] = client_host.name
        measurement["port"] = port
        measurement["reverse"] = reverse
        return measurement
    except Exception as exc:  # preserve one test failure and continue the suite
        return {
            "client": client_host.name,
            "port": port,
            "reverse": reverse,
            "error": str(exc),
            "bits_per_second": None,
            "retransmits": None,
        }
    finally:
        stop_process(server)
        stop_process(client)


def run_concurrent(tracker, seed, leechers, first_port, secs, processes):
    servers = []
    clients = []
    results = []
    hosts = [seed, *leechers]
    try:
        for offset, _host in enumerate(hosts):
            port = first_port + offset
            server = tracker.popen(
                ["iperf3", "-s", "-1", "-p", str(port)],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            servers.append(server)
            processes.append(server)
        for offset in range(len(hosts)):
            port = first_port + offset
            if not wait_for_port(tracker, port):
                raise RuntimeError(f"iperf3 server did not listen on port {port}")

        for offset, host in enumerate(hosts):
            port = first_port + offset
            client = host.popen(
                client_args(tracker.IP(), port, secs),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            clients.append((host, port, client))
            processes.append(client)

        for host, port, client in clients:
            output, _ = client.communicate(timeout=secs + 15)
            if client.returncode != 0:
                raise RuntimeError(
                    f"{host.name} concurrent iperf3 exited {client.returncode}: {output[-500:]}"
                )
            measurement = parse_iperf_json(output)
            measurement.update({"client": host.name, "port": port, "reverse": False})
            results.append(measurement)
        return results
    except Exception as exc:
        return [{"error": str(exc), "bits_per_second": None, "retransmits": None}]
    finally:
        for _host, _port, client in clients:
            stop_process(client)
        for server in servers:
            stop_process(server)


def rtt_summary(output):
    times = [float(value) for value in re.findall(r"time[=<]([0-9.]+)\s*ms", output)]
    if not times:
        raise ValueError("ping produced no RTT samples")
    ordered = sorted(times)
    p95_index = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return {
        "samples": len(ordered),
        "median_ms": statistics.median(ordered),
        "p95_ms": ordered[p95_index],
        "max_ms": ordered[-1],
    }


def run_latency_under_load(tracker, l1, port, secs, processes):
    server = ping = client = None
    try:
        server = tracker.popen(
            ["iperf3", "-s", "-1", "-p", str(port)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        processes.append(server)
        if not wait_for_port(tracker, port):
            raise RuntimeError(f"iperf3 server did not listen on port {port}")

        ping_count = max(5, math.ceil(secs / 0.2))
        ping = l1.popen(
            ["ping", "-n", "-i", "0.2", "-c", str(ping_count), tracker.IP()],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        processes.append(ping)
        client = l1.popen(
            client_args(tracker.IP(), port, secs),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        processes.append(client)
        iperf_output, _ = client.communicate(timeout=secs + 15)
        ping_output, _ = ping.communicate(timeout=secs + 15)
        if client.returncode != 0:
            raise RuntimeError(f"latency-load iperf3 failed: {iperf_output[-500:]}")
        if ping.returncode != 0:
            raise RuntimeError(f"ping failed: {ping_output[-500:]}")
        summary = rtt_summary(ping_output)
        summary["pass"] = summary["median_ms"] < 100
        summary["upload"] = parse_iperf_json(iperf_output)
        return summary
    except Exception as exc:
        return {"pass": False, "error": str(exc)}
    finally:
        stop_process(client)
        stop_process(ping)
        stop_process(server)


def within_band(measurement, cap_mbps, low=0.90, high=1.08):
    rate = measurement.get("bits_per_second")
    measurement["cap_mbps"] = cap_mbps
    measurement["pass"] = rate is not None and low * cap_mbps * 1e6 <= rate <= high * cap_mbps * 1e6
    return measurement


def run_suite(tracker, seed, leechers, secs, processes):
    suite = {"tests": [], "concurrent_uploads": [], "latency_under_load": {}}
    suite["tests"].append(
        within_band(run_single(tracker, seed, IPERF_BASE_PORT, secs, processes), 20)
    )
    suite["tests"].append(
        within_band(run_single(tracker, leechers[0], IPERF_BASE_PORT + 1, secs, processes), 5)
    )

    download = run_single(
        tracker, leechers[0], IPERF_BASE_PORT + 2, secs, processes, reverse=True
    )
    rate = download.get("bits_per_second")
    download["minimum_mbps"] = 100
    download["pass"] = rate is not None and rate >= 100e6
    suite["tests"].append(download)

    concurrent = run_concurrent(
        tracker, seed, leechers, IPERF_BASE_PORT + 3, secs, processes
    )
    for measurement in concurrent:
        cap = 20 if measurement.get("client") == "seed" else 5
        within_band(measurement, cap)
    suite["concurrent_uploads"] = concurrent

    latency_port = IPERF_BASE_PORT + 3 + len(leechers) + 1
    suite["latency_under_load"] = run_latency_under_load(
        tracker, leechers[0], latency_port, secs, processes
    )
    return suite


def uploads_below_90(suite):
    measurements = list(suite["tests"][:2]) + suite["concurrent_uploads"]
    return [
        result
        for result in measurements
        if result.get("bits_per_second") is None
        or result["bits_per_second"] < 0.90 * result.get("cap_mbps", 0) * 1e6
    ]


def apply_offload_fix(hosts):
    changed = []
    for host in hosts:
        intf = host.defaultIntf().name
        output = host.cmd(f"ethtool -K {intf} tso off gso off gro off 2>&1")
        changed.append({"host": host.name, "interface": intf, "output": output.strip()})
    return changed


def qdisc_for(host):
    intf = host.defaultIntf().name
    return {"host": host.name, "interface": intf, "qdisc": host.cmd(f"tc qdisc show dev {intf}").strip()}


def print_suite(suite, qdiscs, offload_fix, offload_fix_needed):
    print(f"{'TEST':<29} {'Mbps':>10} {'retrans':>10} {'RESULT':>10}")
    for result in suite["tests"]:
        rate = result.get("bits_per_second")
        mbps = "N/A" if rate is None else f"{rate / 1e6:.2f}"
        retrans = result.get("retransmits")
        print(f"{result.get('client', 'single') + ' test':<29} {mbps:>10} {str(retrans):>10} {str(result.get('pass', False)):>10}")
    for result in suite["concurrent_uploads"]:
        rate = result.get("bits_per_second")
        mbps = "N/A" if rate is None else f"{rate / 1e6:.2f}"
        print(f"{('concurrent ' + result.get('client', 'unknown')):<29} {mbps:>10} {str(result.get('retransmits')):>10} {str(result.get('pass', False)):>10}")
    latency = suite["latency_under_load"]
    print(
        "latency under load: "
        f"median={latency.get('median_ms', 'N/A')} ms "
        f"p95={latency.get('p95_ms', 'N/A')} ms "
        f"max={latency.get('max_ms', 'N/A')} ms "
        f"retrans={latency.get('upload', {}).get('retransmits', 'N/A')} "
        f"pass={latency.get('pass', False)}"
    )
    for item in qdiscs:
        print(f"tc qdisc {item['host']} ({item['interface']}): {item['qdisc']}")
    if offload_fix:
        outcome = "required" if offload_fix_needed else "attempted but did not restore the upload caps"
        print(
            f"OFFLOAD_FIX: {outcome}; disabled TSO/GSO/GRO on "
            + ", ".join(x["host"] for x in offload_fix)
        )
    else:
        print("OFFLOAD_FIX: not needed")


def suite_passes(suite):
    return (
        all(item.get("pass", False) for item in suite["tests"])
        and bool(suite["concurrent_uploads"])
        and all(item.get("pass", False) for item in suite["concurrent_uploads"])
        and suite["latency_under_load"].get("pass", False)
    )


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--n", type=int, default=4, help="number of leechers (default: 4)")
    parser.add_argument("--shaper", choices=("tbf", "htb"), default="tbf")
    parser.add_argument("--secs", type=int, default=10)
    args = parser.parse_args()
    if args.n < 1:
        parser.error("--n must be at least 1")
    if args.secs <= 2:
        parser.error("--secs must be greater than 2 seconds for the iperf3 omit period")
    return args


def main():
    args = parse_args()
    try:
        require_root()
    except PermissionError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    net = None
    processes = []
    offload_fix = []
    offload_fix_needed = False
    result = {
        "n": args.n,
        "shaper": args.shaper,
        "secs": args.secs,
        "tests": [],
        "concurrent_uploads": [],
        "latency_under_load": {},
        "offload_fix": offload_fix,
    }
    try:
        net, tracker, seed, leechers = build(args.n, args.shaper)
        net.start()
        suite = run_suite(tracker, seed, leechers, args.secs, processes)

        # If an upload is below 90% of its configured cap, disable host offloads
        # and repeat the measurements to check whether segmentation was the cause.
        low_uploads = uploads_below_90(suite)
        if args.shaper == "tbf" and low_uploads:
            offload_fix = apply_offload_fix([seed, *leechers])
            suite = run_suite(tracker, seed, leechers, args.secs, processes)
            offload_fix_needed = not uploads_below_90(suite)

        result.update(suite)
        result["offload_fix"] = offload_fix
        result["offload_fix_needed"] = offload_fix_needed
        result["qdiscs"] = [qdisc_for(seed), qdisc_for(leechers[0])]
        result["pass"] = suite_passes(suite)
    except KeyboardInterrupt:
        result["pass"] = False
        result["error"] = "interrupted"
    except Exception as exc:
        result["pass"] = False
        result["error"] = str(exc)
    finally:
        for process in processes:
            stop_process(process)
        if net is not None:
            try:
                net.stop()
            except Exception as exc:
                result["pass"] = False
                result["cleanup_error"] = str(exc)

    RESULT_PATH.parent.mkdir(parents=True, exist_ok=True)
    RESULT_PATH.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print_suite(
        result,
        result.get("qdiscs", []),
        result.get("offload_fix", []),
        result.get("offload_fix_needed", False),
    )
    status = "PASS" if result.get("pass") else "FAIL"
    print(f"RESULT: {status}")
    return 0 if result.get("pass") else 1


if __name__ == "__main__":
    raise SystemExit(main())

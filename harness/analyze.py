#!/usr/bin/env python3
"""Aggregate valid benchmark runs into summary.csv and report figures."""

import argparse
import csv
import json
import math
from pathlib import Path
import re
import statistics
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

from bounds import d_cs, d_p2p


ROOT = Path(__file__).resolve().parent.parent
PIECE_BYTES = 262_144
RUN_DIR_RE = re.compile(r"^(cs|p2p)_N(\d+)_run(\d+)$")


def theoretical_bound(mode, n):
    return d_cs(n) if mode == "cs" else d_p2p(n)


def mean_std(values):
    if not values:
        return None, None
    mean = float(statistics.mean(values))
    std = float(statistics.stdev(values)) if len(values) > 1 else 0.0
    return mean, std


def load_jsonl(path):
    events = []
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            if line.strip():
                events.append(json.loads(line))
    return events


def last_stats_at_or_before(events, cutoff_ns=None):
    stats = [ev for ev in events if ev.get("ev") == "stats"]
    if not stats:
        return None
    if cutoff_ns is not None:
        eligible = [ev for ev in stats if ev["t_ns"] <= cutoff_ns]
        if eligible:
            return eligible[-1]
    return stats[-1]


def peer_throughput_series(events, t0_ns, complete_ns):
    """Return (times_s, mbps) from consecutive stats lines per LOGSPEC.md section 7."""
    start_ev = next((ev for ev in events if ev.get("ev") == "start"), None)
    if start_ev is None:
        return [], []
    stats = [ev for ev in events if ev.get("ev") == "stats"]
    prev_t = start_ev["t_ns"]
    prev_bytes = 0
    times = []
    rates = []
    for ev in stats:
        t_ns = ev["t_ns"]
        if complete_ns is not None and t_ns > complete_ns + 1_000_000_000:
            break
        dt_s = (t_ns - prev_t) / 1e9
        down_bytes = ev["down_bytes"]
        # Skip sub-0.2s shutdown flush ticks that would artificially spike rate.
        if dt_s >= 0.2:
            rate_mbps = (down_bytes - prev_bytes) * 8.0 / (dt_s * 1e6)
            times.append((t_ns - t0_ns) / 1e9)
            rates.append(max(0.0, rate_mbps))
        prev_t = t_ns
        prev_bytes = down_bytes
        if complete_ns is not None and t_ns >= complete_ns:
            break
    return times, rates


def analyze_run(run_dir, mode, n, run_num):
    """Parse one run directory; return None if invalid or incomplete."""
    meta_path = run_dir / "meta.json"
    if not meta_path.is_file():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if meta.get("valid") is not True:
        return None

    seed_path = run_dir / "seed.jsonl"
    leecher_paths = [run_dir / f"l{i}.jsonl" for i in range(1, n + 1)]
    if not seed_path.is_file() or not all(p.is_file() for p in leecher_paths):
        return None

    seed_events = load_jsonl(seed_path)
    leecher_events = [load_jsonl(p) for p in leecher_paths]

    start_times = []
    complete_times = []
    for events in leecher_events:
        starts = [ev["t_ns"] for ev in events if ev.get("ev") == "start"]
        completes = [ev["t_ns"] for ev in events if ev.get("ev") == "complete"]
        if len(starts) != 1 or len(completes) != 1:
            return None
        start_times.append(starts[0])
        complete_times.append(completes[0])

    t0_ns = min(start_times)
    t_end_ns = max(complete_times)
    d_seconds = (t_end_ns - t0_ns) / 1e9
    bound_s = theoretical_bound(mode, n)

    seed_stats = last_stats_at_or_before(seed_events, t_end_ns)
    seed_up = seed_stats["up_bytes"] if seed_stats else 0

    leecher_down_at_end = 0
    wire_overheads = []
    hash_fails = 0
    peer_series = []
    piece_ok_times = []

    for events, complete_ns in zip(leecher_events, complete_times):
        st_end = last_stats_at_or_before(events, t_end_ns)
        if st_end:
            leecher_down_at_end += st_end["down_bytes"]
        st_last = last_stats_at_or_before(events)
        if st_last and st_last["down_bytes"] > 0:
            wire_overheads.append((st_last["down_wire"] - st_last["down_bytes"]) / st_last["down_bytes"])
        hash_fails += sum(1 for ev in events if ev.get("ev") == "hash_fail")
        peer_series.append(peer_throughput_series(events, t0_ns, complete_ns))
        piece_ok_times.extend((ev["t_ns"] - t0_ns) / 1e9 for ev in events if ev.get("ev") == "piece_ok")

    offload = 1.0 - (seed_up / leecher_down_at_end) if leecher_down_at_end > 0 else 0.0
    if mode == "cs":
        # Per LOGSPEC.md, offload ratio in CS mode is 0 by construction (clamping tiny teardown skew).
        offload = 0.0 if abs(offload) < 0.05 else offload

    seed_sent = [ev["idx"] for ev in seed_events if ev.get("ev") == "piece_sent"]
    dup_seed_uploads = len(seed_sent) - len(set(seed_sent))

    return {
        "mode": mode,
        "n": n,
        "run": run_num,
        "D": d_seconds,
        "bound_s": bound_s,
        "gap": d_seconds / bound_s,
        "offload": offload,
        "wire_overhead": statistics.mean(wire_overheads) if wire_overheads else 0.0,
        "hash_fails": hash_fails,
        "wasted_bytes": hash_fails * PIECE_BYTES,
        "dup_seed_uploads": dup_seed_uploads,
        "peer_series": peer_series,
        "piece_ok_times": sorted(piece_ok_times),
    }


def collect_runs(results_dir):
    runs = []
    if not results_dir.is_dir():
        return runs
    for entry in sorted(results_dir.iterdir()):
        if not entry.is_dir():
            continue
        match = RUN_DIR_RE.match(entry.name)
        if not match:
            continue
        mode, n_str, run_str = match.groups()
        parsed = analyze_run(entry, mode, int(n_str), int(run_str))
        if parsed is not None:
            runs.append(parsed)
    return runs


def summarize_groups(runs):
    grouped = {}
    for run in runs:
        grouped.setdefault((run["mode"], run["n"]), []).append(run)

    rows = []
    for (mode, n) in sorted(grouped, key=lambda key: (key[0], key[1])):
        items = grouped[(mode, n)]
        d_mean, d_std = mean_std([r["D"] for r in items])
        gap_mean, gap_std = mean_std([r["gap"] for r in items])
        off_mean, off_std = mean_std([r["offload"] for r in items])
        wire_mean, wire_std = mean_std([r["wire_overhead"] for r in items])
        dup_mean, dup_std = mean_std([r["dup_seed_uploads"] for r in items])
        hash_total = sum(r["hash_fails"] for r in items)
        rows.append({
            "mode": mode,
            "n": n,
            "valid_runs": len(items),
            "bound_s": items[0]["bound_s"],
            "d_mean_s": d_mean,
            "d_std_s": d_std,
            "gap_mean": gap_mean,
            "gap_std": gap_std,
            "offload_mean": off_mean,
            "offload_std": off_std,
            "wire_overhead_mean": wire_mean,
            "wire_overhead_std": wire_std,
            "hash_fails_total": hash_total,
            "wasted_bytes_total": hash_total * PIECE_BYTES,
            "dup_seed_uploads_mean": dup_mean,
            "dup_seed_uploads_std": dup_std,
        })
    return rows


def write_summary_csv(rows, out_path):
    fields = [
        "mode", "n", "valid_runs", "bound_s",
        "d_mean_s", "d_std_s", "gap_mean", "gap_std",
        "offload_mean", "offload_std",
        "wire_overhead_mean", "wire_overhead_std",
        "hash_fails_total", "wasted_bytes_total",
        "dup_seed_uploads_mean", "dup_seed_uploads_std",
    ]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            formatted = dict(row)
            for key in fields[3:]:
                if isinstance(formatted[key], float):
                    formatted[key] = f"{formatted[key]:.6f}"
            writer.writerow(formatted)


def pick_representative_runs(runs, target_n=16):
    """Pick one valid run per mode at target_n, or the largest N available for both modes."""
    available_ns = sorted({r["n"] for r in runs}, reverse=True)
    chosen_n = target_n if any(r["n"] == target_n for r in runs) else (available_ns[0] if available_ns else None)
    if chosen_n is None:
        return None, {}
    chosen = {}
    for mode in ("cs", "p2p"):
        candidates = sorted((r for r in runs if r["mode"] == mode and r["n"] == chosen_n), key=lambda r: r["run"])
        if candidates:
            chosen[mode] = candidates[0]
    return chosen_n, chosen


def plot_d_vs_n(rows, out_dir):
    fig, ax = plt.subplots(figsize=(7.5, 4.8))
    all_ns = sorted({r["n"] for r in rows})
    n_grid = np.array(all_ns, dtype=float)

    styles = {
        "cs": {"label": "Client-Server (measured)", "bound_label": "Client-Server (bound)", "color": "#d62728", "marker": "o"},
        "p2p": {"label": "P2P (measured)", "bound_label": "P2P (bound)", "color": "#1f77b4", "marker": "s"},
    }
    for mode in ("cs", "p2p"):
        st = styles[mode]
        m_rows = sorted((r for r in rows if r["mode"] == mode), key=lambda r: r["n"])
        if m_rows:
            ns = [r["n"] for r in m_rows]
            means = [r["d_mean_s"] for r in m_rows]
            stds = [r["d_std_s"] for r in m_rows]
            ax.errorbar(
                ns, means, yerr=stds, fmt=f"-{st['marker']}", color=st["color"],
                capsize=4, linewidth=2, markersize=6, label=st["label"],
            )
        bounds = [theoretical_bound(mode, int(n)) for n in n_grid]
        ax.plot(n_grid, bounds, linestyle="--", color=st["color"], alpha=0.75, linewidth=1.6, label=st["bound_label"])

    ax.set_xticks(all_ns)
    ax.set_xlabel("Number of leechers N")
    ax.set_ylabel("Distribution time D (s)")
    ax.set_title("Distribution Time vs Swarm Size N (F = 419.43 Mb)")
    ax.grid(True, linestyle=":", alpha=0.6)
    ax.legend()
    fig.tight_layout()
    fig.savefig(out_dir / "fig1_d_vs_n.png", dpi=180)
    plt.close(fig)


def plot_overhead_gap(rows, out_dir):
    fig, ax = plt.subplots(figsize=(7.2, 4.6))
    all_ns = sorted({r["n"] for r in rows})
    x = np.arange(len(all_ns))
    width = 0.35

    by_key = {(r["mode"], r["n"]): r for r in rows}
    cs_means = [by_key[("cs", n)]["gap_mean"] if ("cs", n) in by_key else 0.0 for n in all_ns]
    cs_stds = [by_key[("cs", n)]["gap_std"] if ("cs", n) in by_key else 0.0 for n in all_ns]
    p2p_means = [by_key[("p2p", n)]["gap_mean"] if ("p2p", n) in by_key else 0.0 for n in all_ns]
    p2p_stds = [by_key[("p2p", n)]["gap_std"] if ("p2p", n) in by_key else 0.0 for n in all_ns]

    ax.bar(x - width / 2, cs_means, width, yerr=cs_stds, capsize=4, color="#d62728", alpha=0.85, label="Client-Server")
    ax.bar(x + width / 2, p2p_means, width, yerr=p2p_stds, capsize=4, color="#1f77b4", alpha=0.85, label="P2P")
    ax.axhline(1.0, color="black", linestyle="--", linewidth=1.2, label="Theoretical bound (1.0x)")

    ax.set_xticks(x)
    ax.set_xticklabels([str(n) for n in all_ns])
    ax.set_xlabel("Number of leechers N")
    ax.set_ylabel("Overhead gap (D_measured / D_bound)")
    ax.set_title("Protocol Overhead Gap Relative to Kurose & Ross Lower Bound")
    ax.grid(True, axis="y", linestyle=":", alpha=0.6)
    ax.legend()
    fig.tight_layout()
    fig.savefig(out_dir / "fig2_overhead_gap.png", dpi=180)
    plt.close(fig)


def plot_throughput_over_time(runs, out_dir):
    chosen_n, chosen = pick_representative_runs(runs, target_n=16)
    if not chosen:
        return
    modes = [m for m in ("cs", "p2p") if m in chosen]
    fig, axes = plt.subplots(1, len(modes), figsize=(6.2 * len(modes), 4.5), sharey=True)
    if len(modes) == 1:
        axes = [axes]

    titles = {"cs": f"Client-Server (N={chosen_n}, run {chosen.get('cs', {}).get('run')})",
              "p2p": f"P2P (N={chosen_n}, run {chosen.get('p2p', {}).get('run')})"}
    colors = {"cs": "#d62728", "p2p": "#1f77b4"}

    for ax, mode in zip(axes, modes):
        run = chosen[mode]
        by_second = {}
        for times, rates in run["peer_series"]:
            if times:
                ax.plot(times, rates, color=colors[mode], alpha=0.22, linewidth=0.9)
            for t_s, r_mbps in zip(times, rates):
                sec = max(1, int(round(t_s)))
                by_second.setdefault(sec, []).append(r_mbps)
        if by_second:
            secs = sorted(by_second)
            means = [statistics.mean(by_second[s]) for s in secs]
            mins = [min(by_second[s]) for s in secs]
            maxs = [max(by_second[s]) for s in secs]
            ax.fill_between(secs, mins, maxs, color=colors[mode], alpha=0.14, label="Min-Max band")
            ax.plot(secs, means, color=colors[mode], linewidth=2.2, label="Mean peer rate")
        ax.set_title(titles[mode])
        ax.set_xlabel("Elapsed time (s)")
        ax.grid(True, linestyle=":", alpha=0.6)
        ax.legend(loc="upper right")

    axes[0].set_ylabel("Download throughput (Mbps)")
    fig.suptitle(f"Per-Peer Download Throughput Over Time (N={chosen_n})", y=1.02)
    fig.tight_layout()
    fig.savefig(out_dir / "fig3_throughput_n16.png", dpi=180, bbox_inches="tight")
    plt.close(fig)


def plot_seed_offload(rows, out_dir):
    fig, ax = plt.subplots(figsize=(7.0, 4.5))
    all_ns = sorted({r["n"] for r in rows})
    x = np.arange(len(all_ns))
    width = 0.35

    by_key = {(r["mode"], r["n"]): r for r in rows}
    cs_means = [by_key[("cs", n)]["offload_mean"] if ("cs", n) in by_key else 0.0 for n in all_ns]
    p2p_means = [by_key[("p2p", n)]["offload_mean"] if ("p2p", n) in by_key else 0.0 for n in all_ns]
    p2p_stds = [by_key[("p2p", n)]["offload_std"] if ("p2p", n) in by_key else 0.0 for n in all_ns]

    ax.bar(x - width / 2, cs_means, width, color="#d62728", alpha=0.85, label="Client-Server")
    bars = ax.bar(x + width / 2, p2p_means, width, yerr=p2p_stds, capsize=4, color="#1f77b4", alpha=0.85, label="P2P")
    for bar, val in zip(bars, p2p_means):
        if val > 0:
            ax.text(bar.get_x() + bar.get_width() / 2, val + 0.02, f"{val:.2f}", ha="center", va="bottom", fontsize=9)

    ax.set_xticks(x)
    ax.set_xticklabels([str(n) for n in all_ns])
    ax.set_ylim(0, 1.05)
    ax.set_xlabel("Number of leechers N")
    ax.set_ylabel("Seed offload ratio (1 - seed_up / sum(leecher_down))")
    ax.set_title("Seed Offload Ratio vs Swarm Size N")
    ax.grid(True, axis="y", linestyle=":", alpha=0.6)
    ax.legend()
    fig.tight_layout()
    fig.savefig(out_dir / "fig4_seed_offload.png", dpi=180)
    plt.close(fig)


def plot_piece_cdf(runs, out_dir):
    chosen_n, chosen = pick_representative_runs(runs, target_n=16)
    if not chosen:
        return
    fig, ax = plt.subplots(figsize=(7.2, 4.6))
    styles = {"cs": ("#d62728", "Client-Server"), "p2p": ("#1f77b4", "P2P")}
    for mode in ("cs", "p2p"):
        if mode not in chosen:
            continue
        times = chosen[mode]["piece_ok_times"]
        if not times:
            continue
        y = np.arange(1, len(times) + 1) / len(times)
        color, label = styles[mode]
        ax.plot(times, y, color=color, linewidth=2.0, label=f"{label} (N={chosen_n}, run {chosen[mode]['run']})")

    ax.set_xlabel("Elapsed time (s)")
    ax.set_ylabel("Fraction of leecher pieces verified")
    ax.set_title(f"Piece-Completion CDF Over Time (N={chosen_n})")
    ax.set_ylim(0, 1.02)
    ax.grid(True, linestyle=":", alpha=0.6)
    ax.legend()
    fig.tight_layout()
    fig.savefig(out_dir / "fig5_piece_cdf.png", dpi=180)
    plt.close(fig)


def print_summary_table(rows):
    print(
        f"{'MODE':<5} {'N':>3} {'RUNS':>5} {'BOUND':>8} {'D_MEAN±STD':>16} "
        f"{'GAP':>7} {'OFFLOAD':>8} {'WIRE_OH':>9} {'HASH_FAIL':>10} {'DUP_SEED':>9}"
    )
    for r in rows:
        d_str = f"{r['d_mean_s']:.2f}±{r['d_std_s']:.2f}"
        print(
            f"{r['mode']:<5} {r['n']:>3} {r['valid_runs']:>5} {r['bound_s']:>8.2f} "
            f"{d_str:>16} {r['gap_mean']:>7.3f} {r['offload_mean']:>8.3f} "
            f"{r['wire_overhead_mean']*100:>8.2f}% {r['hash_fails_total']:>10} "
            f"{r['dup_seed_uploads_mean']:>9.1f}"
        )


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results-dir", default="results")
    parser.add_argument("--figures-dir", default="report/figures")
    parser.add_argument("--summary-csv", default=None, help="default: <results-dir>/summary.csv")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    results_dir = Path(args.results_dir).expanduser()
    if not results_dir.is_absolute():
        results_dir = ROOT / results_dir
    figures_dir = Path(args.figures_dir).expanduser()
    if not figures_dir.is_absolute():
        figures_dir = ROOT / figures_dir
    summary_csv = Path(args.summary_csv).expanduser() if args.summary_csv else (results_dir / "summary.csv")
    if not summary_csv.is_absolute():
        summary_csv = ROOT / summary_csv

    runs = collect_runs(results_dir)
    if not runs:
        print(f"ERROR: no valid completed runs found in {results_dir}", file=sys.stderr)
        return 1

    rows = summarize_groups(runs)
    write_summary_csv(rows, summary_csv)
    figures_dir.mkdir(parents=True, exist_ok=True)
    plot_d_vs_n(rows, figures_dir)
    plot_overhead_gap(rows, figures_dir)
    plot_throughput_over_time(runs, figures_dir)
    plot_seed_offload(rows, figures_dir)
    plot_piece_cdf(runs, figures_dir)

    print_summary_table(rows)
    print(f"\nWrote {summary_csv} and 5 figures to {figures_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

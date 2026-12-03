import csv
import json
from pathlib import Path
import tempfile
import unittest

import analyze


def write_jsonl(path, events):
    path.write_text(
        "".join(json.dumps(ev) + "\n" for ev in events),
        encoding="utf-8",
    )


def make_synthetic_run(base_dir, mode, n, run_num, valid=True, t0_s=100, d_s=30.0,
                       seed_up=1000, leech_down=1000, leech_wire=1050,
                       hash_fails=0, dup_sent=0):
    run_dir = base_dir / f"{mode}_N{n}_run{run_num}"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "meta.json").write_text(
        json.dumps({"mode": mode, "n": n, "run": run_num, "valid": valid, "D": d_s}),
        encoding="utf-8",
    )

    t0_ns = int(t0_s * 1e9)
    t_end_ns = t0_ns + int(d_s * 1e9)

    seed_events = [{"t_ns": t0_ns, "peer": "seed", "ev": "start"}]
    for idx in range(2 + dup_sent):
        piece_idx = 0 if idx < 1 + dup_sent else 1
        seed_events.append({"t_ns": t0_ns + 1_000_000, "peer": "seed", "ev": "piece_sent", "idx": piece_idx, "to": "10.0.0.3:6881"})
    seed_events.append({
        "t_ns": t_end_ns, "peer": "seed", "ev": "stats",
        "down_bytes": 0, "up_bytes": seed_up, "down_wire": 100, "up_wire": seed_up + 50,
    })
    # Post-completion teardown stats must NOT be used for seed offload ratio.
    seed_events.append({
        "t_ns": t_end_ns + 500_000_000, "peer": "seed", "ev": "stats",
        "down_bytes": 0, "up_bytes": seed_up + 999999, "down_wire": 100, "up_wire": seed_up + 999999,
    })
    write_jsonl(run_dir / "seed.jsonl", seed_events)

    for i in range(1, n + 1):
        peer = f"l{i}"
        start_ns = t0_ns + (i - 1) * 100_000_000
        complete_ns = t_end_ns if i == n else t_end_ns - 1_000_000_000
        events = [
            {"t_ns": start_ns, "peer": peer, "ev": "start"},
            {
                "t_ns": start_ns + 1_000_000_000, "peer": peer, "ev": "stats",
                "down_bytes": leech_down // 2, "up_bytes": 0,
                "down_wire": leech_wire // 2, "up_wire": 100,
            },
            {"t_ns": start_ns + 1_500_000_000, "peer": peer, "ev": "piece_ok", "idx": 0, "from": "10.0.0.2:6881"},
        ]
        if i == 1:
            for _ in range(hash_fails):
                events.append({"t_ns": start_ns + 1_600_000_000, "peer": peer, "ev": "hash_fail", "idx": 1, "from": "10.0.0.2:6881"})
        events.extend([
            {
                "t_ns": complete_ns, "peer": peer, "ev": "stats",
                "down_bytes": leech_down, "up_bytes": 0,
                "down_wire": leech_wire, "up_wire": 200,
            },
            {"t_ns": complete_ns, "peer": peer, "ev": "complete"},
        ])
        write_jsonl(run_dir / f"{peer}.jsonl", events)


class AnalyzeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.results = self.root / "results"
        self.figures = self.root / "figures"

    def tearDown(self):
        self.temp.cleanup()

    def test_metrics_exclude_invalid_and_generate_outputs(self):
        make_synthetic_run(
            self.results, "p2p", 2, 1, valid=True, d_s=30.0,
            seed_up=1000, leech_down=1000, leech_wire=1050, hash_fails=1, dup_sent=2,
        )
        make_synthetic_run(
            self.results, "p2p", 2, 2, valid=True, d_s=34.0,
            seed_up=1000, leech_down=1000, leech_wire=1100, hash_fails=0, dup_sent=0,
        )
        # Invalid run must be ignored completely.
        make_synthetic_run(
            self.results, "p2p", 2, 3, valid=False, d_s=999.0,
            seed_up=999999, leech_down=1000, leech_wire=999999, hash_fails=50, dup_sent=10,
        )
        # CS run for completeness.
        make_synthetic_run(
            self.results, "cs", 2, 1, valid=True, d_s=44.0,
            seed_up=2000, leech_down=1000, leech_wire=1020, hash_fails=0, dup_sent=1,
        )

        rc = analyze.main([
            "--results-dir", str(self.results),
            "--figures-dir", str(self.figures),
        ])
        self.assertEqual(rc, 0)

        csv_path = self.results / "summary.csv"
        self.assertTrue(csv_path.is_file())
        with csv_path.open(encoding="utf-8") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(len(rows), 2)

        by_key = {(r["mode"], int(r["n"])): r for r in rows}
        p2p = by_key[("p2p", 2)]
        self.assertEqual(int(p2p["valid_runs"]), 2)
        self.assertAlmostEqual(float(p2p["d_mean_s"]), 32.0, places=5)
        self.assertAlmostEqual(float(p2p["offload_mean"]), 0.5, places=5)
        self.assertAlmostEqual(float(p2p["wire_overhead_mean"]), 0.075, places=5)
        self.assertEqual(int(p2p["hash_fails_total"]), 1)
        self.assertEqual(int(p2p["wasted_bytes_total"]), 262144)
        self.assertAlmostEqual(float(p2p["dup_seed_uploads_mean"]), 1.0, places=5)

        cs = by_key[("cs", 2)]
        self.assertEqual(int(cs["valid_runs"]), 1)
        self.assertAlmostEqual(float(cs["offload_mean"]), 0.0, places=5)

        for name in (
            "fig1_d_vs_n.png",
            "fig2_overhead_gap.png",
            "fig3_throughput_n16.png",
            "fig4_seed_offload.png",
            "fig5_piece_cdf.png",
        ):
            fig_path = self.figures / name
            self.assertTrue(fig_path.is_file(), f"missing figure {name}")
            self.assertGreater(fig_path.stat().st_size, 1000)


if __name__ == "__main__":
    unittest.main()

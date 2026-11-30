import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import run_matrix


ROOT = Path(__file__).resolve().parent.parent
FAKE_RUNNER = ROOT / "harness" / "fake_run_one.py"


class MatrixRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.results = Path(self.temp.name) / "results"
        self._fake_plan = os.environ.get("FAKE_PLAN")
        os.environ.pop("FAKE_PLAN", None)

    def tearDown(self):
        if self._fake_plan is None:
            os.environ.pop("FAKE_PLAN", None)
        else:
            os.environ["FAKE_PLAN"] = self._fake_plan
        self.temp.cleanup()

    def invoke(self, *extra, ns="2", modes="cs", reps="1"):
        args = [
            "--ns", ns,
            "--modes", modes,
            "--reps", reps,
            "--results-dir", str(self.results),
            "--runner", str(FAKE_RUNNER),
            "--max-retries", "2",
            "--cooldown", "0",
            "--allow-dirty",
            *extra,
        ]
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = run_matrix.main(args)
        return code, output.getvalue()

    def attempt_records(self):
        path = self.results / "_attempts.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    def test_plan_is_deterministic_and_shuffled_by_round(self):
        first = run_matrix.make_plan([2, 4, 8, 16], ["cs", "p2p"], 3, 1)
        second = run_matrix.make_plan([2, 4, 8, 16], ["cs", "p2p"], 3, 1)
        self.assertEqual(first, second)
        for rep in range(1, 4):
            round_items = [item for item in first if item["rep"] == rep]
            self.assertEqual(len(round_items), 8)
            self.assertEqual(
                {(item["n"], item["mode"]) for item in round_items},
                {(n, mode) for n in (2, 4, 8, 16) for mode in ("cs", "p2p")},
            )

    def test_resume_skips_valid_run(self):
        self.assertEqual(self.invoke()[0], 0)
        code, output = self.invoke()
        self.assertEqual(code, 0)
        self.assertIn("skip", output)
        self.assertEqual(len(self.attempt_records()), 1)

    def test_retries_and_archives_each_invalid_attempt(self):
        os.environ["FAKE_PLAN"] = json.dumps({"*": "timeout"})
        code, _ = self.invoke()
        self.assertEqual(code, 1)
        self.assertEqual(len(self.attempt_records()), 3)
        archived = list((self.results / "_failed").glob("cs_N2_run1_attempt*"))
        self.assertEqual(len(archived), 3)

    def test_permanent_failure_is_recorded_and_matrix_continues(self):
        # With this fixed seed, N=4 is first and N=2 follows it.
        os.environ["FAKE_PLAN"] = json.dumps({"cs_N4_run1:*": "caps"})
        code, _ = self.invoke(ns="2,4")
        self.assertEqual(code, 1)
        records = self.attempt_records()
        self.assertEqual(len(records), 4)
        self.assertEqual([record["reason"] for record in records[:3]], ["caps"] * 3)
        self.assertEqual(records[3]["name"], "cs_N2_run1")
        self.assertTrue((self.results / "cs_N2_run1" / "meta.json").is_file())

    def test_hash_mismatch_aborts_without_retry(self):
        os.environ["FAKE_PLAN"] = json.dumps({"*": "hash_mismatch"})
        code, _ = self.invoke()
        self.assertEqual(code, 3)
        self.assertEqual(len(self.attempt_records()), 1)

    def test_circuit_breaker_counts_consecutive_invalid_attempts(self):
        os.environ["FAKE_PLAN"] = json.dumps({"*": "timeout"})
        code, _ = self.invoke(ns="2,4")
        self.assertEqual(code, 5)
        self.assertEqual(len(self.attempt_records()), 4)

    def test_below_bound_aborts_and_archives(self):
        os.environ["FAKE_PLAN"] = json.dumps({"*": "below_bound"})
        code, _ = self.invoke()
        self.assertEqual(code, 4)
        record, = self.attempt_records()
        self.assertFalse(record["valid"])
        self.assertEqual(record["reason"], "below_bound")
        self.assertTrue((self.results / "_failed" / "cs_N2_run1_attempt1").exists())

    def test_saved_plan_mismatch_refuses_resume(self):
        self.assertEqual(self.invoke()[0], 0)
        code, output = self.invoke("--seed", "2")
        self.assertEqual(code, 2)
        self.assertIn("does not match", output)

    def test_fingerprint_mismatch_refuses_existing_valid_run(self):
        run_dir = self.results / "cs_N2_run1"
        run_dir.mkdir(parents=True)
        (run_dir / "meta.json").write_text(
            json.dumps({"valid": True, "fingerprint": "old"}), encoding="utf-8"
        )
        code, output = self.invoke()
        self.assertEqual(code, 2)
        self.assertIn("fingerprint", output)
        self.assertIn("move old results", output)

    def test_dirty_tracked_source_refuses_without_override(self):
        args = [
            "--ns", "2", "--modes", "cs", "--reps", "1",
            "--results-dir", str(self.results), "--runner", str(FAKE_RUNNER),
        ]
        output = io.StringIO()
        with mock.patch.object(run_matrix, "tracked_changes", return_value=["cmd/client/main.go"]), \
             mock.patch.object(run_matrix, "stale_binaries", return_value=[]), \
             contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = run_matrix.main(args)
        self.assertEqual(code, 2)
        self.assertIn("--allow-dirty", output.getvalue())
if __name__ == "__main__":
    unittest.main()

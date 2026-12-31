import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from ops.perf_gate import DEFAULT_BUDGETS, evaluate_gate, format_markdown

GATE_SCRIPT = Path(__file__).resolve().parent.parent / "ops" / "perf_gate.py"


class SingleModePerfGateTests(unittest.TestCase):
    """Single standard same-runner ABBA mode across all 20 metrics."""

    METRIC = "full_index"
    LIMIT = 62.898
    BASE_MS = 95.84  # slower runner: base itself is over the absolute ceiling
    FORMERLY_AB_OFF = {  # (base, candidate) medians from run 52970890691
        "node_concurrent_pagination_12": (21.89, 22.32),
        "format_indented_index": (144.26, 144.41),
        "format_reordered_index": (87.2, 85.93),
        "legacy_cache_upgrade": (97.33, 97.2),
        "post_upgrade_delta_index": (6.35, 6.46),
    }

    @classmethod
    def setUpClass(cls):
        cls.cfg = json.loads(DEFAULT_BUDGETS.read_text())
        cls.scale = cls.cfg["scales"]["standard"]

    def result_at_limits(self, scale_cfg=None):
        sc = self.scale if scale_cfg is None else scale_cfg
        return {
            "digests": sc["goldenDigests"],
            "peakRssMiB": sc["maxPeakRssMiB"],
            "pythonRssMiB": 0,
            "figscanRssMiB": 0,
            "snapshotMiB": 0,
            "disk": {
                "fullIndexMiB": sc["maxFullIndexMiB"],
                "deltaIndexKiB": sc["maxDeltaIndexKiB"],
            },
            "mediansMs": {},
            "statsMs": {},
            "hardening": {
                "concurrentPagination": {
                    "ok": 12,
                    "total": 12,
                    "fail": 0,
                    "stitchedExactMatch": True,
                    "fdDelta": 0,
                },
            },
        }

    def make(self, wall):
        res = self.result_at_limits()
        res["mediansMs"] = {self.METRIC: wall}
        res["statsMs"] = {self.METRIC: {"p95": wall, "iqr": 0}}
        return res

    def make_multi(self, values):
        res = self.result_at_limits()
        res["mediansMs"] = dict(values)
        res["statsMs"] = {m: {"p95": v, "iqr": 0} for m, v in values.items()}
        return res

    def test_budget_schema_is_single_standard_mode_without_ab_opt_outs(self):
        self.assertEqual(list(self.cfg["scales"]), ["standard"])
        metrics = self.scale["metrics"]
        self.assertEqual(len(metrics), 20)
        for name, budget in metrics.items():
            with self.subTest(metric=name):
                self.assertNotIn("strictMaxMs", budget)
                self.assertNotIn("strictMinSpeedup", budget)
                self.assertNotEqual(budget.get("abGate"), False)
                self.assertGreater(budget.get("maxRegressionPct", 0), 0)

    def test_resource_budgets_keep_tighter_limits_with_and_without_base(self):
        base = self.result_at_limits()
        self.assertEqual(base["peakRssMiB"], 170.0)
        self.assertEqual(base["disk"], {"fullIndexMiB": 8.789, "deltaIndexKiB": 38.83})
        for ab_base in (None, base):
            with self.subTest(has_base=ab_base is not None):
                at_limit = self.result_at_limits()
                self.assertEqual(evaluate_gate(self.cfg, self.scale, at_limit, ab_base=ab_base)[1], [])

                over = self.result_at_limits()
                over["peakRssMiB"] = 170.01
                over["disk"] = {"fullIndexMiB": 8.7891, "deltaIndexKiB": 38.831}
                self.assertEqual(
                    evaluate_gate(self.cfg, self.scale, over, ab_base=ab_base)[1],
                    [
                        "combined peak RSS 170.01 MiB exceeds budget 170.0 MiB",
                        "full index disk 8.7891 MiB exceeds budget 8.789 MiB",
                        "delta index disk 38.831 KiB exceeds budget 38.83 KiB",
                    ],
                )

    def test_fd_budget_override_and_fallback(self):
        legacy = {key: value for key, value in self.scale.items() if key != "maxFdDelta"}
        self.assertEqual(self.scale["maxFdDelta"], 0)
        for name, scale, cap in (("standard", self.scale, 0), ("legacy", legacy, 4)):
            with self.subTest(scale=name):
                result = self.result_at_limits(scale)
                pagination = result["hardening"]["concurrentPagination"]
                pagination["fdDelta"] = cap
                self.assertEqual(evaluate_gate(self.cfg, scale, result)[1], [])
                pagination["fdDelta"] += 1
                self.assertEqual(
                    evaluate_gate(self.cfg, scale, result)[1],
                    [f"FD leak detected during concurrent pagination: delta={cap + 1} > {cap}"],
                )

    def test_equal_to_slow_base_passes_with_absolute_advisory(self):
        base = self.make(self.BASE_MS)
        rows, failures, diag = evaluate_gate(self.cfg, self.scale, self.make(self.BASE_MS), ab_base=base)
        self.assertEqual(failures, [])
        self.assertEqual(rows[0]["status"], "PASS")
        self.assertTrue(rows[0]["absOverBudget"])
        self.assertEqual(rows[0]["absGateMode"], "advisory")
        self.assertEqual(rows[0]["budgetMs"], self.LIMIT)
        self.assertEqual(
            diag["absoluteAdvisories"],
            [f"{self.METRIC}: {self.BASE_MS} ms exceeds budget {self.LIMIT} ms"],
        )
        report = format_markdown(
            "standard",
            self.make(self.BASE_MS),
            rows,
            failures,
            ab_base=base,
            advisories=diag["absoluteAdvisories"],
        )
        self.assertIn("same-runner-abba", report)
        self.assertIn("ABSOLUTE BUDGET ADVISORIES", report)
        self.assertIn("abs exceeded, advisory", report)
        self.assertIn("GATE PASSED", report)

    def test_small_fluctuation_within_tolerance_passes(self):
        base = self.make(self.BASE_MS)
        for cand in (self.BASE_MS * 0.9, self.BASE_MS * 1.10, self.BASE_MS * 1.17):
            with self.subTest(cand=cand):
                self.assertEqual(
                    evaluate_gate(self.cfg, self.scale, self.make(cand), ab_base=base)[1], []
                )

    def test_relative_regression_beyond_tolerance_fails_and_triggers_retest(self):
        base = self.make(self.BASE_MS)
        cand = self.BASE_MS * 1.19  # > 18% and > +4 ms
        rows, failures, diag = evaluate_gate(self.cfg, self.scale, self.make(cand), ab_base=base)
        self.assertEqual(len(failures), 1)
        self.assertIn("A/B wall regression in full_index", failures[0])
        self.assertEqual(rows[0]["status"], "FAIL")
        self.assertEqual(diag["abOnlyFailures"], [self.METRIC])

    def test_formerly_ab_off_metrics_pass_on_slow_base_and_catch_2x_regression(self):
        base = self.make_multi({m: v[0] for m, v in self.FORMERLY_AB_OFF.items()})
        cand = self.make_multi({m: v[1] for m, v in self.FORMERLY_AB_OFF.items()})
        rows, failures, diag = evaluate_gate(self.cfg, self.scale, cand, ab_base=base)
        self.assertEqual(failures, [])
        self.assertEqual({r["absGateMode"] for r in rows}, {"advisory"})
        self.assertEqual(len(diag["absoluteAdvisories"]), len(self.FORMERLY_AB_OFF))

        for name, (base_ms, _) in self.FORMERLY_AB_OFF.items():
            with self.subTest(regressed_metric=name):
                regressed = self.make_multi(
                    {m: (base_ms * 2.0 if m == name else v[1]) for m, v in self.FORMERLY_AB_OFF.items()}
                )
                reg_rows, reg_failures, reg_diag = evaluate_gate(
                    self.cfg, self.scale, regressed, ab_base=base
                )
                self.assertEqual(len(reg_failures), 1)
                self.assertIn(f"A/B wall regression in {name}", reg_failures[0])
                self.assertEqual(reg_diag["abOnlyFailures"], [name])
                row = next(r for r in reg_rows if r["metric"] == name)
                self.assertEqual(row["status"], "FAIL")

    def test_missing_base_median_and_no_base_enforce_absolute_ceiling(self):
        empty_base = self.result_at_limits()
        rows, failures, diag = evaluate_gate(
            self.cfg, self.scale, self.make(self.BASE_MS), ab_base=empty_base
        )
        self.assertEqual(
            failures, [f"{self.METRIC}: {self.BASE_MS} ms exceeds budget {self.LIMIT} ms"]
        )
        self.assertEqual(rows[0]["absGateMode"], "enforced")
        self.assertTrue(rows[0]["absOverBudget"])
        self.assertEqual(diag["absoluteAdvisories"], [])

        # Without ab_base at all, exact decimal budget precision is enforced.
        _, ok_failures, ok_diag = evaluate_gate(self.cfg, self.scale, self.make(62.898))
        self.assertEqual(ok_failures, [])
        self.assertNotIn("absoluteAdvisories", ok_diag)
        _, over_failures, _ = evaluate_gate(self.cfg, self.scale, self.make(62.8981))
        self.assertEqual(over_failures, ["full_index: 62.8981 ms exceeds budget 62.898 ms"])

    def test_resource_ceilings_and_correctness_stay_enforced(self):
        result = self.make(self.BASE_MS)
        result["peakRssMiB"] = self.scale["maxPeakRssMiB"] + 0.01
        result["digests"] = {name: "0" * 64 for name in self.scale["goldenDigests"]}
        failures = evaluate_gate(
            self.cfg, self.scale, result, ab_base=self.make(self.BASE_MS)
        )[1]
        self.assertTrue(any("combined peak RSS" in f for f in failures))
        self.assertTrue(any("SHA-256 mismatch" in f for f in failures))

    @unittest.skipUnless(
        os.environ.get("PERF_T18_REPORT"), "set PERF_T18_REPORT to run 52970890691 replay"
    )
    def test_replay_run_52970890691_report(self):
        report = json.loads(Path(os.environ["PERF_T18_REPORT"]).read_text())
        rows, failures, diag = evaluate_gate(
            self.cfg, self.scale, report["candidate"], ab_base=report["baseline"]
        )
        self.assertEqual(failures, [])
        self.assertEqual(len(rows), 20)
        self.assertEqual(len(diag["absoluteAdvisories"]), 20)
        self.assertEqual(diag["abOnlyFailures"], [])

    def test_cli_rejects_removed_mode_flags(self):
        ok = subprocess.run(
            [sys.executable, str(GATE_SCRIPT), "--help"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(ok.returncode, 0)
        for flag in ("--strict", "--relative-gate", "--scale"):
            self.assertNotIn(flag, ok.stdout)
        for args in (["--strict"], ["--relative-gate"], ["--scale", "quick"]):
            with self.subTest(args=args):
                proc = subprocess.run(
                    [sys.executable, str(GATE_SCRIPT), *args],
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("unrecognized arguments", proc.stderr)

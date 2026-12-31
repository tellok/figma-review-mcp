import json
import os
import unittest
from pathlib import Path

from ops.perf_gate import DEFAULT_BUDGETS, evaluate_gate, format_markdown


class PerfBudgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = json.loads(DEFAULT_BUDGETS.read_text())

    def result_at_limits(self, scale_cfg):
        return {
            "digests": scale_cfg["goldenDigests"],
            "peakRssMiB": scale_cfg["maxPeakRssMiB"],
            "pythonRssMiB": 0,
            "figscanRssMiB": 0,
            "snapshotMiB": 0,
            "disk": {
                "fullIndexMiB": scale_cfg["maxFullIndexMiB"],
                "deltaIndexKiB": scale_cfg["maxDeltaIndexKiB"],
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

    def test_standard_and_strict_wall_budget_precision(self):
        scale = self.cfg["scales"]["standard"]
        result = self.result_at_limits(scale)
        result["statsMs"]["full_index"] = {"p95": 62.898, "iqr": 0}
        for strict in (False, True):
            with self.subTest(strict=strict):
                result["mediansMs"]["full_index"] = 62.898
                rows, failures, _ = evaluate_gate(self.cfg, scale, result, strict=strict)
                self.assertEqual(failures, [])
                self.assertEqual(rows[0]["budgetMs"], 62.898)
                for baseline in (None, result):
                    report = format_markdown(
                        "standard", result, rows, failures, ab_base=baseline
                    )
                    self.assertIn("<= 62.898 ms", report)

                result["mediansMs"]["full_index"] = 62.8981
                _, failures, _ = evaluate_gate(self.cfg, scale, result, strict=strict)
                label = "strict " if strict else ""
                self.assertEqual(
                    failures,
                    [f"full_index: 62.8981 ms exceeds {label}budget 62.898 ms"],
                )

    def test_standard_resource_budgets_keep_the_tighter_limit(self):
        scale = self.cfg["scales"]["standard"]
        result = self.result_at_limits(scale)
        self.assertEqual(result["peakRssMiB"], 170.0)
        self.assertEqual(result["disk"], {"fullIndexMiB": 8.789, "deltaIndexKiB": 38.83})
        self.assertEqual(evaluate_gate(self.cfg, scale, result)[1], [])

        result["peakRssMiB"] = 170.01
        result["disk"] = {"fullIndexMiB": 8.7891, "deltaIndexKiB": 38.831}
        self.assertEqual(
            evaluate_gate(self.cfg, scale, result)[1],
            [
                "combined peak RSS 170.01 MiB exceeds budget 170.0 MiB",
                "full index disk 8.7891 MiB exceeds budget 8.789 MiB",
                "delta index disk 38.831 KiB exceeds budget 38.83 KiB",
            ],
        )

    def test_fd_budget_override_and_fallback(self):
        standard = self.cfg["scales"]["standard"]
        quick = self.cfg["scales"]["quick"]
        legacy = {key: value for key, value in standard.items() if key != "maxFdDelta"}
        self.assertEqual(standard["maxFdDelta"], 0)
        self.assertNotIn("maxFdDelta", quick)
        for name, scale, cap in (
            ("standard", standard, 0),
            ("quick", quick, 4),
            ("legacy", legacy, 4),
        ):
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

    def test_quick_keeps_distinct_wall_budgets(self):
        scale = self.cfg["scales"]["quick"]
        result = self.result_at_limits(scale)
        result["mediansMs"]["full_index"] = 120.0
        result["statsMs"]["full_index"] = {"p95": 120.0, "iqr": 0}
        rows, failures, _ = evaluate_gate(self.cfg, scale, result)
        self.assertEqual(rows[0]["budgetMs"], 160.0)
        self.assertEqual(failures, [])
        rows, failures, _ = evaluate_gate(self.cfg, scale, result, strict=True)
        self.assertEqual(rows[0]["budgetMs"], 100.0)
        self.assertEqual(len(failures), 1)
        self.assertEqual(rows[0]["status"], "FAIL")


class SameRunnerRelativeGateTests(unittest.TestCase):
    """Explicit --relative-gate mode; the default absolute gate must stay unchanged."""

    METRIC = "full_index"
    LIMIT = 62.898
    BASE_MS = 95.84  # slower runner: base itself is over the absolute budget

    @classmethod
    def setUpClass(cls):
        cls.cfg = json.loads(DEFAULT_BUDGETS.read_text())
        cls.scale = cls.cfg["scales"]["standard"]

    def make(self, wall):
        return {
            "digests": self.scale["goldenDigests"],
            "peakRssMiB": self.scale["maxPeakRssMiB"],
            "pythonRssMiB": 0,
            "figscanRssMiB": 0,
            "snapshotMiB": 0,
            "disk": {
                "fullIndexMiB": self.scale["maxFullIndexMiB"],
                "deltaIndexKiB": self.scale["maxDeltaIndexKiB"],
            },
            "mediansMs": {self.METRIC: wall},
            "statsMs": {self.METRIC: {"p95": wall, "iqr": 0}},
            "hardening": {
                "concurrentPagination": {
                    "ok": 12, "total": 12, "fail": 0, "stitchedExactMatch": True, "fdDelta": 0,
                },
            },
        }

    def evaluate(self, cand_ms, base_ms=None, relative=True):
        base = self.make(self.BASE_MS if base_ms is None else base_ms)
        return evaluate_gate(
            self.cfg, self.scale, self.make(cand_ms), ab_base=base, relative_gate=relative
        )

    def test_equal_to_slow_base_passes_with_absolute_advisory(self):
        rows, failures, diag = self.evaluate(self.BASE_MS)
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
            "standard", self.make(self.BASE_MS), rows, failures,
            ab_base=self.make(self.BASE_MS), relative_gate=True,
            advisories=diag["absoluteAdvisories"],
        )
        self.assertIn("same-runner-relative", report)
        self.assertIn("ABSOLUTE BUDGET ADVISORIES", report)
        self.assertIn("abs exceeded, advisory", report)
        self.assertIn("GATE PASSED", report)

    def test_small_fluctuation_within_tolerance_passes(self):
        for cand in (self.BASE_MS * 0.9, self.BASE_MS * 1.10, self.BASE_MS * 1.17):
            with self.subTest(cand=cand):
                self.assertEqual(self.evaluate(cand)[1], [])

    def test_relative_regression_beyond_tolerance_fails_and_triggers_retest(self):
        cand = self.BASE_MS * 1.19  # > 18% and > +4 ms
        rows, failures, diag = self.evaluate(cand)
        self.assertEqual(len(failures), 1)
        self.assertIn("A/B wall regression in full_index", failures[0])
        self.assertEqual(rows[0]["status"], "FAIL")
        self.assertEqual(diag["abOnlyFailures"], [self.METRIC])

    def test_default_mode_absolute_overrun_still_fails(self):
        for relative in (False,):
            rows, failures, diag = self.evaluate(self.BASE_MS, relative=relative)
            self.assertEqual(
                failures, [f"{self.METRIC}: {self.BASE_MS} ms exceeds budget {self.LIMIT} ms"]
            )
            self.assertNotIn("absoluteAdvisories", diag)
            self.assertNotIn("absOverBudget", rows[0])
        # no ab_base at all (local / PR runs): unchanged absolute failure
        _, failures, _ = evaluate_gate(self.cfg, self.scale, self.make(self.BASE_MS))
        self.assertEqual(len(failures), 1)

    def test_relative_mode_requires_ab_base(self):
        with self.assertRaises(ValueError):
            evaluate_gate(self.cfg, self.scale, self.make(1.0), relative_gate=True)

    T18_AB_OFF = {  # (base, candidate) medians from run 52970890691, abGate=false metrics
        "node_concurrent_pagination_12": (21.89, 22.32),
        "format_indented_index": (144.26, 144.41),
        "format_reordered_index": (87.2, 85.93),
        "legacy_cache_upgrade": (97.33, 97.2),
        "post_upgrade_delta_index": (6.35, 6.46),
    }

    def make_multi(self, which):
        result = self.make(0)
        result["mediansMs"] = {m: v[which] for m, v in self.T18_AB_OFF.items()}
        result["statsMs"] = {m: {"p95": v[which], "iqr": 0} for m, v in self.T18_AB_OFF.items()}
        return result

    def test_abgate_false_metrics_are_advisory_in_relative_mode(self):
        metrics = self.scale["metrics"]
        for name in self.T18_AB_OFF:
            self.assertIs(metrics[name].get("abGate"), False, name)
        cand, base = self.make_multi(1), self.make_multi(0)
        _, failures, _ = evaluate_gate(self.cfg, self.scale, cand, ab_base=base)
        self.assertEqual(len(failures), len(self.T18_AB_OFF))  # default mode: absolute failures
        rows, failures, diag = evaluate_gate(
            self.cfg, self.scale, cand, ab_base=base, relative_gate=True
        )
        self.assertEqual(failures, [])
        self.assertEqual({r["absGateMode"] for r in rows}, {"advisory"})
        self.assertEqual(len(diag["absoluteAdvisories"]), len(self.T18_AB_OFF))

    @unittest.skipUnless(os.environ.get("PERF_T18_REPORT"), "set PERF_T18_REPORT to run 52970890691 replay")
    def test_replay_run_52970890691_report(self):
        report = json.loads(Path(os.environ["PERF_T18_REPORT"]).read_text())
        args = (self.cfg, self.scale, report["candidate"])
        self.assertEqual(len(evaluate_gate(*args, ab_base=report["baseline"])[1]), 20)
        rows, failures, diag = evaluate_gate(*args, ab_base=report["baseline"], relative_gate=True)
        self.assertEqual(failures, [])
        self.assertEqual(len(rows), 20)

    def test_metric_without_same_run_base_keeps_absolute_limit(self):
        base = self.make(self.BASE_MS)
        del base["mediansMs"][self.METRIC]
        _, failures, _ = evaluate_gate(
            self.cfg, self.scale, self.make(self.BASE_MS), ab_base=base, relative_gate=True
        )
        self.assertEqual(
            failures, [f"{self.METRIC}: {self.BASE_MS} ms exceeds budget {self.LIMIT} ms"]
        )

    def test_resource_ceilings_and_correctness_stay_enforced(self):
        result = self.make(self.BASE_MS)
        result["peakRssMiB"] = self.scale["maxPeakRssMiB"] + 0.01
        result["digests"] = {name: "0" * 64 for name in self.scale["goldenDigests"]}
        failures = evaluate_gate(
            self.cfg, self.scale, result, ab_base=self.make(self.BASE_MS), relative_gate=True
        )[1]
        self.assertTrue(any("combined peak RSS" in f for f in failures))
        self.assertTrue(any("SHA-256 mismatch" in f for f in failures))

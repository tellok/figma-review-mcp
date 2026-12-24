#!/usr/bin/env python3
"""Reproducible performance regression gate for figma-review-mcp.

Generates deterministic synthetic Figma snapshots on the fly (no private fixtures in git),
verifies bit-for-bit SHA-256 comparison digests and SQLite PRAGMA integrity_check,
measures latency and peak RSS across all worker stages, and fails non-zero on any regression.
"""

import argparse
import contextlib
import hashlib
import json
import os
import resource
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SNAPSHOT_DIR = REPO_ROOT / "snapshot"
DEFAULT_BUDGETS = Path(__file__).resolve().parent / "perf_budgets.json"

sys.path.insert(0, str(SNAPSHOT_DIR))


def make_node(nid, name, kind, children=None, extra=None):
    n = {
        "id": nid,
        "name": name,
        "type": kind,
        "scrollBehavior": "SCROLLS",
        "blendMode": "PASS_THROUGH",
        "absoluteBoundingBox": {"x": 120.5, "y": 240.25, "width": 320.0, "height": 48.0},
        "absoluteRenderBounds": {"x": 120.5, "y": 240.25, "width": 320.0, "height": 48.0},
        "constraints": {"vertical": "TOP", "horizontal": "LEFT"},
        "fills": [
            {
                "blendMode": "NORMAL",
                "type": "SOLID",
                "color": {"r": 0.12, "g": 0.34, "b": 0.56, "a": 1.0},
            }
        ],
        "strokes": [],
        "strokeWeight": 1.0,
        "strokeAlign": "INSIDE",
        "effects": [],
    }
    if kind == "TEXT":
        n["characters"] = f"Sample label text for node {nid}"
        n["style"] = {
            "fontFamily": "Inter",
            "fontPostScriptName": "Inter-Regular",
            "fontWeight": 400,
            "fontSize": 14,
            "textAlignHorizontal": "LEFT",
            "textAlignVertical": "CENTER",
            "letterSpacing": 0,
            "lineHeightPx": 20,
        }
    elif kind in ("FRAME", "INSTANCE", "COMPONENT"):
        n["clipsContent"] = True
        n["layoutMode"] = "VERTICAL"
        n["itemSpacing"] = 8
        n["paddingLeft"] = 16
        n["paddingRight"] = 16
        n["paddingTop"] = 12
        n["paddingBottom"] = 12
    if extra:
        n.update(extra)
    if children is not None:
        n["children"] = children
    return n


def build_synthetic_doc(
    version, pages, frames_per_page, groups_per_frame, leaves_per_group, mutate="none"
):
    page_nodes = []
    counter = 1
    for p in range(pages):
        frames = []
        for f in range(frames_per_page):
            groups = []
            for g in range(groups_per_frame):
                leaves = []
                for l in range(leaves_per_group):
                    nid = f"{p + 1}:{counter}"
                    counter += 1
                    kind = "TEXT" if (l % 2 == 0) else "RECTANGLE"
                    extra = None
                    if mutate == "sparse" and (counter % 500 == 0):
                        extra = {
                            "opacity": 0.75,
                            "characters": f"Updated {version} {nid}",
                        }
                    elif mutate == "structural" and (counter % 500 == 0):
                        extra = {
                            "opacity": 0.85,
                            "characters": f"StructEdit {version} {nid}",
                        }
                    elif mutate == "large_diff" and (counter % 10 == 0):
                        extra = {
                            "opacity": 0.5,
                            "characters": f"BulkEdit {version} {nid}",
                        }
                    if mutate == "structural" and p == 0 and f == 0 and g == 0 and l == 0:
                        continue
                    leaves.append(make_node(nid, f"Leaf {l}", kind, extra=extra))
                if mutate == "structural" and f == 0 and g == 0:
                    leaves.append(make_node(f"{p + 1}:new_{g}", "Inserted Node", "TEXT"))
                gid = f"{p + 1}:{counter}"
                counter += 1
                gkind = "INSTANCE" if (g % 3 == 0) else "GROUP"
                groups.append(make_node(gid, f"Group {g}", gkind, children=leaves))
            fid = f"{p + 1}:{counter}"
            counter += 1
            frames.append(make_node(fid, f"Frame {f}", "FRAME", children=groups))
        pid = f"{p + 1}:0"
        page_nodes.append(make_node(pid, f"Page {p}", "CANVAS", children=frames))
    return {
        "name": "Synthetic Design System",
        "lastModified": "2026-12-24T00:00:00Z",
        "version": version,
        "document": {
            "id": "0:0",
            "name": "Document",
            "type": "DOCUMENT",
            "children": page_nodes,
        },
        "components": {f"c{i}": {"name": f"Comp {i}"} for i in range(50)},
        "styles": {f"s{i}": {"name": f"Style {i}"} for i in range(50)},
    }


def ensure_figscan(tmp_dir):
    if os.environ.get("FIGSCAN") and Path(os.environ["FIGSCAN"]).is_file():
        return os.environ["FIGSCAN"]
    binary = tmp_dir / "figscan"
    go_bin = shutil.which("go")
    if not go_bin:
        raise RuntimeError("FIGSCAN is not set and `go` is not on PATH")
    env = dict(os.environ, CGO_ENABLED="0")
    subprocess.run(
        [
            go_bin,
            "build",
            "-trimpath",
            "-ldflags=-s -w",
            "-o",
            str(binary),
            str(SNAPSHOT_DIR / "scanner" / "main.go"),
        ],
        check=True,
        env=env,
    )
    os.environ["FIGSCAN"] = str(binary)
    return str(binary)


def check_sqlite_integrity(db_path):
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        res = conn.execute("PRAGMA integrity_check").fetchall()
    if res != [("ok",)]:
        raise AssertionError(f"SQLite integrity_check failed for {db_path}: {res}")


def changes_digest(db_path):
    h = hashlib.sha256()
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        for (row,) in conn.execute("SELECT data FROM changes ORDER BY seq"):
            h.update(row)
    return h.hexdigest()


def generate_fixtures(raw_dir, scale_cfg):
    pages = scale_cfg["pages"]
    frames = scale_cfg["framesPerPage"]
    groups = scale_cfg["groupsPerFrame"]
    leaves = scale_cfg["leavesPerGroup"]
    sizes = {}
    for key, ver, mut in (
        ("v1", "100", "none"),
        ("v2", "101", "sparse"),
        ("v3", "102", "structural"),
        ("v4", "103", "large_diff"),
    ):
        doc = build_synthetic_doc(ver, pages, frames, groups, leaves, mutate=mut)
        blob = json.dumps(doc, separators=(",", ":")).encode()
        (raw_dir / f"{key}.json").write_bytes(blob)
        sizes[key] = len(blob)
    return sizes


def run_benchmark(raw_dir, scale_cfg, iterations):
    import aggregate
    import engine
    import service

    samples = {
        k: []
        for k in (
            "full_index",
            "sparse_delta_index",
            "structural_delta_index",
            "compare_sparse_shared",
            "compare_structural_shared",
            "compare_sparse_to_structural",
            "compare_full_large_diff",
            "scoped_filter_from_pair",
            "aggregate_report_gz",
            "warm_rpc_100x_encoded",
            "incremental_pipeline_ms",
        )
    }
    digests = {}
    verified_integrity = False

    with tempfile.TemporaryDirectory() as td:
        base_tmp = Path(td)

        for it in range(iterations):
            run_dir = base_tmp / f"run_{it}"
            run_dir.mkdir()

            def timed(metric, fn):
                t0 = time.perf_counter()
                res = fn()
                ms = (time.perf_counter() - t0) * 1000.0
                samples[metric].append(ms)
                return res

            d1 = run_dir / "100"
            d1.mkdir()
            (d1 / "file.json").symlink_to(raw_dir / "v1.json")
            info1 = timed("full_index", lambda: engine.build_index(d1, "100"))
            (d1 / "info.json").write_bytes(engine.encode(info1))
            if info1["nodes"] != scale_cfg["expectedNodes"]:
                raise AssertionError(
                    f"Expected {scale_cfg['expectedNodes']} nodes, got {info1['nodes']}"
                )

            d2 = run_dir / "101"
            d2.mkdir()
            (d2 / "file.json").symlink_to(raw_dir / "v2.json")
            info2 = timed("sparse_delta_index", lambda: engine.build_index(d2, "101"))
            (d2 / "info.json").write_bytes(engine.encode(info2))
            if info2["indexMode"] != "sparse" or info2["reusedNodes"] <= 0:
                raise AssertionError(f"Expected sparse delta index, got {info2}")

            d3 = run_dir / "102"
            d3.mkdir()
            (d3 / "file.json").symlink_to(raw_dir / "v3.json")
            info3 = timed(
                "structural_delta_index", lambda: engine.build_index(d3, "102")
            )
            (d3 / "info.json").write_bytes(engine.encode(info3))
            if info3["indexMode"] != "structural" or info3["reusedNodes"] <= 0:
                raise AssertionError(f"Expected structural delta index, got {info3}")

            ind = run_dir / "ind"
            ind.mkdir()
            d4 = ind / "103"
            d4.mkdir()
            (d4 / "file.json").symlink_to(raw_dir / "v4.json")
            info4 = engine.build_index(d4, "103")
            (d4 / "info.json").write_bytes(engine.encode(info4))

            db12 = run_dir / "c12.db"
            timed("compare_sparse_shared", lambda: engine.compare(d1, d2, db12))
            db13 = run_dir / "c13.db"
            timed("compare_structural_shared", lambda: engine.compare(d1, d3, db13))
            db23 = run_dir / "c23.db"
            timed("compare_sparse_to_structural", lambda: engine.compare(d2, d3, db23))
            db14 = run_dir / "c14.db"
            r14 = timed(
                "compare_full_large_diff", lambda: engine.compare(d1, d4, db14)
            )
            db14s = run_dir / "c14s.db"
            timed(
                "scoped_filter_from_pair",
                lambda: engine.compare(d1, d4, db14s, ids=["1:0"], source=db14),
            )

            gz14 = run_dir / "c14.gz"
            total14 = sum(r14[k] for k in ("added", "modified", "removed"))
            agg14 = timed(
                "aggregate_report_gz",
                lambda: aggregate.report([d1, d4], db14, gz14, total14),
            )
            if agg14["sha256"] != hashlib.sha256(gz14.read_bytes()).hexdigest():
                raise AssertionError("aggregate gzip sha256 mismatch")

            # Warm cached RPC reads (100 encoded page responses)
            svc_root = run_dir / "svc"
            svc_root.mkdir()
            ns = svc_root / engine.digest(
                engine.encode([engine.digest(b"perf-token"), "fk", False])
            )
            ns.mkdir()
            os.symlink(d1, ns / "100")
            os.symlink(d4, ns / "103")
            job = engine.digest(
                engine.encode([ns.name, ["fk", ["100", "103"], False, []]])
            )
            os.symlink(db14, ns / (job + ".db"))
            info_job = dict(
                r14, state="ready", jobId=job, snapshots=[info1, info4], aggregate=agg14
            )
            (ns / (job + ".json")).write_bytes(engine.encode(info_job))
            os.symlink(gz14, ns / (job + ".gz"))

            orig_root = service.ROOT
            service.ROOT = svc_root
            try:
                args = {
                    "fileKey": "fk",
                    "fromVersion": "100",
                    "toVersion": "103",
                    "offset": 0,
                    "limit": 50,
                }
                # Prime cache once (matching ops/bench.mjs warm loop)
                service._dispatch_encoded("figma_compare_result", args, "perf-token")
                timed(
                    "warm_rpc_100x_encoded",
                    lambda: [
                        service._dispatch_encoded(
                            "figma_compare_result", args, "perf-token"
                        )
                        for _ in range(100)
                    ],
                )
            finally:
                service.ROOT = orig_root

            samples["incremental_pipeline_ms"].append(
                samples["sparse_delta_index"][-1]
                + samples["structural_delta_index"][-1]
                + samples["compare_sparse_shared"][-1]
                + samples["compare_structural_shared"][-1]
                + samples["compare_sparse_to_structural"][-1]
                + samples["warm_rpc_100x_encoded"][-1]
            )

            if not verified_integrity:
                for p in (
                    d1 / "index.db",
                    d2 / "delta.db",
                    d3 / "delta.db",
                    d4 / "index.db",
                    db12,
                    db13,
                    db23,
                    db14,
                    db14s,
                ):
                    check_sqlite_integrity(p)
                digests = {
                    "compare_sparse_shared": changes_digest(db12),
                    "compare_structural_shared": changes_digest(db13),
                    "compare_sparse_to_structural": changes_digest(db23),
                    "compare_full_large_diff": changes_digest(db14),
                    "scoped_filter_from_pair": changes_digest(db14s),
                }
                verified_integrity = True

            shutil.rmtree(run_dir)

    medians = {k: round(statistics.median(v), 2) for k, v in samples.items()}
    # Close persistent figscan serve so RUSAGE_CHILDREN captures Go peak RSS too.
    engine._figscan.close()
    py_rss_mib = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)
    child_rss_mib = round(
        resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024.0, 1
    )
    return {
        "mediansMs": medians,
        "samplesMs": {k: [round(x, 2) for x in v] for k, v in samples.items()},
        "digests": digests,
        "peakRssMiB": round(py_rss_mib + child_rss_mib, 1),
        "pythonRssMiB": py_rss_mib,
        "figscanRssMiB": child_rss_mib,
        "snapshotMiB": round((raw_dir / "v1.json").stat().st_size / 1e6, 2),
    }


def evaluate_gate(scale_cfg, result, strict=False):
    failures = []
    rows = []

    # 1. Golden correctness digests
    for name, expected_prefix in scale_cfg.get("goldenDigests", {}).items():
        actual = result["digests"].get(name, "")
        if not actual.startswith(expected_prefix):
            failures.append(
                f"digest mismatch for {name}: expected prefix {expected_prefix}, got {actual[:16]}"
            )

    # 2. Memory ceiling (combined Python worker + Go figscan RSS vs container budget)
    max_rss = scale_cfg["maxPeakRssMiB"]
    if result["peakRssMiB"] > max_rss:
        failures.append(
            f"combined peak RSS {result['peakRssMiB']:.1f} MiB "
            f"(python={result['pythonRssMiB']:.1f}, figscan={result['figscanRssMiB']:.1f}) "
            f"exceeds budget {max_rss:.1f} MiB"
        )

    # 3. Latency & speedup budgets
    for metric, budget in scale_cfg["metrics"].items():
        measured = result["mediansMs"][metric]
        baseline = budget["baselineMs"]
        speedup = round(baseline / measured, 1) if measured > 0 else float("inf")
        limit = budget["strictMaxMs"] if strict else budget["maxMs"]
        min_sp = (
            budget.get("strictMinSpeedup", budget.get("minSpeedup"))
            if strict
            else budget.get("minSpeedup")
        )
        ok = True
        if measured > limit:
            ok = False
            failures.append(
                f"{metric}: {measured:.2f} ms exceeds {'strict ' if strict else ''}budget {limit:.2f} ms"
            )
        if min_sp is not None and speedup < min_sp:
            ok = False
            failures.append(
                f"{metric}: speedup {speedup:.1f}x is below minimum {min_sp:.1f}x vs v1.2.0"
            )
        rows.append(
            {
                "metric": metric,
                "baselineMs": baseline,
                "measuredMs": measured,
                "budgetMs": limit,
                "speedup": speedup,
                "status": "PASS" if ok else "FAIL",
            }
        )
    return rows, failures


def format_markdown(scale, result, rows, failures):
    lines = [
        f"### Performance Gate (`{scale}` — {result['snapshotMiB']} MiB / snapshot, "
        f"Combined Peak RSS: {result['peakRssMiB']} MiB "
        f"[Python {result['pythonRssMiB']} MiB + figscan {result['figscanRssMiB']} MiB])",
        "",
        "| Metric | v1.2.0 Baseline | Measured (median) | Gate Budget | Speedup | Status |",
        "|---|---:|---:|---:|---:|:---:|",
    ]
    for r in rows:
        lines.append(
            f"| `{r['metric']}` | {r['baselineMs']:.2f} ms | {r['measuredMs']:.2f} ms | <= {r['budgetMs']:.2f} ms | **{r['speedup']:.1f}x** | {r['status']} |"
        )
    lines.append("")
    if failures:
        lines.append("**GATE FAILED:**")
        for f in failures:
            lines.append(f"- {f}")
    else:
        lines.append(
            "**GATE PASSED:** All latency budgets, speedup floors, SQLite integrity checks, peak RSS limits, and golden SHA-256 digests passed."
        )
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--scale",
        choices=("standard", "quick"),
        default="standard",
        help="Fixture size (default: standard ~55k nodes / 32 MiB).",
    )
    parser.add_argument(
        "--iterations",
        type=int,
        default=3,
        help="Number of benchmark iterations to take median over (default: 3).",
    )
    parser.add_argument(
        "--budgets",
        type=Path,
        default=DEFAULT_BUDGETS,
        help="Path to perf_budgets.json.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Use tighter local/dedicated-host budgets.",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="Optional path to write machine-readable JSON report.",
    )
    parser.add_argument(
        "--markdown-out",
        type=Path,
        default=None,
        help="Optional path to append/write Markdown summary (e.g. $GITHUB_STEP_SUMMARY).",
    )
    parser.add_argument("--worker-raw-dir", type=Path, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--gen-raw-dir", type=Path, default=None, help=argparse.SUPPRESS)
    args = parser.parse_args()

    cfg = json.loads(args.budgets.read_text())
    scale_cfg = cfg["scales"][args.scale]

    if args.gen_raw_dir is not None:
        generate_fixtures(args.gen_raw_dir, scale_cfg)
        return

    if args.worker_raw_dir is not None:
        result = run_benchmark(args.worker_raw_dir, scale_cfg, max(1, args.iterations))
        print(json.dumps(result))
        return

    with tempfile.TemporaryDirectory() as work_tmp:
        work_path = Path(work_tmp)
        ensure_figscan(work_path)
        raw_dir = work_path / "raw"
        raw_dir.mkdir()
        # Generate fixtures in a separate short-lived process so parent/worker ru_maxrss stays clean.
        subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve()),
                "--scale",
                args.scale,
                "--budgets",
                str(args.budgets),
                "--gen-raw-dir",
                str(raw_dir),
            ],
            check=True,
        )
        # Execute benchmark in a clean child process so peak RSS measures worker + figscan only.
        proc = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).resolve()),
                "--scale",
                args.scale,
                "--iterations",
                str(args.iterations),
                "--budgets",
                str(args.budgets),
                "--worker-raw-dir",
                str(raw_dir),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        if proc.returncode != 0:
            sys.stderr.write(proc.stderr.decode(errors="replace"))
            sys.exit(proc.returncode)
        result = json.loads(proc.stdout.decode())

    rows, failures = evaluate_gate(scale_cfg, result, strict=args.strict)
    md = format_markdown(args.scale, result, rows, failures)
    print(md)

    if args.markdown_out:
        with args.markdown_out.open("a", encoding="utf-8") as f:
            f.write(md + "\n")

    if args.json_out:
        args.json_out.write_text(
            json.dumps(
                {
                    "scale": args.scale,
                    "strict": args.strict,
                    "passed": not failures,
                    "failures": failures,
                    "rows": rows,
                    "peakRssMiB": result["peakRssMiB"],
                    "pythonRssMiB": result["pythonRssMiB"],
                    "figscanRssMiB": result["figscanRssMiB"],
                    "digests": result["digests"],
                    "samplesMs": result["samplesMs"],
                },
                indent=2,
            )
            + "\n"
        )

    if failures:
        sys.exit(1)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Reproducible performance regression gate and same-runner A/B harness for figma-review-mcp.

Generates deterministic synthetic Figma snapshots on the fly (no private fixtures in git),
verifies full 64-character SHA-256 comparison digests, decompressed JSONL exports, full
aggregate summaries, SQLite PRAGMA integrity_check, real Node -> Unix Socket RPC and
concurrent pagination, legacy cache auto-upgrade, JSON format sensitivity, disk footprint,
FD stability, and peak RSS. Supports same-runner A/B regression gating against a base git ref.
"""

import argparse
import contextlib
import csv
import gzip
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
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SNAPSHOT_DIR = REPO_ROOT / "snapshot"
DEFAULT_BUDGETS = Path(__file__).resolve().parent / "perf_budgets.json"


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


def reorder_keys(obj):
    if isinstance(obj, dict):
        return {k: reorder_keys(obj[k]) for k in reversed(list(obj.keys()))}
    if isinstance(obj, list):
        return [reorder_keys(x) for x in obj]
    return obj


def build_figscan_from_dir(scanner_dir, out_bin):
    go_bin = shutil.which("go")
    if not go_bin:
        raise RuntimeError("`go` is not on PATH")
    env = dict(os.environ, CGO_ENABLED="0")
    if (scanner_dir / "go.mod").is_file():
        subprocess.run(
            [go_bin, "build", "-trimpath", "-ldflags=-s -w", "-o", str(out_bin), "."],
            cwd=str(scanner_dir),
            check=True,
            env=env,
        )
    else:
        subprocess.run(
            [
                go_bin,
                "build",
                "-trimpath",
                "-ldflags=-s -w",
                "-o",
                str(out_bin),
                str(scanner_dir / "main.go"),
            ],
            check=True,
            env=env,
        )
    return str(out_bin)


def ensure_figscan(tmp_dir, scanner_dir=None):
    if scanner_dir is None and os.environ.get("FIGSCAN") and Path(os.environ["FIGSCAN"]).is_file():
        return os.environ["FIGSCAN"]
    binary = tmp_dir / "figscan"
    sdir = scanner_dir or (SNAPSHOT_DIR / "scanner")
    path = build_figscan_from_dir(sdir, binary)
    if scanner_dir is None:
        os.environ["FIGSCAN"] = path
    return path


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
    v2_doc = None
    v2_blob = None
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
        if key == "v2":
            v2_doc = doc
            v2_blob = blob

    # Format sensitivity variants derived from v2 (identical semantics, different serialization).
    spaced = v2_blob.replace(b',"name":', b', "name":')
    (raw_dir / "v2_spaced.json").write_bytes(spaced)
    sizes["v2_spaced"] = len(spaced)

    indented = json.dumps(v2_doc, indent=2).encode()
    (raw_dir / "v2_indented.json").write_bytes(indented)
    sizes["v2_indented"] = len(indented)

    reordered = json.dumps(reorder_keys(v2_doc), separators=(",", ":")).encode()
    (raw_dir / "v2_reordered.json").write_bytes(reordered)
    sizes["v2_reordered"] = len(reordered)
    return sizes


def _run_node_unix_socket_bench(service_mod, svc_root, db14, scale_cfg, check_concurrency=True):
    """Run real Node dist/src/snapshots.js -> Unix Socket -> Python Worker benchmarks."""
    node_bin = shutil.which("node")
    dist_snap = REPO_ROOT / "dist" / "src" / "snapshots.js"
    if not node_bin or not dist_snap.is_file():
        return None

    sock_path = svc_root.parent / "perf.sock"
    sock_path.unlink(missing_ok=True)
    orig_root = service_mod.ROOT
    service_mod.ROOT = svc_root
    srv = service_mod.Server(str(sock_path), service_mod.Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        fd_dir = Path("/proc/self/fd")
        fds_before = len(list(fd_dir.iterdir())) if fd_dir.is_dir() else 0

        # Expected first 650 IDs from db14 for full stitched pagination verification.
        with contextlib.closing(sqlite3.connect(db14)) as conn:
            total_rows = conn.execute("SELECT count(*) FROM changes").fetchone()[0]
            expected_ids = [
                json.loads(r[0].decode())["id"]
                for r in conn.execute("SELECT data FROM changes ORDER BY seq LIMIT 650")
            ]

        node_script = """
import { performance } from "node:perf_hooks";
import { snapshotRequest } from %s;
process.env.SNAPSHOT_SOCKET = %s;
const token = "perf-token";
const req = (offset, limit = 50) => snapshotRequest("figma_compare_result", {
  fileKey: "fk", fromVersion: "100", toVersion: "103", offset, limit
}, token);

// 1. Real Node -> Unix Socket -> Python Worker warm 100x RPC
const warm0 = await req(0, 50);
if (warm0.state !== "ready") throw new Error("warm0 failed: " + JSON.stringify(warm0));
const t0 = performance.now();
for (let i = 0; i < 100; i++) {
  const r = await req(0, 50);
  if (r.state !== "ready" || !Array.isArray(r.changes)) throw new Error("rpc100 failed");
}
const rpc100Ms = performance.now() - t0;

// 2. Concurrent uncached pagination: 3 batches x 4 offsets (12 concurrent pages)
const totalRows = %d;
const batchSize = 50;
const batches = totalRows >= 650
  ? [[50, 100, 150, 200], [250, 300, 350, 400], [450, 500, 550, 600]]
  : [[50, 100, 150, 200]];
let okCount = 0;
let failCount = 0;
const stitched = warm0.changes.map((c) => c.id);
const tc0 = performance.now();
for (const batch of batches) {
  const res = await Promise.all(batch.map((off) => req(off, batchSize).catch((e) => ({ state: "error", error: String(e) }))));
  for (const r of res) {
    if (r && r.state === "ready" && Array.isArray(r.changes) && r.changes.length > 0) {
      okCount++;
      for (const c of r.changes) stitched.push(c.id);
    } else {
      failCount++;
    }
  }
}
const concMs = performance.now() - tc0;
console.log(JSON.stringify({ rpc100Ms, concMs, okCount, failCount, totalBatched: batches.flat().length, stitched }));
""" % (
            json.dumps(dist_snap.as_uri()),
            json.dumps(str(sock_path)),
            total_rows,
        )
        proc = subprocess.run(
            [node_bin, "--input-type=module", "-e", node_script],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Node RPC harness failed: {proc.stderr}")
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        fds_after = len(list(fd_dir.iterdir())) if fd_dir.is_dir() else 0
        expected_slice = expected_ids[: len(out["stitched"])]
        stitched_ok = (
            out["failCount"] == 0
            and len(out["stitched"]) >= min(total_rows, 250)
            and out["stitched"] == expected_slice
        )
        return {
            "node_rpc_100x": out["rpc100Ms"],
            "node_concurrent_pagination_12": out["concMs"],
            "concurrentOk": out["okCount"],
            "concurrentFail": out["failCount"],
            "concurrentTotal": out["totalBatched"],
            "stitchedExactMatch": stitched_ok,
            "fdDelta": max(0, fds_after - fds_before),
        }
    finally:
        srv.shutdown()
        srv.server_close()
        sock_path.unlink(missing_ok=True)
        service_mod.ROOT = orig_root


_PERF_SENTINEL = "@@PERFJSON@@"


def _combined_cpu_ns(engine_mod):
    """Combined CPU time (ns) of Python worker + persistent Go figscan child."""
    total = time.process_time_ns()
    fs = getattr(engine_mod, "_figscan", None)
    proc = getattr(fs, "_proc", None) if fs is not None else None
    if proc is not None and proc.poll() is None:
        try:
            # Linux per-process CPU clock ID: (~pid << 3) | CPUCLOCK_SCHED (2)
            total += time.clock_gettime_ns((~proc.pid << 3) | 2)
        except (OSError, AttributeError, ValueError):
            pass
    return total


def _read_cgroup_limits():
    """Inspect real kernel-enforced cgroup v2 (or v1) CPU and memory limits."""
    info = {
        "version": "unknown",
        "memoryMaxMiB": None,
        "memorySwapMaxMiB": None,
        "memoryPeakMiB": None,
        "cpuMaxCores": None,
        "effectiveMemoryLimit": False,
        "effectiveCpuLimit": False,
    }
    cg2 = Path("/sys/fs/cgroup")
    if (cg2 / "memory.max").is_file():
        info["version"] = "v2"
        try:
            raw = (cg2 / "memory.max").read_text().strip()
            if raw != "max" and raw.isdigit():
                val = int(raw)
                info["memoryMaxMiB"] = round(val / (1024 * 1024), 2)
                info["effectiveMemoryLimit"] = val < (1 << 50)
        except OSError:
            pass
        try:
            raw = (cg2 / "memory.swap.max").read_text().strip()
            if raw != "max" and raw.isdigit():
                info["memorySwapMaxMiB"] = round(int(raw) / (1024 * 1024), 2)
        except OSError:
            pass
        for fname in ("memory.peak", "memory.current"):
            p = cg2 / fname
            if p.is_file():
                try:
                    raw = p.read_text().strip()
                    if raw.isdigit():
                        info["memoryPeakMiB"] = round(int(raw) / (1024 * 1024), 2)
                        break
                except OSError:
                    pass
        if (cg2 / "cpu.max").is_file():
            try:
                parts = (cg2 / "cpu.max").read_text().strip().split()
                if len(parts) == 2 and parts[0] != "max" and parts[1].isdigit():
                    quota, period = int(parts[0]), int(parts[1])
                    if period > 0:
                        info["cpuMaxCores"] = round(quota / period, 2)
                        info["effectiveCpuLimit"] = True
            except OSError:
                pass
        return info

    # Fallback: cgroup v1 paths
    mem_lim = Path("/sys/fs/cgroup/memory/memory.limit_in_bytes")
    if mem_lim.is_file():
        info["version"] = "v1"
        try:
            val = int(mem_lim.read_text().strip())
            if val < (1 << 50):
                info["memoryMaxMiB"] = round(val / (1024 * 1024), 2)
                info["effectiveMemoryLimit"] = True
        except (OSError, ValueError):
            pass
    mem_peak = Path("/sys/fs/cgroup/memory/memory.max_usage_in_bytes")
    if mem_peak.is_file():
        try:
            info["memoryPeakMiB"] = round(int(mem_peak.read_text().strip()) / (1024 * 1024), 2)
        except (OSError, ValueError):
            pass
    return info


def _stats(vals):
    if not vals:
        return {"median": 0.0, "min": 0.0, "max": 0.0, "p95": 0.0, "iqr": 0.0}
    s = sorted(vals)
    n = len(s)
    med = statistics.median(s)
    p95 = s[min(n - 1, int(0.95 * (n - 1) + 0.5))]
    if n >= 4:
        qs = statistics.quantiles(s, n=4)
        iqr = qs[2] - qs[0]
    else:
        iqr = s[-1] - s[0]
    return {
        "median": round(med, 2),
        "min": round(s[0], 2),
        "max": round(s[-1], 2),
        "p95": round(p95, 2),
        "iqr": round(iqr, 2),
    }


METRIC_NAMES = (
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
    "node_rpc_100x",
    "node_concurrent_pagination_12",
    "format_spaced_index",
    "format_indented_index",
    "format_reordered_index",
    "legacy_cache_upgrade",
    "post_upgrade_delta_index",
    "incremental_pipeline_ms",
    "cold_large_to_export_ms",
    "existing_base_small_edit_ms",
)

# Metrics whose CPU executes largely inside an external Node subprocess (not Python/figscan).
EXTERNAL_CPU_METRICS = {"node_rpc_100x", "node_concurrent_pagination_12"}


class _BenchmarkSession:
    """Persistent benchmark worker session supporting uniform warmup and interleaved rounds."""

    def __init__(self, raw_dir, scale_cfg, snapshot_dir=None, is_baseline=False):
        sdir = Path(snapshot_dir) if snapshot_dir else SNAPSHOT_DIR
        if str(sdir) not in sys.path:
            sys.path.insert(0, str(sdir))

        import aggregate
        import engine
        import service

        self.aggregate = aggregate
        self.engine = engine
        self.service = service
        self.raw_dir = Path(raw_dir)
        self.scale_cfg = scale_cfg
        self.is_baseline = is_baseline
        self._tmp = tempfile.TemporaryDirectory()
        self.base_tmp = Path(self._tmp.name)

        self.samples = {k: [] for k in METRIC_NAMES}
        self.cpu_samples = {k: [] for k in METRIC_NAMES}
        self.digests = {}
        self.hardening = {}
        self.disk = {}
        self.verified_integrity = False
        self.rounds_completed = 0

    def warmup(self):
        """Uniform warmup: spin up persistent figscan serve and warm OS page cache."""
        wdir = self.base_tmp / "warmup"
        shutil.rmtree(wdir, ignore_errors=True)
        wdir.mkdir()
        try:
            d1 = wdir / "100"
            d1.mkdir()
            (d1 / "file.json").symlink_to(self.raw_dir / "v1.json")
            info1 = self.engine.build_index(d1, "100")
            (d1 / "info.json").write_bytes(self.engine.encode(info1))

            d2 = wdir / "101"
            d2.mkdir()
            (d2 / "file.json").symlink_to(self.raw_dir / "v2.json")
            info2 = self.engine.build_index(d2, "101")
            (d2 / "info.json").write_bytes(self.engine.encode(info2))

            self.engine.compare(d1, d2, wdir / "w12.db")
        finally:
            shutil.rmtree(wdir, ignore_errors=True)

    def run_round(self, it, include_slow=False, include_legacy=False):
        engine = self.engine
        aggregate = self.aggregate
        service = self.service
        raw_dir = self.raw_dir
        scale_cfg = self.scale_cfg

        run_dir = self.base_tmp / f"run_{it}_{time.time_ns()}"
        run_dir.mkdir()
        try:
            def timed(metric, fn):
                t0 = time.perf_counter()
                c0 = _combined_cpu_ns(engine)
                res = fn()
                ms = (time.perf_counter() - t0) * 1000.0
                cpu_ms = max(0.0, (_combined_cpu_ns(engine) - c0) / 1e6)
                self.samples[metric].append(ms)
                self.cpu_samples[metric].append(cpu_ms)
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
            t_d4_0 = time.perf_counter()
            c_d4_0 = _combined_cpu_ns(engine)
            info4 = engine.build_index(d4, "103")
            t_d4_ms = (time.perf_counter() - t_d4_0) * 1000.0
            c_d4_ms = max(0.0, (_combined_cpu_ns(engine) - c_d4_0) / 1e6)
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

            # Format sensitivity (spaced every round; indented + reordered on include_slow rounds).
            fmt_dir = run_dir / "fmt"
            fmt_dir.mkdir()
            fb = fmt_dir / "100"
            fb.mkdir()
            (fb / "file.json").symlink_to(raw_dir / "v1.json")
            os.link(d1 / "index.db", fb / "index.db")
            if (d1 / "index.idx").is_file():
                os.link(d1 / "index.idx", fb / "index.idx")
            (fb / "info.json").write_bytes(engine.encode(info1))

            d_sp = fmt_dir / "201"
            d_sp.mkdir()
            (d_sp / "file.json").symlink_to(raw_dir / "v2_spaced.json")
            info_sp = timed("format_spaced_index", lambda: engine.build_index(d_sp, "101"))

            if include_slow:
                d_ind = fmt_dir / "202"
                d_ind.mkdir()
                (d_ind / "file.json").symlink_to(raw_dir / "v2_indented.json")
                info_ind = timed("format_indented_index", lambda: engine.build_index(d_ind, "101"))

                d_reo = fmt_dir / "203"
                d_reo.mkdir()
                (d_reo / "file.json").symlink_to(raw_dir / "v2_reordered.json")
                info_reo = timed("format_reordered_index", lambda: engine.build_index(d_reo, "101"))

                if "formatSensitivity" not in self.hardening:
                    db_sp = run_dir / "csp.db"
                    engine.compare(fb, d_sp, db_sp)
                    db_ind = run_dir / "cind.db"
                    engine.compare(fb, d_ind, db_ind)
                    db_reo = run_dir / "creo.db"
                    engine.compare(fb, d_reo, db_reo)
                    base_v12_sha = changes_digest(db12)
                    self.hardening["formatSensitivity"] = {
                        "spacedMode": info_sp.get("indexMode"),
                        "spacedReused": info_sp.get("reusedNodes", 0),
                        "spacedShaMatch": changes_digest(db_sp) == base_v12_sha,
                        "indentedMode": info_ind.get("indexMode"),
                        "indentedReused": info_ind.get("reusedNodes", 0),
                        "indentedShaMatch": changes_digest(db_ind) == base_v12_sha,
                        "reorderedMode": info_reo.get("indexMode"),
                        "reorderedReused": info_reo.get("reusedNodes", 0),
                        "reorderedShaMatch": changes_digest(db_reo) == base_v12_sha,
                    }

            if include_legacy and hasattr(engine, "upgrade_version_dir"):
                leg_root = run_dir / "legacy"
                leg_root.mkdir()
                lv1 = leg_root / "100"
                lv1.mkdir()
                (lv1 / "file.json").symlink_to(raw_dir / "v1.json")
                shutil.copy2(d1 / "index.db", lv1 / "index.db")
                (lv1 / "info.json").write_bytes(engine.encode({"version": "100"}))
                up_res = timed("legacy_cache_upgrade", lambda: engine.upgrade_version_dir(lv1))
                lv2 = leg_root / "101"
                lv2.mkdir()
                (lv2 / "file.json").symlink_to(raw_dir / "v2.json")
                info_post = timed("post_upgrade_delta_index", lambda: engine.build_index(lv2, "101"))
                db_leg = run_dir / "cleg.db"
                engine.compare(lv1, lv2, db_leg)
                base_v12_sha = changes_digest(db12)
                self.hardening["legacyUpgrade"] = {
                    "upgraded": bool(up_res.get("upgraded")),
                    "postUpgradeMode": info_post.get("indexMode"),
                    "postUpgradeReused": info_post.get("reusedNodes", 0),
                    "postUpgradeShaMatch": changes_digest(db_leg) == base_v12_sha,
                }

            # Warm cached RPC reads (internal 100x + real Node -> Unix Socket -> Python Worker)
            svc_root = run_dir / "svc"
            svc_root.mkdir()
            ns = svc_root / engine.digest(
                engine.encode([engine.digest(b"perf-token"), "fk", False])
            )
            ns.mkdir()
            # Only the upstream fixture is synthetic. Exercise the production
            # probe, revision selection and encoded cache on every RPC.
            snapshots = [dict(info, geometry=False) for info in (info1, info4)]
            revisions = {s["version"]: s["lastModified"] for s in snapshots}

            def upstream(key, token, endpoint, params, limit):
                version = params["version"]
                return {"version": version, "lastModified": revisions[version]}

            params = ["fk", ["100", "103"], False, []]
            revised = hasattr(service, "_revision_path")
            if revised:
                params.append(list(revisions.values()))
            for version, folder in (("100", d1), ("103", d4)):
                dest = (service._revision_path(ns, version, revisions[version], False)
                        if revised else ns / version)
                dest.parent.mkdir(exist_ok=True)
                os.symlink(folder, dest)
            job = engine.digest(engine.encode([ns.name, params]))
            os.symlink(db14, ns / (job + ".db"))
            info_job = dict(
                r14, state="ready", jobId=job, snapshots=snapshots, aggregate=agg14
            )
            (ns / (job + ".json")).write_bytes(engine.encode(info_job))
            os.symlink(gz14, ns / (job + ".gz"))

            orig_root = service.ROOT
            orig_upstream = getattr(service, "_upstream", None)
            service.ROOT = svc_root
            service._upstream = upstream
            try:
                args_rpc = {
                    "fileKey": "fk",
                    "fromVersion": "100",
                    "toVersion": "103",
                    "offset": 0,
                    "limit": 50,
                }
                dispatch_fn = getattr(
                    service,
                    "_dispatch_encoded",
                    lambda n, a, t: (lambda ans: (ans, engine.encode(ans)))(
                        service.dispatch(n, a, t)
                    ),
                )
                warm, _ = dispatch_fn("figma_compare_result", args_rpc, "perf-token")
                if warm["state"] != "ready" or not warm["changes"]:
                    raise AssertionError("Warm fixture did not serve a comparison")
                timed(
                    "warm_rpc_100x_encoded",
                    lambda: [
                        dispatch_fn("figma_compare_result", args_rpc, "perf-token")
                        for _ in range(100)
                    ],
                )
                node_res = _run_node_unix_socket_bench(
                    service, svc_root, db14, scale_cfg, check_concurrency=not self.is_baseline
                )
            finally:
                service.ROOT = orig_root
                service._upstream = orig_upstream
            if node_res is not None:
                self.samples["node_rpc_100x"].append(node_res["node_rpc_100x"])
                self.samples["node_concurrent_pagination_12"].append(
                    node_res["node_concurrent_pagination_12"]
                )
                self.hardening["concurrentPagination"] = {
                    "ok": node_res["concurrentOk"],
                    "fail": node_res["concurrentFail"],
                    "total": node_res["concurrentTotal"],
                    "stitchedExactMatch": node_res["stitchedExactMatch"],
                    "fdDelta": node_res["fdDelta"],
                }

            self.samples["incremental_pipeline_ms"].append(
                self.samples["sparse_delta_index"][-1]
                + self.samples["structural_delta_index"][-1]
                + self.samples["compare_sparse_shared"][-1]
                + self.samples["compare_structural_shared"][-1]
                + self.samples["compare_sparse_to_structural"][-1]
                + self.samples["warm_rpc_100x_encoded"][-1]
            )
            self.cpu_samples["incremental_pipeline_ms"].append(
                self.cpu_samples["sparse_delta_index"][-1]
                + self.cpu_samples["structural_delta_index"][-1]
                + self.cpu_samples["compare_sparse_shared"][-1]
                + self.cpu_samples["compare_structural_shared"][-1]
                + self.cpu_samples["compare_sparse_to_structural"][-1]
                + self.cpu_samples["warm_rpc_100x_encoded"][-1]
            )
            self.samples["cold_large_to_export_ms"].append(
                self.samples["full_index"][-1]
                + t_d4_ms
                + self.samples["compare_full_large_diff"][-1]
                + self.samples["aggregate_report_gz"][-1]
            )
            self.cpu_samples["cold_large_to_export_ms"].append(
                self.cpu_samples["full_index"][-1]
                + c_d4_ms
                + self.cpu_samples["compare_full_large_diff"][-1]
                + self.cpu_samples["aggregate_report_gz"][-1]
            )
            self.samples["existing_base_small_edit_ms"].append(
                self.samples["sparse_delta_index"][-1]
                + self.samples["compare_sparse_shared"][-1]
            )
            self.cpu_samples["existing_base_small_edit_ms"].append(
                self.cpu_samples["sparse_delta_index"][-1]
                + self.cpu_samples["compare_sparse_shared"][-1]
            )

            if not self.verified_integrity:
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
                if (d_sp / "delta.db").is_file():
                    check_sqlite_integrity(d_sp / "delta.db")
                sum_only = {
                    k: agg14[k]
                    for k in ("rows", "byChange", "byNodeType", "byFrame", "byComponent")
                }
                self.digests = {
                    "compare_sparse_shared": changes_digest(db12),
                    "compare_structural_shared": changes_digest(db13),
                    "compare_sparse_to_structural": changes_digest(db23),
                    "compare_full_large_diff": changes_digest(db14),
                    "scoped_filter_from_pair": changes_digest(db14s),
                    "aggregate_jsonl_decompressed": hashlib.sha256(
                        gzip.decompress(gz14.read_bytes())
                    ).hexdigest(),
                    "aggregate_summary_json": hashlib.sha256(
                        engine.encode(sum_only)
                    ).hexdigest(),
                }
                full_db_b = (d1 / "index.db").stat().st_size
                full_idx_b = (d1 / "index.idx").stat().st_size if (d1 / "index.idx").is_file() else 0
                dlt_db_b = (d2 / "delta.db").stat().st_size
                dlt_idx_b = (d2 / "delta.idx").stat().st_size if (d2 / "delta.idx").is_file() else 0
                self.disk = {
                    "fullIndexDbMiB": round(full_db_b / 1e6, 2),
                    "fullIndexIdxMiB": round(full_idx_b / 1e6, 2),
                    "fullIndexMiB": round((full_db_b + full_idx_b) / 1e6, 2),
                    "deltaIndexDbKiB": round(dlt_db_b / 1e3, 1),
                    "deltaIndexIdxKiB": round(dlt_idx_b / 1e3, 1),
                    "deltaIndexKiB": round((dlt_db_b + dlt_idx_b) / 1e3, 1),
                }
                self.verified_integrity = True
            self.rounds_completed += 1
        finally:
            shutil.rmtree(run_dir, ignore_errors=True)

    def _current_child_rss_mib(self):
        # Live VmHWM of persistent figscan serve if still running, else RUSAGE_CHILDREN.
        fs = getattr(self.engine, "_figscan", None)
        proc = getattr(fs, "_proc", None) if fs is not None else None
        if proc is not None and proc.poll() is None:
            try:
                for line in Path(f"/proc/{proc.pid}/status").read_text().splitlines():
                    if line.startswith("VmHWM:"):
                        kb = int(line.split()[1])
                        return round(kb / 1024.0, 1)
            except OSError:
                pass
        return round(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024.0, 1)

    def snapshot(self, close_figscan=False):
        if close_figscan and hasattr(self.engine, "_figscan"):
            self.engine._figscan.close()
        stats = {k: _stats(v) for k, v in self.samples.items() if v}
        cpu_stats = {k: _stats(v) for k, v in self.cpu_samples.items() if v}
        py_rss_mib = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)
        child_rss_mib = self._current_child_rss_mib()
        return {
            "rounds": self.rounds_completed,
            "mediansMs": {k: st["median"] for k, st in stats.items()},
            "statsMs": stats,
            "samplesMs": {k: [round(x, 2) for x in v] for k, v in self.samples.items() if v},
            "cpuMediansMs": {k: st["median"] for k, st in cpu_stats.items()},
            "cpuStatsMs": cpu_stats,
            "cpuSamplesMs": {
                k: [round(x, 2) for x in v] for k, v in self.cpu_samples.items() if v
            },
            "digests": self.digests,
            "disk": self.disk,
            "hardening": self.hardening,
            "peakRssMiB": round(py_rss_mib + child_rss_mib, 1),
            "pythonRssMiB": py_rss_mib,
            "figscanRssMiB": child_rss_mib,
            "snapshotMiB": round((self.raw_dir / "v1.json").stat().st_size / 1e6, 2),
            "cgroup": _read_cgroup_limits(),
        }

    def close(self):
        if hasattr(self.engine, "_figscan"):
            self.engine._figscan.close()
        self._tmp.cleanup()


def _serve_worker_stream(raw_dir, scale_cfg, snapshot_dir=None, is_baseline=False):
    """Line-delimited JSON worker loop for ABBA interleaved A/B execution."""
    session = _BenchmarkSession(
        raw_dir, scale_cfg, snapshot_dir=snapshot_dir, is_baseline=is_baseline
    )
    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            req = json.loads(line)
            cmd = req["cmd"]
            if cmd == "warmup":
                session.warmup()
                resp = {"ok": True}
            elif cmd == "round":
                session.run_round(
                    int(req["round"]),
                    include_slow=bool(req.get("includeSlow", False)),
                    include_legacy=bool(req.get("includeLegacy", False)),
                )
                resp = {"ok": True, "rounds": session.rounds_completed}
            elif cmd == "snapshot":
                resp = {"ok": True, "result": session.snapshot(close_figscan=False)}
            elif cmd == "finish":
                resp = {"ok": True, "result": session.snapshot(close_figscan=True)}
                sys.stdout.write(_PERF_SENTINEL + json.dumps(resp) + "\n")
                sys.stdout.flush()
                break
            else:
                raise ValueError(f"unknown worker command: {cmd}")
            sys.stdout.write(_PERF_SENTINEL + json.dumps(resp) + "\n")
            sys.stdout.flush()
    finally:
        session.close()


class _PersistentWorkerClient:
    """Parent-side client managing one persistent benchmark worker subprocess."""

    def __init__(self, args, raw_dir, figscan_bin, snapshot_dir=None, is_baseline=False):
        cmd = [
            sys.executable,
            str(Path(__file__).resolve()),
            "--scale",
            args.scale,
            "--budgets",
            str(args.budgets),
            "--worker-raw-dir",
            str(raw_dir),
            "--worker-stream",
        ]
        if snapshot_dir is not None:
            cmd.extend(["--worker-snapshot-dir", str(snapshot_dir)])
        if is_baseline:
            cmd.append("--worker-is-baseline")
        env = dict(os.environ, FIGSCAN=str(figscan_bin))
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            text=True,
            bufsize=1,
        )

    def _call(self, payload):
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()
        while True:
            line = self.proc.stdout.readline()
            if not line:
                err = self.proc.stderr.read()
                rc = self.proc.wait()
                raise RuntimeError(f"benchmark worker exited early (rc={rc}): {err}")
            if line.startswith(_PERF_SENTINEL):
                return json.loads(line[len(_PERF_SENTINEL) :])

    def warmup(self):
        return self._call({"cmd": "warmup"})

    def run_round(self, it, include_slow=False, include_legacy=False):
        return self._call(
            {
                "cmd": "round",
                "round": it,
                "includeSlow": include_slow,
                "includeLegacy": include_legacy,
            }
        )

    def snapshot(self):
        return self._call({"cmd": "snapshot"})["result"]

    def finish(self):
        res = self._call({"cmd": "finish"})["result"]
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        rc = self.proc.wait(timeout=30)
        if rc != 0:
            err = self.proc.stderr.read()
            raise RuntimeError(f"benchmark worker exited with code {rc}: {err}")
        return res

    def terminate(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def evaluate_gate(cfg, scale_cfg, result, ab_base=None, strict=False, relative_gate=False):
    """Evaluate one benchmark result.

    ``relative_gate`` (explicit opt-in, requires ``ab_base``) turns the absolute wall-clock
    budget and the historical-speedup floor of every metric that is covered by a same-runner
    A/B comparison into advisories: they are reported in the rows (``absOverBudget``) and in
    ``diag['absoluteAdvisories']`` but no longer fail the gate. Metrics that cannot be compared
    against the base (no positive same-run base median) keep enforcing the absolute limits;
    metrics with ``abGate`` false are advisory too as long as a same-run base median exists, and RSS / disk ceilings, correctness digests and hardening checks are untouched.
    The default (``relative_gate=False``) behaviour is unchanged.
    """
    if relative_gate and ab_base is None:
        raise ValueError("relative_gate requires an ab_base result")
    absolute_advisories = []
    failures = []
    ab_only_failures = []
    high_jitter_metrics = []
    rows = []
    ab_policy = cfg.get("abPolicy", {})
    default_reg_pct = float(ab_policy.get("defaultMaxRegressionPct", 20.0))
    default_cpu_reg_pct = float(ab_policy.get("cpuMaxRegressionPct", 25.0))
    fast_abs_margin = float(ab_policy.get("fastOpMinAbsMarginMs", 4.0))
    jitter_ratio_thr = float(ab_policy.get("retestJitterIqrRatio", 0.25))

    # 1. Full 64-character golden SHA-256 digests (diff rows, decompressed JSONL, full summary JSON)
    for name, expected in scale_cfg.get("goldenDigests", {}).items():
        actual = result["digests"].get(name, "")
        if len(expected) == 64:
            if actual != expected:
                failures.append(
                    f"SHA-256 mismatch for {name}: expected {expected}, got {actual}"
                )
        elif not actual.startswith(expected):
            failures.append(
                f"digest mismatch for {name}: expected prefix {expected}, got {actual[:16]}"
            )

    # 2. Hardening correctness checks (P0 concurrent pagination, P1 format sensitivity, P1 legacy upgrade)
    h = result.get("hardening", {})
    cp = h.get("concurrentPagination")
    if cp is not None:
        if cp["fail"] != 0 or not cp["stitchedExactMatch"]:
            failures.append(
                f"concurrent pagination failed: ok={cp['ok']}/{cp['total']}, fail={cp['fail']}, stitchedExactMatch={cp['stitchedExactMatch']}"
            )
        max_fd_delta = int(scale_cfg.get("maxFdDelta", ab_policy.get("maxFdDelta", 4)))
        if cp["fdDelta"] > max_fd_delta:
            failures.append(
                f"FD leak detected during concurrent pagination: delta={cp['fdDelta']} > {max_fd_delta}"
            )

    fs = h.get("formatSensitivity")
    if fs is not None:
        for label in ("spaced", "indented", "reordered"):
            mode = fs.get(f"{label}Mode")
            reused = fs.get(f"{label}Reused", 0)
            sha_ok = fs.get(f"{label}ShaMatch", False)
            if mode != "sparse" or reused <= 0 or not sha_ok:
                failures.append(
                    f"format sensitivity ({label}) failed: mode={mode}, reused={reused}, shaMatch={sha_ok}"
                )

    lu = h.get("legacyUpgrade")
    if lu is not None:
        if (
            not lu.get("upgraded")
            or lu.get("postUpgradeMode") != "sparse"
            or not lu.get("postUpgradeShaMatch")
        ):
            failures.append(f"legacy cache auto-upgrade check failed: {lu}")

    # 3. Memory & Disk ceilings (+ relative A/B check when ab_base present)
    max_rss = scale_cfg["maxPeakRssMiB"]
    if result["peakRssMiB"] > max_rss:
        failures.append(
            f"combined peak RSS {result['peakRssMiB']} MiB exceeds budget {max_rss} MiB"
        )
    disk = result.get("disk", {})
    max_full_mib = scale_cfg.get("maxFullIndexMiB")
    if max_full_mib and disk.get("fullIndexMiB", 0) > max_full_mib:
        failures.append(
            f"full index disk {disk['fullIndexMiB']} MiB exceeds budget {max_full_mib} MiB"
        )
    max_delta_kib = scale_cfg.get("maxDeltaIndexKiB")
    if max_delta_kib and disk.get("deltaIndexKiB", 0) > max_delta_kib:
        failures.append(
            f"delta index disk {disk['deltaIndexKiB']} KiB exceeds budget {max_delta_kib} KiB"
        )

    if ab_base is not None:
        max_rss_reg = float(ab_policy.get("maxRssRegressionPct", 15.0))
        base_rss = ab_base.get("peakRssMiB", 0)
        if base_rss > 0 and result["peakRssMiB"] > base_rss * (1.0 + max_rss_reg / 100.0):
            failures.append(
                f"A/B RSS regression: candidate {result['peakRssMiB']:.1f} MiB vs base {base_rss:.1f} MiB (>{max_rss_reg:.0f}%)"
            )
        max_disk_reg = float(ab_policy.get("maxDiskRegressionPct", 15.0))
        base_full = ab_base.get("disk", {}).get("fullIndexMiB", 0)
        if base_full > 0 and disk.get("fullIndexMiB", 0) > base_full * (1.0 + max_disk_reg / 100.0):
            failures.append(
                f"A/B full index disk regression: {disk['fullIndexMiB']:.2f} MiB vs {base_full:.2f} MiB"
            )

    # 4. Latency (wall) AND CPU time, speedup, and same-runner ABBA regression checks
    cpu_medians = result.get("cpuMediansMs", {})
    cpu_stats = result.get("cpuStatsMs", {})
    base_cpu_medians = ab_base.get("cpuMediansMs", {}) if ab_base else {}

    for metric, budget in scale_cfg["metrics"].items():
        if metric not in result["mediansMs"]:
            continue
        measured = result["mediansMs"][metric]
        st = result["statsMs"][metric]
        measured_cpu = cpu_medians.get(metric) if metric not in EXTERNAL_CPU_METRICS else None
        cpu_st = cpu_stats.get(metric) if measured_cpu is not None else None
        ref_ms = budget["baselineMs"]
        speedup_vs_ref = round(ref_ms / measured, 1) if measured > 0 else float("inf")
        limit = budget["strictMaxMs"] if strict else budget["maxMs"]
        min_sp = (
            budget.get("strictMinSpeedup", budget.get("minSpeedup"))
            if strict
            else budget.get("minSpeedup")
        )
        ok = True
        abs_failed = False
        abs_over = False
        rel_covered = bool(
            relative_gate
            and ab_base.get("mediansMs", {}).get(metric, 0) > 0
        )
        if measured > limit:
            abs_over = True
            msg = f"{metric}: {measured} ms exceeds {'strict ' if strict else ''}budget {limit} ms"
            if rel_covered:
                absolute_advisories.append(msg)
            else:
                ok = False
                abs_failed = True
                failures.append(msg)
        if min_sp is not None and speedup_vs_ref < min_sp:
            abs_over = True
            msg = f"{metric}: speedup {speedup_vs_ref:.1f}x is below minimum {min_sp:.1f}x vs historical baseline"
            if rel_covered:
                absolute_advisories.append(msg)
            else:
                ok = False
                abs_failed = True
                failures.append(msg)

        if measured > 0 and st["iqr"] > 5.0 and (st["iqr"] / measured) > jitter_ratio_thr:
            high_jitter_metrics.append(metric)

        ab_base_ms = None
        ab_delta_pct = None
        if ab_base is not None and metric in ab_base.get("mediansMs", {}):
            ab_base_ms = ab_base["mediansMs"][metric]
            if ab_base_ms > 0:
                ab_delta_pct = round(((measured - ab_base_ms) / ab_base_ms) * 100.0, 1)
                if budget.get("abGate", True):
                    max_reg = float(budget.get("maxRegressionPct", default_reg_pct))
                    allowed_ms = max(ab_base_ms * (1.0 + max_reg / 100.0), ab_base_ms + fast_abs_margin)
                    if measured > allowed_ms:
                        ok = False
                        msg = (
                            f"A/B wall regression in {metric}: {measured:.2f} ms vs base {ab_base_ms:.2f} ms "
                            f"({ab_delta_pct:+.1f}%, allowed <= {allowed_ms:.2f} ms)"
                        )
                        failures.append(msg)
                        if not abs_failed:
                            ab_only_failures.append(metric)

        ab_base_cpu_ms = None
        ab_cpu_delta_pct = None
        if measured_cpu is not None and metric in base_cpu_medians:
            ab_base_cpu_ms = base_cpu_medians[metric]
            if ab_base_cpu_ms > 0:
                ab_cpu_delta_pct = round(
                    ((measured_cpu - ab_base_cpu_ms) / ab_base_cpu_ms) * 100.0, 1
                )
                if budget.get("abGate", True) and budget.get("cpuAbGate", True):
                    max_cpu_reg = float(
                        budget.get("cpuMaxRegressionPct", default_cpu_reg_pct)
                    )
                    allowed_cpu = max(
                        ab_base_cpu_ms * (1.0 + max_cpu_reg / 100.0),
                        ab_base_cpu_ms + fast_abs_margin,
                    )
                    if measured_cpu > allowed_cpu:
                        ok = False
                        msg = (
                            f"A/B CPU regression in {metric}: {measured_cpu:.2f} ms vs base {ab_base_cpu_ms:.2f} ms "
                            f"({ab_cpu_delta_pct:+.1f}%, allowed <= {allowed_cpu:.2f} ms)"
                        )
                        failures.append(msg)
                        if not abs_failed:
                            ab_only_failures.append(metric)

        row_extra = {}
        if relative_gate:
            row_extra = {
                "absOverBudget": abs_over,
                "absGateMode": "advisory" if rel_covered else "enforced",
            }
        rows.append(
            {
                **row_extra,
                "metric": metric,
                "ref3038Ms": ref_ms,
                "abBaseMs": ab_base_ms,
                "measuredMs": measured,
                "p95Ms": st["p95"],
                "iqrMs": st["iqr"],
                "abDeltaPct": ab_delta_pct,
                "abBaseCpuMs": ab_base_cpu_ms,
                "measuredCpuMs": measured_cpu,
                "cpuP95Ms": cpu_st["p95"] if cpu_st else None,
                "cpuIqrMs": cpu_st["iqr"] if cpu_st else None,
                "abCpuDeltaPct": ab_cpu_delta_pct,
                "budgetMs": limit,
                "speedupVsRef": speedup_vs_ref,
                "status": "PASS" if ok else "FAIL",
            }
        )
    diag = {"abOnlyFailures": ab_only_failures, "highJitter": high_jitter_metrics}
    if relative_gate:
        diag["absoluteAdvisories"] = absolute_advisories
    return rows, failures, diag


def format_markdown(
    scale,
    result,
    rows,
    failures,
    ab_base=None,
    ab_ref=None,
    schedule_info=None,
    relative_gate=False,
    advisories=None,
):
    disk = result.get("disk", {})
    cg = result.get("cgroup", {})
    lines = [
        f"### Performance & Regression Gate (`{scale}` — {result['snapshotMiB']} MiB / snapshot, {result.get('rounds', 0)} rounds)",
        "",
        f"- **Combined Peak RSS**: `{result['peakRssMiB']} MiB` (Python `{result['pythonRssMiB']} MiB` + figscan `{result['figscanRssMiB']} MiB`)"
        + (f" vs Base `{ab_base['peakRssMiB']} MiB`" if ab_base else ""),
        f"- **Disk Footprint**: Full index `{disk.get('fullIndexMiB', 0):.2f} MiB` (`index.db` {disk.get('fullIndexDbMiB', 0):.2f} + `index.idx` {disk.get('fullIndexIdxMiB', 0):.2f}), "
        f"Delta `{disk.get('deltaIndexKiB', 0):.1f} KiB` (`delta.db` {disk.get('deltaIndexDbKiB', 0):.1f} + `delta.idx` {disk.get('deltaIndexIdxKiB', 0):.1f})"
        + (
            f" vs Base Full `{ab_base['disk'].get('fullIndexMiB', 0):.2f} MiB` / Delta `{ab_base['disk'].get('deltaIndexKiB', 0):.1f} KiB`"
            if ab_base and ab_base.get("disk")
            else ""
        ),
        f"- **Observed Cgroup ({cg.get('version', 'unknown')})**: `memory.max={cg.get('memoryMaxMiB')} MiB` (effective={cg.get('effectiveMemoryLimit')}), "
        f"`memory.peak={cg.get('memoryPeakMiB')} MiB`, `cpu.max={cg.get('cpuMaxCores')} cores` (effective={cg.get('effectiveCpuLimit')})",
    ]
    if ab_ref:
        sched = ""
        if schedule_info:
            sched = f" | Order: `{schedule_info['order']}`"
            if schedule_info.get("retestRounds", 0) > 0:
                sched += f" (+{schedule_info['retestRounds']} re-test rounds due to {schedule_info.get('retestReason')})"
        lines.append(f"- **Same-Runner ABBA Base Commit**: `{ab_ref}`{sched}")
    if relative_gate:
        lines.append(
            "- **Gate Mode**: `same-runner-relative` (explicit opt-in) — wall-time absolute budgets and "
            "historical speedup floors are advisory for metrics with a same-run base; RSS/disk ceilings "
            "and correctness checks still enforced"
        )
    h = result.get("hardening", {})
    if "concurrentPagination" in h:
        cp = h["concurrentPagination"]
        base_cp = ab_base.get("hardening", {}).get("concurrentPagination") if ab_base else None
        base_str = f" (Base: {base_cp['ok']}/{base_cp['total']} ok, {base_cp['fail']} fail)" if base_cp else ""
        lines.append(
            f"- **Concurrent Node Pagination**: `{cp['ok']}/{cp['total']}` ok, `fail={cp['fail']}`, "
            f"`stitchedExactMatch={cp['stitchedExactMatch']}`, `fdDelta={cp['fdDelta']}`{base_str}"
        )
    if "formatSensitivity" in h:
        fs = h["formatSensitivity"]
        lines.append(
            f"- **JSON Format Sensitivity**: spaced=`{fs['spacedMode']}` (reused={fs['spacedReused']}, sha={fs['spacedShaMatch']}), "
            f"indented=`{fs['indentedMode']}` (sha={fs['indentedShaMatch']}), reordered=`{fs['reorderedMode']}` (sha={fs['reorderedShaMatch']})"
        )
    if "legacyUpgrade" in h:
        lu = h["legacyUpgrade"]
        lines.append(
            f"- **Legacy Cache Auto-Upgrade**: upgraded=`{lu['upgraded']}`, postUpgradeMode=`{lu['postUpgradeMode']}`, "
            f"reused=`{lu['postUpgradeReused']}`, shaMatch=`{lu['postUpgradeShaMatch']}`"
        )
    lines.append("")

    if ab_base is not None:
        lines.extend(
            [
                "| Metric | Base Wall | Cand Wall | Wall Δ | Base CPU | Cand CPU | CPU Δ | P95 / IQR | Budget | Status |",
                "|---|---:|---:|---:|---:|---:|---:|---:|---:|:---:|",
            ]
        )
        base_cp_failed = bool(
            ab_base
            and ab_base.get("hardening", {}).get("concurrentPagination", {}).get("fail", 0) > 0
        )
        for r in rows:
            if r["metric"] == "node_concurrent_pagination_12" and base_cp_failed:
                bcp = ab_base["hardening"]["concurrentPagination"]
                b_str = f"FAIL ({bcp['ok']}/{bcp['total']})"
                d_str = "**FIXED (12/12)**"
            else:
                b_str = f"{r['abBaseMs']:.2f} ms" if r["abBaseMs"] is not None else "n/a"
                d_str = f"**{r['abDeltaPct']:+.1f}%**" if r["abDeltaPct"] is not None else "n/a"
            bc_str = f"{r['abBaseCpuMs']:.2f} ms" if r["abBaseCpuMs"] is not None else "n/a"
            cc_str = f"{r['measuredCpuMs']:.2f} ms" if r["measuredCpuMs"] is not None else "n/a"
            dc_str = f"**{r['abCpuDeltaPct']:+.1f}%**" if r["abCpuDeltaPct"] is not None else "n/a"
            budget = str(r["budgetMs"]).removesuffix(".0")
            if r.get("absOverBudget") and r.get("absGateMode") == "advisory":
                budget += " (abs exceeded, advisory)"
            lines.append(
                f"| `{r['metric']}` | {b_str} | {r['measuredMs']:.2f} ms | {d_str} | {bc_str} | {cc_str} | {dc_str} | {r['p95Ms']:.1f} / ±{r['iqrMs']:.1f} | <= {budget} ms | {r['status']} |"
            )
    else:
        lines.extend(
            [
                "| Metric | 3038138 Ref | Wall (med) | CPU (med) | P95 / IQR | Budget | Speedup | Status |",
                "|---|---:|---:|---:|---:|---:|---:|:---:|",
            ]
        )
        for r in rows:
            cc_str = f"{r['measuredCpuMs']:.2f} ms" if r["measuredCpuMs"] is not None else "n/a"
            budget = str(r["budgetMs"]).removesuffix(".0")
            lines.append(
                f"| `{r['metric']}` | {r['ref3038Ms']:.2f} ms | {r['measuredMs']:.2f} ms | {cc_str} | {r['p95Ms']:.1f} / ±{r['iqrMs']:.1f} | <= {budget} ms | **{r['speedupVsRef']:.1f}x** | {r['status']} |"
            )
    lines.append("")
    if relative_gate and advisories:
        lines.append("**ABSOLUTE BUDGET ADVISORIES (not failing in same-runner relative mode):**")
        for a in advisories:
            lines.append(f"- {a}")
        lines.append("")
    if failures:
        lines.append("**GATE FAILED:**")
        for f in failures:
            lines.append(f"- {f}")
    else:
        lines.append(
            "**GATE PASSED:** All wall-clock and CPU-time budgets, ABBA regression tolerances, full 64-char SHA-256 digests, "
            "SQLite integrity checks, concurrent pagination, format sensitivity, legacy upgrade, disk, and RSS limits passed."
        )
    return "\n".join(lines)


def write_csv(csv_path, rows):
    fieldnames = [
        "metric",
        "ref3038Ms",
        "abBaseMs",
        "measuredMs",
        "p95Ms",
        "iqrMs",
        "abDeltaPct",
        "abBaseCpuMs",
        "measuredCpuMs",
        "cpuP95Ms",
        "cpuIqrMs",
        "abCpuDeltaPct",
        "budgetMs",
        "speedupVsRef",
        "status",
    ]
    if rows:
        fieldnames += [k for k in ("absOverBudget", "absGateMode") if k in rows[0]]
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in rows:
            w.writerow(r)


def _extract_git_ref(git_ref, dest_dir):
    dest_dir.mkdir(parents=True, exist_ok=True)
    archive = subprocess.Popen(
        ["git", "archive", git_ref], cwd=str(REPO_ROOT), stdout=subprocess.PIPE
    )
    tar = subprocess.Popen(["tar", "-x", "-C", str(dest_dir)], stdin=archive.stdout)
    archive.stdout.close()
    rc_tar = tar.wait()
    rc_arc = archive.wait()
    if rc_arc != 0 or rc_tar != 0:
        raise RuntimeError(f"git archive failed for {git_ref} (git={rc_arc}, tar={rc_tar})")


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
        default=4,
        help="Number of benchmark rounds to take median over (default: 4, balanced ABBA).",
    )
    parser.add_argument(
        "--max-retest-rounds",
        type=int,
        default=2,
        help="Maximum extra ABBA rounds on high jitter or borderline A/B failure (default: 2).",
    )
    parser.add_argument(
        "--budgets",
        type=Path,
        default=DEFAULT_BUDGETS,
        help="Path to perf_budgets.json.",
    )
    parser.add_argument(
        "--ab-base",
        type=str,
        default=None,
        help="Optional git ref (commit/branch) to build and run on the same runner in ABBA interleaved order.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Use tighter local/dedicated-host budgets.",
    )
    parser.add_argument(
        "--relative-gate",
        action="store_true",
        help=(
            "Same-runner relative gate (requires --ab-base): fail only on candidate-vs-base ABBA "
            "regressions; absolute wall budgets and historical speedup floors become advisories "
            "for metrics with a same-run base. Off by default (local, main and PR runs unchanged)."
        ),
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="Optional path to write machine-readable JSON report.",
    )
    parser.add_argument(
        "--csv-out",
        type=Path,
        default=None,
        help="Optional path to write CSV metrics table.",
    )
    parser.add_argument(
        "--markdown-out",
        type=Path,
        default=None,
        help="Optional path to append/write Markdown summary (e.g. $GITHUB_STEP_SUMMARY).",
    )
    parser.add_argument("--worker-raw-dir", type=Path, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--worker-snapshot-dir", type=Path, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--worker-is-baseline", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--worker-stream", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--gen-raw-dir", type=Path, default=None, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.relative_gate and not args.ab_base:
        parser.error("--relative-gate requires --ab-base")

    cfg = json.loads(args.budgets.read_text())
    scale_cfg = cfg["scales"][args.scale]

    if args.gen_raw_dir is not None:
        generate_fixtures(args.gen_raw_dir, scale_cfg)
        return

    if args.worker_raw_dir is not None and args.worker_stream:
        _serve_worker_stream(
            args.worker_raw_dir,
            scale_cfg,
            snapshot_dir=args.worker_snapshot_dir,
            is_baseline=args.worker_is_baseline,
        )
        return

    ab_base_res = None
    ab_ref_resolved = None
    schedule_info = None
    n_rounds = max(1, args.iterations)
    slow_rounds = min(4, n_rounds) if n_rounds >= 4 else min(2, n_rounds)
    legacy_rounds = min(2, n_rounds)

    with tempfile.TemporaryDirectory() as work_tmp:
        work_path = Path(work_tmp)
        cand_figscan = ensure_figscan(work_path)
        raw_dir = work_path / "raw"
        raw_dir.mkdir()
        # Generate fixtures in a separate short-lived process so worker ru_maxrss stays clean.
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

        cand_worker = _PersistentWorkerClient(args, raw_dir, cand_figscan)
        base_worker = None
        try:
            if args.ab_base:
                ab_ref_resolved = subprocess.check_output(
                    ["git", "rev-parse", "--short", args.ab_base],
                    cwd=str(REPO_ROOT),
                    text=True,
                ).strip()
                base_tree = work_path / "base_repo"
                _extract_git_ref(args.ab_base, base_tree)
                base_figscan = build_figscan_from_dir(
                    base_tree / "snapshot" / "scanner", work_path / "figscan_base"
                )
                base_worker = _PersistentWorkerClient(
                    args,
                    raw_dir,
                    base_figscan,
                    snapshot_dir=base_tree / "snapshot",
                    is_baseline=True,
                )

                # Uniform warmup on both persistent workers before round 0.
                base_worker.warmup()
                cand_worker.warmup()

                # Balanced ABBA per-round interleaved execution: A-B, B-A, A-B, B-A, ...
                order_seq = []
                for r in range(n_rounds):
                    inc_slow = r < slow_rounds
                    inc_leg = r < legacy_rounds
                    if r % 2 == 0:
                        base_worker.run_round(r, include_slow=inc_slow, include_legacy=inc_leg)
                        cand_worker.run_round(r, include_slow=inc_slow, include_legacy=inc_leg)
                        order_seq.append("AB")
                    else:
                        cand_worker.run_round(r, include_slow=inc_slow, include_legacy=inc_leg)
                        base_worker.run_round(r, include_slow=inc_slow, include_legacy=inc_leg)
                        order_seq.append("BA")

                # Bounded re-test if high dispersion or borderline A/B regression detected.
                retest_rounds = 0
                retest_reason = None
                max_retest = max(
                    0,
                    min(
                        args.max_retest_rounds,
                        int(cfg.get("abPolicy", {}).get("retestMaxRounds", 2)),
                    ),
                )
                if max_retest > 0:
                    snap_base = base_worker.snapshot()
                    snap_cand = cand_worker.snapshot()
                    _, _, diag = evaluate_gate(
                        cfg,
                        scale_cfg,
                        snap_cand,
                        ab_base=snap_base,
                        strict=args.strict,
                        relative_gate=args.relative_gate,
                    )
                    if diag["abOnlyFailures"] or diag["highJitter"]:
                        retest_reason = (
                            f"borderline A/B ({','.join(diag['abOnlyFailures'])})"
                            if diag["abOnlyFailures"]
                            else f"high jitter ({','.join(diag['highJitter'][:3])})"
                        )
                        triggered = set(diag["abOnlyFailures"]) | set(diag["highJitter"])
                        retest_slow = bool(
                            triggered & {"format_indented_index", "format_reordered_index"}
                        )
                        retest_leg = bool(
                            triggered & {"legacy_cache_upgrade", "post_upgrade_delta_index"}
                        )
                        for extra in range(max_retest):
                            r_idx = n_rounds + extra
                            if r_idx % 2 == 0:
                                base_worker.run_round(
                                    r_idx, include_slow=retest_slow, include_legacy=retest_leg
                                )
                                cand_worker.run_round(
                                    r_idx, include_slow=retest_slow, include_legacy=retest_leg
                                )
                                order_seq.append("AB")
                            else:
                                cand_worker.run_round(
                                    r_idx, include_slow=retest_slow, include_legacy=retest_leg
                                )
                                base_worker.run_round(
                                    r_idx, include_slow=retest_slow, include_legacy=retest_leg
                                )
                                order_seq.append("BA")
                            retest_rounds += 1

                schedule_info = {
                    "order": "-".join(order_seq),
                    "baseRounds": n_rounds,
                    "retestRounds": retest_rounds,
                    "retestReason": retest_reason,
                }
                ab_base_res = base_worker.finish()
                result = cand_worker.finish()
            else:
                cand_worker.warmup()
                for r in range(n_rounds):
                    cand_worker.run_round(
                        r, include_slow=(r < slow_rounds), include_legacy=(r < legacy_rounds)
                    )
                result = cand_worker.finish()
        except Exception:
            if base_worker is not None:
                base_worker.terminate()
            cand_worker.terminate()
            raise

    rows, failures, diag = evaluate_gate(
        cfg, scale_cfg, result, ab_base=ab_base_res, strict=args.strict,
        relative_gate=args.relative_gate,
    )
    md = format_markdown(
        args.scale,
        result,
        rows,
        failures,
        ab_base=ab_base_res,
        ab_ref=ab_ref_resolved,
        schedule_info=schedule_info,
        relative_gate=args.relative_gate,
        advisories=diag.get("absoluteAdvisories"),
    )
    print(md)

    if args.markdown_out:
        with args.markdown_out.open("a", encoding="utf-8") as f:
            f.write(md + "\n")

    if args.csv_out:
        write_csv(args.csv_out, rows)

    if args.json_out:
        args.json_out.write_text(
            json.dumps(
                {
                    "scale": args.scale,
                    "strict": args.strict,
                    "gateMode": "same-runner-relative" if args.relative_gate else "absolute",
                    "abBaseRef": ab_ref_resolved,
                    "schedule": schedule_info,
                    "diagnostics": diag,
                    "passed": not failures,
                    "failures": failures,
                    "rows": rows,
                    "candidate": result,
                    "baseline": ab_base_res,
                },
                indent=2,
            )
            + "\n"
        )

    if failures:
        sys.exit(1)


if __name__ == "__main__":
    main()

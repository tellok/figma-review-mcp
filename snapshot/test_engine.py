import contextlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import engine
import service


def node(i, *children, text=""):
    return {
        "id": str(i),
        "name": str(i),
        "type": "DOCUMENT" if not i else "FRAME",
        "children": children,
        "characters": text,
    }


class TestSnapshot(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def build(self, v, tree):
        dest = self.root / v
        dest.mkdir()
        raw = dest / "file.json"
        raw.write_text(
            json.dumps({"version": v, "document": tree, "styles": {"x": [1, 2]}})
        )
        with contextlib.closing(sqlite3.connect(dest / "index.db")) as db:
            return engine.index_file(raw, db, v)

    def test_deep_and_scoped(self):
        self.build("1", node(0, node(1, node(2, node(3, text="A"))), node(4)))
        self.build("2", node(0, node(1, node(2, node(3, text="B"))), node(4)))
        a, b = self.root / "1", self.root / "2"
        r = engine.compare(a, b, self.root / "delta")
        self.assertEqual((r["coverage"], r["modified"]), ([5, 5], 1))
        r = engine.compare(a, b, self.root / "sub", ["1", "2"])
        self.assertEqual((r["coverage"], r["modified"]), ([3, 3], 1))
        self.assertEqual(engine.compare(a, b, self.root / "same", ["4"])["modified"], 0)
        with self.assertRaises(ValueError):
            engine.compare(a, b, self.root / "missing", ["999"])

    def test_move_and_insert(self):
        self.build("1", node(0, node(1, node(3), node(5)), node(2)))
        self.build("2", node(0, node(1), node(2, node(3), node(6))))
        r = engine.compare(self.root / "1", self.root / "2", self.root / "diff")
        self.assertEqual((r["modified"], r["removed"], r["added"]), (3, 1, 1))

    def test_reject_partial_or_wrong_version(self):
        for data in [
            b'{"document":',
            b'{"version":"1"}',
            json.dumps({"version": "2", "document": node(0)}).encode(),
        ]:

            def write(raw, *args, data=data):
                raw.write_bytes(data)

            with (
                patch.object(engine, "download", write),
                self.assertRaises(ValueError),
            ):
                engine.snapshot(
                    self.root, "abc", "1", "secret", False, lambda *args: None
                )
            self.assertFalse((self.root / "1").exists())

    def test_invalid_ticket(self):
        with self.assertRaises(ValueError):
            service.dispatch("figma_download_snapshot", {"ticket": "bad"}, "test")

    def test_expiry_in_active_file(self):
        import os

        ns = self.root / ("1" * 64)
        ns.mkdir()
        (ns / "123").mkdir()
        os.utime(ns / "123", (1, 1))
        (ns / "456").mkdir()
        with patch.object(service, "ROOT", self.root):
            service.cleanup()
        self.assertFalse((ns / "123").exists())
        self.assertTrue((ns / "456").exists())

    def test_pressure_lru_and_continue(self):
        import os
        from types import SimpleNamespace

        ns = self.root / ("a" * 64)
        other = self.root / ("b" * 64)
        ns.mkdir()
        other.mkdir()
        old, next_old, recent = other / "7", ns / "8", ns / "9"
        for p, age in [(recent, 3), (next_old, 2), (old, 1)]:
            p.mkdir()
            os.utime(p, (age, age))
        (other / "job.json").write_text('{"snapshots":[{"version":"7"}]}')
        (other / "job.db").touch()

        def usage(path):
            return SimpleNamespace(
                free=engine.RESERVE - int(old.exists()) - int(next_old.exists())
            )

        def download(raw, *args):
            self.assertTrue(recent.exists())
            self.assertFalse(any(other.iterdir()))
            self.assertFalse(next_old.exists())
            raw.write_text(json.dumps({"version": "10", "document": node(0)}))

        with (
            patch.object(service, "ROOT", self.root),
            patch.object(engine.shutil, "disk_usage", usage),
            patch.object(engine, "download", download),
        ):
            self.assertEqual(
                service.prepare(ns, "abc", ["10"], "test", False, lambda *args: None),
                [ns / "10"],
            )

    def test_pressure_protects_required_ticket_and_stream(self):
        import time

        ns = self.root / ("a" * 64)
        ns.mkdir()
        for n in ["1", "2", "3", "4"]:
            (ns / n).mkdir()
        with (
            patch.object(service, "ROOT", self.root),
            patch.dict(
                service.tickets, {"valid": (time.time() + 60, ns / "2" / "file.json")}
            ),
            patch.dict(service.streams, {ns / "3": 1}),
            patch.object(engine.shutil, "disk_usage") as usage,
            patch.object(engine, "download") as download,
        ):
            usage.return_value.free = 0
            with self.assertRaisesRegex(ValueError, "disk reserve"):
                service.prepare(
                    ns, "abc", ["5", "1"], "test", False, lambda *args: None
                )
            download.assert_not_called()
            self.assertEqual(sorted(p.name for p in ns.iterdir()), ["1", "2", "3"])

    def test_offsets_and_formatting(self):
        tree = node(0, node(1, node(2, text='交易🚀 "x"\n' * 12000), text="尾部属性"))
        tree["children"][0]["style"] = {"n": 1.0, "nested": [{"children": []}]}
        self.build("1", tree)
        dest = self.root / "2"
        dest.mkdir()
        raw = dest / "file.json"
        raw.write_text(
            json.dumps(
                {"document": tree, "version": "2"},
                ensure_ascii=False,
                sort_keys=True,
                indent=2,
            )
        )
        with contextlib.closing(sqlite3.connect(dest / "index.db")) as db:
            engine.index_file(raw, db, "2")
        with contextlib.closing(engine.connect(dest)) as db, raw.open("rb") as src:
            for nid in ("0", "1", "2"):
                row = db.execute("SELECT * FROM nodes WHERE id=?", (nid,)).fetchone()
                data = engine.attributes(src, row)
                expected = dict(tree)
                expected["children"] = [c["id"] for c in tree["children"]]
                self.assertEqual(data, expected)
                if tree["children"]:
                    tree = tree["children"][0]
        self.assertEqual(
            engine.compare(self.root / "1", dest, self.root / "delta")["modified"], 0
        )

    def test_moving_into_scope(self):
        self.build("1", node(0, node(1, node(3)), node(2)))
        self.build("2", node(0, node(1), node(2, node(3))))
        for scope, coverage in [(["2"], [1, 2]), (["1"], [2, 1]), (["0", "1"], [4, 4])]:
            r = engine.compare(
                self.root / "1", self.root / "2", self.root / ("m" + scope[0]), scope
            )
            self.assertEqual(r["coverage"], coverage)
            self.assertEqual(r["modified"], 3 if "0" in scope else 2)

    def test_node_read(self):
        ns = self.root / engine.digest(
            engine.encode([engine.digest(b"test"), "file", False])
        )
        ns.mkdir()
        with patch.object(self, "root", ns), patch.object(service, "ROOT", ns.parent):
            info = self.build("1", node(0, node(1, text="深层文字")))
            (ns / "1" / "info.json").write_bytes(engine.encode(info))
            data = service.dispatch(
                "figma_read_nodes",
                {"fileKey": "file", "version": "1", "nodeIds": ["0", "1", "2"]},
                "test",
            )
            self.assertEqual(data["nodes"]["0"]["children"], ["1"])
            self.assertEqual(data["nodes"]["1"]["characters"], "深层文字")
            self.assertIsNone(data["nodes"]["2"])

    def test_invalid_stream(self):
        raw = self.root / "file.json"
        for document in [
            '{"id":"0","type":"DOCUMENT","children":{}}',
            '{"id":"0","id":"1","type":"DOCUMENT"}',
            '{"id":"0","type":"DOCUMENT","children":[',
        ]:
            raw.write_text('{"version":"1","document":' + document + "}")
            with (
                contextlib.closing(sqlite3.connect(":memory:")) as db,
                self.assertRaises(ValueError),
            ):
                engine.index_file(raw, db, "1")

    def test_delta_shifts_chain_and_eviction(self):
        import shutil

        def build(v, text, extra=False):
            dest = self.root / (v + ".partial")
            dest.mkdir()
            leaf = node(3, text="unchanged")
            leaf["name"] = "same"
            tree = node(0, node(1, node(2, text=text)), leaf)
            if extra:
                tree["children"] += (node(4),)
            (dest / "file.json").write_bytes(
                engine.encode({"version": v, "document": tree})
            )
            engine.build_index(dest, v)
            dest.rename(self.root / v)
            return self.root / v

        a = build("1", "A")
        b = build("2", "much longer 交易")
        c = build("3", "x")
        for v in [b, c]:
            self.assertTrue((v / "index.db").samefile(a / "index.db"))
            with (
                contextlib.closing(engine.connect(v)) as db,
                (v / "file.json").open("rb") as raw,
            ):
                for row in db.execute("select * from nodes"):
                    data = engine.attributes(raw, row)
                    self.assertEqual(data["id"], row["id"])
                    self.assertEqual(data["name"], row["name"])
        shutil.rmtree(a)
        self.assertEqual(engine.compare(b, c, self.root / "out")["modified"], 1)
        d = build("4", "x", True)
        self.assertTrue((d / "delta.db").exists())
        self.assertEqual(engine.compare(c, d, self.root / "next")["added"], 1)

    def test_structural_matches_independent_indexes(self):
        import time

        trees = [
            node(
                0,
                node(1, node(3, node(7)), node(5), node(8)),
                node(2, node(9)),
                node(10),
            ),
            node(
                0,
                node(2, node(3, node(7)), node(6), node(9)),
                node(1, node(8)),
                node(11),
            ),
            node(
                0,
                node(2, node(9), node(6), node(3, node(7))),
                node(1, node(8, text="edit")),
                node(11),
            ),
        ]

        def rows(path):
            with contextlib.closing(sqlite3.connect(path)) as db:
                return [
                    json.loads(r[0])
                    for r in db.execute("SELECT data FROM changes ORDER BY seq")
                ]

        for i, tree in enumerate(trees, 1):
            v = str(i)
            tmp = self.root / (v + ".partial")
            tmp.mkdir()
            (tmp / "file.json").write_bytes(
                engine.encode({"document": tree, "version": v})
            )
            info = engine.build_index(tmp, v)
            if i > 1:
                self.assertEqual(info["indexMode"], "structural")
                self.assertGreater(info["reusedNodes"], 0)
            (tmp / "info.json").write_bytes(engine.encode(info))
            tmp.rename(self.root / v)
        for i, tree in enumerate(trees, 1):
            self.build(str(i + 10), tree)
        for i, j in [(1, 2), (2, 3), (3, 1)]:
            a, b = self.root / str(i), self.root / str(j)
            full = self.root / f"full{i}"
            engine.compare(a, b, full)
            for k, ids in enumerate(
                [[], ["1"], ["2"], ["1", "2", "3"], ["3"], ["10", "11"]]
            ):
                if i == 2 and k == 5:
                    continue
                dest = self.root / f"scope{i}-{k}"
                ref = self.root / f"ref{i}-{k}"
                actual = engine.compare(a, b, dest, ids, full if ids else None)
                expected = engine.compare(
                    self.root / str(i + 10), self.root / str(j + 10), ref, ids
                )
                self.assertEqual(actual, expected)
                self.assertEqual(
                    sorted(rows(dest), key=lambda r: r["id"]),
                    sorted(rows(ref), key=lambda r: r["id"]),
                )

        def compare(ids):
            return service.comparison(
                self.root,
                ["abc", ["1", "2"], False, ids],
                [self.root / "1", self.root / "2"],
                [True, True],
                time.monotonic(),
            )

        self.assertFalse(compare(["1"])["pairCacheHit"])
        with patch.object(engine, "differences", side_effect=AssertionError):
            self.assertTrue(compare(["2"])["pairCacheHit"])

    def test_nested_page_and_timer(self):
        import prewarm

        token = "t"
        with patch.object(service, "ROOT", self.root):
            self.root = self.root / engine.digest(
                engine.encode([engine.digest(token.encode()), "abc", False])
            )
            self.root.mkdir()
            self.build("1", node(0, node(1, node(3)), node(2)))
            self.build("2", node(0, node(1), node(2, node(3))))
            self.assertEqual(
                service.active_pages((token, "abc", False), ["1", "2"], ["3"]),
                ["2", "1", "3"],
            )
        timer = prewarm.Scheduler()
        with (
            patch.object(prewarm.time, "monotonic", return_value=1),
            patch.object(
                timer.wake, "wait", side_effect=[False, KeyboardInterrupt]
            ) as wait,
        ):
            with self.assertRaises(KeyboardInterrupt):
                timer.run(None)
            self.assertEqual(wait.call_args.args, (300,))

    def test_timer_and_limits(self):
        import urllib.error

        import prewarm

        versions = [
            {"id": "2", "created_at": "2026-12-22T16:30:00Z"},
            {"id": "1", "created_at": "2026-12-22T15:59:00Z"},
            {"id": "3", "created_at": "2026-12-23T03:00:00Z"},
        ]
        self.assertEqual(prewarm.pairs(versions), [("2", "3"), ("1", "3")])
        timer = prewarm.Scheduler()
        with patch.object(prewarm.time, "monotonic", return_value=100) as clock:
            timer.record("a", "x", False, ["1", "2"], "3")
            timer.record("a", "x", False, ["2"])
            timer.record("a", "y", True)
            timer.record("b", "x", False)
            self.assertEqual(timer.active()[0][1], ["2", "1"])

            def latest(key, token):
                if token == "a":
                    raise urllib.error.HTTPError(
                        "", 429, "", {"Retry-After": "600"}, None
                    )
                return versions

            calls = []
            with patch.object(prewarm, "latest", side_effect=latest) as history:
                timer.tick(lambda t, a: calls.append(t))
                self.assertEqual(calls, ["b", "b"])
                clock.return_value += 300
                timer.tick(lambda t, a: calls.append(t))
                self.assertEqual(history.call_count, 3)
                clock.return_value += 300
                timer.tick(lambda t, a: calls.append(t))
                self.assertEqual(history.call_count, 5)
                self.assertFalse(timer.charge("a"))
                for _ in range(10):
                    timer.charge("b")
                self.assertEqual(timer.calls, prewarm.MAX_CALLS)
                clock.return_value += 86400
                self.assertEqual(timer.active(), [])
        with patch.object(prewarm.time, "time", return_value=0):
            self.assertEqual(prewarm.retry_seconds("Thu, 01 Jan 1970 00:01:00 GMT"), 61)

    def test_scheduler_cold_hot_and_notifications(self):
        import queue

        import prewarm

        class Stop(Exception):
            pass

        class Jobs(queue.Queue):
            def get(self, timeout):
                if self.empty():
                    raise Stop
                return super().get(timeout=timeout)

        timer = prewarm.Scheduler()
        versions = [
            {"id": str(i), "created_at": f"2026-01-01T00:0{i}:00Z"} for i in [2, 1]
        ]

        def download(path, key, v, token, paths):
            data = engine.encode(
                {"version": v, "document": node(0, node(1, text=v), node(2))}
            )
            path.write_bytes(data)
            return engine.digest(data)

        with (
            patch.object(service, "ROOT", self.root),
            patch.object(service, "scheduler", timer),
            patch.object(service, "jobs", {}),
            patch.object(service, "pending", Jobs(8)),
            patch.object(prewarm, "latest", return_value=versions) as latest,
            patch.object(engine, "download", side_effect=download) as fetch,
        ):
            for key in ["x", "y"]:
                service.dispatch(
                    "activity",
                    {"fileKey": key, "nodeIds": ["1", "2"], "head": "2"},
                    "t",
                )
            before = timer.active()
            timer.tick(service.warm_submit)
            self.assertEqual(service.pending.qsize(), 6)
            with self.assertRaises(Stop):
                service.worker()
            self.assertEqual(fetch.call_count, 4)
            self.assertEqual(service.jobs, {})
            timer.tick(service.warm_submit, True)
            self.assertEqual(latest.call_count, 2)
            timer.tick(service.warm_submit)
            self.assertTrue(service.pending.empty())
            self.assertEqual(timer.active(), before)
            for key in ["x", "y"]:
                for ids in [[], ["1"], ["2"]]:
                    args = {
                        "fileKey": key,
                        "nodeIds": ids,
                        "fromVersion": "1",
                        "toVersion": "2",
                    }
                    result = service.dispatch("figma_compare_result", args, "t")
                    self.assertTrue(result["cacheHit"])
                    self.assertEqual(result["total"], int(ids != ["2"]))
                    self.assertEqual(
                        service.dispatch("figma_compare_result", args, "other")[
                            "state"
                        ],
                        "not_found",
                    )
            versions.insert(0, {"id": "3", "created_at": "2026-01-01T00:03:00Z"})
            timer.record("t", "x", False, head="3")
            timer.tick(service.warm_submit, True)
            with self.assertRaises(Stop):
                service.worker()
            self.assertEqual(fetch.call_count, 5)
            self.assertEqual(service.jobs, {})


class ReportTests(unittest.TestCase):
    def test_complete(self):
        import gzip

        from aggregate import report

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            versions = []
            for version in ("1", "2"):
                folder = root / version
                folder.mkdir()
                versions.append(folder)
                raw = folder / "file.json"
                children = [node(i, text=version) for i in range(10, 320)]
                for child in children:
                    child["type"] = "TEXT"
                component = node(2, *children)
                component["type"] = "INSTANCE"
                raw.write_bytes(
                    engine.encode(
                        {"version": version, "document": node(0, node(1, component))}
                    )
                )
                engine.build_index(folder, version)
            db = root / "changes.db"
            r = engine.compare(*versions, db)
            self.assertEqual(r["modified"], 310)
            path = root / "changes.gz"
            stats = report(versions, db, path, 310)
            self.assertEqual(stats["byFrame"]["items"][0]["count"], 310)
            self.assertEqual(stats["byComponent"]["items"][0]["id"], "2")
            self.assertEqual(stats["sha256"], engine.digest(path.read_bytes()))
            with gzip.open(path) as f:
                self.assertEqual(
                    [json.loads(row)["id"] for row in f], list(map(str, range(10, 320)))
                )

    def test_cached_views(self):
        import base64
        import gzip
        import time

        with (
            tempfile.TemporaryDirectory() as d,
            patch.object(service, "ROOT", Path(d)),
            patch.object(service, "tickets", {}),
        ):
            root = Path(d) / engine.digest(
                engine.encode([engine.digest(b"t"), "abc", False])
            )
            job = engine.digest(
                engine.encode([root.name, ["abc", ["1", "2"], False, []]])
            )
            root.mkdir()
            for v in ("1", "2"):
                (root / v).mkdir()
            row = engine.encode({"id": "1", "change": "added"})
            with contextlib.closing(sqlite3.connect(root / (job + ".db"))) as db:
                db.execute("create table changes(seq integer primary key,data blob)")
                db.executemany("insert into changes(data) values(?)", [(row,)] * 53)
                db.commit()
            blob = gzip.compress((row + b"\n") * 53)
            (root / (job + ".gz")).write_bytes(blob)
            info = {
                "state": "ready",
                "complete": True,
                "added": 53,
                "removed": 0,
                "modified": 0,
                "aggregate": {
                    "rows": 53,
                    "sha256": engine.digest(blob),
                    "bytes": len(blob),
                    "byFrame": {"truncated": True},
                    "byComponent": {"truncated": False},
                },
            }
            (root / (job + ".json")).write_bytes(engine.encode(info))

            def call(**kw):
                return service.dispatch(
                    "figma_compare_result",
                    dict(fileKey="abc", fromVersion="1", toVersion="2", **kw),
                    "t",
                )

            self.assertEqual(call()["returned"], 10)
            self.assertEqual(call(limit=50)["nextOffset"], 50)
            self.assertFalse(call(offset=50)["hasMore"])
            with self.assertRaises(ValueError):
                call(limit=1000)
            self.assertTrue(call(view="summary")["truncated"])
            export = call(view="export")
            self.assertEqual(export["rows"], 53)
            chunk = service.dispatch(
                "figma_download_snapshot", {"ticket": export["ticket"]}, "t"
            )
            self.assertEqual(base64.b64decode(chunk["base64"]), blob)
            service.tickets[export["ticket"]] = (time.time() - 1, root / (job + ".gz"))
            with self.assertRaises(ValueError):
                service.dispatch(
                    "figma_download_snapshot", {"ticket": export["ticket"]}, "t"
                )


class OptimizedEngineTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def _integrity(self, db_path):
        with contextlib.closing(sqlite3.connect(db_path)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])

    def _rows_bytes(self, db_path):
        with contextlib.closing(sqlite3.connect(db_path)) as db:
            return [r[0] for r in db.execute("SELECT data FROM changes ORDER BY seq")]

    def test_sqlite_integrity_overflow_and_empty(self):
        # Build a tree with huge children list (>16KB) and huge name (>20KB) to force SQLite overflow pages
        wide_children = [node(i, text="x") for i in range(10, 1510)]
        big = node(0, node(1, *wide_children))
        big["children"][0]["name"] = "🚀" * 6000
        d1 = self.root / "1"
        d1.mkdir()
        (d1 / "file.json").write_bytes(engine.encode({"version": "1", "document": big}))
        info1 = engine.build_index(d1, "1")
        self.assertEqual(info1["nodes"], 1502)
        self._integrity(d1 / "index.db")

        # Identical second version -> sparse delta with 0 override rows & empty changes table
        d2 = self.root / "2"
        d2.mkdir()
        (d2 / "file.json").write_bytes(engine.encode({"version": "2", "document": big}))
        info2 = engine.build_index(d2, "2")
        self.assertEqual(info2["indexMode"], "sparse")
        self.assertEqual(info2["reusedNodes"], 1502)
        self._integrity(d2 / "delta.db")

        diff_empty = self.root / "empty.db"
        res = engine.compare(d1, d2, diff_empty)
        self.assertEqual((res["added"], res["removed"], res["modified"]), (0, 0, 0))
        self._integrity(diff_empty)

    def test_canonical_go_vs_python_diff_parity(self):
        # Exercise tricky floats, booleans, HTML chars, control chars, multi-byte UTF-8 truncation, brief >512B
        n1_a = {
            "id": "1:1",
            "name": "A" * 250 + "🚀",
            "type": "TEXT",
            "characters": '<tag>&"\x01\b\f\n\r\t交易' + "🚀" * 200,
            "f_zero": 0.0,
            "f_negzero": -0.0,
            "f_one": 1.0,
            "f_small": 1e-5,
            "f_border": 1e-4,
            "f_big": 1e16,
            "i_one": 1,
            "b_true": True,
            "removed_key": {"z": 1, "a": [1.0, 2]},
        }
        n1_b = {
            "id": "1:1",
            "name": "A" * 250 + "🚀",
            "type": "TEXT",
            "characters": '<tag>&"\x01\b\f\n\r\t更新' + "中" * 200,
            "f_zero": -0.0,
            "f_negzero": 0.0,
            "f_one": 1,  # 1.0 vs 1: canonical differs, Python == is True -> fields omits f_one
            "f_small": 2e-5,
            "f_border": 1e-4,
            "f_big": 2e16,
            "i_one": True,
            "b_true": False,
            "added_key": "new<&>",
        }
        doc1 = {"id": "0:0", "name": "Doc" + "名" * 120, "type": "DOCUMENT", "children": [{"id": "1:0", "name": "P" * 120, "type": "CANVAS", "children": [n1_a]}]}
        doc2 = {"id": "0:0", "name": "Doc" + "名" * 120, "type": "DOCUMENT", "children": [{"id": "1:0", "name": "P" * 120, "type": "CANVAS", "children": [n1_b]}]}

        # Go fast path (build_index with index.idx)
        g1, g2 = self.root / "g1", self.root / "g2"
        g1.mkdir()
        g2.mkdir()
        (g1 / "file.json").write_bytes(engine.encode({"version": "1", "document": doc1}))
        (g2 / "file.json").write_bytes(engine.encode({"version": "2", "document": doc2}))
        engine.build_index(g1, "1")
        engine.build_index(g2, "2")
        go_db = self.root / "go.db"
        go_res = engine.compare(g1, g2, go_db)
        self._integrity(go_db)

        # Python fallback path (index_file without index.idx)
        p1, p2 = self.root / "p1", self.root / "p2"
        p1.mkdir()
        p2.mkdir()
        (p1 / "file.json").write_bytes(engine.encode({"version": "1", "document": doc1}))
        (p2 / "file.json").write_bytes(engine.encode({"version": "2", "document": doc2}))
        with contextlib.closing(sqlite3.connect(p1 / "index.db")) as db:
            engine.index_file(p1 / "file.json", db, "1")
        with contextlib.closing(sqlite3.connect(p2 / "index.db")) as db:
            engine.index_file(p2 / "file.json", db, "2")
        py_db = self.root / "py.db"
        py_res = engine.compare(p1, p2, py_db)

        self.assertEqual(go_res, py_res)
        self.assertEqual(self._rows_bytes(go_db), self._rows_bytes(py_db))

    def test_span_structural_connect_attributes_and_active_pages(self):
        ns = self.root / engine.digest(engine.encode([engine.digest(b"tok"), "fk", False]))
        ns.mkdir()
        t1 = node(0, node(1, node(3, text="a"), node(4, text="b")), node(2, node(5, text="c")))
        t2 = node(0, node(1, node(4, text="b")), node(2, node(3, text="a"), node(5, text="c"), node(6, text="new")))
        for v, tree in (("1", t1), ("2", t2)):
            tmp = ns / (v + ".partial")
            tmp.mkdir()
            (tmp / "file.json").write_bytes(engine.encode({"version": v, "document": tree}))
            info = engine.build_index(tmp, v)
            (tmp / "info.json").write_bytes(engine.encode(info))
            tmp.rename(ns / v)
            if v == "2":
                self.assertEqual(info["indexMode"], "structural")
                self._integrity(ns / v / "delta.db")

        # Verify SQLite connect() + SELECT * FROM nodes + attributes() over spans view
        with contextlib.closing(engine.connect(ns / "2")) as db, (ns / "2" / "file.json").open("rb") as raw:
            rows = db.execute("SELECT * FROM nodes ORDER BY pos").fetchall()
            self.assertEqual([r["id"] for r in rows], ["0", "1", "4", "2", "3", "5", "6"])
            for r in rows:
                attr = engine.attributes(raw, r)
                self.assertEqual(attr["id"], r["id"])
                by_id = db.execute("SELECT * FROM nodes WHERE id=?", (r["id"],)).fetchone()
                self.assertEqual(by_id["pos"], r["pos"])

        # Verify service.active_pages resolves moved node across spans delta
        with patch.object(service, "ROOT", self.root):
            self.assertEqual(service.active_pages(("tok", "fk", False), ["1", "2"], ["3"]), ["2", "1", "3"])

    def test_legacy_v5_cross_compare_and_cache_invalidation(self):
        # Legacy v5 index (no index.idx) compared with new index (with index.idx)
        l1 = self.root / "1"
        l1.mkdir()
        (l1 / "file.json").write_bytes(engine.encode({"version": "1", "document": node(0, node(1, text="old"))}))
        with contextlib.closing(sqlite3.connect(l1 / "index.db")) as db:
            engine.index_file(l1 / "file.json", db, "1")
        self.assertFalse((l1 / "index.idx").exists())

        n2 = self.root / "2"
        n2.mkdir()
        (n2 / "file.json").write_bytes(engine.encode({"version": "2", "document": node(0, node(1, text="new"))}))
        info2 = engine.build_index(n2, "2")
        self.assertGreaterEqual(info2["nodes"], 2)
        res = engine.compare(l1, n2, self.root / "cross.db")
        self.assertEqual(res["modified"], 1)

        # Verify _dispatch_encoded invalidates when version dir disappears
        svc_root = self.root / "svc"
        svc_root.mkdir()
        ns = svc_root / engine.digest(engine.encode([engine.digest(b"t"), "abc", False]))
        ns.mkdir()
        (ns / "1").mkdir()
        (ns / "2").mkdir()
        job = engine.digest(engine.encode([ns.name, ["abc", ["1", "2"], False, []]]))
        row = engine.encode({"id": "1", "change": "added"})
        with contextlib.closing(sqlite3.connect(ns / (job + ".db"))) as db:
            db.execute("CREATE TABLE changes(seq INTEGER PRIMARY KEY, data BLOB)")
            db.execute("INSERT INTO changes(data) VALUES(?)", (row,))
            db.commit()
        (ns / (job + ".json")).write_bytes(
            engine.encode({"state": "ready", "complete": True, "added": 1, "removed": 0, "modified": 0})
        )
        with patch.object(service, "ROOT", svc_root):
            args = {"fileKey": "abc", "fromVersion": "1", "toVersion": "2"}
            ans1, raw1 = service._dispatch_encoded("figma_compare_result", args, "t")
            self.assertTrue(ans1["cacheHit"])
            ans2, raw2 = service._dispatch_encoded("figma_compare_result", args, "t")
            self.assertEqual(raw1, raw2)
            (ns / "2").rmdir()
            ans3, _ = service._dispatch_encoded("figma_compare_result", args, "t")
            self.assertEqual(ans3["state"], "not_found")


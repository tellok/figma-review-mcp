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

    def test_alternatives(self):
        import review, preview

        v = self.root / "1"
        self.build(
            "1",
            node(
                0,
                node(1, node(3, text="</script>"), node(5)),
                node(2, node(4, text="B")),
            ),
        )
        path = self.root / "pairs"
        roots = ["1", "2"]
        result = review.nodes(v, v, path, roots)
        self.assertEqual(result["coverage"], [3, 2])
        self.assertEqual((result["removed"], result["added"]), (2, 1))
        self.assertEqual(result["mode"], "same-snapshot")
        result["snapshots"] = [{"lastModified": "2026-01-01T00:00:00Z"}] * 2
        with patch.object(preview, "renders", return_value={}):
            meta = preview.generate("file", "test", [v, v], path, roots, result)
        with contextlib.closing(sqlite3.connect(path)) as db:
            html = db.execute("select html from report").fetchone()[0]
        self.assertIn(r"\u003c/script>", html)
        self.assertEqual(meta["sha256"], engine.digest(html.encode()))
        self.assertEqual(
            review.nodes(v, v, self.root / "same", ["1", "1"])["modified"], 0
        )
        with self.assertRaises(ValueError):
            review.nodes(v, v, self.root / "bad", ["1", "999"])

    def test_review_tags(self):
        import review

        self.assertEqual(
            review.classify({"absoluteBoundingBox": [{"x": 0}, {"x": 1}]}), ["moved"]
        )
        self.assertEqual(
            review.classify({"absoluteBoundingBox": [{"width": 1}, {"width": 2}]}),
            ["style"],
        )
        self.assertEqual(review.classify({"characters": ["a", "b"]}), ["text"])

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
        self.assertFalse((d / "delta.db").exists())
        self.assertEqual(engine.compare(c, d, self.root / "next")["added"], 1)

    def test_precompute(self):
        import prewarm

        versions = [
            {"id": "2", "created_at": "2026-12-22T16:30:00Z"},
            {"id": "1", "created_at": "2026-12-22T15:59:00Z"},
            {"id": "3", "created_at": "2026-12-23T03:00:00Z"},
        ]
        self.assertEqual(prewarm.pairs(versions), [("2", "3"), ("1", "3")])
        ready = {"state": "ready", "complete": True, "coverage": [3, 3], "modified": 1}
        with (
            patch.object(prewarm, "latest", return_value=versions),
            patch.object(
                prewarm, "submit", side_effect=[{"state": "queued"}] + [ready] * 4
            ) as submit,
            patch.object(prewarm.time, "sleep"),
        ):
            prewarm.run("file", ["1"], "secret", self.root)
            self.assertEqual(submit.call_count, 5)
            self.assertTrue(submit.call_args_list[1].args[2])
            prewarm.run("file", ["1"], "secret", self.root)
            self.assertEqual(submit.call_count, 5)
        self.assertNotIn(b"secret", next(self.root.iterdir()).read_bytes())

    def test_precompute_failure(self):
        import prewarm

        versions = [
            {"id": "2", "created_at": "2026-12-22T16:30:00Z"},
            {"id": "1", "created_at": "2026-12-22T15:59:00Z"},
        ]
        with (
            patch.object(prewarm, "latest", return_value=versions),
            patch.object(
                prewarm, "submit", return_value={"state": "failed", "retryAfter": "600"}
            ) as submit,
        ):
            with self.assertRaises(RuntimeError):
                prewarm.run("file", ["1"], "secret", self.root)
            prewarm.run("file", ["1"], "secret", self.root)
            self.assertEqual(submit.call_count, 1)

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


STAMP = "2026-01-01T00:00:00Z"
EDIT = "2026-01-01T00:24:04Z"


def fixture_head(key, token, endpoint, params, limit):
    return dict(version=params["version"], lastModified=STAMP)


def fixture_pair(root, key, versions=("1", "2")):
    # Older tests hand-build result files and indexes. Give these the same
    # revision identity as the synthetic shallow endpoint.
    snapshots = []
    for v in versions:
        path = root / v / "info.json"
        info = json.loads(path.read_bytes()) if path.exists() else {}
        info.update(version=v, lastModified=STAMP, geometry=False)
        path.write_bytes(engine.encode(info))
        snapshots.append(info)
    return service._job_hash(root.name, key, versions, False, (), (STAMP, STAMP)), snapshots


class RevisionTests(unittest.TestCase):
    def setUp(self):
        import queue

        class Jobs(queue.Queue):
            def get(self, timeout):
                if self.empty():
                    raise StopIteration
                return super().get(timeout=timeout)

        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.stamps = {"1": STAMP, "2": STAMP}
        self.pair = dict(fileKey="demo", fromVersion="1", toVersion="2")
        self.downloaded = []
        self.probes = []
        self.enterContext(patch.multiple(service, ROOT=self.root, pending=Jobs(8),
                                         jobs={}, tickets={}, _page_sessions=service._BoundedLRU(128),
                                         scheduler=None, _upstream=self.head))
        self.enterContext(patch.object(engine, "download", self.download))

    def head(self, key, token, endpoint, params, limit):
        self.assertEqual(params["depth"], 1)
        v = params["version"]
        self.probes.append((key, token, v, params.get("geometry")))
        return dict(version=v, lastModified=self.stamps[v])

    def download(self, path, key, version, token, paths):
        self.downloaded.append((key, token, version, paths))
        old = version == "2" and self.stamps["2"] == STAMP
        # 93 changed leaves and their parent, plus 24 removed and 48 added.
        common = [node(i, text="stale" if old else "") for i in range(10, 103)]
        extra = range(200, 248) if old else range(103, 127)
        page = node(1, *common, *(node(i) for i in extra))
        if version == "2" and not old:
            page["name"] = "renamed"
        if version == "1" and self.stamps["1"] == EDIT:
            page["name"] = "renamed"
        raw = engine.encode(dict(version=version, lastModified=self.stamps[version],
                                 document=node(0, page)))
        path.write_bytes(raw)
        return engine.digest(raw)

    def drain(self):
        with self.assertRaises(StopIteration):
            service.worker()
        self.assertEqual(service.jobs, {})

    def call(self, start=False, token="fixture", **opts):
        name = "figma_compare_versions" if start else "figma_compare_result"
        result, body = service._dispatch_encoded(name, dict(self.pair, **opts), token)
        self.assertEqual(result, json.loads(body))
        return result

    def ready(self, **opts):
        result = self.call(True, **opts)
        for _ in range(2):
            if result["state"] == "queued":
                self.drain()
                result = self.call(**opts)
        self.assertEqual(result["state"], "ready")
        return result

    def restart(self):
        for cache in (service._resp_cache, service._json_cache, service._page_cache,
                      service._heads, service._design_bases, service._dep_cache, service._page_sessions):
            cache.clear()
        service._legacy_pair.cache_clear()
        service.jobs.clear()

    def test_cached_and_restarted(self):
        before = self.ready()
        self.assertEqual([before[k] for k in ("added", "removed", "modified")], [48, 24, 94])
        self.assertEqual(self.call()["jobId"], before["jobId"])
        self.restart()
        self.stamps["2"] = EDIT
        after = self.ready()
        self.assertEqual([after[k] for k in ("added", "removed", "modified")], [0, 0, 1])
        self.assertEqual(after["changes"][0]["id"], "1")
        self.assertNotEqual(before["jobId"], after["jobId"])
        self.assertEqual(self.ready()["jobId"], after["jobId"])
        self.stamps["1"] = EDIT
        self.assertEqual(self.ready()["total"], 0)
        self.assertEqual([d[2] for d in self.downloaded], ["1", "2", "2", "1"])

    def test_only_old_snapshots(self):
        self.ready()
        for group in list(service.cache_groups()):
            if group[0].is_file():
                service.remove_group(group)
        self.restart()
        self.stamps["2"] = EDIT
        self.assertEqual(self.ready(nodeIds=["1"])["total"], 1)
        self.assertEqual([d[2] for d in self.downloaded], ["1", "2", "2"])

    def snapshot(self, name, **args):
        return service.dispatch("figma_" + name, dict(fileKey="demo", version="2", **args), "fixture")

    def test_views_snapshot_reads_and_tickets(self):
        import base64

        def ticket_bytes(ticket):
            result = bytearray()
            while True:
                part = service.dispatch("figma_download_snapshot",
                                        dict(ticket=ticket["ticket"], offset=len(result)), "fixture")
                result.extend(base64.b64decode(part["base64"]))
                if part["eof"]:
                    self.assertEqual(engine.digest(result), ticket["sha256"])
                    return bytes(result)

        old = self.ready(limit=1)
        self.assertEqual(self.call(offset=1, limit=1)["offset"], 1)
        self.assertEqual(self.call(offset=1, jobId=old["jobId"], limit=1)["offset"], 1)
        self.assertEqual(self.ready(view="overview")["totalChanges"], 166)
        self.assertEqual(self.ready(view="summary")["total"], 166)
        old_export = self.ready(view="export")
        old_snapshot = self.snapshot("download_snapshot")
        self.assertEqual(self.snapshot("read_nodes", nodeIds=["10"])["nodes"]["10"]["characters"], "stale")
        self.assertEqual(self.ready(nodeIds=["1"])["total"], 166)
        self.assertEqual(len(self.downloaded), 2)
        self.stamps["2"] = EDIT
        for name, args in (("read_nodes", dict(nodeIds=["1"])), ("get_snapshot_info", {}),
                           ("download_snapshot", {})):
            self.assertEqual(self.snapshot(name, **args)["state"], "not_found")
        self.assertEqual(self.call()["state"], "not_found")
        self.assertEqual(self.call(nodeIds=["1"])["state"], "not_found")
        new = self.ready(nodeIds=["1"])
        self.assertFalse(new["pairCacheHit"])
        self.assertEqual(new["total"], 1)
        full = self.call()
        self.assertEqual(full["total"], 1)
        self.assertEqual(self.snapshot("get_snapshot_info")["lastModified"], EDIT)
        self.assertEqual(self.snapshot("read_nodes", nodeIds=["1"])["nodes"]["1"]["name"], "renamed")
        self.assertEqual(self.snapshot("prepare_snapshot")["state"], "queued")
        self.drain()
        self.assertEqual(self.snapshot("prepare_snapshot")["snapshots"][0]["lastModified"], EDIT)
        for view, options in (("overview", {}), ("compact", {}), ("detail", dict(changeIds=["1"]))):
            result = self.ready(view=view, **options)
            self.assertEqual(result["totalChanges"], 1)
            self.assertEqual(result["snapshots"][1]["lastModified"], EDIT)
        self.assertEqual(self.ready(view="summary")["total"], 1)
        new_export = self.ready(view="export")
        self.assertEqual(new_export["rows"], 1)
        self.assertNotEqual(ticket_bytes(old_export), ticket_bytes(new_export))
        self.assertEqual(json.loads(ticket_bytes(old_snapshot))["lastModified"], STAMP)
        self.assertEqual(json.loads(ticket_bytes(self.snapshot("download_snapshot")))["lastModified"], EDIT)
        self.assertEqual(len(self.downloaded), 3)
        before = len(self.probes)
        for start in (False, True):
            for view in ("page", "compact", "overview"):
                page = self.call(start, jobId=old["jobId"], offset=1, view=view)
                self.assertEqual(page["snapshots"][1]["lastModified"], STAMP)
                self.assertEqual(page["total"], 166)
                self.assertEqual(page["jobId"], old["jobId"])
        self.assertEqual(len(self.probes), before)
        for start in (False, True):
            for view in ("page", "compact", "overview", "summary", "export", "detail"):
                options = dict(changeIds=["1"]) if view == "detail" else {}
                self.assertEqual(self.call(start, jobId=old["jobId"], view=view, **options)["error"],
                                 "comparison_revision_mismatch")
        self.assertEqual(len(self.probes), before + 24)
        self.restart()
        self.assertEqual(self.call(offset=1, jobId=full["jobId"])["error"], "comparison_revision_mismatch")
        self.assertEqual(self.call()["jobId"], full["jobId"])
        for start in (False, True):
            for view in ("page", "compact", "overview", "summary", "export"):
                self.assertEqual(self.call(start, jobId=old["jobId"], offset=1, view=view)["error"],
                                 "comparison_revision_mismatch")
                self.assertEqual(self.call(start, offset=1, view=view)["error"], "pin_job_id_for_pagination")
            self.assertEqual(self.call(start, jobId=full["jobId"], offset=1)["changes"], [])
            for opts in (dict(nodeIds=["1"]), dict(paths=True), dict(token="other"), dict(fileKey="other")):
                self.assertEqual(self.call(start, jobId=full["jobId"], **opts)["error"],
                                 "comparison_revision_mismatch")
        self.assertEqual(self.call(jobId=full["jobId"], offset=0)["total"], 1)
        self.assertEqual(self.call(offset=1)["error"], "pin_job_id_for_pagination")

    def rejected(self, job, **opts):
        result = self.call(jobId=job, offset=1, **opts)
        self.assertEqual(result["error"], "comparison_revision_mismatch")
        self.assertFalse(result["complete"])
        self.assertIn("offset 0 without jobId", result["hint"])
        self.assertNotIn("changes", result)
        self.assertNotIn("groups", result)

    def test_frozen_scope_order_and_grouping(self):
        scope = ["10", "12", "11"]
        views = [dict(view="page"), dict(view="compact", groupBy="module"),
                 dict(view="overview", groupBy="frame")]
        first = [self.ready(nodeIds=scope, limit=1, **view) for view in views]
        expected = [self.call(nodeIds=scope, limit=50, **view) for view in views]
        job = first[0]["jobId"]
        self.stamps["1"] = self.stamps["2"] = EDIT
        self.assertEqual(self.ready(nodeIds=scope)["total"], 0)
        before = len(self.probes), len(self.downloaded)
        for start in (True, False):
            for view, initial, whole in zip(views, first, expected):
                field = "groups" if view["view"] == "overview" else "changes"
                rows = list(initial[field])
                self.assertEqual(initial["nextOffset"], 1)
                for offset in (1, 2):
                    page = self.call(start, nodeIds=["11", "10", "11", "12"], jobId=job,
                                     offset=offset, limit=1, **view)
                    self.assertEqual(page["jobId"], job)
                    self.assertEqual([m["lastModified"] for m in page["snapshots"]], [STAMP, STAMP])
                    rows.extend(page[field])
                self.assertIsNone(page["nextOffset"])
                self.assertEqual(rows, whole[field])
                self.assertEqual({r["id"] for r in rows}, set(scope))
        self.assertEqual(before, (len(self.probes), len(self.downloaded)))
        self.assertTrue(service.pending.empty())

    def test_frozen_authorization_and_expiry(self):
        import time

        job = self.ready()["jobId"]
        before = len(self.probes)
        for opts in (dict(paths=True), dict(nodeIds=["1"]), dict(token="other"), dict(fileKey="other"),
                     dict(fromVersion="2", toVersion="1"), dict(toVersion="3")):
            self.rejected(job, **opts)
        for bad in (None, [], "../" + job, "f" * 64):
            self.rejected(bad)
        status = next(self.root.glob("*/" + job + ".json"))
        stamp = status.stat().st_mtime_ns
        now = time.monotonic()
        with patch.object(service.time, "monotonic", return_value=now + 899), \
                patch.object(service.time, "time", return_value=time.time() + 899):
            self.assertEqual(self.call(jobId=job, offset=1)["jobId"], job)
            self.assertEqual(status.stat().st_mtime_ns, stamp)
        with patch.object(service.time, "monotonic", return_value=now + 900):
            self.rejected(job)
        self.assertEqual(len(self.probes), before)
        self.rejected(job)
        self.assertEqual(self.call()["jobId"], job)
        with patch.object(service.time, "time", return_value=time.time() + 901):
            self.rejected(job)
        self.rejected(job)
        self.assertEqual(self.call()["jobId"], job)
        import os
        os.utime(status, (1, 1))
        self.rejected(job)
        self.assertEqual(status.stat().st_mtime, 1)
        self.assertTrue(service.pending.empty())

    def test_frozen_corruption_and_reclaim_bypass_no_cache(self):
        import os
        import threading
        from concurrent.futures import ThreadPoolExecutor

        job = self.ready(view="overview")["jobId"]
        status = next(self.root.glob("*/" + job + ".json"))
        before = len(self.probes)
        self.assertEqual(self.call(jobId=job, offset=1)["jobId"], job)
        status.with_suffix(".quick2").unlink()
        self.rejected(job, view="overview")
        self.rejected(job, view="compact", groupBy="frame")
        raw = status.read_bytes()
        stamp = status.stat().st_mtime_ns
        for corrupt in (raw.replace(STAMP.encode(), EDIT.encode()), b"{",
                        engine.encode(dict(json.loads(raw), complete=False)),
                        engine.encode(dict(json.loads(raw), scope=["1"])),
                        engine.encode(dict(json.loads(raw), state="failed")),
                        engine.encode(dict(json.loads(raw), jobId="f"*64))):
            self.assertNotEqual(raw, corrupt)
            status.write_bytes(corrupt)
            os.utime(status, ns=(stamp, stamp))
            self.rejected(job)
        status.write_bytes(raw)
        db = status.with_suffix(".db")
        self.assertEqual(self.call(jobId=job, offset=1)["jobId"], job)
        db.write_bytes(b"broken")
        self.rejected(job)
        started = threading.Event()

        def waiting():
            started.set()
            self.rejected(job)

        with ThreadPoolExecutor(1) as pool:
            with service.lock:
                task = pool.submit(waiting)
                self.assertTrue(started.wait(2))
                service.remove_group([status, db])
            task.result(timeout=3)
        self.assertFalse(status.exists())
        self.assertEqual(len(self.probes), before)
        self.assertTrue(service.pending.empty())

    def test_frozen_revoke_and_late_first_page(self):
        import threading
        import urllib.error
        from concurrent.futures import ThreadPoolExecutor

        job = self.ready()["jobId"]
        other = self.ready(fileKey="other")["jobId"]
        independent = self.ready(token="other")["jobId"]
        self.assertTrue(self.call(jobId=job, offset=1)["changes"])
        probe = service._probe_versions
        checked, resume = threading.Event(), threading.Event()

        def late(*args):
            result = probe(*args)
            checked.set()
            self.assertTrue(resume.wait(3))
            return result

        with ThreadPoolExecutor(1) as pool:
            with patch.object(service, "_probe_versions", late):
                pending = pool.submit(self.call)
                self.assertTrue(checked.wait(2))
            with patch.object(service, "_upstream", side_effect=urllib.error.HTTPError("", 403, "", {}, None)):
                self.assertEqual(self.snapshot("get_snapshot_info")["status"], 403)
                self.rejected(job)
            resume.set()
            self.assertEqual(pending.result(timeout=3)["error"], "comparison_revision_mismatch")
        self.rejected(job)
        self.assertTrue(self.call(fileKey="other", jobId=other, offset=1)["changes"])
        self.assertEqual(self.call()["jobId"], job)
        self.assertTrue(self.call(jobId=job, offset=1)["changes"])
        service.dispatch("activity", dict(fileKey="demo", accessDenied=401), "fixture")
        self.rejected(job)
        self.rejected(other, fileKey="other")
        self.assertTrue(self.call(token="other", jobId=independent, offset=1)["changes"])

    def test_frozen_prewarm_denial(self):
        import prewarm
        import urllib.error

        job = self.ready()["jobId"]
        geometry = self.ready(paths=True)["jobId"]
        other = self.ready(fileKey="other")["jobId"]
        independent = self.ready(token="other")["jobId"]
        for code in (403, 401):
            timer = service.Scheduler(on_denied=service._history_denied)
            timer.record("fixture", "demo", True)
            timer.record("fixture", "demo", False)
            error = urllib.error.HTTPError("", code, "", {}, None)
            with patch.object(prewarm, "latest", side_effect=error) as latest:
                timer.tick(lambda *_: self.fail("cannot enqueue denied work"))
                self.assertEqual(latest.call_count, 1)
                self.assertFalse(timer.revisions)
            self.rejected(job)
            self.rejected(geometry, paths=True)
            if code == 403:
                self.assertTrue(self.call(jobId=other, offset=1, fileKey="other")["changes"])
            else:
                self.rejected(other, fileKey="other")
            self.assertTrue(self.call(jobId=independent, offset=1, token="other")["changes"])
            self.assertEqual(self.call()["jobId"], job)
            self.assertEqual(self.call(paths=True)["jobId"], geometry)
            self.assertTrue(self.call(jobId=job, offset=1)["changes"])

    def test_frozen_late_probe_and_download_denial(self):
        import threading
        import urllib.error
        from concurrent.futures import ThreadPoolExecutor

        job = self.ready()["jobId"]
        entered, release = threading.Event(), threading.Event()

        def late(*args):
            entered.set()
            self.assertTrue(release.wait(3))
            return self.head(*args)

        with patch.object(service, "_upstream", late), ThreadPoolExecutor(1) as pool:
            pending = pool.submit(self.call)
            self.assertTrue(entered.wait(2))
            service.dispatch("activity", dict(fileKey="demo", accessDenied=403), "fixture")
            release.set()
            self.assertEqual(pending.result(timeout=3)["status"], 403)
        self.rejected(job)
        self.assertEqual(self.call()["jobId"], job)
        self.stamps["2"] = EDIT
        with patch.object(engine, "download", side_effect=urllib.error.HTTPError("", 403, "", {}, None)):
            self.assertEqual(self.call(True)["state"], "queued")
            with self.assertRaises(StopIteration):
                service.worker()
            self.assertEqual(self.call()["status"], 403)
        self.rejected(job)

    def test_failed_probe_download_and_recovery(self):
        import urllib.error

        self.ready()
        timer = service.Scheduler()
        with patch.object(service, "scheduler", timer):
            for code in (403, 429):
                def denied(key, token, endpoint, params, limit):
                    if params["version"] == "2":
                        raise urllib.error.HTTPError("", code, "", {"Retry-After": "17"}, None)
                    return self.head(key, token, endpoint, params, limit)

                with patch.object(service, "_upstream", denied):
                    for result in (self.call(), self.call(True), self.snapshot("download_snapshot")):
                        self.assertEqual(result["status"], code)
                        self.assertFalse(result["complete"])
                        self.assertNotIn("changes", result)
                        self.assertNotIn("ticket", result)
            self.assertEqual(result["retryAfter"], 17)
            self.assertIn("fixture", timer.after)
        for head in (dict(version="9", lastModified=STAMP), dict(version="1"),
                     dict(version="1", lastModified="invalid")):
            with patch.object(service, "_upstream", return_value=head):
                self.assertEqual(self.call()["state"], "error")
        self.assertEqual(len(self.downloaded), 2)
        self.stamps["2"] = EDIT
        with patch.object(engine, "download", side_effect=lambda path, *a: path.write_bytes(
                engine.encode(dict(version="2", lastModified=STAMP, document=node(0))))):
            self.assertEqual(self.call(True)["state"], "queued")
            with self.assertRaises(StopIteration):
                service.worker()
            self.assertEqual(self.call()["error"], "RevisionMismatch")
            self.assertTrue(self.call()["retryable"])
            self.assertFalse(list(self.root.glob("*/*.partial")))
            self.assertEqual(self.snapshot("get_snapshot_info")["state"], "not_found")
        self.assertEqual(self.ready()["total"], 1)
        self.assertEqual(len(self.downloaded), 3)

    def test_concurrent_requests_and_late_completion(self):
        from concurrent.futures import ThreadPoolExecutor
        import threading

        entered, release = threading.Event(), threading.Event()

        def slow(path, key, version, token, paths):
            sha = self.download(path, key, version, token, paths)
            if version == "2" and not entered.is_set():
                entered.set()
                self.assertTrue(release.wait(5))
            return sha

        with (patch.object(engine, "download", slow), ThreadPoolExecutor(max_workers=8) as pool):
            calls = [pool.submit(self.call, True) for _ in range(8)]
            old_jobs = {f.result()["jobId"] for f in calls}
            self.assertEqual(len(old_jobs), 1)
            self.assertEqual(service.pending.qsize(), 1)
            work = pool.submit(self.drain)
            try:
                self.assertTrue(entered.wait(5))
                self.stamps["2"] = EDIT
                self.assertEqual(self.call()["state"], "not_found")
                new = self.call(True)
                self.assertNotIn(new["jobId"], old_jobs)
                self.assertEqual(self.call(True)["jobId"], new["jobId"])
            finally:
                release.set()
            work.result()
        self.assertEqual(self.call()["total"], 1)
        self.assertEqual([d[2] for d in self.downloaded], ["1", "2", "2"])
        for opts in (dict(paths=True), dict(token="other"), dict(fileKey="other")):
            self.assertEqual(self.call(**opts)["state"], "not_found")
            self.assertEqual(self.ready(**opts)["total"], 1)
        self.assertEqual(len(self.downloaded), 9)

    def test_prewarm_rechecks_both_sides_and_scopes(self):
        import prewarm

        history = [dict(id=v, created_at=f"2026-01-01T00:00:0{v}Z") for v in ("2", "1")]
        timer = prewarm.Scheduler()
        timer.record("fixture", "demo", False, ["1"])
        with (patch.object(service, "scheduler", timer),
              patch.object(prewarm, "latest", return_value=history)):
            for v, expected, downloads in ((None, 166, 2), (None, 166, 2), ("2", 1, 3), ("1", 0, 4)):
                if v:
                    self.stamps[v] = EDIT
                self.probes.clear()
                timer.tick(service.warm_submit, resolve=service.active_pages)
                self.assertEqual([p[2] for p in self.probes], ["1", "2"])
                if not v and self.downloaded:
                    self.assertTrue(service.pending.empty())
                self.drain()
                self.assertEqual(len(self.downloaded), downloads)
                self.assertEqual(self.call()["total"], expected)
                self.assertEqual(self.call(nodeIds=["1"])["total"], expected)
                self.assertLessEqual(timer.calls, prewarm.MAX_CALLS)

    def test_pair_probe_sharing_and_mode_isolation(self):
        from concurrent.futures import ThreadPoolExecutor
        import threading

        entered, release = threading.Event(), threading.Event()
        args = dict(fileKey="demo", version="2")

        def blocked(*args):
            entered.set()
            self.assertTrue(release.wait(5))
            return self.head(*args)

        with (patch.object(service, "_upstream", blocked),
              ThreadPoolExecutor(max_workers=3) as pool):
            try:
                requests = [service._cache_fetch("design_head", args, "fixture", pool=pool)
                            for _ in range(8)]
                self.assertTrue(entered.wait(5))
                self.assertTrue(all(r is requests[0] for r in requests))
            finally:
                release.set()
            self.assertEqual(requests[0].result()["lastModified"], STAMP)
        self.assertEqual(len(self.probes), 1)
        self.probes.clear()
        self.assertEqual(self.call(fromVersion="2")["state"], "not_found")
        self.assertEqual(len(self.probes), 1)
        self.assertEqual(self.call(paths=True)["state"], "not_found")
        self.assertEqual([p[3] for p in self.probes], [None, "paths", "paths"])
        self.ready()
        for latest, expected in ((True, "not_found"), (False, "ready")):
            result = service.dispatch("design_tree", dict(args, lastModified=STAMP, latest=latest, depth=1),
                                      "fixture")
            self.assertEqual(result["state"], expected)

    def test_prewarm_budget_rotates_and_backs_off(self):
        import prewarm
        import urllib.error

        timer = prewarm.Scheduler()
        history = [dict(id=v, created_at=f"2026-01-01T00:00:0{v}Z") for v in ("2", "1")]
        for key in ("a", "b", "c", "d"):
            timer.record("fixture", key, False)
        with (patch.object(service, "scheduler", timer),
              patch.object(prewarm, "latest", return_value=history) as latest):
            for _ in range(4):
                timer.tick(service.warm_submit, resolve=service.active_pages)
                self.drain()
                self.assertEqual(timer.calls, prewarm.MAX_CALLS)
            self.assertEqual(sorted(d[0] for d in self.downloaded), list("aabbccdd"))
            with patch.object(service, "_upstream", side_effect=urllib.error.HTTPError(
                    "", 429, "", {"Retry-After": "17"}, None)):
                timer.tick(service.warm_submit, resolve=service.active_pages)
                self.assertIn("fixture", timer.after)
                self.assertTrue(service.pending.empty())
                latest.reset_mock()
                timer.tick(service.warm_submit)
                latest.assert_not_called()

    def test_prewarm_wide_files_finish_within_four_windows(self):
        import prewarm

        history = [dict(id=v, created_at=f"2026-01-01T00:00:0{v}Z") for v in ("2", "1")]

        def wide(key, token, endpoint, params, limit):
            version = params["version"]
            if endpoint == "/nodes":
                self.assertEqual(params["ids"], "0:1")
                self.assertIn(version, overflow)
                fallbacks.add((key, version))
            elif version in overflow:
                raise OverflowError
            return self.head(key, token, endpoint, params, limit)

        for prefix, ids, overflow in (("a", [], {"1"}), ("b", [], {"1", "2"}),
                                      ("c", ["1"], {"2"}), ("d", ["1"], {"1", "2"})):
            with self.subTest(ids=ids, overflow=overflow):
                keys = [prefix + str(i) for i in range(4)]
                timer = prewarm.Scheduler()
                for key in keys:
                    timer.record("fixture", key, False, ids)
                self.downloaded.clear()
                for stamp, downloads in ((STAMP, 8), (EDIT, 12), (EDIT, 12)):
                    self.stamps["2"] = stamp
                    fallbacks = set()
                    with (patch.object(service, "scheduler", timer),
                          patch.object(service, "_upstream", side_effect=wide) as probes,
                          patch.object(prewarm, "latest", return_value=history) as latest):
                        for _ in range(4):
                            before = len(self.downloaded)
                            probes.reset_mock()
                            latest.reset_mock()
                            timer.tick(service.warm_submit, resolve=service.active_pages)
                            self.drain()
                            self.assertEqual(timer.calls, latest.call_count + probes.call_count +
                                             len(self.downloaded) - before)
                            self.assertLessEqual(timer.calls, 8)
                    self.assertEqual(len(self.downloaded), downloads)
                    self.assertEqual(fallbacks, {(k, v) for k in keys for v in overflow})
                    for key in keys:
                        self.assertEqual([item[2] for item in self.downloaded if item[0] == key],
                                         ["1", "2"] if stamp == STAMP else ["1", "2", "2"])
                        for scope in ([], ids):
                            result = self.call(fileKey=key, nodeIds=scope)
                            self.assertEqual(result["state"], "ready")
                            self.assertEqual(result["total"], 166 if stamp == STAMP else 1)

    def test_wide_probe_foreground_takes_over_warm_flight(self):
        from concurrent.futures import ThreadPoolExecutor
        import prewarm
        import threading
        import urllib.error

        args = dict(fileKey="demo", version="2")
        for mode in ("alone", "joined", "limited"):
            with self.subTest(mode=mode), ThreadPoolExecutor(max_workers=2) as pool:
                timer = service.Scheduler()
                timer.calls = prewarm.MAX_CALLS - 3
                entered, release = threading.Event(), threading.Event()
                endpoints = []

                def wide(key, token, endpoint, params, limit):
                    endpoints.append(endpoint)
                    if not endpoint:
                        entered.set()
                        self.assertTrue(release.wait(5))
                        raise OverflowError
                    if mode == "limited":
                        raise urllib.error.HTTPError("", 429, "", {"Retry-After": "17"}, None)
                    return self.head(key, token, endpoint, params, limit)

                with patch.multiple(service, scheduler=timer, _upstream=wide):
                    warm = pool.submit(service._cache_fetch, "design_head", args, "fixture", True)
                    try:
                        self.assertTrue(entered.wait(5))
                        if mode != "alone":
                            joined = service._cache_fetch("design_head", args, "fixture", pool=pool)
                    finally:
                        release.set()
                    result = warm.result(timeout=5)
                    self.assertEqual(timer.calls, prewarm.MAX_CALLS - 2)
                    self.assertFalse(service._flights)
                    if mode == "alone":
                        self.assertEqual(result["state"], "busy")
                        self.assertEqual(endpoints, [""])
                        continue
                    self.assertEqual(joined.result(timeout=5), result)
                    self.assertEqual(endpoints, ["", "/nodes"])
                    if mode == "joined":
                        self.assertEqual(result["lastModified"], STAMP)
                    else:
                        self.assertEqual((result["status"], result["retryAfter"]), (429, 17))
                        self.assertIn("fixture", timer.after)

    def test_warm_job_promotion_before_and_during_download(self):
        from concurrent.futures import ThreadPoolExecutor
        import prewarm
        import threading
        import urllib.error

        for mode in ("queued", "poll", "running", "limited", "alone"):
            with self.subTest(mode=mode), ThreadPoolExecutor(max_workers=1) as pool:
                self.pair["fileKey"] = mode
                timer = service.Scheduler()
                entered, release = threading.Event(), threading.Event()

                def download(path, key, version, token, paths):
                    if mode == "running" and version == "1":
                        entered.set()
                        self.assertTrue(release.wait(5))
                    if mode == "limited":
                        raise urllib.error.HTTPError("", 429, "", {"Retry-After": "17"}, None)
                    return self.download(path, key, version, token, paths)

                with patch.object(service, "scheduler", timer), patch.object(engine, "download", download):
                    self.assertEqual(service.warm_submit("fixture", self.pair), "queued")
                    job, = service.jobs
                    if mode == "running":
                        work = pool.submit(self.drain)
                        try:
                            self.assertTrue(entered.wait(5))
                            timer.calls = prewarm.MAX_CALLS
                            self.assertEqual(self.call(True)["jobId"], job)
                        finally:
                            release.set()
                        work.result(timeout=5)
                    else:
                        timer.calls = prewarm.MAX_CALLS
                        timer.backoff("fixture", 60)
                        if mode != "alone":
                            result = self.call(mode != "poll")
                            self.assertEqual((result["state"], result["jobId"]), ("queued", job))
                            self.assertEqual(service.pending.qsize(), 1)
                        else:
                            self.assertEqual(self.call(True, jobId="0" * 64)["error"],
                                             "comparison_revision_mismatch")
                        with self.assertRaises(StopIteration):
                            service.worker()
                    poll = self.call(jobId=job)
                    self.assertEqual(timer.calls, prewarm.MAX_CALLS)
                    downloads = [v for k, _, v, _ in self.downloaded if k == mode]
                    if mode == "alone":
                        self.assertEqual(poll["state"], "not_found")
                        self.assertEqual(downloads, [])
                    elif mode == "limited":
                        self.assertEqual(poll.get("state"), "failed")
                        self.assertEqual((poll["status"], poll["retryAfter"]), (429, 17))
                        service.jobs.clear()
                    else:
                        self.assertEqual(poll["state"], "ready")
                        self.assertEqual(poll["total"], 166)
                        self.assertEqual(downloads, ["1", "2"])

    def test_legacy_pagination_guard_before_reclaim(self):
        import os
        from types import SimpleNamespace

        for key, scoped, pressure, cascade, changed in (
                ("pressure", False, True, False, True), ("ttl", True, False, False, True),
                ("cascade", False, False, True, True), ("scope", True, True, True, True),
                ("mixed", True, False, False, True),
                ("unchanged", True, False, False, False)):
            with self.subTest(key=key):
                self.pair["fileKey"] = key
                self.stamps["2"] = STAMP
                root = self.root / service._ns_name(service._token_digest("fixture"), key, False)
                root.mkdir()
                for v in ("1", "2"):
                    engine.snapshot(root, key, v, "fixture", False, lambda *_: None)
                ids = ("1",) if scoped else ()
                old = service._job_hash(root.name, key, ("1", "2"), False, ids)
                status = root / (old + ".json")
                status.write_bytes(engine.encode(dict(snapshots=[
                    engine.read_version_info(root / v) for v in ("1", "2")])))
                db = root / (old + ".db")
                db.touch()
                if key == "mixed":
                    replacement = service._revision_path(root, "1", STAMP, False)
                    replacement.parent.mkdir()
                    (root / "1").rename(replacement)
                for path in ([root / "2"] if cascade else [status, db]):
                    os.utime(path, (1, 1))

                def usage(_):
                    return SimpleNamespace(free=engine.RESERVE - int(status.exists()))

                with patch.object(service.shutil, "disk_usage", usage):
                    service.reclaim(pressure=pressure)
                self.assertFalse(status.exists() or db.exists())
                self.assertEqual((root / "2").exists(), not cascade)
                self.restart()
                if changed:
                    self.stamps["2"] = EDIT
                fresh = self.ready(nodeIds=list(ids))
                self.restart()
                self.rejected(fresh["jobId"], nodeIds=list(ids))
                self.assertEqual(self.call(nodeIds=list(ids))["jobId"], fresh["jobId"])
                for start in (True, False):
                    page = dict(nodeIds=list(ids), offset=1)
                    valid = self.call(start, jobId=fresh["jobId"], **page)
                    self.assertEqual(valid["state"], "ready")
                    self.assertEqual(self.call(start, jobId=old, **page)["error"],
                                     "comparison_revision_mismatch")
                    unbound = self.call(start, **page)
                    if changed:
                        self.assertEqual(unbound.get("error"), "pin_job_id_for_pagination")
                    else:
                        self.assertEqual(unbound["changes"], valid["changes"])
                self.assertEqual([v for k, _, v, _ in self.downloaded if k == key],
                                 ["1", "2", "2"] if changed else ["1", "2"])

    def test_legacy_preparation_dependency_and_empty_dirs(self):
        import os

        base = self.root / service._ns_name(service._token_digest("fixture"), "demo", False)
        base.mkdir()
        source = engine.snapshot(base, "demo", "2", "fixture", False, lambda *_: None)
        for stamp in (STAMP, EDIT):
            self.stamps["2"] = stamp
            self.assertEqual(self.snapshot("prepare_snapshot")["state"], "queued")
            self.drain()
            state = self.snapshot("prepare_snapshot")
            self.assertEqual(state["snapshots"][0]["lastModified"], stamp)
            self.assertNotIn(base.name, json.dumps(state))
        self.assertEqual(len(self.downloaded), 2)
        legacy_ns, latest_ns = [service._revision_path(base, "2", m, False).parent
                                for m in (STAMP, EDIT)]
        status, = legacy_ns.glob("*.json")
        self.assertEqual(service._dep_versions(status), (source,))
        for target in (source, latest_ns / "2"):
            os.utime(target, (1, 1))
        service.reclaim()
        self.assertFalse(status.exists() or source.exists())
        self.assertFalse(legacy_ns.exists() or latest_ns.exists())
        self.assertEqual(self.snapshot("prepare_snapshot")["state"], "queued")
        self.drain()
        result = self.snapshot("prepare_snapshot")
        self.assertEqual(result["snapshots"][0]["lastModified"], EDIT)
        self.assertEqual(len(self.downloaded), 3)

    def test_unreadable_legacy_status_never_authorizes_pagination(self):
        root = self.root / service._ns_name(service._token_digest("fixture"), "demo", False)
        root.mkdir()
        legacy = service._job_hash(root.name, "demo", ("1", "2"), False, ("1",))
        status = root / (legacy + ".json")
        status.write_bytes(engine.encode(dict(snapshots=[
            dict(version=v, lastModified=STAMP, geometry=False) for v in ("1", "2")])))
        read = Path.read_bytes

        def deny(p):
            if p == status:
                raise PermissionError
            return read(p)

        self.stamps["2"] = EDIT
        with patch.object(Path, "read_bytes", deny):
            service.remove_group([status])
            self.assertTrue(status.exists())
            self.assertEqual(self.call(True, offset=1).get("error"), "pin_job_id_for_pagination")
            self.assertTrue(service.pending.empty())
            fresh = self.ready()
        self.restart()
        self.assertEqual(self.call(offset=1).get("error"), "pin_job_id_for_pagination")
        self.assertEqual(self.call(offset=1, jobId=fresh["jobId"])["error"], "comparison_revision_mismatch")
        self.assertEqual(self.call()["jobId"], fresh["jobId"])
        self.assertEqual(self.call(offset=1, jobId=fresh["jobId"])["state"], "ready")

    def test_migrate_surviving_legacy_scope(self):
        import os
        import time

        def download(path, key, version, token, paths):
            stamp = self.stamps[version]
            self.downloaded.append((key, version))
            changed = {2, 3} if stamp == STAMP else {4, 5}
            page = node(1, *(node(i, text="edit" if version == "2" and i in changed else "")
                             for i in range(2, 6)))
            raw = engine.encode(dict(version=version, lastModified=stamp,
                                     document=node(0, page, node(9, text=version))))
            path.write_bytes(raw)
            return engine.digest(raw)

        self.enterContext(patch.object(engine, "download", download))
        for key, first, changed in (("full", [], True), ("other", ["9"], True),
                                    ("same", ["1"], True), ("stable", [], False)):
            with self.subTest(first=first, changed=changed):
                self.stamps["2"] = STAMP
                self.pair["fileKey"] = key
                base = self.root / service._ns_name(service._token_digest("fixture"), key, False)
                base.mkdir()
                versions = ["1", "2"]
                dirs = [engine.snapshot(base, key, v, "fixture", False, lambda *_: None)
                        for v in versions]
                # Use the actual pre-upgrade job layout and remove only its
                # full result through the ordinary TTL sweep.
                old = service.comparison(base, [key, versions, False, ["1"]], dirs,
                                         [True, True], time.monotonic())
                full = engine.digest(engine.encode([base.name, [key, versions, False, []]]))
                self.assertEqual(old["jobId"], engine.digest(engine.encode(
                    [base.name, [key, versions, False, ["1"]]])))
                for path in base.glob(full + ".*"):
                    os.utime(path, (1, 1))
                service.reclaim()
                self.assertFalse((base / (full + ".json")).exists())
                self.assertFalse((base / (full + ".pin")).exists())
                # A pre-upgrade sweep did not leave any migration records.
                for path in base.glob("*.prior"):
                    path.unlink()
                legacy = list(base.glob(old["jobId"] + ".*"))
                self.assertEqual({p.suffix for p in legacy}, {".json", ".db"})
                self.restart()
                if changed:
                    self.stamps["2"] = EDIT
                    self.assertEqual(self.call(True, nodeIds=first, offset=1).get("error"),
                                     "pin_job_id_for_pagination")
                    self.assertTrue(service.pending.empty())
                self.ready(nodeIds=first)
                fresh = self.ready(nodeIds=["1"], limit=1)
                self.assertEqual(fresh["changes"][0]["id"], "4" if changed else "2")
                self.assertEqual([v for k, v in self.downloaded if k == key],
                                 ["1", "2", "2"] if changed else ["1", "2"])
                # An old client may return after the old scope itself expires.
                service.remove_group(legacy)
                self.restart()
                self.rejected(fresh["jobId"], nodeIds=["1"])
                self.assertEqual(self.call(nodeIds=["1"])["jobId"], fresh["jobId"])
                for start in (False, True):
                    for view in ("page", "compact"):
                        page = dict(nodeIds=["1"], offset=1, limit=1, view=view)
                        valid = self.call(start, jobId=fresh["jobId"], **page)
                        self.assertEqual(valid["changes"][0]["id"], "5" if changed else "3")
                        self.assertEqual(self.call(start, jobId=old["jobId"], **page)["error"],
                                         "comparison_revision_mismatch")
                        unbound = self.call(start, **page)
                        if changed:
                            self.assertEqual(unbound.get("error"), "pin_job_id_for_pagination", unbound)
                            self.assertNotIn("changes", unbound)
                        else:
                            self.assertEqual(unbound["changes"], valid["changes"])

    def test_legacy_reuse_and_eviction(self):
        import os

        base = self.root / service._ns_name(service._token_digest("fixture"), "demo", False)
        base.mkdir()
        for v in ("1", "2"):
            engine.snapshot(base, "demo", v, "fixture", False, lambda *_: None)
        snapshots = [engine.read_version_info(base / v) for v in ("1", "2")]
        legacy_job = engine.digest(engine.encode([base.name, ["demo", ["1", "2"], False, []]]))
        (base / (legacy_job + ".json")).write_bytes(engine.encode(dict(snapshots=snapshots)))
        (base / (legacy_job + ".db")).write_bytes(b"must not be read")
        self.stamps["2"] = EDIT
        for start in (False, True):
            self.assertEqual(self.call(start, offset=1).get("error"), "pin_job_id_for_pagination")
        self.assertTrue(service.pending.empty())
        fresh = self.ready()
        self.assertEqual(fresh["total"], 1)
        self.assertEqual([d[2] for d in self.downloaded], ["1", "2", "2"])
        self.assertEqual(self.call(offset=1)["error"], "pin_job_id_for_pagination")
        self.assertEqual(service.read_version_info(base / "2")["lastModified"], STAMP)
        path = service._revision_path(base, "2", EDIT, False)
        ticket = self.snapshot("download_snapshot")
        os.utime(path, (1, 1))
        service.reclaim()
        self.assertTrue(path.exists())
        del service.tickets[ticket["ticket"]]
        service.reclaim()
        self.assertFalse(path.exists())
        self.assertFalse((base / (fresh["jobId"] + ".db")).exists())
        self.assertEqual(self.ready()["total"], 1)
        self.assertEqual(self.call(offset=1)["error"], "pin_job_id_for_pagination")

    def test_probe_pool_parallelism_dedup_timeout_and_shutdown(self):
        import threading
        import urllib.error
        from concurrent.futures import ThreadPoolExecutor

        # 1. Both ends of a comparison MUST probe in parallel when a _ProbePool is supplied.
        barrier = threading.Barrier(2, timeout=5)
        seen_versions = []
        seen_lock = threading.Lock()

        def parallel_head(key, token, endpoint, params, limit):
            v = params["version"]
            with seen_lock:
                seen_versions.append(v)
            barrier.wait()
            return {"version": v, "lastModified": self.stamps[v]}

        pool = service._ProbePool(max_workers=3)
        try:
            with patch.object(service, "_upstream", parallel_head):
                ans, body = service._dispatch_encoded("figma_compare_result", self.pair, "fixture", pool)
            self.assertEqual(ans["state"], "not_found")
            self.assertEqual(sorted(seen_versions), ["1", "2"])
            self.assertTrue(body)
        finally:
            pool.shutdown()

        # 2. _Flight multi-waiter wakeup and timeout cleanup.
        flight = service._Flight(warm=False)
        with self.assertRaises(TimeoutError):
            flight.result(timeout=0.01)
        self.assertIsNone(flight._waiter)
        self.assertIsNone(flight._waiters)
        with ThreadPoolExecutor(max_workers=6) as waiters:
            futs = [waiters.submit(flight.result, 5) for _ in range(6)]
            flight.set_result({"state": "ready", "version": "2"})
            self.assertEqual([f.result(timeout=5) for f in futs], [{"state": "ready", "version": "2"}] * 6)
        self.assertEqual(flight.result(timeout=0.01), {"state": "ready", "version": "2"})

        # 3. Submitting to a shut-down _ProbePool fails safe with busy and leaves no leaked flight.
        token_hash = service._token_digest("fixture")
        res = service._probe_head(token_hash, "fixture", "demo", False, "2", pool=pool)
        self.assertEqual(res.result(timeout=1), {"state": "busy"})
        self.assertFalse(service._flights)

        # 4. Synchronous explicit probe failure MUST NOT fall back to a cached design_head entry.
        with patch.object(service, "_heads", service._BoundedLRU(16)):
            warm_head = service._cache_fetch(
                "design_head", dict(fileKey="demo", version="2", maxAgeMs=2000), "fixture"
            )
            self.assertEqual(warm_head["state"], "ready")
            with patch.object(service, "_upstream", side_effect=urllib.error.HTTPError(
                "https://api.figma.com", 403, "Forbidden", {}, None
            )):
                failed = service.dispatch("figma_compare_result", self.pair, "fixture")
                self.assertEqual(failed["state"], "error")
                self.assertEqual(failed["status"], 403)
                # Cached head for explicit version was invalidated before I/O.
                again = service._cache_fetch(
                    "design_head", dict(fileKey="demo", version="2", maxAgeMs=2000), "fixture"
                )
                self.assertEqual(again["state"], "error")
                self.assertEqual(again["status"], 403)

        # 5. Hot path still rejects malformed inputs and invalid/mismatched upstream versions.
        with self.assertRaises(ValueError):
            service.dispatch("figma_compare_result", dict(self.pair, fileKey="../bad"), "fixture")
        with self.assertRaises(ValueError):
            service.dispatch("figma_compare_result", dict(self.pair, fromVersion="bad"), "fixture")
        for bad_ver in (None, 1, "999"):
            with patch.object(service, "_upstream", return_value={"version": bad_ver, "lastModified": STAMP}):
                bad_res = service.dispatch("figma_compare_result", self.pair, "fixture")
                self.assertEqual(bad_res["state"], "error")
                self.assertEqual(bad_res["error"], "ValueError")

    def test_probe_pool_start_failure_scale_up_and_worker_exception_recovery(self):
        import threading

        token_hash = service._token_digest("fixture")

        def probe_key(pool, key):
            return service._probe_head(token_hash, "fixture", key, False, "2", pool=pool)

        # 1. Cold start failure (1x and 3x consecutively): atomic rollback, no replay, busy immutable, clean recovery.
        for failures in (1, 3):
            with self.subTest(cold_start_failures=failures):
                pool = service._ProbePool(max_workers=3)
                seen = []

                def up(key, token, endpoint, params, limit):
                    seen.append(key)
                    return {"version": "2", "lastModified": STAMP}

                try:
                    with patch.object(service, "_upstream", up):
                        with patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
                            rejected = [probe_key(pool, f"discard{i}") for i in range(failures)]
                            self.assertEqual([f.result(timeout=1)["state"] for f in rejected], ["busy"] * failures)
                            self.assertEqual(pool._pending, 0)
                            self.assertEqual(pool._queue.qsize(), 0)
                            self.assertEqual(len(pool._threads), 0)
                            self.assertFalse(service._flights)
                            self.assertEqual(seen, [])
                        # Same-key retry and fresh key both succeed after recovery; rejected flights stay busy.
                        same_key = probe_key(pool, "discard0")
                        fresh = probe_key(pool, f"fresh{failures}")
                        self.assertEqual(same_key.result(timeout=5)["state"], "ready")
                        self.assertEqual(fresh.result(timeout=5)["state"], "ready")
                        self.assertEqual(sorted(seen), sorted(["discard0", f"fresh{failures}"]))
                        self.assertEqual([f.result(timeout=1)["state"] for f in rejected], ["busy"] * failures)
                        # Write-once guard: a completed busy flight can never flip to ready.
                        rejected[0].set_result({"state": "ready"})
                        self.assertEqual(rejected[0].result(timeout=1)["state"], "busy")
                finally:
                    pool.shutdown()
                self.assertEqual(len(pool._threads), 0)
                self.assertEqual(pool._pending, 0)

        # 2. Scale-up failure while an existing worker is busy: safe reject, no replay by live worker, recovery to parallel.
        pool = service._ProbePool(max_workers=3)
        entered_a, release_a = threading.Event(), threading.Event()
        seen = []
        seen_lock = threading.Lock()

        def controlled_up(key, token, endpoint, params, limit):
            with seen_lock:
                seen.append(key)
            if key == "activeA":
                entered_a.set()
                self.assertTrue(release_a.wait(5))
            return {"version": "2", "lastModified": STAMP}

        try:
            with patch.object(service, "_upstream", controlled_up):
                flight_a = probe_key(pool, "activeA")
                self.assertTrue(entered_a.wait(5))
                with patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
                    flight_b = probe_key(pool, "rejectedB")
                    self.assertEqual(flight_b.result(timeout=1)["state"], "busy")
                    self.assertEqual(pool._pending, 1)
                    self.assertEqual(pool._queue.qsize(), 0)
                    self.assertEqual(len(pool._threads), 1)
                    self.assertEqual(len(service._flights), 1)
                release_a.set()
                self.assertEqual(flight_a.result(timeout=5)["state"], "ready")
                self.assertEqual(flight_b.result(timeout=1)["state"], "busy")
                self.assertEqual(seen, ["activeA"])
                self.assertFalse(service._flights)

            # After recovery, scaling up to 2 parallel workers succeeds cleanly.
            barrier = threading.Barrier(2, timeout=5)

            def par_up(key, token, endpoint, params, limit):
                barrier.wait()
                return {"version": "2", "lastModified": STAMP}

            with patch.object(service, "_upstream", par_up):
                f1 = probe_key(pool, "par1")
                f2 = probe_key(pool, "par2")
                self.assertEqual(f1.result(timeout=5)["state"], "ready")
                self.assertEqual(f2.result(timeout=5)["state"], "ready")
                self.assertEqual(len(pool._threads), 2)
        finally:
            release_a.set()
            pool.shutdown()
        self.assertEqual(len(pool._threads), 0)

        # 3. Worker task exception (Exception and BaseException): wakes waiter, preserves newer same-key flight, keeps serving.
        pool = service._ProbePool(max_workers=2)
        try:
            # 3a. Unexpected Exception on an owned flight wakes waiter and cleans only its own flight.
            owned_id = (token_hash, "ownedKey", "design_head", "", False, "2", None, False)
            owned_flight = service._Flight(warm=False)
            with service.lock:
                service._flights[owned_id] = owned_flight

            def fail_owned(identity, token, params, flight):
                raise RuntimeError("boom owned")

            pool.submit(fail_owned, owned_id, "fixture", {}, owned_flight)
            owned_res = owned_flight.result(timeout=5)
            self.assertEqual(owned_res["state"], "error")
            self.assertEqual(owned_res["error"], "RuntimeError")
            self.assertNotIn(owned_id, service._flights)

            # 3b. Exception on a stale flight MUST NOT evict a newer same-key flight in _flights.
            shared_id = (token_hash, "sameKey", "design_head", "", False, "2", None, False)
            stale_flight = service._Flight(warm=False)
            newer_flight = service._Flight(warm=False)
            with service.lock:
                service._flights[shared_id] = newer_flight

            pool.submit(fail_owned, shared_id, "fixture", {}, stale_flight)
            stale_res = stale_flight.result(timeout=5)
            self.assertEqual(stale_res["state"], "error")
            with service.lock:
                self.assertIs(service._flights.get(shared_id), newer_flight)
                service._flights.pop(shared_id, None)

            # 3c. Pool remains alive and serves new probes after exceptions.
            with patch.object(service, "_upstream", return_value={"version": "2", "lastModified": STAMP}):
                after_exc = probe_key(pool, "afterExc")
                self.assertEqual(after_exc.result(timeout=5)["state"], "ready")

            # 3d. Fatal BaseException removes dead thread, wakes flight, and allows clean recovery.
            class _SyntheticFatal(BaseException):
                pass

            fatal_id = (token_hash, "fatalKey", "design_head", "", False, "2", None, False)
            fatal_flight = service._Flight(warm=False)
            with service.lock:
                service._flights[fatal_id] = fatal_flight

            def fail_fatal(identity, token, params, flight):
                raise _SyntheticFatal("fatal")

            with patch.object(threading, "excepthook", lambda args: None):
                pool.submit(fail_fatal, fatal_id, "fixture", {}, fatal_flight)
                fatal_res = fatal_flight.result(timeout=5)
            self.assertEqual(fatal_res["state"], "error")
            self.assertNotIn(fatal_id, service._flights)
            with patch.object(service, "_upstream", return_value={"version": "2", "lastModified": STAMP}):
                after_fatal = probe_key(pool, "afterFatal")
                self.assertEqual(after_fatal.result(timeout=5)["state"], "ready")
        finally:
            pool.shutdown()
        self.assertEqual(len(pool._threads), 0)
        self.assertEqual(pool._pending, 0)

    def test_probe_inline_owner_only_takes_its_own_submission(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor

        pool = service._ProbePool(1)
        entered, release = threading.Event(), threading.Event()
        calls = []
        token_hash = service._token_digest("fixture")

        def block():
            entered.set()
            release.wait(5)

        def upstream(key, token, endpoint, params, limit):
            calls.append((key, params["version"], threading.current_thread()))
            return fixture_head(key, token, endpoint, params, limit)

        def pair(key):
            return service._probe_versions("fixture", key, False, ("1", "2"), pool=pool)

        def queued(key):
            return service._probe_head(token_hash, "fixture", key, False, "2", pool=pool)

        with patch.object(service, "_upstream", upstream), ThreadPoolExecutor(5) as readers:
            try:
                # Stop the only worker before dequeue. An unrelated flight at
                # the front must not be stolen, even by another caller joining it.
                pool.submit(block)
                self.assertTrue(entered.wait(5))
                other = queued("other")
                joined = threading.Event()
                original = service._Flight.result

                def observe(flight, timeout=None):
                    if flight is other and timeout == 32:
                        joined.set()
                    return original(flight, timeout)

                with patch.object(service._Flight, "result", observe):
                    reader = readers.submit(pair, "other")
                    self.assertTrue(joined.wait(5))
                    self.assertIs(queued("other"), other)
                    with self.assertRaises(TimeoutError):
                        other.result(0.001)
                    waiting = [readers.submit(other.result, 5) for _ in range(4)]
                    for _ in range(32):
                        self.assertEqual(pair("own"), ((STAMP, STAMP), None))
                        self.assertEqual(pool._pending, 2)
                        self.assertEqual(pool._queue.qsize(), 1)
                    self.assertEqual([(k, v) for k, v, _ in calls], [("other", "1")] +
                                     [("own", v) for v in ("1", "2")] * 32)
                    self.assertTrue(all(t is threading.current_thread() for _, _, t in calls[1:]))
                    pool.shutdown(wait=False)
                    release.set()
                    self.assertEqual(reader.result(5), ((STAMP, STAMP), None))
                    for w in waiting:
                        self.assertIs(w.result(5), other.result(0))
                    self.assertEqual([(k, v) for k, v, _ in calls if k == "other"],
                                     [("other", "1"), ("other", "2")])
            finally:
                release.set()
                pool.shutdown()
        self.assertEqual((pool._pending, pool._queue.qsize(), pool._threads), (0, 0, []))
        self.assertFalse(service._flights)

    def test_probe_worker_owns_dequeued_item_before_fetch(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor

        pool = service._ProbePool(1)
        owned, tried, release = threading.Event(), threading.Event(), threading.Event()
        execute, attempt = pool._execute, pool.run_if_queued
        seen = []

        def paused(fn, args):
            owned.set()
            release.wait(5)
            execute(fn, args)

        def try_inline(ticket):
            attempt(ticket)
            tried.set()

        def upstream(key, token, endpoint, params, limit):
            seen.append((params["version"], threading.current_thread()))
            if params["version"] == "1" and not owned.wait(5):
                raise TimeoutError
            return fixture_head(key, token, endpoint, params, limit)

        with patch.object(pool, "_execute", paused), patch.object(pool, "run_if_queued", try_inline), \
                patch.object(service, "_upstream", upstream), ThreadPoolExecutor(1) as reader:
            try:
                request = reader.submit(service._probe_versions, "fixture", "demo", False, ("1", "2"), pool=pool)
                self.assertTrue(tried.wait(5))
                self.assertTrue(owned.is_set())
                self.assertFalse(request.done())
                self.assertEqual([v for v, _ in seen], ["1"])
                self.assertEqual((pool._pending, pool._queue.qsize()), (1, 0))
                worker = pool._threads[0]
                release.set()
                self.assertEqual(request.result(5), ((STAMP, STAMP), None))
                self.assertEqual(seen[1:], [("2", worker)])
            finally:
                release.set()
                pool.shutdown()
        self.assertFalse(worker.is_alive())
        self.assertFalse(service._flights)

    def test_probe_shutdown_waits_for_inline_work(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor

        pool = service._ProbePool(1)
        blocked, unblock = threading.Event(), threading.Event()
        entered, release = threading.Event(), threading.Event()

        def block():
            blocked.set()
            unblock.wait(5)

        def upstream(key, token, endpoint, params, limit):
            if params["version"] == "2":
                entered.set()
                release.wait(5)
            return fixture_head(key, token, endpoint, params, limit)

        with patch.object(service, "_upstream", upstream), ThreadPoolExecutor(2) as executor:
            try:
                pool.submit(block)
                self.assertTrue(blocked.wait(5))
                worker = pool._threads[0]
                pair = executor.submit(service._probe_versions, "fixture", "demo", False, ("1", "2"), pool=pool)
                self.assertTrue(entered.wait(5))
                pool.shutdown(wait=False)
                unblock.set()
                worker.join(5)
                self.assertFalse(worker.is_alive())
                self.assertEqual(pool._pending, 1)
                closed = executor.submit(pool.shutdown)
                with self.assertRaises(TimeoutError):
                    closed.result(0.02)
                release.set()
                self.assertEqual(pair.result(5), ((STAMP, STAMP), None))
                closed.result(5)
            finally:
                unblock.set()
                release.set()
                pool.shutdown()
        self.assertEqual((pool._pending, pool._queue.qsize(), pool._threads), (0, 0, []))
        self.assertFalse(service._flights)

    def test_probe_last_worker_failure_completes_backlog(self):
        import threading

        class Fatal(BaseException):
            pass

        token_hash = service._token_digest("fixture")
        for closing in (True, False):
            pool = service._ProbePool(1)
            entered, release = threading.Event(), threading.Event()

            def crash():
                entered.set()
                release.wait(5)
                raise Fatal()

            def probe():
                return service._probe_head(token_hash, "fixture", "demo", False, "2", pool=pool)

            with self.subTest(closing=closing), patch.object(threading, "excepthook", lambda a: None), \
                    patch.object(service, "_upstream", side_effect=fixture_head) as upstream:
                try:
                    pool.submit(crash)
                    self.assertTrue(entered.wait(5))
                    worker = pool._threads[0]
                    rejected = probe()
                    self.assertIs(probe(), rejected)
                    if closing:
                        pool.shutdown(wait=False)
                    with patch.object(threading.Thread, "start", side_effect=RuntimeError("exhausted")):
                        release.set()
                        worker.join(5)
                    self.assertFalse(worker.is_alive())
                    failed = rejected.result(1)
                    self.assertEqual((failed["state"], failed["retryable"]), ("error", True))
                    self.assertFalse(service._flights)
                    self.assertEqual((pool._pending, pool._queue.qsize(), pool._threads), (0, 0, []))
                    upstream.assert_not_called()
                    if not closing:
                        self.assertEqual(probe().result(5)["state"], "ready")
                        upstream.assert_called_once()
                        self.assertIs(rejected.result(0), failed)
                finally:
                    release.set()
                    pool.shutdown()
            self.assertFalse(service._flights)


class TestSnapshot(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def build(self, v, tree, **meta):
        dest = self.root / v
        dest.mkdir()
        raw = dest / "file.json"
        raw.write_text(
            json.dumps({"version": v, "document": tree, "styles": {"x": [1, 2]}, **meta})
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

    def test_rest_snapshot(self):
        tree = node(0, node(1, dict(node(2, text="hidden"), visible=False)))
        info = self.build("1", tree)
        path = self.root / "1"
        info.update(geometry=True, bytes=(path / "file.json").stat().st_size)
        def read(tool="figma_get_file", **kwargs):
            return service._rest_snapshot(path, info, "1", True, dict(tool=tool, **kwargs))["data"]
        self.assertEqual(read(), json.loads((path / "file.json").read_bytes()))
        page = read(depth=1)
        self.assertEqual(page["version"], "1")
        self.assertNotIn("children", page["document"]["children"][0])
        batch = read("figma_get_file_nodes", ids="1,2,3", depth=1)
        self.assertIsNone(batch["nodes"]["3"])
        self.assertFalse(batch["nodes"]["1"]["document"]["children"][0]["visible"])
        self.assertEqual(batch["nodes"]["2"]["document"]["characters"], "hidden")
        with self.assertRaises(ValueError):
            service._rest_snapshot(path, info, "1", False, dict(tool="figma_get_file"))

    def test_scanner_kill_does_not_replay(self):
        import os
        import sys
        client = engine._FigscanClient()
        self.addCleanup(client.close)
        marker = self.root / "attempts"
        # The client launches [FIGSCAN, "serve"]. Let the installed Python
        # interpreter read "serve" as a script on the noexec test tmpfs.
        helper = self.root / "serve"
        helper.write_text(f"""
import os, signal, sys
sys.stdin.readline()
with open({str(marker)!r}, 'a') as f:
    f.write('X')
os.kill(os.getpid(), signal.SIGKILL)
""")
        with (
            contextlib.chdir(self.root),
            patch.dict(os.environ, FIGSCAN=sys.executable),
            self.assertRaises(engine.ScannerKilled) as caught,
        ):
            client.call("index", {})
        self.assertEqual(marker.read_text(), "X")
        self.assertTrue(service._failure(caught.exception)["retryable"])
        raw = self.root / "file.json"
        raw.write_bytes(engine.encode(dict(version="42", document=node(0))))
        ok, _, result, _ = client.call("index", dict(
            raw=str(raw), version="42", outDb=str(self.root / "out.db")))
        self.assertTrue(ok)
        self.assertEqual(result["version"], "42")

    def test_head_freshness_and_access(self):
        from urllib.error import HTTPError
        args = dict(fileKey="demo", maxAgeMs=2000)
        def probe(token="a", **options):
            return service._cache_fetch("design_head", dict(args, **options), token)
        with (patch.object(service, "_heads", service._BoundedLRU(16)),
              patch.object(service.time, "monotonic", return_value=1) as now,
              patch.object(service, "_upstream") as fetch):
            fetch.return_value = dict(version="42", lastModified="2026-01-01T00:00:00Z")
            self.assertFalse(probe()["cacheHit"])
            now.return_value = 2
            self.assertEqual(probe()["headAgeMs"], 1000)
            self.assertFalse(probe("b")["cacheHit"])
            self.assertFalse(probe(paths=True)["cacheHit"])
            self.assertFalse(probe(version="42")["cacheHit"])
            now.return_value = 3
            fetch.return_value = dict(version="42", lastModified="2026-01-01T00:00:02Z")
            self.assertEqual(probe()["lastModified"], fetch.return_value["lastModified"])
            fetch.side_effect = HTTPError("fixture", 403, "denied", {}, None)
            self.assertFalse(probe(maxAgeMs=0)["retryable"])
            self.assertEqual(probe()["status"], 403)
            self.assertEqual(fetch.call_count, 7)
            fetch.side_effect = HTTPError("fixture", 429, "slow", {"Retry-After": "17"}, None)
            self.assertEqual(probe()["retryAfter"], 17)
            self.assertTrue(service._failure(BrokenPipeError())["retryable"])
            self.assertFalse(service._failure(ValueError())["retryable"])

    def test_shared_head_across_clients(self):
        from concurrent.futures import ThreadPoolExecutor
        import threading
        entered, release = threading.Event(), threading.Event()
        def fetch(*args):
            entered.set()
            self.assertTrue(release.wait(5))
            return dict(version="42", lastModified="2026-01-01T00:00:00Z")
        with (patch.object(service, "_upstream", side_effect=fetch) as upstream,
              ThreadPoolExecutor(max_workers=8) as pool):
            def probe():
                return service._cache_fetch("design_head", dict(fileKey="demo", maxAgeMs=2000), "shared")
            futures = [pool.submit(probe) for _ in range(8)]
            self.assertTrue(entered.wait(5))
            release.set()
            for f in futures:
                self.assertEqual(f.result()["version"], "42")
            self.assertEqual(upstream.call_count, 1)

    def test_design_delta_isolation_and_eviction(self):
        import shutil
        def build(edit, token="a", latest=True, paths=False):
            stamp = f"2026-01-01T00:00:0{edit}Z"
            ns = service._ns_name(service._token_digest(token), "file", paths)
            root = self.root / service._design_namespace(ns, "42", stamp, latest)
            root.mkdir()
            def download(raw, *_):
                raw.write_bytes(engine.encode(dict(version="42", lastModified=stamp, document=node(
                    0, node(1, text="x" * edit), node(2, text="unchanged")))))
                return "fixture"
            with patch.object(engine, "download", download):
                dest, = service.prepare(root, "file", ["42"], token, paths, lambda *_: None,
                                        modified=stamp, latest=latest)
            info = engine.read_version_info(dest)
            for nid, text in [("1", "x"*edit), ("2", "unchanged")]:
                tree = service.design_tree(dest, info, "42", nid, 1, paths)
                self.assertEqual(tree["data"]["document"]["characters"], text)
            return dest, info["indexMode"]

        with patch.object(service, "ROOT", self.root):
            base, mode = build(0)
            self.assertEqual(mode, "full")
            delta, mode = build(1)
            self.assertEqual(mode, "sparse")
            self.assertTrue((base / "index.db").samefile(delta / "index.db"))
            self.assertEqual(build(2)[1], "sparse")
            self.assertEqual(build(2, token="b")[1], "full")
            self.assertEqual(build(2, latest=False)[1], "full")
            self.assertEqual(build(2, paths=True)[1], "full")
            shutil.rmtree(base)
            self.assertEqual(build(3)[1], "full")
            value = service.design_tree(delta, engine.read_version_info(delta), "42", "1", 1)
            self.assertEqual(value["data"]["document"]["characters"], "x")

    def test_design_download_query(self):
        from io import BytesIO
        with patch.object(engine.urllib.request, "build_opener") as factory:
            for i, (version, paths, suffix) in enumerate([
                (None, False, ""), (None, True, "?geometry=paths"),
                ("42", False, "?version=42"), ("42", True, "?version=42&geometry=paths"),
            ]):
                response = BytesIO(b"{}")
                response.headers = {}
                factory.return_value.open.return_value = response
                engine.download(self.root / str(i), "file", version, "fixture", paths)
                req = factory.return_value.open.call_args.args[0]
                self.assertEqual(req.full_url, "https://api.figma.com/v1/files/file" + suffix)

    def test_upstream_opener_reuses_tls_context_and_preserves_security(self):
        import io
        import ssl
        import threading
        import urllib.request
        from concurrent.futures import ThreadPoolExecutor

        saved_opener = service._upstream_opener
        service._upstream_opener = None
        seen_headers = []
        seen_lock = threading.Lock()

        def fake_open(opener_self, req, timeout=None):
            with seen_lock:
                seen_headers.append((
                    req.full_url,
                    req.get_header("X-figma-token"),
                    req.get_header("Cache-control"),
                    timeout,
                ))
            return io.BytesIO(engine.encode({"version": "1", "lastModified": STAMP}))

        try:
            with (patch.object(urllib.request.OpenerDirector, "open", fake_open),
                  patch.object(ssl, "_create_default_https_context", wraps=ssl._create_default_https_context) as ctx):
                barrier = threading.Barrier(6, timeout=5)

                def invoke(i):
                    barrier.wait()
                    tok = f"tok-{i}"
                    res = service._upstream("demo", tok, "", {"version": "1", "depth": 1}, 4096)
                    self.assertEqual(res["version"], "1")
                    return service._get_upstream_opener()

                with ThreadPoolExecutor(max_workers=6) as pool:
                    openers = list(pool.map(invoke, range(6)))
                for i in range(6, 12):
                    res = service._upstream("demo", f"tok-{i}", "", {"version": "1", "depth": 1}, 4096)
                    self.assertEqual(res["version"], "1")
                self.assertEqual(ctx.call_count, 1)
                self.assertTrue(all(op is openers[0] for op in openers))

            opener = service._get_upstream_opener()
            https_handlers = [h for h in opener.handlers if isinstance(h, urllib.request.HTTPSHandler)]
            self.assertEqual(len(https_handlers), 1)
            ssl_ctx = https_handlers[0]._context
            self.assertEqual(ssl_ctx.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(ssl_ctx.check_hostname)
            self.assertFalse(any(isinstance(h, urllib.request.HTTPCookieProcessor) for h in opener.handlers))
            self.assertTrue(any(isinstance(h, service._NoRedirect) for h in opener.handlers))

            redir_handler = service._NoRedirect()
            req = urllib.request.Request(
                "https://api.figma.com/v1/files/demo?depth=1",
                headers={"X-Figma-Token": "secret-tok"},
            )
            for code in (301, 302, 303, 307, 308):
                self.assertIsNone(
                    redir_handler.redirect_request(req, None, code, "Found", {}, "https://evil.example/steal")
                )

            self.assertEqual(len(seen_headers), 12)
            tokens = sorted(item[1] for item in seen_headers)
            self.assertEqual(tokens, sorted(f"tok-{i}" for i in range(12)))
            self.assertTrue(all(item[2] == "no-cache" and item[3] == 15 for item in seen_headers))
        finally:
            service._upstream_opener = saved_opener

    def test_live_projection_and_pinned_projection(self):
        stamp = "2026-01-01T00:00:00Z"
        args = dict(fileKey="file", tool="figma_get_file_nodes", ids="1:2",
                    plugin_data="shared", version="42", lastModified=stamp)
        def fetch(key, token, endpoint, params, limit):
            self.assertEqual(endpoint, "/nodes")
            return dict(version="42", lastModified=stamp,
                        nodes={"1:2": {"name": params.get("version", "live")}})
        with patch.object(service, "_upstream", fetch), patch.object(service, "_variant_cache", service._BoundedLRU(16)):
            for hit in (False, True):
                for latest in (True, False):
                    result = service._cache_fetch("design_variant", dict(args, latest=latest), "fixture")
                    self.assertEqual(result["cacheHit"], hit)
                    self.assertEqual(result["data"]["nodes"]["1:2"]["name"], "live" if latest else "42")
            # The live request has no version query. Its flight and cache
            # still need the observed version as well as lastModified.
            mismatch = service._cache_fetch("design_variant", dict(args, latest=True, version="43"), "fixture")
            self.assertEqual(mismatch["error"], "RevisionMismatch")

    def test_live_rejects_wrong_full_response(self):
        for version, modified in [("42", "2026-01-01T00:00:01Z"), ("43", "2026-01-01T00:00:00Z")]:
            def fetch(path, key, requested, token, paths):
                self.assertIsNone(requested)
                path.write_bytes(engine.encode(dict(version=version, lastModified=modified, document=node(0))))
            with patch.object(engine, "download", fetch), self.assertRaises(engine.RevisionMismatch):
                engine.snapshot(self.root, "file", "42", "fixture", False, lambda *a: None,
                                "2026-01-01T00:00:00Z", latest=True)
            self.assertFalse((self.root / "42").exists())
            self.assertFalse((self.root / "42.partial").exists())

    def test_projection_cache(self):
        count = []
        stamp = "2026-01-01T00:00:00Z"
        def fetch(key, token, endpoint, params, limit):
            count.append((endpoint, params))
            return dict(version=params.get("version", "1"), lastModified=stamp, document={})
        args = dict(fileKey="file", tool="figma_get_file", version="1",
                    branch_data=True, plugin_data="shared", ids="1:2", lastModified=stamp)
        with patch.object(service, "_upstream", fetch), patch.object(service, "_variant_cache", service._BoundedLRU(16)):
            def read(token="a", **changes):
                return service._cache_fetch("design_variant", dict(args, **changes), token)
            self.assertFalse(read()["cacheHit"])
            self.assertTrue(read()["cacheHit"])
            self.assertFalse(read("b")["cacheHit"])
            self.assertFalse(read(version="2")["cacheHit"])
            self.assertFalse(read(geometry="paths")["cacheHit"])
            self.assertFalse(read(plugin_data="other")["cacheHit"])
            self.assertEqual(count[0][1]["branch_data"], "true")
            self.assertEqual(len(count), 5)
            for _ in range(2):
                service._cache_fetch("design_head", dict(fileKey="file"), "a")
            self.assertEqual(len(count), 7)
            stamp = "2026-01-01T00:00:01Z"
            self.assertFalse(read(lastModified=stamp)["cacheHit"])
            self.assertTrue(read(lastModified=stamp)["cacheHit"])
            self.assertEqual(read(lastModified="2026-01-01T00:00:02Z")["error"], "RevisionMismatch")
            with patch.object(service, "_upstream", return_value=dict(version="1")):
                self.assertEqual(service._cache_fetch("design_head", dict(fileKey="file"), "a")["state"], "error")
            with patch.object(service, "_upstream", return_value=dict(version="3", document={})):
                self.assertEqual(read(version="4")["state"], "error")

    def test_design_tree(self):
        ns = self.root / service._ns_name(service._token_digest("test"), "file", False)
        ns.mkdir()
        with patch.object(self, "root", ns), patch.object(service, "ROOT", ns.parent), patch.object(service, "scheduler", None):
            stamp = "2026-01-01T00:00:00Z"
            info = self.build("1", node(0, node(1, *(node(i) for i in range(2, 8000)))), lastModified=stamp)
            info.update(geometry=False, bytes=(ns / "1/file.json").stat().st_size)
            (ns / "1/info.json").write_bytes(engine.encode(info))
            def read(token="test", **kwargs):
                return service.dispatch("design_tree", dict(
                    {"fileKey": "file", "version": "1", "depth": 3, "lastModified": stamp}, **kwargs), token)
            self.assertEqual(read("other")["state"], "not_found")
            self.assertEqual(read(latest=True)["state"], "not_found")
            self.assertEqual(read(lastModified="2026-01-01T00:00:01Z")["state"], "not_found")
            with self.assertRaises(ValueError):
                read(lastModified=None)
            self.assertEqual(read(paths=True)["state"], "not_found")
            self.assertEqual(read(version="2")["state"], "not_found")
            self.assertEqual(read(nodeId="9999")["state"], "missing")
            page = read(depth=1)
            self.assertFalse(page["truncated"])
            self.assertNotIn("children", page["data"]["document"]["children"][0])
            data = read()
            self.assertTrue(data["truncated"])
            self.assertLess(len(engine.encode(data)), 1024 * 1024)
            nid = data["omitted"][0]
            self.assertEqual(read(nodeId=nid)["data"]["document"]["id"], nid)
            with self.assertRaises(ValueError):
                service.design_tree(ns / "1", info, "2", None, 1)

    def test_node_read(self):
        ns = self.root / engine.digest(
            engine.encode([engine.digest(b"test"), "file", False])
        )
        ns.mkdir()
        with (patch.object(self, "root", ns), patch.object(service, "ROOT", ns.parent),
              patch.object(service, "_upstream", fixture_head)):
            info = self.build("1", node(0, node(1, text="深层文字")), lastModified=STAMP)
            info.update(geometry=False)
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
            info = dict(version=v.name, geometry=False, bytes=(v / "file.json").stat().st_size)
            data = service.design_tree(v, info, v.name, "3", 0)
            self.assertEqual(data["data"]["document"]["characters"], "unchanged")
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
            fixture_pair(self.root, "abc")
            self.enterContext(patch.object(service, "_upstream", fixture_head))
            self.enterContext(patch.object(service, "scheduler", prewarm.Scheduler()))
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
                {"version": v, "lastModified": STAMP, "document": node(0, node(1, text=v), node(2))}
            )
            path.write_bytes(data)
            return engine.digest(data)

        with (
            patch.object(service, "ROOT", self.root),
            patch.object(service, "scheduler", timer),
            patch.object(service, "_upstream", fixture_head),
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
            # Two history reads, four probes and two downloads fill the
            # existing budget. A fresh window finishes the second pair.
            self.assertEqual(timer.calls, prewarm.MAX_CALLS)
            self.assertEqual(fetch.call_count, 2)
            timer.tick(service.warm_submit)
            with self.assertRaises(Stop):
                service.worker()
            self.assertEqual(fetch.call_count, 4)
            self.assertEqual(service.jobs, {})
            timer.tick(service.warm_submit, True)
            self.assertEqual(latest.call_count, 4)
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
            unchanged = list(versions)
            latest.side_effect = lambda key, token: versions if key == "x" else unchanged
            versions.insert(0, {"id": "3", "created_at": "2026-01-01T00:03:00Z"})
            timer.record("t", "x", False, head="3")
            timer.tick(service.warm_submit, True)
            self.assertTrue(service.pending.empty())  # probe budget spent
            timer.tick(service.warm_submit)
            with self.assertRaises(Stop):
                service.worker()
            self.assertEqual(fetch.call_count, 5)
            self.assertEqual(fetch.call_args.args[1:3], ("x", "3"))
            self.assertEqual(service.jobs, {})
            # With just one active file, a hot tick has budget for a new
            # notification before the next timer window.
            timer.drop(("t", "y", False))
            timer.tick(service.warm_submit)
            self.assertTrue(service.pending.empty())
            versions.insert(0, {"id": "4", "created_at": "2026-01-01T00:04:00Z"})
            timer.record("t", "x", False, head="4")
            timer.tick(service.warm_submit, True)
            self.assertEqual(service.pending.qsize(), 3)
            with self.assertRaises(Stop):
                service.worker()
            self.assertEqual(fetch.call_count, 6)
            self.assertEqual(fetch.call_args.args[1:3], ("x", "4"))
            self.assertEqual(service.jobs, {})


class ReportTests(unittest.TestCase):
    def test_quick_comparison_views(self):
        import queue

        class Jobs(queue.Queue):
            def get(self, timeout):
                if self.empty():
                    raise StopIteration
                return super().get(timeout=timeout)

        def download(path, key, version, token, paths):
            pages = []
            for i in range(1, 74):
                label = dict(node(200+i, text=version), type="TEXT",
                             x=int(version), fills=[version * 5000])
                frame = node(100+i, label)
                if i == 1:
                    frame["children"] += (dict(node(400+int(version)), type="TEXT"),)
                pages.append(dict(node(i, frame), type="CANVAS"))
            raw = engine.encode(dict(version=version, lastModified=STAMP, document=node(0, *pages)))
            path.write_bytes(raw)
            return engine.digest(raw)

        def drain():
            with self.assertRaises(StopIteration):
                service.worker()
            self.assertEqual(service.jobs, {})

        def call(view, start=False, token="t", **options):
            name = "figma_compare_versions" if start else "figma_compare_result"
            args = dict(fileKey="demo", fromVersion="1", toVersion="2", view=view, **options)
            result, body = service._dispatch_encoded(name, args, token)
            self.assertLessEqual(len(body), 48000)
            return result

        def pages(view, **options):
            rows = []
            while True:
                result = call(view, offset=len(rows), limit=13, **options)
                self.assertTrue(result["complete"])
                self.assertEqual(result["totalChanges"], 76)
                self.assertEqual(result["scope"], [])
                self.assertEqual(result["coverage"], [221, 221])
                rows.extend(result["groups" if view == "overview" else "changes"])
                if result["nextOffset"] is None:
                    self.assertEqual(result["total"], len(rows))
                    return rows
                self.assertGreater(result["returned"], 0)
                self.assertEqual(result["nextOffset"], len(rows))

        with (tempfile.TemporaryDirectory() as d,
              patch.object(service, "ROOT", Path(d)),
              patch.object(service, "scheduler", None),
              patch.object(service, "jobs", {}),
              patch.object(service, "pending", Jobs(8)),
              patch.object(service, "_upstream", fixture_head),
              patch.object(engine, "download", side_effect=download) as fetch):
            self.assertEqual(call("compact", start=True)["state"], "queued")
            drain()
            light = pages("compact")
            self.assertEqual(len({r["id"] for r in light}), 76)
            row = next(r for r in light if r["id"] == "201")
            self.assertEqual(set(row), {"id", "name", "change", "categories", "fields"})
            self.assertEqual(row["fields"], ["characters", "fills", "x"])
            self.assertEqual(set(row["categories"]), {"位置", "文案", "样式"})
            self.assertEqual(call("overview")["state"], "queued")
            self.assertEqual(call("detail", changeIds=["201"])["state"], "queued")
            self.assertEqual(service.pending.qsize(), 1)
            drain()
            for group, first in [("frame", "101"), ("page", "1")]:
                groups = pages("overview", groupBy=group)
                self.assertEqual(len(groups), 73)
                self.assertEqual(groups[0], dict(id=first, name=first, count=4))
                self.assertEqual(sum(r["count"] for r in groups), 76)
                self.assertEqual(groups, sorted(groups, key=lambda r: (-r["count"], r["id"])))
                self.assertEqual(call("overview", start=True, groupBy=group)["groups"], groups[:10])
            self.assertEqual(pages("overview", groupBy="module"), pages("overview"))
            grouped = pages("compact", groupBy="module")
            self.assertEqual([r["groupId"] for r in grouped if r["id"] == "201"], ["101"])
            ids = ["402", "201", "401", "201", "999"]
            details = pages("detail", changeIds=ids)
            self.assertEqual([r["id"] for r in details], ids[:3])
            self.assertIsNone(details[0]["before"])
            self.assertIsNone(details[2]["after"])
            self.assertEqual(details[1]["fields"]["characters"], ["1", "2"])
            self.assertEqual(call("detail", changeIds=ids)["missingChangeIds"], ["999"])
            self.assertEqual(call("compact", offset=76)["changes"], [])
            self.assertEqual(call("overview", token="other")["state"], "not_found")
            self.assertEqual(call("detail", changeIds=ids, paths=True)["state"], "not_found")
            self.assertEqual(call("page")["total"], 76)
            for view, extra in [("detail", {}), ("detail", {"changeIds": []}),
                                ("page", {"changeIds": ["201"]}), ("summary", {"groupBy": "page"})]:
                with self.assertRaises(ValueError):
                    call(view, **extra)
            scoped = dict(nodeIds=["102"], changeIds=["201", "202"])
            self.assertEqual(call("detail", start=True, **scoped)["state"], "queued")
            drain()
            self.assertEqual(call("detail", **scoped)["state"], "queued")
            drain()
            detail = call("detail", **scoped)
            self.assertEqual(detail["scope"], ["102"])
            self.assertEqual(detail["coverage"], [2, 2])
            self.assertEqual(detail["total"], 1)
            self.assertEqual(detail["missingChangeIds"], ["201"])
            self.assertEqual(detail["changes"][0]["id"], "202")
            self.assertEqual(fetch.call_count, 2)
            for group in service.cache_groups():
                if any(p.suffix == ".quick2" for p in group):
                    self.assertIn(".db", {p.suffix for p in group})
                    service.remove_group(group)
            self.assertFalse(list(Path(d).glob("*/*.quick2")))

    def test_quick_rename_and_unchanged_trigger(self):
        import quick
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            dirs = []
            for version in ("1", "2"):
                folder = root / version
                folder.mkdir()
                dirs.append(folder)
                entry = dict(node(4), type="INSTANCE", name="Help icon")
                dialog = dict(node(5), name="Dialog" if version == "1" else "Dialog - Help")
                section = dict(node(2, node(3, entry, dialog)), type="SECTION")
                doc = node(0, dict(node(1, section), type="CANVAS"))
                (folder / "file.json").write_bytes(engine.encode(dict(version=version, document=doc)))
                engine.build_index(folder, version)
            source, index = root / "pair.db", root / "pair.quick2"
            meta = engine.compare(*dirs, source)
            meta.update(jobId="pair", snapshots=[{"version": v} for v in ("1", "2")])
            quick.build(dirs, source, index, 1)

            def read(**args):
                return quick.read(source, index, meta, args, 1)

            result = read(view="compact", groupBy="module")
            self.assertEqual(result["changes"], [dict(id="5", name="Dialog - Help", oldName="Dialog",
                change="modified", fields=["name"], categories=["命名"], groupId="2")])
            self.assertEqual(read(view="overview")["groups"][0]["id"], "5")
            self.assertEqual(read(view="overview", groupBy="module")["groups"][0]["id"], "2")
            self.assertEqual(read(view="overview", groupBy="page")["groups"][0]["id"], "1")
            details = read(view="detail", changeIds=["4", "5"])
            self.assertEqual(details["missingChangeIds"], ["4"])
            self.assertEqual(details["changes"][0]["fields"]["name"], ["Dialog", "Dialog - Help"])

    def test_quick_detail_budget(self):
        import quick
        with tempfile.TemporaryDirectory() as d:
            dbfile, index = Path(d) / "r.db", Path(d) / "r.quick"
            meta = dict(jobId="x", scope=[], coverage=[3, 3], added=0, removed=0,
                        modified=3, snapshots=[{"version": "1"}, {"version": "2"}])
            with contextlib.closing(sqlite3.connect(dbfile)) as db:
                db.execute("CREATE TABLE changes(seq INTEGER PRIMARY KEY,data BLOB)")
                db.execute("ATTACH DATABASE ? AS side", (str(index),))
                db.execute("CREATE TABLE side.lookup(id TEXT PRIMARY KEY,seq INTEGER)")
                for i in range(1, 4):
                    node_info = dict(type="TEXT", name="标题", path=[])
                    row = dict(id=str(i), change="modified", before=node_info, after=node_info,
                               fields={str(k): ["字"*120, "字"*120] for k in range(100 if i == 1 else 40)})
                    db.execute("INSERT INTO changes VALUES (?,?)", (i, engine.encode(row)))
                    db.execute("INSERT INTO side.lookup VALUES (?,?)", (str(i), i))
                db.commit()
            for offset in range(3):
                result = quick.read(dbfile, index, meta,
                                    dict(view="detail", changeIds=["1","2","3"], offset=offset), 3)
                self.assertLessEqual(len(engine.encode(result)), 48000)
                self.assertEqual(result["returned"], 1)
                self.assertEqual(result["nextOffset"], offset+1 if offset < 2 else None)
                self.assertEqual(result["changes"][0]["id"], str(offset+1))
                self.assertEqual(result["changes"][0].get("rowTruncated", False), offset == 0)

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
            root.mkdir()
            for v in ("1", "2"):
                (root / v).mkdir()
            self.enterContext(patch.object(service, "_upstream", fixture_head))
            job, snapshots = fixture_pair(root, "abc")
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
                "snapshots": snapshots,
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
        fixture_pair(ns, "fk")
        with (patch.object(service, "ROOT", self.root),
              patch.object(service, "_upstream", fixture_head),
              patch.object(service, "scheduler", service.Scheduler())):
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
        self.enterContext(patch.object(service, "_upstream", fixture_head))
        job, snapshots = fixture_pair(ns, "abc")
        row = engine.encode({"id": "1", "change": "added"})
        with contextlib.closing(sqlite3.connect(ns / (job + ".db"))) as db:
            db.execute("CREATE TABLE changes(seq INTEGER PRIMARY KEY, data BLOB)")
            db.execute("INSERT INTO changes(data) VALUES(?)", (row,))
            db.commit()
        (ns / (job + ".json")).write_bytes(
            engine.encode({"state": "ready", "complete": True, "added": 1, "removed": 0, "modified": 0,
                           "snapshots": snapshots})
        )
        with patch.object(service, "ROOT", svc_root):
            args = {"fileKey": "abc", "fromVersion": "1", "toVersion": "2"}
            ans1, raw1 = service._dispatch_encoded("figma_compare_result", args, "t")
            self.assertTrue(ans1["cacheHit"])
            ans2, raw2 = service._dispatch_encoded("figma_compare_result", args, "t")
            self.assertEqual(raw1, raw2)
            (ns / "2" / "info.json").unlink()
            (ns / "2").rmdir()
            ans3, _ = service._dispatch_encoded("figma_compare_result", args, "t")
            self.assertEqual(ans3["state"], "not_found")


class RegressionAndHardeningTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        service._json_cache.clear()
        service._page_cache.clear()
        service._resp_cache.clear()
        service._dep_cache.clear()

    def _changes_rows(self, db_path):
        with contextlib.closing(sqlite3.connect(db_path)) as db:
            return [r[0] for r in db.execute("SELECT data FROM changes ORDER BY seq")]

    def _changes_sha256(self, db_path):
        import hashlib

        h = hashlib.sha256()
        for row in self._changes_rows(db_path):
            h.update(row)
        return h.hexdigest()

    def test_concurrent_unix_socket_pagination_lifecycle_and_fd_stability(self):
        """P0 + P2: Concurrent Unix socket pagination, keep-alive, reconnect, DB replacement,
        eviction, cross-job isolation, stitched equality, TTL refresh, and zero FD leak."""
        import concurrent.futures
        import http.client
        import os
        import shutil
        import socket
        import subprocess
        import threading
        import time

        svc_root = self.root / "cache"
        svc_root.mkdir()
        sock_path = self.root / "snapshot.sock"
        token = "tok-concurrent"
        key_a, key_b = "fileA", "fileB"

        def setup_job(file_key, count, prefix):
            ns = svc_root / engine.digest(
                engine.encode([engine.digest(token.encode()), file_key, False])
            )
            ns.mkdir(exist_ok=True)
            (ns / "1").mkdir(exist_ok=True)
            (ns / "2").mkdir(exist_ok=True)
            job, snapshots = fixture_pair(ns, file_key)
            db_path = ns / (job + ".db")
            rows = []
            with contextlib.closing(sqlite3.connect(db_path)) as db:
                db.execute("CREATE TABLE changes(seq INTEGER PRIMARY KEY, data BLOB)")
                for i in range(1, count + 1):
                    row = engine.encode(
                        {
                            "id": f"{prefix}:{i}",
                            "change": "modified",
                            "fields": {"name": [f"old-{i}", f"new-{i}"]},
                        }
                    )
                    rows.append(row)
                    db.execute("INSERT INTO changes(seq, data) VALUES(?, ?)", (i, row))
                db.commit()
            status_path = ns / (job + ".json")
            status_path.write_bytes(
                engine.encode(
                    {
                        "state": "ready",
                        "complete": True,
                        "added": 0,
                        "removed": 0,
                        "modified": count,
                        "snapshots": snapshots,
                    }
                )
            )
            return ns, job, db_path, status_path, rows

        ns_a, job_a, db_a, status_a, rows_a = setup_job(key_a, 700, "A")
        ns_b, job_b, db_b, status_b, rows_b = setup_job(key_b, 200, "B")

        class UnixHTTPConnection(http.client.HTTPConnection):
            def connect(self):
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.connect(str(sock_path))
                self.sock = s

        def rpc_call(conn, args):
            body = json.dumps({"name": "figma_compare_result", "args": args}).encode()
            conn.request(
                "POST",
                "/rpc",
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "Content-Length": str(len(body)),
                    "X-Figma-Token": token,
                },
            )
            resp = conn.getresponse()
            data = resp.read()
            self.assertEqual(resp.status, 200)
            return json.loads(data.decode())

        with (patch.object(service, "ROOT", svc_root),
              patch.object(service, "_upstream", fixture_head)):
            srv = service.Server(str(sock_path), service.Handler)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                fd_dir = Path("/proc/self/fd")
                fds_before = len(list(fd_dir.iterdir())) if fd_dir.is_dir() else 0

                # 1. Warm page 0, then 3 concurrent batches of 4 uncached offsets (same repro as Codex).
                def fetch_page(file_key, offset, limit=50):
                    conn = UnixHTTPConnection("localhost", timeout=10)
                    try:
                        return rpc_call(
                            conn,
                            {
                                "fileKey": file_key,
                                "fromVersion": "1",
                                "toVersion": "2",
                                "offset": offset,
                                "limit": limit,
                            },
                        )
                    finally:
                        conn.close()

                first = fetch_page(key_a, 0, 50)
                self.assertEqual(first["state"], "ready")
                self.assertEqual(len(first["changes"]), 50)
                collected_ids = [it["id"] for it in first["changes"]]

                batches = [
                    [50, 100, 150, 200],
                    [250, 300, 350, 400],
                    [450, 500, 550, 600],
                ]
                with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
                    for batch in batches:
                        futs_a = [ex.submit(fetch_page, key_a, off, 50) for off in batch]
                        # Interleave job B concurrently to verify zero cross-job contamination.
                        futs_b = [
                            ex.submit(fetch_page, key_b, (off - 50) % 150, 50)
                            for off in batch[:2]
                        ]
                        for off, f in zip(batch, futs_a):
                            res = f.result()
                            self.assertEqual(res["state"], "ready")
                            self.assertEqual(len(res["changes"]), 50)
                            expected_ids = [f"A:{i}" for i in range(off + 1, off + 51)]
                            self.assertEqual(
                                [it["id"] for it in res["changes"]], expected_ids
                            )
                            collected_ids.extend(expected_ids)
                        for f in futs_b:
                            res_b = f.result()
                            self.assertEqual(res_b["state"], "ready")
                            self.assertTrue(
                                all(it["id"].startswith("B:") for it in res_b["changes"])
                            )

                # Last page [650..700] -> verify complete stitched pagination equals serial DB.
                tail = fetch_page(key_a, 650, 50)
                self.assertIsNone(tail["nextOffset"])
                collected_ids.extend(it["id"] for it in tail["changes"])
                self.assertEqual(collected_ids, [f"A:{i}" for i in range(1, 701)])

                # 2. Keep-alive reuse + disconnect/reconnect on same socket.
                ka = UnixHTTPConnection("localhost", timeout=10)
                try:
                    for off in (0, 50, 100):
                        r = rpc_call(
                            ka,
                            {
                                "fileKey": key_a,
                                "fromVersion": "1",
                                "toVersion": "2",
                                "offset": off,
                                "limit": 50,
                            },
                        )
                        self.assertEqual(r["changes"][0]["id"], f"A:{off + 1}")
                finally:
                    ka.close()
                reconn = fetch_page(key_a, 150, 50)
                self.assertEqual(reconn["changes"][0]["id"], "A:151")

                # 3. DB replacement (new inode) invalidates caches cleanly.
                new_db = ns_a / (job_a + ".db.new")
                with contextlib.closing(sqlite3.connect(new_db)) as db:
                    db.execute("CREATE TABLE changes(seq INTEGER PRIMARY KEY, data BLOB)")
                    db.execute(
                        "INSERT INTO changes(seq, data) VALUES(1, ?)",
                        (engine.encode({"id": "REPLACED:1", "change": "added"}),),
                    )
                    db.commit()
                new_db.replace(db_a)
                status_a.write_bytes(
                    engine.encode(
                        {
                            "state": "ready",
                            "complete": True,
                            "added": 1,
                            "removed": 0,
                            "modified": 0,
                            "snapshots": json.loads(status_a.read_bytes())["snapshots"],
                        }
                    )
                )
                replaced = fetch_page(key_a, 0, 50)
                self.assertEqual([it["id"] for it in replaced["changes"]], ["REPLACED:1"])

                # 4. TTL refresh on warm _dispatch_encoded cache hit.
                old_ts = time.time() - (service.UTIME_MIN_INTERVAL + 120)
                for p in (ns_a, status_a, db_a, ns_a / "1", ns_a / "2"):
                    os.utime(p, (old_ts, old_ts))
                _ = fetch_page(key_a, 0, 50)  # primes cache after replacement
                os.utime(status_a, (old_ts, old_ts))
                os.utime(db_a, (old_ts, old_ts))
                os.utime(ns_a / "1", (old_ts, old_ts))
                os.utime(ns_a / "2", (old_ts, old_ts))
                _ = fetch_page(key_a, 0, 50)
                for p in (status_a, db_a, ns_a / "1", ns_a / "2"):
                    self.assertGreater(p.stat().st_mtime, old_ts + 60)

                # 5. Cache eviction removes cached responses cleanly.
                service.remove_group([db_b, status_b])
                evicted = fetch_page(key_b, 0, 50)
                self.assertEqual(evicted["state"], "not_found")

                # 6. Optional real Node dist/src/snapshots.js concurrent pagination check.
                repo_root = Path(__file__).resolve().parent.parent
                dist_snap = repo_root / "dist" / "src" / "snapshots.js"
                node_bin = shutil.which("node")
                if node_bin and dist_snap.is_file():
                    ns_n, _, _, _, _ = setup_job("nodeFile", 650, "N")
                    node_script = """
import { snapshotRequest } from %s;
process.env.SNAPSHOT_SOCKET = %s;
const req = (offset) => snapshotRequest("figma_compare_result", {
  fileKey: "nodeFile", fromVersion: "1", toVersion: "2", offset, limit: 50
}, %s);
const p0 = await req(0);
if (p0.state !== "ready" || p0.changes.length !== 50) process.exit(2);
const seen = new Set(p0.changes.map((x) => x.id));
for (const batch of [[50,100,150,200],[250,300,350,400],[450,500,550,600]]) {
  const res = await Promise.all(batch.map((off) => req(off)));
  for (let i = 0; i < batch.length; i++) {
    const r = res[i];
    if (r.state !== "ready" || r.changes.length !== 50) process.exit(3);
    for (const it of r.changes) seen.add(it.id);
  }
}
if (seen.size !== 650) process.exit(4);
""" % (
                        json.dumps(dist_snap.as_uri()),
                        json.dumps(str(sock_path)),
                        json.dumps(token),
                    )
                    proc = subprocess.run(
                        [node_bin, "--input-type=module", "-e", node_script],
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertEqual(
                        proc.returncode,
                        0,
                        f"Node snapshotRequest concurrent pagination failed: {proc.stderr}",
                    )

                # 7. Sustained concurrent burst must not leak file descriptors.
                if fd_dir.is_dir():
                    fds_after = len(list(fd_dir.iterdir()))
                    self.assertLessEqual(fds_after - fds_before, 4)
            finally:
                srv.shutdown()
                srv.server_close()

        # 8. Byte-bounded LRU enforcement check.
        lru = service._BoundedLRU(cap=100, max_bytes=1024)
        for i in range(10):
            lru.put((f"k{i}",), i, size=300)
        self.assertLessEqual(lru._bytes, 1024)
        self.assertLessEqual(len(lru._data), 4)

    def test_legacy_cache_auto_upgrade_lifecycle_and_safety(self):
        """P1: Auto-detect legacy/incomplete cache, on-demand + background progressive upgrade,
        hard-link delta safety, idempotency, concurrent dedup, failure fallback, restart recovery."""
        import concurrent.futures
        import os

        ns = self.root / engine.digest(b"ns-legacy")
        ns.mkdir()

        def make_doc(ver, label, extra=None):
            kids = [
                node(1, node(2, text=label), node(3, text="stay")),
                node(4, text="other"),
            ]
            if extra is not None:
                kids.append(extra)
            return {"version": ver, "lastModified": "2026-01-01T00:00:00Z", "document": node(0, *kids)}

        # Build legacy v1 (index.db only, 32-byte SHA-256) and hard-linked legacy delta v2.
        v1 = ns / "1"
        v1.mkdir()
        (v1 / "file.json").write_bytes(engine.encode(make_doc("1", "v1")))
        with contextlib.closing(sqlite3.connect(v1 / "index.db")) as db:
            info1 = engine.index_file(v1 / "file.json", db, "1")
        (v1 / "info.json").write_bytes(engine.encode(info1))

        v2 = ns / "2"
        v2.mkdir()
        (v2 / "file.json").write_bytes(engine.encode(make_doc("2", "v2")))
        os.link(v1 / "index.db", v2 / "index.db")
        with (
            contextlib.closing(sqlite3.connect(v2 / "index.db")) as base_db,
            contextlib.closing(sqlite3.connect(v2 / "delta.db")) as d_db,
        ):
            info2 = engine.index_file(v2 / "file.json", d_db, "2", base_db)
        (v2 / "info.json").write_bytes(engine.encode(info2))

        self.assertTrue(engine.needs_upgrade(v1))
        self.assertTrue(engine.needs_upgrade(v2))

        # Capture golden diff on legacy caches BEFORE any upgrade (with auto-migrate disabled).
        with patch.dict(os.environ, {"FIGMA_AUTO_MIGRATE": "0"}):
            legacy_cmp = self.root / "legacy_cmp.db"
            res_before = engine.compare(v1, v2, legacy_cmp)
            sha_before = self._changes_sha256(legacy_cmp)
            self.assertEqual(res_before["modified"], 1)

        # Simulate crash leftover temp dir and low-disk failure -> legacy cache stays intact & readable.
        stale_tmp = v1 / ".upgrade.tmp.99999.1"
        stale_tmp.mkdir()
        (stale_tmp / "partial.db").write_bytes(b"junk")
        low_disk = engine.upgrade_version_dir(v1, min_free=1 << 60)
        self.assertFalse(low_disk["upgraded"])
        self.assertEqual(low_disk["reason"], "low_disk")
        self.assertFalse(stale_tmp.exists())  # cleaned up on attempt
        self.assertTrue(engine.needs_upgrade(v1))
        with contextlib.closing(engine.connect(v1)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM nodes").fetchone()[0], 5)

        # Read-only directory must not fail or corrupt.
        v_ro = self.root / "ro_test" / "9"
        v_ro.mkdir(parents=True)
        (v_ro / "file.json").write_bytes(engine.encode(make_doc("9", "ro")))
        with contextlib.closing(sqlite3.connect(v_ro / "index.db")) as db:
            engine.index_file(v_ro / "file.json", db, "9")
        v_ro.chmod(0o555)
        try:
            ro_res = engine.upgrade_version_dir(v_ro)
            self.assertFalse(ro_res["upgraded"])
            self.assertEqual(ro_res["reason"], "readonly")
        finally:
            v_ro.chmod(0o755)

        # Outdated FGIDX001 magic must be detected as needing upgrade.
        (v1 / "index.idx").write_bytes(b"FGIDX001" + b"\x00" * 64)
        self.assertTrue(engine.needs_upgrade(v1))

        # On-demand upgrade via build_index(v3): upgrades v1 automatically & builds v3 as fast v2 delta,
        # while hard-linked legacy v2 retains its old inode and stays 100% readable!
        v1_old_ino = (v1 / "index.db").stat().st_ino
        v2_base_ino = (v2 / "index.db").stat().st_ino
        self.assertEqual(v1_old_ino, v2_base_ino)

        orig_mtime_ns = v1.stat().st_mtime_ns - 5_000_000_000
        os.utime(v1, ns=(orig_mtime_ns, orig_mtime_ns))

        v3 = ns / "3"
        v3.mkdir()
        (v3 / "file.json").write_bytes(engine.encode(make_doc("3", "v3")))
        info3 = engine.build_index(v3, "3")
        self.assertEqual(info3["indexMode"], "sparse")
        self.assertEqual(info3["indexFormat"], engine.INDEX_FORMAT_VERSION)
        self.assertTrue(engine.has_current_idx(v1))
        self.assertTrue(engine.has_current_idx(v3))
        # v1 got a new inode, while v2 still points to old inode and reads cleanly!
        self.assertNotEqual((v1 / "index.db").stat().st_ino, v1_old_ino)
        self.assertEqual((v2 / "index.db").stat().st_ino, v2_base_ino)
        self.assertEqual(v1.stat().st_mtime_ns, orig_mtime_ns)
        with contextlib.closing(engine.connect(v2)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM nodes").fetchone()[0], 5)

        # Idempotent repeat upgrade & concurrent upgrade deduplication on v2.
        self.assertTrue(engine.upgrade_version_dir(v1).get("alreadyCurrent"))
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            results = list(ex.map(lambda _: engine.upgrade_version_dir(v2), range(4)))
        self.assertEqual(sum(1 for r in results if r.get("upgraded")), 1)
        self.assertTrue(engine.has_current_idx(v2))
        self.assertTrue((v2 / "delta.idx").is_file())
        info2_after = json.loads((v2 / "info.json").read_bytes().decode())
        self.assertEqual(info2_after["indexFormat"], engine.INDEX_FORMAT_VERSION)
        self.assertTrue(info2_after["upgradedFromLegacy"])

        # Diff after upgrade must match pre-upgrade golden SHA-256 byte-for-byte!
        after_cmp = self.root / "after_cmp.db"
        res_after = engine.compare(v1, v2, after_cmp)
        self.assertEqual(res_after["modified"], res_before["modified"])
        self.assertEqual(self._changes_sha256(after_cmp), sha_before)

        # Background progressive migration via service.migrate_legacy_cache()
        v4 = ns / "4"
        v4.mkdir()
        (v4 / "file.json").write_bytes(engine.encode(make_doc("4", "v4")))
        with contextlib.closing(sqlite3.connect(v4 / "index.db")) as db:
            engine.index_file(v4 / "file.json", db, "4")
        with (
            patch.object(service, "ROOT", self.root),
            patch.object(service, "RESERVE", 1024),
        ):
            migrated = service.migrate_legacy_cache(max_dirs=2)
            self.assertGreaterEqual(migrated, 1)
            self.assertTrue(engine.has_current_idx(v4))

    def test_json_format_sensitivity_reuses_nodes_and_detects_real_changes(self):
        """P1: Extra whitespace, newlines/indentation, and deep key reordering must reuse nodes
        without full rebuild, preserve exact SQLite attributes & diff SHA-256, and NEVER ignore
        in-string spaces or real attribute changes."""

        def reorder_keys(obj):
            if isinstance(obj, dict):
                return {k: reorder_keys(obj[k]) for k in reversed(list(obj.keys()))}
            if isinstance(obj, list):
                return [reorder_keys(x) for x in obj]
            return obj

        def make_tree(ver, mod_text="hello world", extra_child=False, extra_val=1):
            children = []
            for i in range(1, 26):
                txt = mod_text if i == 5 else f"item {i} with  spaces"
                children.append(
                    {
                        "id": f"1:{i}",
                        "name": f"Node {i}",
                        "type": "TEXT",
                        "characters": txt,
                        "fills": [{"type": "SOLID", "color": {"r": 0.2, "g": 0.4, "b": 0.6, "a": 1}}],
                        "absoluteBoundingBox": {"x": i * 10, "y": 20, "width": 100, "height": 30},
                        "extra": extra_val if i == 5 else 1,
                    }
                )
            if extra_child:
                children.insert(
                    2,
                    {
                        "id": "1:999",
                        "name": "Inserted",
                        "type": "RECTANGLE",
                        "fills": [{"type": "SOLID", "color": {"r": 1, "g": 0, "b": 0, "a": 1}}],
                    },
                )
            return {
                "version": ver,
                "lastModified": "2026-01-01T00:00:00Z",
                "document": {
                    "id": "0:0",
                    "name": "Doc",
                    "type": "DOCUMENT",
                    "children": [
                        {"id": "0:1", "name": "Page 1", "type": "CANVAS", "children": children}
                    ],
                },
            }

        d1 = self.root / "1"
        d1.mkdir()
        (d1 / "file.json").write_bytes(json.dumps(make_tree("1"), separators=(",", ":")).encode())
        engine.build_index(d1, "1")

        # Baseline compact v2 (1 modified node)
        v2_doc = make_tree("2", mod_text="updated text")
        d2 = self.root / "2"
        d2.mkdir()
        v2_compact = json.dumps(v2_doc, separators=(",", ":")).encode()
        (d2 / "file.json").write_bytes(v2_compact)
        info2 = engine.build_index(d2, "2")
        self.assertEqual(info2["indexMode"], "sparse")
        cmp_base = self.root / "cmp_base.db"
        res_base = engine.compare(d1, d2, cmp_base)
        self.assertEqual(res_base["modified"], 1)
        sha_base = self._changes_sha256(cmp_base)

        variants = {
            "3": v2_compact.replace(b',"name":', b', "name":'),
            "4": json.dumps(v2_doc, indent=2).encode(),
            "5": json.dumps(reorder_keys(v2_doc), separators=(",", ":")).encode(),
        }
        for ver, payload in variants.items():
            dv = self.root / ver
            dv.mkdir()
            (dv / "file.json").write_bytes(payload)
            info = engine.build_index(dv, "2")
            self.assertEqual(info["indexMode"], "sparse", f"variant {ver} degraded to {info['indexMode']}")
            self.assertGreaterEqual(info["reusedNodes"], 25)
            # Verify SQLite overlay + attributes() reads EVERY node accurately despite reformatted offsets.
            with contextlib.closing(engine.connect(dv)) as db, (dv / "file.json").open("rb") as raw:
                rows = db.execute("SELECT * FROM nodes ORDER BY pos").fetchall()
                self.assertEqual(len(rows), 27)
                for r in rows:
                    attr = engine.attributes(raw, r)
                    self.assertEqual(attr["id"], r["id"])
            cmp_v = self.root / f"cmp_{ver}.db"
            res_v = engine.compare(d1, dv, cmp_v)
            self.assertEqual(res_v["modified"], 1)
            self.assertEqual(self._changes_sha256(cmp_v), sha_base)

        # Structural edit + pretty-print indentation
        v3_doc = make_tree("6", mod_text="hello world", extra_child=True)
        d6 = self.root / "6"
        d6.mkdir()
        (d6 / "file.json").write_bytes(json.dumps(v3_doc, indent=2).encode())
        info6 = engine.build_index(d6, "6")
        self.assertEqual(info6["indexMode"], "structural")
        self.assertGreaterEqual(info6["reusedNodes"], 24)
        with contextlib.closing(engine.connect(d6)) as db, (d6 / "file.json").open("rb") as raw:
            rows = db.execute("SELECT * FROM nodes ORDER BY pos").fetchall()
            self.assertEqual(len(rows), 28)
            for r in rows:
                self.assertEqual(engine.attributes(raw, r)["id"], r["id"])
        cmp6 = self.root / "cmp6.db"
        res6 = engine.compare(d1, d6, cmp6)
        self.assertEqual(res6["added"], 1)
        self.assertEqual(res6["modified"], 1)  # page children array changed

        # Negative test: in-string space change MUST be detected!
        d7 = self.root / "7"
        d7.mkdir()
        (d7 / "file.json").write_bytes(
            json.dumps(make_tree("7", mod_text="hello  world"), separators=(",", ":")).encode()
        )
        engine.build_index(d7, "7")
        cmp7 = self.root / "cmp7.db"
        res7 = engine.compare(d1, d7, cmp7)
        self.assertEqual(res7["modified"], 1)
        row7 = json.loads(self._changes_rows(cmp7)[0].decode())
        self.assertEqual(row7["id"], "1:5")
        self.assertEqual(row7["fields"]["characters"], ["hello world", "hello  world"])

    def test_aggregate_top30_tie_breaking_full_summary_parity(self):
        """P1: Go aggregate topGroups must match Python Counter.most_common(30) exact
        first-seen tie order, truncation, remainingChanges, null bucket, and decompressed JSONL."""
        import aggregate
        import gzip
        import hashlib

        def make_many_groups(ver, suffix):
            # 40 frames in non-lexicographic ID order ("f-40", "f-09", ...) + 40 components + 2 unassigned leaves
            frames = []
            for idx in range(40):
                # Deliberately non-sorted IDs so lexicographic order differs from first-seen order!
                fid = f"9:{100 - idx}"
                cid = f"8:{200 - idx}"
                # First 3 groups have count 3, remaining 37 groups all tie at count 1!
                n_kids = 3 if idx < 3 else 1
                kids = [
                    {
                        "id": f"7:{idx}:{k}",
                        "name": f"Leaf-{idx}-{k}",
                        "type": "TEXT",
                        "characters": f"{suffix}-{idx}-{k}",
                    }
                    for k in range(n_kids)
                ]
                frames.append(
                    {
                        "id": fid,
                        "name": f"Frame {idx}",
                        "type": "FRAME",
                        "children": [
                            {
                                "id": cid,
                                "name": f"Comp {idx}",
                                "type": "COMPONENT",
                                "children": kids,
                            }
                        ],
                    }
                )
            # Add 2 top-level non-frame, non-component nodes to test the null bucket.
            frames.append({"id": "5:1", "name": "Loose1", "type": "TEXT", "characters": f"u1-{suffix}"})
            frames.append({"id": "5:2", "name": "Loose2", "type": "TEXT", "characters": f"u2-{suffix}"})
            return {
                "version": ver,
                "lastModified": "2026-01-01T00:00:00Z",
                "document": {
                    "id": "0:0",
                    "name": "Doc",
                    "type": "DOCUMENT",
                    "children": [
                        {"id": "0:1", "name": "Page", "type": "CANVAS", "children": frames}
                    ],
                },
            }

        d1, d2 = self.root / "1", self.root / "2"
        d1.mkdir()
        d2.mkdir()
        (d1 / "file.json").write_bytes(engine.encode(make_many_groups("1", "a")))
        (d2 / "file.json").write_bytes(engine.encode(make_many_groups("2", "b")))
        engine.build_index(d1, "1")
        engine.build_index(d2, "2")

        cmp_db = self.root / "tie_cmp.db"
        res = engine.compare(d1, d2, cmp_db)
        total = res["added"] + res["modified"] + res["removed"]
        self.assertEqual(total, 3 * 3 + 37 * 1 + 2)

        gz_go = self.root / "go.gz"
        go_rep = aggregate.report([d1, d2], cmp_db, gz_go, total)

        gz_py = self.root / "py.gz"
        with patch.object(engine, "has_current_idx", return_value=False):
            py_rep = aggregate.report([d1, d2], cmp_db, gz_py, total)

        for field in ("rows", "byChange", "byNodeType", "byFrame", "byComponent"):
            self.assertEqual(go_rep[field], py_rep[field], f"Mismatch in aggregate.{field}")

        self.assertTrue(go_rep["byFrame"]["truncated"])
        self.assertEqual(len(go_rep["byFrame"]["items"]), 30)
        self.assertEqual(go_rep["byFrame"]["groups"], 41)  # 40 frames + null bucket
        self.assertEqual(go_rep["byComponent"]["groups"], 41)
        # First-seen tie order: index 3 ("9:97") must appear BEFORE index 39 ("9:61"), NOT lexicographically!
        tie_ids = [it["id"] for it in go_rep["byFrame"]["items"][4:10]]
        self.assertEqual(tie_ids, ["9:97", "9:96", "9:95", "9:94", "9:93", "9:92"])

        # Decompressed JSONL must match full SHA-256 identically.
        self.assertEqual(
            hashlib.sha256(gzip.decompress(gz_go.read_bytes())).hexdigest(),
            hashlib.sha256(gzip.decompress(gz_py.read_bytes())).hexdigest(),
        )

    def test_atomic_cache_migration_fault_injection_sigkill_and_concurrency(self):
        """P1: Generation-based atomic index switching must keep caches readable immediately
        after ENOSPC/EIO/PermissionError/SIGKILL at any boundary without retrying migration,
        support concurrent readers and callers, preserve hard-linked bases, and clean leftovers."""
        import aggregate
        import concurrent.futures
        import errno
        import gzip
        import hashlib
        import os
        import shutil
        import signal
        import subprocess
        import sys
        import threading
        import time

        def make_doc(version, text2, extra_nodes=0):
            kids = [
                {
                    "id": str(i + 1),
                    "name": f"N{i + 1}",
                    "type": "TEXT",
                    "characters": text2 if i == 1 else f"val-{i + 1}",
                }
                for i in range(100 + extra_nodes)
            ]
            return {
                "version": version,
                "lastModified": "2026-01-01T00:00:00Z",
                "document": {
                    "id": "0:0",
                    "name": "Doc",
                    "type": "DOCUMENT",
                    "children": [
                        {
                            "id": "0:1",
                            "name": "Page 1",
                            "type": "CANVAS",
                            "children": [
                                {
                                    "id": "0:2",
                                    "name": "Frame 1",
                                    "type": "FRAME",
                                    "children": kids,
                                }
                            ],
                        }
                    ],
                },
            }

        def build_legacy_full(d, version, doc):
            d.mkdir(parents=True, exist_ok=True)
            raw = d / "file.json"
            raw.write_bytes(engine.encode(doc))
            with contextlib.closing(sqlite3.connect(d / "index.db")) as db:
                info = engine.index_file(raw, db, version)
            (d / "info.json").write_bytes(engine.encode(info))
            self.assertFalse(engine.has_current_idx(d))
            return info

        def build_legacy_delta(d, base_d, version, doc):
            d.mkdir(parents=True, exist_ok=True)
            raw = d / "file.json"
            raw.write_bytes(engine.encode(doc))
            os.link(base_d / "index.db", d / "index.db")
            with (
                contextlib.closing(sqlite3.connect(d / "index.db")) as base_db,
                contextlib.closing(sqlite3.connect(d / "delta.db")) as delta_db,
            ):
                info = engine.index_file(raw, delta_db, version, base_db)
            (d / "info.json").write_bytes(engine.encode(info))
            self.assertTrue((base_d / "index.db").samefile(d / "index.db"))
            self.assertFalse(engine.has_current_idx(d))
            return info

        def read_node_chars(d, nid="2"):
            with (
                contextlib.closing(engine.connect(d)) as db,
                (d / "file.json").open("rb") as raw,
            ):
                row = db.execute("SELECT * FROM nodes WHERE id=?", (nid,)).fetchone()
                self.assertIsNotNone(row)
                return engine.attributes(raw, row)["characters"]

        def read_all_ids_valid(d):
            with (
                contextlib.closing(engine.connect(d)) as db,
                (d / "file.json").open("rb") as raw,
            ):
                rows = db.execute("SELECT * FROM nodes ORDER BY pos").fetchall()
                for r in rows:
                    self.assertEqual(engine.attributes(raw, r)["id"], r["id"])
                return len(rows)

        doc_100 = make_doc("100", "A much longer initial characters payload for offset shift")
        doc_101 = make_doc("101", "B")  # sparse delta vs 100
        doc_102 = make_doc("102", "C-struct", extra_nodes=5)  # structural delta vs 100
        doc_103 = make_doc("103", "B")  # new v2 full base with DIFFERENT offsets from 100!

        # 1. Exact Codex atomic.py repro + ENOSPC at EVERY file replacement boundary
        #    for BOTH sparse delta (101) and structural delta (102).
        for mode_label, delta_ver, delta_doc, expected_chars, expected_nodes in [
            ("sparse", "101", doc_101, "B", 103),
            ("structural", "102", doc_102, "C-struct", 108),
        ]:
            for target_file, exc_obj in [
                ("index.gen", OSError(errno.ENOSPC, "ENOSPC")),
                ("index.db", OSError(errno.ENOSPC, "ENOSPC")),
                ("delta.db", OSError(errno.ENOSPC, "ENOSPC")),
                ("index.idx", OSError(errno.ENOSPC, "ENOSPC")),
                ("delta.idx", OSError(errno.ENOSPC, "ENOSPC")),
                ("info.json", OSError(errno.ENOSPC, "ENOSPC")),
                ("index.gen", OSError(errno.EIO, "EIO")),
                ("index.gen", PermissionError(errno.EACCES, "EACCES")),
            ]:
                case_dir = self.root / f"case_{mode_label}_{target_file}_{exc_obj.errno}"
                v100 = case_dir / "100"
                vd = case_dir / delta_ver
                v103 = case_dir / "103"
                v_sibling = case_dir / "104"  # shares legacy 100/index.db
                build_legacy_full(v100, "100", doc_100)
                build_legacy_delta(vd, v100, delta_ver, delta_doc)
                build_legacy_delta(v_sibling, v100, "104", make_doc("104", "SIBLING"))

                # Independent v2 full checkpoint with different offsets from 100.
                v103_iso = self.root / f"iso_{mode_label}_{target_file}_{exc_obj.errno}"
                v103_iso.mkdir()
                (v103_iso / "file.json").write_bytes(engine.encode(doc_103))
                info103 = engine.build_index(v103_iso, "103")
                self.assertEqual(info103["indexMode"], "full")
                v103_iso.rename(v103)

                # Reference diff SHA-256 before upgrade (auto-migrate off)
                ref_db = case_dir / "ref.db"
                with patch.dict(os.environ, {"FIGMA_AUTO_MIGRATE": "0"}):
                    engine.compare(v100, vd, ref_db)
                ref_sha = self._changes_sha256(ref_db)
                self.assertEqual(read_node_chars(vd), expected_chars)

                orig_replace = os.replace

                def failing_replace(src, dst, _orig=orig_replace, _tgt=vd / target_file, _exc=exc_obj):
                    if Path(dst) == _tgt:
                        raise _exc
                    return _orig(src, dst)

                with patch.object(os, "replace", failing_replace):
                    res = engine.upgrade_version_dir(vd, base_dir=v103)

                if target_file == "index.gen":
                    # Failure BEFORE atomic commit: legacy cache untouched & immediately readable!
                    self.assertFalse(res["upgraded"])
                    self.assertEqual(res["reason"], "os_error")
                    self.assertFalse(engine.has_current_idx(vd))
                else:
                    # Failure AFTER index.gen atomic commit (info.json or top-level mirror):
                    # index.gen already committed cleanly to immutable gen_dir!
                    self.assertTrue(res["upgraded"])
                    self.assertTrue(engine.has_current_idx(vd))

                # CRITICAL: First read immediately after failure MUST succeed WITHOUT retrying migration!
                self.assertEqual(read_node_chars(vd), expected_chars)
                self.assertEqual(read_all_ids_valid(vd), expected_nodes)
                # Sibling sharing legacy 100/index.db must stay intact.
                self.assertEqual(read_node_chars(v_sibling), "SIBLING")
                after_fail_db = case_dir / "after_fail.db"
                with patch.dict(os.environ, {"FIGMA_AUTO_MIGRATE": "0"}):
                    engine.compare(v100, vd, after_fail_db)
                self.assertEqual(self._changes_sha256(after_fail_db), ref_sha)

                # Retry without fault -> completes cleanly, links to v103, and matches SHA-256.
                retry = engine.upgrade_version_dir(vd, base_dir=v103)
                self.assertTrue(engine.has_current_idx(vd))
                if target_file == "index.gen":
                    self.assertTrue(retry["upgraded"])
                else:
                    self.assertTrue(retry.get("alreadyCurrent"))
                self.assertEqual(read_node_chars(vd), expected_chars)
                self.assertTrue((v103 / "index.db").samefile(vd / "index.db"))
                self.assertTrue((v103 / "index.idx").samefile(vd / "index.idx"))
                self.assertEqual(read_node_chars(v_sibling), "SIBLING")
                after_ok_db = case_dir / "after_ok.db"
                engine.compare(v100, vd, after_ok_db)
                self.assertEqual(self._changes_sha256(after_ok_db), ref_sha)

                # No leftover temp files or multiple stale .idxgen.* dirs.
                gen_dirs = [e for e in vd.iterdir() if e.name.startswith(engine._GEN_DIR_PREFIX)]
                self.assertEqual(len(gen_dirs), 1)
                self.assertFalse(
                    any(
                        e.name.startswith(
                            (
                                engine._UPGRADE_TMP_PREFIX,
                                engine._GEN_PTR_TMP_PREFIX,
                                engine._MIRROR_TMP_PREFIX,
                                engine._INFO_TMP_PREFIX,
                            )
                        )
                        for e in vd.iterdir()
                    )
                )

        # 2. Staging write failure (_write_file_durable ENOSPC) leaves legacy intact and cleans gen_dir.
        stage_fail_dir = self.root / "case_stage_write_fail"
        sf100 = stage_fail_dir / "100"
        sf101 = stage_fail_dir / "101"
        build_legacy_full(sf100, "100", doc_100)
        build_legacy_delta(sf101, sf100, "101", doc_101)
        with patch.object(
            engine, "_write_file_durable", side_effect=OSError(errno.ENOSPC, "ENOSPC")
        ):
            r_sf = engine.upgrade_version_dir(sf101)
        self.assertFalse(r_sf["upgraded"])
        self.assertEqual(r_sf["reason"], "os_error")
        self.assertEqual(read_node_chars(sf101), "B")
        self.assertEqual(
            [e for e in sf101.iterdir() if e.name.startswith(engine._GEN_DIR_PREFIX)],
            [],
        )

        # 3. Real subprocess SIGKILL mid-migration (both BEFORE and AFTER index.gen flip) + restart cleanup.
        snap_dir = Path(__file__).resolve().parent
        for kill_stage in ("before_commit", "after_commit"):
            sk_dir = self.root / f"sigkill_{kill_stage}"
            sk100 = sk_dir / "100"
            sk101 = sk_dir / "101"
            sk103_iso = self.root / f"sigkill_iso_{kill_stage}"
            build_legacy_full(sk100, "100", doc_100)
            build_legacy_delta(sk101, sk100, "101", doc_101)
            sk103_iso.mkdir()
            (sk103_iso / "file.json").write_bytes(engine.encode(doc_103))
            engine.build_index(sk103_iso, "103")
            sk103 = sk_dir / "103"
            sk103_iso.rename(sk103)

            ref_sk_db = sk_dir / "ref.db"
            with patch.dict(os.environ, {"FIGMA_AUTO_MIGRATE": "0"}):
                engine.compare(sk100, sk101, ref_sk_db)
            ref_sk_sha = self._changes_sha256(ref_sk_db)

            ready_flag = sk_dir / "ready.flag"
            child_code = f"""
import os, sys, time
from pathlib import Path
sys.path.insert(0, {json.dumps(str(snap_dir))})
import engine
orig_replace = os.replace
target_ptr = Path({json.dumps(str(sk101 / "index.gen"))})
target_mirror = Path({json.dumps(str(sk101 / "index.db"))})
flag = Path({json.dumps(str(ready_flag))})
stage = {json.dumps(kill_stage)}
def hooked(src, dst):
    if stage == "before_commit" and Path(dst) == target_ptr:
        flag.write_text("ready")
        time.sleep(30)
    res = orig_replace(src, dst)
    if stage == "after_commit" and Path(dst) == target_ptr:
        flag.write_text("ready")
        time.sleep(30)
    return res
os.replace = hooked
engine.upgrade_version_dir(Path({json.dumps(str(sk101))}), base_dir=Path({json.dumps(str(sk103))}))
"""
            proc = subprocess.Popen(
                [sys.executable, "-c", child_code],
                env=os.environ.copy(),
            )
            deadline = time.monotonic() + 10
            while not ready_flag.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(ready_flag.exists(), f"child did not reach {kill_stage}")
            os.kill(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)

            # Immediately after SIGKILL (before cleanup or retry), cache MUST read cleanly!
            self.assertEqual(read_node_chars(sk101), "B")
            self.assertEqual(read_all_ids_valid(sk101), 103)
            after_kill_db = sk_dir / "after_kill.db"
            with patch.dict(os.environ, {"FIGMA_AUTO_MIGRATE": "0"}):
                engine.compare(sk100, sk101, after_kill_db)
            self.assertEqual(self._changes_sha256(after_kill_db), ref_sk_sha)

            # Worker restart cleanup removes leftover temps/stale generations and finishes mirroring.
            engine.cleanup_upgrade_temps(sk101)
            self.assertFalse(
                any(
                    e.name.startswith(
                        (
                            engine._GEN_PTR_TMP_PREFIX,
                            engine._MIRROR_TMP_PREFIX,
                            engine._INFO_TMP_PREFIX,
                        )
                    )
                    for e in sk101.iterdir()
                )
            )
            if kill_stage == "before_commit":
                self.assertFalse(engine.has_current_idx(sk101))
                self.assertEqual(
                    [e for e in sk101.iterdir() if e.name.startswith(engine._GEN_DIR_PREFIX)],
                    [],
                )
                self.assertTrue(engine.upgrade_version_dir(sk101, base_dir=sk103)["upgraded"])
            else:
                self.assertTrue(engine.has_current_idx(sk101))
                self.assertTrue((sk103 / "index.db").samefile(sk101 / "index.db"))
            self.assertEqual(read_node_chars(sk101), "B")

        # 4. Concurrent readers (node reads, pagination, summary, export) + concurrent upgraders.
        conc_root = self.root / "conc_cache"
        token = "tok-atomic-conc"
        ns = conc_root / engine.digest(
            engine.encode([engine.digest(token.encode()), "fkAtomic", False])
        )
        c100 = ns / "100"
        c101 = ns / "101"
        build_legacy_full(c100, "100", doc_100)
        build_legacy_delta(c101, c100, "101", doc_101)
        job, snapshots = fixture_pair(ns, "fkAtomic", ("100", "101"))
        job_db = ns / (job + ".db")
        with patch.dict(os.environ, {"FIGMA_AUTO_MIGRATE": "0"}):
            cmp_meta = engine.compare(c100, c101, job_db)
        ref_conc_sha = self._changes_sha256(job_db)
        total_changes = cmp_meta["added"] + cmp_meta["modified"] + cmp_meta["removed"]
        job_gz = ns / (job + ".gz")
        with patch.dict(os.environ, {"FIGMA_AUTO_MIGRATE": "0"}):
            agg_ref = aggregate.report([c100, c101], job_db, job_gz, total_changes)
        ref_jsonl_sha = hashlib.sha256(gzip.decompress(job_gz.read_bytes())).hexdigest()
        cmp_meta.update(state="ready", jobId=job, aggregate=agg_ref, snapshots=snapshots)
        (ns / (job + ".json")).write_bytes(engine.encode(cmp_meta))

        stop_readers = threading.Event()
        reader_errors = []

        def reader_worker(idx):
            try:
                while not stop_readers.is_set():
                    if read_node_chars(c101) != "B":
                        raise AssertionError("corrupt node chars during concurrent upgrade")
                    with service.lock:
                        rn = service.dispatch(
                            "figma_read_nodes",
                            {"fileKey": "fkAtomic", "version": "101", "nodeIds": ["2"]},
                            token,
                        )
                        if rn["nodes"]["2"]["characters"] != "B":
                            raise AssertionError("bad figma_read_nodes")
                        pg = service.dispatch(
                            "figma_compare_result",
                            {
                                "fileKey": "fkAtomic",
                                "fromVersion": "100",
                                "toVersion": "101",
                                "view": "page",
                                "offset": 0,
                                "limit": 10,
                            },
                            token,
                        )
                        if pg["state"] != "ready" or pg["total"] != total_changes:
                            raise AssertionError("bad page read")
                        sm = service.dispatch(
                            "figma_compare_result",
                            {
                                "fileKey": "fkAtomic",
                                "fromVersion": "100",
                                "toVersion": "101",
                                "view": "summary",
                            },
                            token,
                        )
                        if sm["summary"]["rows"] != total_changes:
                            raise AssertionError("bad summary read")
                        ex = service.dispatch(
                            "figma_compare_result",
                            {
                                "fileKey": "fkAtomic",
                                "fromVersion": "100",
                                "toVersion": "101",
                                "view": "export",
                            },
                            token,
                        )
                        if ex["rows"] != total_changes:
                            raise AssertionError("bad export ticket")
                        # Release each test ticket so loop speed cannot exhaust the shared pool.
                        _, exported_path = service.tickets.pop(ex["ticket"])
                        if exported_path != job_gz:
                            raise AssertionError("wrong export target")
            except Exception as exc:  # noqa: BLE001
                reader_errors.append(f"reader-{idx}: {exc!r}")

        with (patch.object(service, "ROOT", conc_root),
              patch.object(service, "_upstream", fixture_head)):
            readers = [threading.Thread(target=reader_worker, args=(i,)) for i in range(4)]
            for t in readers:
                t.start()
            try:
                # First upgrade 100 concurrently from 4 threads, then 101 concurrently from 6 threads.
                with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                    res100 = list(pool.map(lambda _: engine.upgrade_version_dir(c100), range(4)))
                    self.assertEqual(sum(1 for r in res100 if r.get("upgraded")), 1)
                    self.assertEqual(sum(1 for r in res100 if r.get("alreadyCurrent")), 3)

                    res101 = list(pool.map(lambda _: engine.upgrade_version_dir(c101), range(6)))
                    self.assertEqual(sum(1 for r in res101 if r.get("upgraded")), 1)
                    self.assertEqual(sum(1 for r in res101 if r.get("alreadyCurrent")), 5)
                time.sleep(0.05)
            finally:
                stop_readers.set()
                for t in readers:
                    t.join(timeout=5)
        self.assertEqual(reader_errors, [])
        self.assertTrue((c100 / "index.db").samefile(c101 / "index.db"))
        self.assertTrue((c100 / "index.idx").samefile(c101 / "index.idx"))

        # Post-migration Go diff + Go aggregate must match pre-migration SHA-256 identically.
        post_db = self.root / "post_conc.db"
        post_gz = self.root / "post_conc.gz"
        engine.compare(c100, c101, post_db)
        self.assertEqual(self._changes_sha256(post_db), ref_conc_sha)
        post_agg = aggregate.report([c100, c101], post_db, post_gz, total_changes)
        for k in ("rows", "byChange", "byNodeType", "byFrame", "byComponent"):
            self.assertEqual(post_agg[k], agg_ref[k])
        self.assertEqual(
            hashlib.sha256(gzip.decompress(post_gz.read_bytes())).hexdigest(),
            ref_jsonl_sha,
        )

    def test_partial_mirror_cleanup_transient_errors_and_concurrency(self):
        """Regression for P1: transient EIO/EACCES/EMFILE during cleanup or read must never
        delete a valid generation or expose partially mirrored mixed top-level files."""
        import concurrent.futures
        import errno
        import os
        import shutil
        import subprocess
        import sys
        import textwrap
        import threading

        def make_100_text_doc(v2_text):
            return {
                "id": "0:0",
                "name": "doc",
                "type": "DOCUMENT",
                "children": [
                    {
                        "id": str(i),
                        "type": "TEXT",
                        "name": str(i),
                        "characters": v2_text if i == 2 else str(i),
                    }
                    for i in range(100)
                ],
            }

        def read_node_chars(vdir, nid):
            with (
                contextlib.closing(engine.connect(vdir)) as db,
                (vdir / "file.json").open("rb") as raw,
            ):
                row = db.execute("SELECT * FROM nodes WHERE id=?", (nid,)).fetchone()
                return engine.attributes(raw, row)["characters"]

        def build_legacy_pair(parent):
            parent.mkdir(parents=True, exist_ok=True)
            v100 = parent / "100"
            v101 = parent / "101"
            v100.mkdir()
            v101.mkdir()
            (v100 / "file.json").write_bytes(
                engine.encode({"document": make_100_text_doc("A longer value"), "version": "100"})
            )
            (v101 / "file.json").write_bytes(
                engine.encode({"document": make_100_text_doc("B"), "version": "101"})
            )
            with contextlib.closing(sqlite3.connect(v100 / "index.db")) as db:
                info100 = engine.index_file(v100 / "file.json", db, "100")
            (v100 / "info.json").write_bytes(engine.encode(info100))
            os.link(v100 / "index.db", v101 / "index.db")
            with (
                contextlib.closing(sqlite3.connect(v100 / "index.db")) as base_db,
                contextlib.closing(sqlite3.connect(v101 / "delta.db")) as dlt_db,
            ):
                info101 = engine.index_file(v101 / "file.json", dlt_db, "101", base_db)
            (v101 / "info.json").write_bytes(engine.encode(info101))
            self.assertTrue((v100 / "index.db").samefile(v101 / "index.db"))
            return v100, v101

        def build_v2_base_103(parent):
            sep = parent / "sep" / "103"
            sep.mkdir(parents=True, exist_ok=True)
            (sep / "file.json").write_bytes(
                engine.encode({"document": make_100_text_doc("B"), "version": "103"})
            )
            info = engine.build_index(sep, "103")
            (sep / "info.json").write_bytes(engine.encode(info))
            dst = parent / "103"
            sep.rename(dst)
            return dst

        helper = self.root / "partial_kill_helper.py"
        helper.write_text(
            textwrap.dedent(
                f"""
                import errno, os, sys
                from pathlib import Path
                from unittest.mock import patch
                sys.path.insert(0, {str(Path(__file__).resolve().parent)!r})
                import engine

                b = Path(sys.argv[1])
                mode = sys.argv[2]
                orig = os.replace

                def hook(src, dst):
                    if mode == "partial" and dst == b / "index.db":
                        orig(src, dst)
                        os.kill(os.getpid(), 9)
                    if mode == "mixed" and dst == b / "index.db":
                        raise OSError(errno.ENOSPC, "ENOSPC")
                    orig(src, dst)
                    if mode == "mixed" and dst == b / "delta.db":
                        os.kill(os.getpid(), 9)

                with patch.object(os, "replace", hook):
                    engine.upgrade_version_dir(b)
                """
            )
        )

        # 1. Partial mirror SIGKILL (both orders) + transient EIO / EMFILE on index.gen and gen_dir validation.
        for kill_mode, check_nid, check_val in (
            ("partial", "3", "3"),
            ("mixed", "2", "B"),
        ):
            for err_no, target in (
                (errno.EIO, "ptr"),
                (errno.EMFILE, "ptr"),
                (errno.EIO, "gen_idx"),
            ):
                case_dir = self.root / f"pm_{kill_mode}_{err_no}_{target}"
                _, leg101 = build_legacy_pair(case_dir / "leg")
                work = case_dir / "work"
                work.mkdir()
                b = work / "101"
                shutil.copytree(leg101, b, copy_function=os.link)
                a = build_v2_base_103(work)

                proc = subprocess.run(
                    [sys.executable, str(helper), str(b), kill_mode],
                    env=os.environ.copy(),
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(proc.returncode, -9)
                ptr = b / engine.INDEX_GEN_FILE
                self.assertTrue(ptr.is_file())
                self.assertTrue((b / engine._MIRROR_STATE_FILE).is_file())

                # First read & compare immediately after SIGKILL (auto-migrate off).
                with patch.dict(os.environ, {"FIGMA_AUTO_MIGRATE": "0"}):
                    self.assertEqual(read_node_chars(b, check_nid), check_val)
                    c = engine.compare(a, b, work / "c1.db")
                    self.assertEqual((c["modified"], c["added"], c["removed"]), (0, 0, 0))

                if target == "ptr":
                    orig_read = Path.read_bytes

                    def fail_ptr(self_p):
                        if self_p == ptr:
                            raise OSError(err_no, "simulated ptr err")
                        return orig_read(self_p)

                    patcher = patch.object(Path, "read_bytes", fail_ptr)
                else:
                    orig_magic = engine._read_magic_strict

                    def fail_gen(p, size=8):
                        if p.name == "index.idx" and p.parent.name.startswith(engine._GEN_DIR_PREFIX):
                            return None, OSError(err_no, "simulated gen err")
                        return orig_magic(p, size)

                    patcher = patch.object(engine, "_read_magic_strict", fail_gen)

                with patcher:
                    # Cleanup must preserve index.gen and active .idxgen.* on transient error.
                    self.assertEqual(engine.cleanup_upgrade_temps(b), 0)
                    # Readers must fail explicitly with OSError rather than silently reading mixed top-level.
                    with self.assertRaises(OSError):
                        engine.connect(b)
                    with self.assertRaises(OSError):
                        engine.active_index_dir(b)
                    self.assertFalse(engine.needs_upgrade(b))

                # Once transient error clears: pointer & generation are still intact, immediate read works with NO retry.
                self.assertTrue(ptr.is_file())
                self.assertEqual(len(list(b.glob(".idxgen.*"))), 1)
                with patch.dict(os.environ, {"FIGMA_AUTO_MIGRATE": "0"}):
                    self.assertEqual(read_node_chars(b, check_nid), check_val)
                    c2 = engine.compare(a, b, work / "c2.db")
                    self.assertEqual((c2["modified"], c2["added"], c2["removed"]), (0, 0, 0))

                # Subsequent cleanup / alreadyCurrent completes mirroring and removes .mirror.active.
                retry = engine.upgrade_version_dir(b)
                self.assertEqual(retry, {"upgraded": False, "alreadyCurrent": True})
                self.assertFalse((b / engine._MIRROR_STATE_FILE).exists())
                self.assertTrue((b / "index.db").samefile(a / "index.db"))
                self.assertTrue((b / "index.idx").samefile(a / "index.idx"))

        # 2. Real Linux chmod 000 EACCES test (non-root): both Python and Go must refuse mixed fallback.
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            perm_dir = self.root / "pm_real_eacces"
            _, leg101 = build_legacy_pair(perm_dir / "leg")
            work = perm_dir / "work"
            work.mkdir()
            b = work / "101"
            shutil.copytree(leg101, b, copy_function=os.link)
            a = build_v2_base_103(work)
            proc = subprocess.run(
                [sys.executable, str(helper), str(b), "partial"],
                env=os.environ.copy(),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, -9)
            ptr = b / engine.INDEX_GEN_FILE
            ptr.chmod(0)
            try:
                self.assertEqual(engine.cleanup_upgrade_temps(b), 0)
                self.assertTrue(ptr.exists())
                with self.assertRaises(PermissionError):
                    engine.connect(b)
                # Direct Go figscan diff call must also reject unreadable index.gen (never mix top-level).
                ok, _, _, err = engine._figscan_call(
                    "diff", {"a": str(a), "b": str(b), "out": str(work / "go_err.db"), "ids": []}
                )
                self.assertFalse(ok, f"Go diff unexpectedly succeeded under chmod 000: {err}")
            finally:
                ptr.chmod(0o600)
            with patch.dict(os.environ, {"FIGMA_AUTO_MIGRATE": "0"}):
                self.assertEqual(read_node_chars(b, "3"), "3")
                c3 = engine.compare(a, b, work / "c3.db")
                self.assertEqual((c3["modified"], c3["added"], c3["removed"]), (0, 0, 0))
            self.assertEqual(engine.upgrade_version_dir(b), {"upgraded": False, "alreadyCurrent": True})
            self.assertFalse((b / engine._MIRROR_STATE_FILE).exists())

        # 3. Corrupt index.gen with .mirror.active must NOT prune valid .idxgen.* or serve mixed top-level;
        #    corrupt index.gen with clean untouched legacy top-level IS safely discarded.
        corrupt_mixed = self.root / "pm_corrupt_mixed"
        _, leg101 = build_legacy_pair(corrupt_mixed / "leg")
        work = corrupt_mixed / "work"
        work.mkdir()
        b = work / "101"
        shutil.copytree(leg101, b, copy_function=os.link)
        a = build_v2_base_103(work)
        proc = subprocess.run(
            [sys.executable, str(helper), str(b), "partial"],
            env=os.environ.copy(),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, -9)
        (b / engine.INDEX_GEN_FILE).write_bytes(b"{corrupt")
        self.assertEqual(engine.cleanup_upgrade_temps(b), 0)
        self.assertEqual(len(list(b.glob(".idxgen.*"))), 1)
        with self.assertRaises(OSError):
            engine.connect(b)

        corrupt_clean = self.root / "pm_corrupt_clean"
        _, clean101 = build_legacy_pair(corrupt_clean)
        (clean101 / engine.INDEX_GEN_FILE).write_bytes(b"{corrupt")
        stale_dead = clean101 / f"{engine._GEN_DIR_PREFIX}1.99999999.1"
        stale_dead.mkdir()
        # Live foreign PID directory (PID 1 is always alive on Linux or parent PID) must NOT be pruned.
        live_foreign_pid = os.getppid()
        live_gen = clean101 / f"{engine._GEN_DIR_PREFIX}2.{live_foreign_pid}.1"
        live_gen.mkdir()
        removed = engine.cleanup_upgrade_temps(clean101)
        self.assertGreaterEqual(removed, 1)
        self.assertFalse((clean101 / engine.INDEX_GEN_FILE).exists())
        self.assertFalse(stale_dead.exists())
        if live_foreign_pid != os.getpid():
            self.assertTrue(live_gen.exists())
            shutil.rmtree(live_gen)
        self.assertEqual(read_node_chars(clean101, "2"), "B")

        # 4. Concurrent cleanup_upgrade_temps vs upgrade_version_dir must never race or delete in-flight staging.
        race_dir = self.root / "pm_cleanup_race"
        v100, v101 = build_legacy_pair(race_dir)
        stop_clean = threading.Event()
        clean_errors = []

        def cleaner():
            try:
                while not stop_clean.is_set():
                    engine.cleanup_upgrade_temps(v100)
                    engine.cleanup_upgrade_temps(v101)
            except Exception as exc:  # noqa: BLE001
                clean_errors.append(repr(exc))

        t = threading.Thread(target=cleaner)
        t.start()
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                r0 = list(pool.map(lambda _: engine.upgrade_version_dir(v100), range(4)))
                r1 = list(pool.map(lambda _: engine.upgrade_version_dir(v101), range(4)))
            self.assertEqual(sum(1 for r in r0 if r.get("upgraded")), 1)
            self.assertEqual(sum(1 for r in r1 if r.get("upgraded")), 1)
        finally:
            stop_clean.set()
            t.join(timeout=5)
        self.assertEqual(clean_errors, [])
        self.assertEqual(read_node_chars(v101, "2"), "B")
        self.assertEqual(read_node_chars(v101, "3"), "3")

    def test_metadata_atomic_commit_and_crash_recovery_all_modes(self):
        """Regression for P2: index.gen commit followed by SIGKILL/ENOSPC/EIO before top-level
        info.json update must keep metadata consistent across full, sparse, and structural modes
        while preserving business fields and directory mtime."""
        import errno
        import os
        import shutil
        import subprocess
        import sys
        import textwrap
        import time

        def make_doc(edit_text=None, extra_child=False):
            children = [
                {
                    "id": str(i),
                    "type": "TEXT",
                    "name": str(i),
                    "characters": edit_text if (edit_text is not None and i == 2) else str(i),
                }
                for i in range(100)
            ]
            if extra_child:
                children.append({"id": "999", "type": "TEXT", "name": "added", "characters": "new"})
            return {"id": "0:0", "name": "doc", "type": "DOCUMENT", "children": children}

        kill_after_commit = self.root / "meta_kill_helper.py"
        kill_after_commit.write_text(
            textwrap.dedent(
                f"""
                import os, sys
                from pathlib import Path
                from unittest.mock import patch
                sys.path.insert(0, {str(Path(__file__).resolve().parent)!r})
                import engine

                target = Path(sys.argv[1])
                orig = os.replace

                def hook(src, dst):
                    orig(src, dst)
                    if dst == target / engine.INDEX_GEN_FILE:
                        os.kill(os.getpid(), 9)

                with patch.object(os, "replace", hook):
                    engine.upgrade_version_dir(target)
                """
            )
        )

        # Build a legacy full (100), legacy sparse delta (101), and legacy structural delta (102).
        src_root = self.root / "meta_src"
        src_root.mkdir()
        d100 = src_root / "100"
        d101 = src_root / "101"
        d102 = src_root / "102"
        for d in (d100, d101, d102):
            d.mkdir()
        (d100 / "file.json").write_bytes(
            engine.encode({"document": make_doc("A longer value"), "version": "100"})
        )
        (d101 / "file.json").write_bytes(
            engine.encode({"document": make_doc("B"), "version": "101"})
        )
        (d102 / "file.json").write_bytes(
            engine.encode({"document": make_doc("B", extra_child=True), "version": "102"})
        )
        biz_meta = {
            "downloadMs": 42,
            "indexMs": 17,
            "sha256": "a" * 64,
            "bytes": 12345,
            "geometry": False,
            "customTag": "keep-me",
        }
        with contextlib.closing(sqlite3.connect(d100 / "index.db")) as db:
            i100 = dict(biz_meta, **engine.index_file(d100 / "file.json", db, "100"))
        (d100 / "info.json").write_bytes(engine.encode(i100))

        for ver, ddir in (("101", d101), ("102", d102)):
            os.link(d100 / "index.db", ddir / "index.db")
            with (
                contextlib.closing(sqlite3.connect(d100 / "index.db")) as base_db,
                contextlib.closing(sqlite3.connect(ddir / "delta.db")) as dlt_db,
            ):
                info = dict(biz_meta, **engine.index_file(ddir / "file.json", dlt_db, ver, base_db))
            (ddir / "info.json").write_bytes(engine.encode(info))

        # Case A (full): isolated legacy sparse delta 101 with NO v2 base -> upgrades to full, SIGKILL right after index.gen!
        # Case B (sparse): legacy sparse delta 101 with v2 full base 100 -> upgrades to sparse, SIGKILL right after index.gen!
        # Case C (structural): legacy structural delta 102 with v2 full base 100 -> upgrades to structural, SIGKILL right after index.gen!
        for mode_name, src_dir, with_base, expected_mode, expected_nodes, expect_delta in (
            ("full", d101, False, "full", 101, False),
            ("sparse", d101, True, "sparse", 101, True),
            ("structural", d102, True, "structural", 102, True),
        ):
            w = self.root / f"meta_case_{mode_name}"
            w.mkdir()
            if with_base:
                base_v2 = w / "100"
                shutil.copytree(d100, base_v2, copy_function=os.link)
                up0 = engine.upgrade_version_dir(base_v2)
                self.assertTrue(up0.get("upgraded"))
            target = w / src_dir.name
            shutil.copytree(src_dir, target, copy_function=os.link)
            # Pin an older mtime so we can verify recovery does NOT distort TTL/mtime.
            old_ts = int((time.time() - 86400) * 1e9)
            os.utime(target, ns=(old_ts, old_ts))

            proc = subprocess.run(
                [sys.executable, str(kill_after_commit), str(target)],
                env=os.environ.copy(),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, -9)
            self.assertTrue((target / engine.INDEX_GEN_FILE).is_file())
            self.assertEqual((engine.active_index_dir(target) / "delta.db").exists(), expect_delta)

            # Immediately after SIGKILL (before cleanup), read_version_info is ALREADY consistent!
            live_info = engine.read_version_info(target)
            self.assertEqual(live_info["indexMode"], expected_mode)
            self.assertEqual(live_info["indexFormat"], engine.INDEX_FORMAT_VERSION)
            self.assertEqual(live_info["nodes"], expected_nodes)
            for k, v in biz_meta.items():
                self.assertEqual(live_info[k], v)

            # Simulate ENOSPC / EIO / EACCES while syncing top-level info.json -> must not crash or corrupt.
            orig_replace = os.replace
            for err_no in (errno.ENOSPC, errno.EIO, errno.EACCES):
                def fail_info(s, d, e=err_no):
                    if Path(d) == target / "info.json":
                        raise OSError(e, "simulated info.json error")
                    return orig_replace(s, d)

                with patch.object(os, "replace", fail_info):
                    engine.cleanup_upgrade_temps(target)
                # Generation metadata stays intact even when top-level info.json update fails.
                self.assertEqual(engine.read_version_info(target)["indexMode"], expected_mode)

            # Pin old mtime again before clean recovery and verify cleanup repairs top-level info.json
            # WITHOUT changing directory mtime!
            os.utime(target, ns=(old_ts, old_ts))
            engine.cleanup_upgrade_temps(target)
            self.assertEqual(target.stat().st_mtime_ns, old_ts)

            top_info = json.loads((target / "info.json").read_bytes().decode())
            self.assertEqual(top_info["indexMode"], expected_mode)
            self.assertEqual(top_info["indexFormat"], engine.INDEX_FORMAT_VERSION)
            self.assertEqual(top_info["nodes"], expected_nodes)
            self.assertEqual(len(top_info["pages"]), expected_nodes - 1)
            for k, v in biz_meta.items():
                self.assertEqual(top_info[k], v)

            # alreadyCurrent path also succeeds cleanly and preserves mtime.
            retry = engine.upgrade_version_dir(target)
            self.assertEqual(retry, {"upgraded": False, "alreadyCurrent": True})
            self.assertEqual(target.stat().st_mtime_ns, old_ts)

            # Also verify fallback metadata reconstruction when gen_dir/info.json is absent
            # (e.g. a generation committed by an earlier build) and top-level info.json is stale!
            gen_dir = engine.active_index_dir(target)
            (gen_dir / "info.json").unlink(missing_ok=True)
            stale_mode = "sparse" if expected_mode == "full" else "full"
            stale = dict(top_info, indexMode=stale_mode, indexFormat=1, nodes=1)
            (target / "info.json").write_bytes(engine.encode(stale))
            os.utime(target, ns=(old_ts, old_ts))
            engine.cleanup_upgrade_temps(target)
            self.assertEqual(target.stat().st_mtime_ns, old_ts)
            repaired = json.loads((target / "info.json").read_bytes().decode())
            self.assertEqual(repaired["indexMode"], expected_mode)
            self.assertEqual(repaired["indexFormat"], engine.INDEX_FORMAT_VERSION)
            self.assertEqual(repaired["nodes"], expected_nodes)
            for k, v in biz_meta.items():
                self.assertEqual(repaired[k], v)

    def test_cross_process_cleanup_publish_race_and_crash_lock_recovery(self):
        """Regression for Codex P1 cross-process race: cleanup A paused after reading
        missing index.gen (before Path.iterdir/os.listdir) vs subprocess B publishing
        index.gen + mirroring index.db + SIGKILL + reap, plus crash lock release,
        same-thread re-entrancy, .mirror.active ENOSPC abort, and Go delta mismatch check."""
        import errno
        import os
        import subprocess
        import sys
        import threading
        import time

        def make_legacy_and_v2_pair(root):
            def doc_with(val2):
                children = [
                    {
                        "id": str(i),
                        "name": f"T{i}",
                        "type": "TEXT",
                        "characters": val2 if i == 2 else str(i),
                    }
                    for i in range(1, 101)
                ]
                return {
                    "version": "100",
                    "lastModified": "2026-01-01T00:00:00Z",
                    "document": {
                        "id": "0:0",
                        "name": "Doc",
                        "type": "DOCUMENT",
                        "children": children,
                    },
                }

            v100 = root / "100"
            v101 = root / "101"
            v103 = root / "103"
            for d in (v100, v101, v103):
                d.mkdir(parents=True, exist_ok=True)
            d100 = doc_with("A longer value")
            d101 = doc_with("B")
            d101["version"] = "101"
            d103 = doc_with("B")
            d103["version"] = "103"
            (v100 / "file.json").write_bytes(engine.encode(d100))
            (v101 / "file.json").write_bytes(engine.encode(d101))
            (v103 / "file.json").write_bytes(engine.encode(d103))

            # Build independent v2 full base v103 FIRST (same content as v101, shifted offsets vs v100).
            info3 = engine.build_index(v103, "103")
            (v103 / "info.json").write_bytes(engine.encode(info3))
            self.assertFalse(engine.is_delta_dir(v103))

            # Build legacy v100 and legacy sparse delta v101 sharing index.db inode.
            with contextlib.closing(sqlite3.connect(v100 / "index.db")) as db0:
                info0 = engine.index_file(v100 / "file.json", db0, "100")
            (v100 / "info.json").write_bytes(engine.encode(info0))
            os.link(v100 / "index.db", v101 / "index.db")
            with (
                contextlib.closing(sqlite3.connect(v101 / "index.db")) as base_db,
                contextlib.closing(sqlite3.connect(v101 / "delta.db")) as dlt_db,
            ):
                info1 = engine.index_file(v101 / "file.json", dlt_db, "101", base_db)
            (v101 / "info.json").write_bytes(engine.encode(info1))

            self.assertTrue(os.path.samefile(v100 / "index.db", v101 / "index.db"))
            self.assertTrue(engine.needs_upgrade(v101))
            return v100, v101, v103

        def verify_first_read_and_compare(v103, v101, out_db):
            with patch.dict(os.environ, {"FIGMA_AUTO_MIGRATE": "0"}):
                with (
                    contextlib.closing(engine.connect(v101)) as db,
                    (v101 / "file.json").open("rb") as raw,
                ):
                    row = db.execute("SELECT * FROM nodes WHERE id='3'").fetchone()
                    self.assertIsNotNone(row)
                    val = engine.attributes(raw, row)["characters"]
                    self.assertEqual(val, "3")
                out_db.unlink(missing_ok=True)
                cmp = engine.compare(v103, v101, out_db)
                self.assertEqual(
                    (cmp["added"], cmp["removed"], cmp["modified"]), (0, 0, 0)
                )

        def spawn_publish_then_kill(v101, v103):
            script = f"""
import os, signal, sys
from pathlib import Path
sys.path.insert(0, {json.dumps(str(Path(__file__).resolve().parent))})
import engine
target = Path({json.dumps(str(v101))})
base = Path({json.dumps(str(v103))})
orig_replace = os.replace
def kill_mid_mirror(src, dst):
    res = orig_replace(src, dst)
    if Path(dst) == target / "index.db":
        os.kill(os.getpid(), signal.SIGKILL)
    return res
os.replace = kill_mid_mirror
engine.upgrade_version_dir(target, base_dir=base)
"""
            return subprocess.Popen(
                [sys.executable, "-c", script],
                env=os.environ.copy(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )

        # Case 1: Primary cross-process flock mutual exclusion.
        # Process A enters cleanup_upgrade_temps, reads missing index.gen, pauses right inside
        # Path.iterdir() (with os.listdir audit observation). Subprocess B attempts upgrade_version_dir
        # and MUST block on .upgrade.lock until A exits; then B publishes index.gen, mirrors index.db,
        # gets SIGKILLed and reaped. First read + compare + subsequent cleanup must all succeed!
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, v101, v103 = make_legacy_and_v2_pair(root)
            in_iterdir = threading.Event()
            resume_a = threading.Event()
            listdir_seen = []
            orig_iterdir = Path.iterdir

            def paused_iterdir(self_p):
                if self_p == v101:
                    in_iterdir.set()
                    self.assertTrue(resume_a.wait(timeout=15))
                return orig_iterdir(self_p)

            def audit_hook(event, args):
                if event == "os.listdir" and args and os.fspath(args[0]) == os.fspath(v101):
                    listdir_seen.append(True)

            sys.addaudithook(audit_hook)
            a_result = []

            def run_a():
                with patch.object(Path, "iterdir", paused_iterdir):
                    a_result.append(engine.cleanup_upgrade_temps(v101))

            th = threading.Thread(target=run_a)
            th.start()
            self.assertTrue(in_iterdir.wait(timeout=10))

            # Spawn independent subprocess B while A holds .upgrade.lock paused before iterdir.
            proc_b = spawn_publish_then_kill(v101, v103)
            time.sleep(0.35)
            # B must still be alive waiting on flock and must NOT have committed index.gen yet.
            self.assertIsNone(proc_b.poll())
            self.assertFalse((v101 / engine.INDEX_GEN_FILE).exists())

            resume_a.set()
            th.join(timeout=10)
            self.assertEqual(a_result, [0])
            self.assertTrue(listdir_seen)

            # Now B acquires flock, commits index.gen, replaces top-level index.db, and SIGKILLs itself.
            proc_b.communicate(timeout=20)
            self.assertEqual(proc_b.returncode, -9)
            self.assertTrue((v101 / engine.INDEX_GEN_FILE).is_file())
            self.assertTrue((v101 / engine._MIRROR_STATE_FILE).is_file())
            self.assertEqual(len(list(v101.glob(".idxgen.*"))), 1)

            # First read & compare immediately after SIGKILL (no retry, no auto-migrate) must succeed!
            verify_first_read_and_compare(v103, v101, root / "cmp1.db")

            # Kernel released B's flock on SIGKILL -> next cleanup acquires lock immediately,
            # completes mirroring, clears .mirror.active, keeps the valid generation.
            engine.cleanup_upgrade_temps(v101)
            self.assertFalse((v101 / engine._MIRROR_STATE_FILE).exists())
            self.assertEqual(len(list(v101.glob(".idxgen.*"))), 1)
            self.assertEqual(len(list(v101.glob(".*tmp*"))), 0)
            verify_first_read_and_compare(v103, v101, root / "cmp2.db")

        # Case 2: Defense-in-depth pre-delete re-check even if another writer bypassed flock.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, v101, v103 = make_legacy_and_v2_pair(root)
            orig_iterdir = Path.iterdir
            spawned = {"done": False}

            class _NoopLock:
                def acquire(self, blocking=True):
                    return True

                def release(self):
                    pass

            def race_iterdir(self_p):
                if self_p == v101 and not spawned["done"]:
                    spawned["done"] = True
                    # While cleanup A already saw index.gen=missing, subprocess B publishes,
                    # mirrors index.db, gets SIGKILLed and reaped BEFORE A lists the directory!
                    p = spawn_publish_then_kill(v101, v103)
                    p.communicate(timeout=20)
                    self.assertEqual(p.returncode, -9)
                return orig_iterdir(self_p)

            with (
                patch.object(engine, "_get_upgrade_lock", return_value=_NoopLock()),
                patch.object(Path, "iterdir", race_iterdir),
            ):
                engine.cleanup_upgrade_temps(v101)

            # Defense-in-depth re-check MUST retain B's valid committed generation!
            self.assertTrue((v101 / engine.INDEX_GEN_FILE).is_file())
            self.assertEqual(len(list(v101.glob(".idxgen.*"))), 1)
            verify_first_read_and_compare(v103, v101, root / "cmp_dod.db")

        # Case 3: Nested same-thread re-entrancy + clean flock release across processes.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, v101, v103 = make_legacy_and_v2_pair(root)
            with engine._get_upgrade_lock(v101):
                self.assertEqual(engine.cleanup_upgrade_temps(v101), 0)
                res = engine.upgrade_version_dir(v101, base_dir=v103)
                self.assertTrue(res.get("upgraded"))
                self.assertEqual(engine.cleanup_upgrade_temps(v101), 0)
            # After exiting the outer lock, an independent process must immediately get LOCK_NB.
            probe = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    f"import fcntl, os; fd=os.open({json.dumps(str(v101 / engine._UPGRADE_LOCK_FILE))}, os.O_RDWR); fcntl.flock(fd, fcntl.LOCK_EX|fcntl.LOCK_NB); os.close(fd)",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(probe.returncode, 0, probe.stderr)

        # Case 4: _sync_top_level_links must abort without mutating top-level files if .mirror.active fails (ENOSPC).
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, v101, v103 = make_legacy_and_v2_pair(root)
            orig_idx_ino = (v101 / "index.db").stat().st_ino
            orig_dlt_ino = (v101 / "delta.db").stat().st_ino
            fake_gen = v101 / ".idxgen.1.1.1"
            fake_gen.mkdir()
            os.link(v103 / "index.db", fake_gen / "index.db")
            os.link(v103 / "index.idx", fake_gen / "index.idx")
            orig_write = engine._write_file_durable

            def fail_mirror_marker(p, data):
                if Path(p) == v101 / engine._MIRROR_STATE_FILE:
                    raise OSError(errno.ENOSPC, "ENOSPC")
                return orig_write(p, data)

            with patch.object(engine, "_write_file_durable", fail_mirror_marker):
                self.assertFalse(engine._sync_top_level_links(v101, fake_gen, False))
            self.assertEqual((v101 / "index.db").stat().st_ino, orig_idx_ino)
            self.assertEqual((v101 / "delta.db").stat().st_ino, orig_dlt_ino)

        # Case 5: Go resolveIndexDir (genPtrMissing) must reject mixed top-level delta.db without delta.idx.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, v101, v103 = make_legacy_and_v2_pair(root)
            mixed = root / "104"
            mixed.mkdir()
            os.link(v103 / "file.json", mixed / "file.json")
            os.link(v103 / "index.db", mixed / "index.db")
            os.link(v103 / "index.idx", mixed / "index.idx")
            os.link(v101 / "delta.db", mixed / "delta.db")  # delta.db WITHOUT delta.idx!
            ok, _, _, err = engine._figscan_call(
                "diff",
                {"a": str(v103), "b": str(mixed), "out": str(root / "mixed.db")},
            )
            self.assertFalse(ok)
            self.assertIn("mixed", (err or "").lower())

    def test_service_handler_parse_request_and_connection_close(self):
        """Regression for Handler.parse_request: malformed headers after valid headers must
        return HTTP 400 (never fall back to super().parse_request() on partially consumed rfile),
        and comma-separated Connection: close must emit Connection: close and close socket."""
        import socket
        import threading
        import service

        with tempfile.TemporaryDirectory() as td:
            sock_path = Path(td) / "test.sock"
            srv = service.Server(str(sock_path), service.Handler)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                # 1. Valid header followed by malformed header -> must return HTTP 400 (never 200 or hang).
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.settimeout(5)
                    s.connect(str(sock_path))
                    s.sendall(
                        b"POST /rpc HTTP/1.1\r\n"
                        b"Host: localhost\r\n"
                        b"Content-Length: 2\r\n"
                        b"MalformedHeaderWithoutColon\r\n"
                        b"\r\n"
                        b"{}"
                    )
                    resp = b""
                    while True:
                        chunk = s.recv(4096)
                        if not chunk:
                            break
                        resp += chunk
                self.assertTrue(resp.startswith(b"HTTP/1.1 400 "), resp[:120])

                # 2. Comma-separated Connection: keep-alive, close -> must include Connection: close and EOF.
                body = b'{"name":"unknown","args":{}}'
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                    s.settimeout(5)
                    s.connect(str(sock_path))
                    s.sendall(
                        f"POST /rpc HTTP/1.1\r\n"
                        f"Host: localhost\r\n"
                        f"Content-Length: {len(body)}\r\n"
                        f"X-Figma-Token: tok\r\n"
                        f"Connection: keep-alive, close\r\n"
                        f"\r\n".encode("ascii")
                        + body
                    )
                    resp = b""
                    while True:
                        chunk = s.recv(4096)
                        if not chunk:
                            break
                        resp += chunk
                head, _, _ = resp.partition(b"\r\n\r\n")
                self.assertIn(b"HTTP/1.1 200 OK", head)
                self.assertIn(b"Connection: close", head)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_path_upgrade_lock_exception_safety_and_blocking_eagain(self):
        """Regression for _PathUpgradeLock: OSError/BaseException in lock_path.exists()
        must never leak _rlock; blocking=True on BlockingIOError/EAGAIN (including inode
        replacement exhaustion) must raise and never allow __enter__ to run unlocked."""
        import errno
        import fcntl
        import os
        import threading

        def assert_rlock_not_leaked(lk):
            other_acquired = []

            def probe():
                ok = lk.acquire(blocking=False)
                other_acquired.append(ok)
                if ok:
                    lk.release()

            t = threading.Thread(target=probe)
            t.start()
            t.join(timeout=5)
            self.assertEqual(other_acquired, [True])
            self.assertEqual(lk._depth, 0)
            self.assertIsNone(lk._fd)

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            lk = engine._PathUpgradeLock(d)

            # 1. lock_path.exists() raising OSError(EIO) -> suppressed for orig_stat, lock still works;
            #    and if os.open also fails, _rlock is cleanly released (no leak).
            orig_exists = Path.exists
            orig_open = os.open

            def fail_exists_eio(self_p):
                if self_p == d / engine._UPGRADE_LOCK_FILE:
                    raise OSError(errno.EIO, "simulated exists EIO")
                return orig_exists(self_p)

            def fail_open_eio(path, *args, **kwargs):
                if Path(path) == d / engine._UPGRADE_LOCK_FILE:
                    raise OSError(errno.EIO, "simulated open EIO")
                return orig_open(path, *args, **kwargs)

            with (
                patch.object(Path, "exists", fail_exists_eio),
                patch.object(os, "open", fail_open_eio),
            ):
                with self.assertRaises(OSError):
                    lk.acquire(blocking=True)
            assert_rlock_not_leaked(lk)

            # 2. Unexpected BaseException inside lock_path.exists() -> _rlock still released!
            def fail_exists_runtime(self_p):
                if self_p == d / engine._UPGRADE_LOCK_FILE:
                    raise RuntimeError("unexpected exists failure")
                return orig_exists(self_p)

            with patch.object(Path, "exists", fail_exists_runtime):
                with self.assertRaises(RuntimeError):
                    lk.acquire(blocking=True)
            assert_rlock_not_leaked(lk)

            # 3. blocking=True receiving BlockingIOError (from flock or inode-replacement EAGAIN):
            #    MUST raise (never return False) and __enter__ MUST NOT enter body unlocked!
            with patch.object(
                fcntl,
                "flock",
                side_effect=BlockingIOError(errno.EAGAIN, "simulated EAGAIN"),
            ):
                with self.assertRaises(BlockingIOError):
                    lk.acquire(blocking=True)
                entered = False
                with self.assertRaises(BlockingIOError):
                    with lk:
                        entered = True
                self.assertFalse(entered)
                # blocking=False on BlockingIOError cleanly returns False.
                self.assertFalse(lk.acquire(blocking=False))
            assert_rlock_not_leaked(lk)

            # 4. Inode-replacement loop exhausting 4 retries (raises OSError(EAGAIN) == BlockingIOError):
            #    blocking=True MUST raise and __enter__ MUST NOT enter unlocked!
            orig_stat = os.stat
            fake_ino = {"n": 999999}

            def mismatched_stat(path, *args, **kwargs):
                st = orig_stat(path, *args, **kwargs)
                if Path(path) == d / engine._UPGRADE_LOCK_FILE:
                    fake_ino["n"] += 1
                    return os.stat_result(
                        (st.st_mode, fake_ino["n"], st.st_dev, st.st_nlink, st.st_uid, st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime)
                    )
                return st

            with patch.object(os, "stat", mismatched_stat):
                entered = False
                with self.assertRaises(BlockingIOError):
                    with lk:
                        entered = True
                self.assertFalse(entered)
                self.assertFalse(lk.acquire(blocking=False))
            assert_rlock_not_leaked(lk)

            # 5. __enter__ defensive guard if acquire(blocking=True) ever returns False.
            with patch.object(lk, "acquire", return_value=False):
                entered = False
                with self.assertRaises(OSError):
                    with lk:
                        entered = True
                self.assertFalse(entered)

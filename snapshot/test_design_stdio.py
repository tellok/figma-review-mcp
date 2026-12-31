"""Offline integration test. Build the adapter and set FIGSCAN before running."""
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import engine
import service


class DesignStdio(unittest.TestCase):
    def test_cold_hot_and_pinned(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sock = str(root / "ipc")
            calls = []
            current = "42"
            modified = "2026-01-01T00:00:00Z"

            def download(path, key, version, token, paths):
                nonlocal modified
                calls.append((version, paths))
                pinned = version is not None
                version = version or current
                if modified.endswith("02Z"):
                    modified = "2026-01-01T00:00:03Z"
                time.sleep(0.25)
                actual = pinned_stamp if pinned else modified
                text = dict(id="2:3", name="Copy", type="TEXT", characters="Example" + version + "/" + actual)
                page = dict(id="1:2", name="Page", type="CANVAS", children=[text])
                if modified.endswith("01Z"):
                    page["children"].append(dict(id="3:4", type="TEXT", name="New", characters="New"))
                doc = dict(id="0:0", type="DOCUMENT", name="Doc", children=[page])
                raw = engine.encode(dict(name="Demo", version=version, lastModified=actual, document=doc))
                path.write_bytes(raw)
                return engine.digest(raw)

            pinned_stamp = "2026-01-01T01:02:03Z"

            def upstream(key, token, endpoint, params, limit):
                return dict(name="Demo", version=params.get("version", current), lastModified=pinned_stamp if "version" in params else modified)

            block = root / "block.mjs"
            block.write_text('globalThis.fetch=async()=>{throw Error("direct read")};')

            def batch(expected, **options):
                queries = [
                    ("get_figma_data", dict(nodeId="1-2")),
                    ("figma_get_file", options),
                    ("figma_get_file_nodes", dict(ids="1:2,9:9", **options)),
                ]
                requests = [
                    dict(jsonrpc="2.0", id=i, method="tools/call",
                         params=dict(name=name, arguments=dict(fileKey="file", **args)))
                    for i, (name, args) in enumerate(queries)
                ]
                result = subprocess.run(
                    ["node", "--import", str(block), "dist/index.js"],
                    input="".join(json.dumps(r) + "\n" for r in requests),
                    text=True, capture_output=True, check=True, timeout=15,
                    env=dict(os.environ, FIGMA_API_KEY="fixture", SNAPSHOT_SOCKET=sock,
                             OUTPUT_FORMAT="json"),
                )
                outputs = [json.loads(line) for line in result.stdout.splitlines()]
                self.assertEqual(len(outputs), 3)
                for out in outputs:
                    response = out["result"]
                    msg = response["content"][0]["text"]
                    pinned = out["id"] != 0 and "version" in options
                    stamp = pinned_stamp if pinned else modified
                    self.assertIn("Example" + (expected if pinned else current) + "/" + stamp, msg)
                    self.assertEqual(response["_meta"]["lastModified"], stamp)
                    if out["id"] != 0:
                        self.assertEqual(json.loads(msg)["lastModified"], stamp)
                    if out["id"] == 2:
                        self.assertIsNone(json.loads(msg)["nodes"]["9:9"])
                return [o["result"]["_meta"]["cacheHit"] for o in outputs]

            with (
                patch.object(service, "ROOT", root),
                patch.object(service, "scheduler", None),
                patch.object(engine, "download", download),
                patch.object(service, "_upstream", upstream),
                service.Server(sock, service.Handler) as server,
            ):
                threading.Thread(target=server.serve_forever, daemon=True).start()
                stopping = threading.Event()
                worker = threading.Thread(target=service.worker, args=(stopping,), daemon=True)
                worker.start()
                try:
                    self.assertFalse(any(batch("42")))
                    self.assertTrue(all(batch("42")))
                    modified = "2026-01-01T00:00:01Z"
                    self.assertFalse(any(batch("42")))
                    self.assertEqual(sorted(batch("42", version="42")), [False, False, True])
                    self.assertTrue(all(batch("42", version="42")))
                    current = "43"
                    self.assertFalse(any(batch("43")))
                    self.assertTrue(all(batch("42", version="42")))
                    batch("43", geometry="paths")
                    modified = "2026-01-01T00:00:02Z"
                    # A save during the first download must discard that build.
                    self.assertFalse(any(batch("43")))
                    self.assertTrue(all(batch("43")))
                    base = service._ns_name(service._token_digest("fixture"), "file", False)
                    raced = service._design_namespace(base, "43", "2026-01-01T00:00:02Z", latest=True)
                    self.assertFalse((root / raced / "43").exists())
                    self.assertFalse((root / raced / "43.partial").exists())
                    self.assertEqual(calls, [(None, False), (None, False), ("42", False), (None, False), (None, True), (None, False), (None, False)])
                finally:
                    stopping.set()
                    server.shutdown()
                    worker.join(timeout=3)
                    self.assertFalse(worker.is_alive())

    def test_saved_history_refresh_and_numeric_continuation(self):
        import queue

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sock = str(root / "ipc")
            mock = root / "history.mjs"
            mock.write_text("""
import {appendFileSync} from 'node:fs';
globalThis.fetch = async url => {
    appendFileSync(process.env.HISTORY_LOG, 'x');
    if (process.env.DENY) return new Response('', {status: Number(process.env.DENY)});
    if (!url.endsWith('/versions?page_size=1')) throw Error('Unexpected upstream');
    return Response.json({versions:[{id:'2',created_at:'2026-01-01T00:00:00Z'}]});
};
""")
            stamps = {"1": "2026-01-01T00:00:00Z", "2": "2026-01-01T00:00:00Z"}
            edited = "2026-01-01T00:24:04Z"
            downloads = []
            history = root / "history.log"
            probes = []
            barrier = threading.Barrier(2, timeout=3)

            def upstream(key, token, endpoint, params, limit):
                v = params["version"]
                probes.append((key, v))
                if paired:
                    # Each side must be able to enter before either returns.
                    barrier.wait()
                self.assertTrue(service.lock.acquire(timeout=1))
                service.lock.release()
                return dict(version=v, lastModified=stamps[v])

            def download(path, key, v, token, paths):
                downloads.append(v)
                name = "new" if v == "2" and stamps[v] != edited else "base"
                doc = dict(id="0:0", type="DOCUMENT", name="doc", children=[
                    dict(id=f"1:{i}", type="CANVAS", name=name, children=[])
                    for i in range(1, 5 if key == "multi" else 2)
                ])
                raw = engine.encode(dict(version=v, lastModified=stamps[v], document=doc))
                path.write_bytes(raw)
                return engine.digest(raw)

            def call(name, fileKey="file", token="fixture", deny="", **args):
                nonlocal paired
                paired = name.startswith("figma_compare")
                if paired:
                    args["fromVersion"] = "1"
                    args.setdefault("toVersion", "latest")
                req = dict(jsonrpc="2.0", id=1, method="tools/call",
                           params=dict(name=name, arguments=dict(fileKey=fileKey, **args)))
                result = subprocess.run(
                    ["node", "--import", str(mock), "dist/index.js"], input=json.dumps(req) + "\n",
                    text=True, capture_output=True, check=True, timeout=15,
                    env=dict(os.environ, FIGMA_API_KEY=token, SNAPSHOT_SOCKET=sock,
                             HISTORY_LOG=str(history), DENY=str(deny)),
                )
                response = json.loads(result.stdout)
                if deny and not paired:
                    self.assertIn(f"Figma HTTP {deny} retry-after unknown", json.dumps(response))
                    return
                reply = response["result"]
                self.assertFalse(reply.get("isError"), reply)
                return json.loads(reply["content"][0]["text"])

            paired = False
            stopping = threading.Event()
            with (patch.multiple(service, ROOT=root, scheduler=None, pending=queue.Queue(8),
                                 jobs={}, _upstream=upstream),
                  patch.object(engine, "download", download),
                  service.Server(sock, service.Handler) as server):
                threading.Thread(target=server.serve_forever, daemon=True).start()
                worker = threading.Thread(target=service.worker, args=(stopping,), daemon=True)
                worker.start()
                try:
                    old = call("figma_compare_versions")
                    self.assertEqual(old["state"], "queued")
                    self.assertEqual(old["resolvedToVersion"], "2")
                    service.pending.join()
                    self.assertEqual(call("figma_compare_result", toVersion="2", jobId=old["jobId"])["total"], 1)
                    self.assertEqual(call("figma_compare_result")["total"], 1)
                    stamps["2"] = edited
                    self.assertEqual(call("figma_compare_result")["state"], "not_found")
                    fresh = call("figma_compare_versions")
                    self.assertEqual(fresh["resolvedCreatedAt"], old["resolvedCreatedAt"])
                    self.assertNotEqual(fresh["jobId"], old["jobId"])
                    service.pending.join()
                    self.assertEqual(call("figma_compare_result")["total"], 0)
                    self.assertEqual(call("figma_compare_result", toVersion="2", offset=0,
                                          jobId=old["jobId"])["error"], "comparison_revision_mismatch")
                    self.assertEqual(history.read_text(), "xxxxx")
                    self.assertEqual(len(probes), 14)
                    tail = call("figma_compare_result", toVersion="2", offset=1, jobId=old["jobId"])
                    self.assertEqual((tail["jobId"], tail["total"], tail["changes"]), (old["jobId"], 1, []))
                    self.assertEqual(len(probes), 14)
                    self.assertEqual(call("figma_get_file_nodes", version="2", ids="1:1")["lastModified"], edited)
                    self.assertEqual(downloads, ["1", "2", "2"])

                    def first(**opts):
                        args = dict(fileKey="multi", toVersion="2", limit=1, **opts)
                        result = call("figma_compare_versions", **args)
                        if result["state"] == "queued":
                            service.pending.join()
                            result = call("figma_compare_result", **args)
                        self.assertEqual(result["state"], "ready")
                        return result

                    def counts():
                        return len(probes), len(downloads), history.read_text()

                    stamps["2"] = stamps["1"]
                    initial = first()
                    self.assertEqual(initial["total"], 4)
                    pin = dict(fileKey="multi", toVersion="2", jobId=initial["jobId"], offset=1, limit=1)
                    stamps["2"] = edited
                    self.assertEqual(first()["total"], 0)
                    before = counts()
                    for name in ("figma_compare_versions", "figma_compare_result"):
                        rows = list(initial["changes"])
                        for offset in range(1, 4):
                            part = call(name, **dict(pin, offset=offset))
                            self.assertEqual(part["jobId"], initial["jobId"])
                            self.assertEqual(part["snapshots"][1]["lastModified"], stamps["1"])
                            rows.extend(part["changes"])
                        self.assertIsNone(part["nextOffset"])
                        self.assertEqual([r["id"] for r in rows], ["1:1", "1:2", "1:3", "1:4"])
                    self.assertEqual(counts(), before)
                    self.assertTrue(service.pending.empty())

                    stamps["2"] = stamps["1"]
                    for name, status in (("figma_get_comments", 403), ("figma_get_file_versions", 401),
                                         ("figma_compare_versions", 403)):
                        call(name, fileKey="multi", token="independent", deny=status)
                        if status == 403:
                            call(name, fileKey="file", deny=status)
                        self.assertEqual(call("figma_compare_result", **pin)["changes"][0]["id"], "1:2")
                        call(name, fileKey="file" if status == 401 else "multi", deny=status)
                        before = counts()
                        self.assertEqual(call("figma_compare_result", **pin)["error"],
                                         "comparison_revision_mismatch")
                        self.assertEqual(counts(), before)
                        self.assertEqual(first()["jobId"], initial["jobId"])
                        self.assertEqual(len(probes), before[0] + 2)
                        self.assertEqual(call("figma_compare_result", **pin)["changes"][0]["id"], "1:2")
                        self.assertEqual(len(downloads), before[1])
                finally:
                    stopping.set()
                    server.shutdown()
                    worker.join(timeout=3)
                    self.assertFalse(worker.is_alive())

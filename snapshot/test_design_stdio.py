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
                if modified.endswith("02Z"):
                    modified = "2026-01-01T00:00:03Z"
                time.sleep(0.25)
                text = dict(id="2:3", name="Copy", type="TEXT", characters="Example" + version + "/" + modified)
                page = dict(id="1:2", name="Page", type="CANVAS", children=[text])
                if modified.endswith("01Z"):
                    page["children"].append(dict(id="3:4", type="TEXT", name="New", characters="New"))
                doc = dict(id="0:0", type="DOCUMENT", name="Doc", children=[page])
                raw = engine.encode(dict(name="Demo", version=version, lastModified=modified, document=doc))
                path.write_bytes(raw)
                return engine.digest(raw)

            def upstream(key, token, endpoint, params, limit):
                return dict(name="Demo", version=params.get("version", current), lastModified=modified)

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
                    self.assertIn("Example" + (current if out["id"] == 0 else expected) + "/" + modified, msg)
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
                threading.Thread(target=service.worker, daemon=True).start()
                try:
                    self.assertFalse(any(batch("42")))
                    self.assertTrue(all(batch("42")))
                    modified = "2026-01-01T00:00:01Z"
                    self.assertFalse(any(batch("42")))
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
                    raced = service._design_namespace(base, "43", "2026-01-01T00:00:02Z")
                    self.assertFalse((root / raced / "43").exists())
                    self.assertFalse((root / raced / "43.partial").exists())
                    self.assertEqual(calls, [("42", False), ("42", False), ("43", False), ("43", True), ("43", False), ("43", False)])
                finally:
                    server.shutdown()

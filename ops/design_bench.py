"""Offline Linux benchmark. Set PYTHONPATH=snapshot and FIGSCAN to a built scanner."""
import hashlib
import json
import resource
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import engine
import service


def run(root, padding):
    service.ROOT = root
    service.scheduler = None
    version = "42"
    ns = service._ns_name(service._token_digest("fixture"), "demo", False)

    def download(path, *_):
        with path.open("xb") as out:
            out.write(b'{"version":"42","lastModified":"' + stamp.encode() +
                      b'","document":{"id":"0:0","type":"DOCUMENT","name":"doc","children":[')
            for page in range(18):
                if page:
                    out.write(b",")
                out.write(b'{"id":"0:%d","type":"CANVAS","name":"page","children":[' % (page+1))
                for i in range(10000):
                    if i:
                        out.write(b",")
                    n = page * 10000 + i
                    out.write(b'{"id":"1:%d","type":"TEXT","name":"label%d","characters":"%d' %
                              (n, n, edit if n == 12345 else 0) + b"x"*padding + b'"}')
                out.write(b"]}")
            out.write(b"]}}")
        with path.open("rb") as f:
            return hashlib.file_digest(f, "sha256").hexdigest()

    with patch.object(engine, "download", download):
        for edit in range(3):
            stamp = f"2026-12-30T06:16:0{edit}Z"
            dest = root / service._design_namespace(ns, version, stamp, True)
            dest.mkdir()
            path, = service.prepare(dest, "demo", [version], "fixture", False,
                                    lambda *_: None, modified=stamp, latest=True)
            info = engine.read_version_info(path)
            start = time.monotonic()
            for _ in range(10):
                tree = service.design_tree(path, info, version, "1:12345", 1)
                assert tree["data"]["document"]["characters"] == str(edit) + "x"*padding
            print(json.dumps({k: info[k] for k in ("bytes","nodes","indexMode","reusedNodes","indexMs")} |
                             {"meanReadMs": round((time.monotonic()-start)*100, 2)}), flush=True)
    engine._figscan.close()
    print("peak KiB (scanner, Python separately)", resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss,
          resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)


if __name__ == "__main__":
    import sys
    with tempfile.TemporaryDirectory() as tmp:
        run(Path(tmp), int(sys.argv[1]) if len(sys.argv) > 1 else 765)

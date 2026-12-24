"""Derive bounded summaries and a lossless row stream from the same SQLite result."""

import contextlib
import gzip
import hashlib
import json
import sqlite3
from collections import Counter
from functools import lru_cache

import engine
from engine import connect


def top(counter):
    groups = counter.most_common(30)
    return dict(
        groups=len(counter),
        truncated=len(groups) < len(counter),
        remainingChanges=sum(counter.values()) - sum(n for _, n in groups),
        items=[dict(id=k[0], name=k[1], count=n) for k, n in groups],
    )


class _HashingFile:
    """Hash compressed output bytes on the fly so we never re-read the export file."""

    def __init__(self, f):
        self._f = f
        self._h = hashlib.sha256()
        self.written = 0

    def write(self, data):
        n = self._f.write(data)
        if n:
            view = memoryview(data)[:n]
            self._h.update(view)
            self.written += n
        return n

    def flush(self):
        self._f.flush()

    def hexdigest(self):
        return self._h.hexdigest()


def report(dirs, dbfile, output, expected):
    if (dirs[0] / "index.idx").is_file() and (dirs[1] / "index.idx").is_file():
        ok, _, res, err = engine._figscan_call(
            "aggregate",
            {
                "a": str(dirs[0]),
                "b": str(dirs[1]),
                "db": str(dbfile),
                "out": str(output),
                "expected": int(expected),
            },
        )
        if not ok:
            raise ValueError(err or "aggregate failed")
        return res

    # Optimized Python fallback for legacy indexes without index.idx.
    frames, components, kinds, types = Counter(), Counter(), Counter(), Counter()
    with contextlib.ExitStack() as stack:
        db = stack.enter_context(
            contextlib.closing(sqlite3.connect(dbfile.as_uri() + "?mode=ro", uri=True))
        )
        trees = [stack.enter_context(contextlib.closing(connect(p))) for p in dirs]

        @lru_cache(maxsize=8192)
        def kind(side, nid):
            row = (
                trees[side]
                .execute("SELECT kind FROM nodes WHERE id=?", (nid,))
                .fetchone()
            )
            return row[0] if row else None

        with output.open("wb") as raw_dst:
            dst = _HashingFile(raw_dst)
            with gzip.GzipFile(
                fileobj=dst, mode="wb", filename="", mtime=0, compresslevel=1
            ) as out:
                buf = bytearray()
                for (raw,) in db.execute("SELECT data FROM changes ORDER BY seq"):
                    item = json.loads(raw.decode())
                    side = int(item["after"] is not None)
                    node = item["after"] or item["before"]
                    kinds[item["change"]] += 1
                    ntype = node["type"]
                    types[ntype] += 1
                    frame = component = None
                    # Use node["type"] directly for the changed node itself instead of querying SQLite.
                    if ntype == "FRAME":
                        frame = (item["id"], node["name"][:100])
                    if ntype in ("COMPONENT", "COMPONENT_SET", "INSTANCE"):
                        component = (item["id"], node["name"][:100])
                    if not (frame and component):
                        for nid, name in reversed(node["path"]):
                            k = kind(side, nid)
                            if frame is None and k == "FRAME":
                                frame = (nid, name[:100])
                            if component is None and k in (
                                "COMPONENT",
                                "COMPONENT_SET",
                                "INSTANCE",
                            ):
                                component = (nid, name[:100])
                            if frame and component:
                                break
                    frames[frame or (None, None)] += 1
                    components[component or (None, None)] += 1
                    buf.extend(raw)
                    buf.append(10)
                    if len(buf) >= 65536:
                        out.write(buf)
                        buf.clear()
                if buf:
                    out.write(buf)
        if sum(kinds.values()) != expected:
            raise ValueError("row count mismatch")
    return dict(
        rows=expected,
        byChange=dict(kinds),
        byNodeType=dict(types),
        byFrame=top(frames),
        byComponent=top(components),
        sha256=dst.hexdigest(),
        bytes=dst.written,
    )

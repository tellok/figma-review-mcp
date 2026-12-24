"""Derive bounded summaries and a lossless row stream from the same SQLite result."""

import contextlib
import gzip
import hashlib
import json
import sqlite3
from functools import lru_cache
from collections import Counter
from engine import connect


def top(counter):
    groups = counter.most_common(30)
    return dict(
        groups=len(counter),
        truncated=len(groups) < len(counter),
        remainingChanges=sum(counter.values()) - sum(n for _, n in groups),
        items=[dict(id=k[0], name=k[1], count=n) for k, n in groups],
    )


def report(dirs, dbfile, output, expected):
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

        with (
            output.open("wb") as dst,
            gzip.GzipFile(
                fileobj=dst, mode="wb", filename="", mtime=0, compresslevel=1
            ) as out,
        ):
            for (raw,) in db.execute("SELECT data FROM changes ORDER BY seq"):
                item = json.loads(raw)
                side = int(item["after"] is not None)
                node = item["after"] or item["before"]
                kinds[item["change"]] += 1
                types[node["type"]] += 1
                frame = component = None
                for nid, name in [[item["id"], node["name"]], *reversed(node["path"])]:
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
                out.write(raw + b"\n")
        if sum(kinds.values()) != expected:
            raise ValueError("row count mismatch")
    with output.open("rb") as f:
        sha = hashlib.file_digest(f, "sha256").hexdigest()
    return dict(
        rows=expected,
        byChange=dict(kinds),
        byNodeType=dict(types),
        byFrame=top(frames),
        byComponent=top(components),
        sha256=sha,
        bytes=output.stat().st_size,
    )

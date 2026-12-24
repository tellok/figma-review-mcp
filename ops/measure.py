"""Measure the worker's CPU and wall time on private cached inputs without logging content."""

import argparse
import contextlib
import hashlib
import json
import os
import resource
import sqlite3
import tempfile
import time
from pathlib import Path


def cpu():
    return sum(
        usage.ru_utime + usage.ru_stime
        for usage in (resource.getrusage(0), resource.getrusage(-1))
    )


def measure(operation, func):
    start, before = time.monotonic(), cpu()
    result = func()
    seconds = time.monotonic() - start
    print(
        json.dumps(
            dict(
                operation=operation,
                seconds=round(seconds, 3),
                cpuPercent=round(100 * (cpu() - before) / seconds, 1),
            )
        ),
        flush=True,
    )
    return result


def main():
    import engine

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    parser.add_argument("nodes", nargs="*")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(
        dir=os.environ.get("SQLITE_TMPDIR", "/tmp")
    ) as folder:
        dest = Path(folder)
        index = dest / "index"
        index.mkdir()
        (index / "file.json").symlink_to((args.after / "file.json").resolve())
        info = measure("index", lambda: engine.build_index(index, args.after.name))
        db = dest / "compare.db"
        result = measure(
            "compare", lambda: engine.compare(args.before, args.after, db, args.nodes)
        )
        h = hashlib.sha256()
        with contextlib.closing(sqlite3.connect(db)) as conn:
            for (row,) in conn.execute("SELECT data FROM changes ORDER BY seq"):
                h.update(row)
        print(
            json.dumps(
                dict(
                    indexed=info["nodes"],
                    coverage=result["coverage"],
                    rows=sum(result[k] for k in ("added", "modified", "removed")),
                    digest=h.hexdigest(),
                )
            )
        )


if __name__ == "__main__":
    main()

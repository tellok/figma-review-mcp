"""Immutable, versioned snapshots. Never build a document tree in RAM."""

import contextlib
import gzip
import hashlib
import json
import multiprocessing
import os
import shutil
import sqlite3
import subprocess
import time
import urllib.request
from array import array
from concurrent.futures import ProcessPoolExecutor
from functools import lru_cache
from itertools import batched

RESERVE = 3 << 30
MAX_FILE = 768 << 20
CHUNK = 128 << 10


def encode(obj):
    return json.dumps(
        obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def download(path, key, version, token, paths):
    url = f"https://api.figma.com/v1/files/{key}?version={version}"
    if paths:
        url += "&geometry=paths"
    req = urllib.request.Request(
        url, headers={"X-Figma-Token": token, "Accept-Encoding": "gzip"}
    )

    # Never forward the credential on redirects.
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args):
            return None

    h = hashlib.sha256()
    start = time.monotonic()
    with (
        urllib.request.build_opener(NoRedirect).open(req, timeout=90) as response,
        path.open("xb") as out,
    ):
        stream = (
            gzip.GzipFile(fileobj=response)
            if response.headers.get("Content-Encoding") == "gzip"
            else response
        )
        while block := stream.read(CHUNK):
            if out.tell() + len(block) > MAX_FILE or time.monotonic() - start > 600:
                raise ValueError("snapshot exceeds budget")
            h.update(block)
            out.write(block)
    return h.hexdigest()


class NewBase(Exception):
    """The immutable index cannot represent this tree compactly."""


def index_file(raw, db, version, base=None):
    """Pipe compact postorder records into a single SQLite transaction."""
    db.executescript("""
        PRAGMA journal_mode=OFF;
        PRAGMA synchronous=OFF;
        PRAGMA cache_size=-4096;
        PRAGMA temp_store=FILE;
        CREATE TABLE nodes(pos INTEGER PRIMARY KEY, endpos INTEGER, id TEXT NOT NULL,
            parent INTEGER, name TEXT, kind TEXT, hash BLOB, start INTEGER,
            prefix_end INTEGER, suffix_start INTEGER, stop INTEGER, children BLOB);
    """)
    if base:
        size = base.execute("SELECT endpos FROM nodes WHERE pos=1").fetchone()[0]
        missing = -(1 << 63)
        shifts = array("q", [missing]) * (size + 1)
        shifts[0] = 0
        structural = False
        db.execute("CREATE TABLE shifts(pos INTEGER PRIMARY KEY, delta INTEGER)")
    pages = []
    meta = None
    count = 0

    def rows(pipe):
        nonlocal meta, count, structural
        for line in pipe:
            record = json.loads(line)
            if isinstance(record, dict):
                meta = record
                return
            (
                pos,
                last,
                nid,
                parent,
                name,
                kind,
                checksum,
                start,
                left,
                right,
                end,
                ids,
            ) = record
            if parent == 1:
                pages.append({"id": nid, "name": name, "nodes": last - pos + 1})
            count += 1
            checksum = bytes.fromhex(checksum)
            if base:
                prior = base.execute(
                    """SELECT pos,endpos,parent,hash,start,prefix_end,suffix_start,stop
                       FROM nodes WHERE id=?""",
                    (nid,),
                ).fetchone()
                shift = start - prior[4] if prior else 0
                if not structural and (
                    not prior or prior[:3] != (pos, last, parent or None)
                ):
                    # Until the first structural edit, offsets alone suffice. The
                    # scanner emits postorder, so previously seen positions may
                    # have gaps where ancestors have not yet been emitted.
                    structural = True
                    db.execute("""CREATE TABLE layout(pos INTEGER PRIMARY KEY,endpos INTEGER,
                               id TEXT UNIQUE,parent INTEGER,basepos INTEGER,shift INTEGER)""")
                    db.executemany(
                        "INSERT INTO layout VALUES(?,?,?,?,?,?)",
                        (
                            (p, e, i, parent_pos, p, shifts[p])
                            for p, e, i, parent_pos in base.execute(
                                "SELECT pos,endpos,id,parent FROM nodes"
                            )
                            if shifts[p] != missing
                        ),
                    )
                if structural:
                    db.execute(
                        "INSERT INTO layout VALUES(?,?,?,?,?,?)",
                        (
                            pos,
                            last,
                            nid,
                            parent or None,
                            prior[0] if prior else None,
                            shift,
                        ),
                    )
                else:
                    shifts[pos] = shift
                if (
                    prior
                    and checksum == prior[3]
                    and left == prior[5] + shift
                    and right == prior[6] + shift
                    and end == prior[7] + shift
                ):
                    continue
            yield (
                pos,
                last,
                nid,
                parent or None,
                name,
                kind,
                checksum,
                start,
                left,
                right,
                end,
                encode(ids) if ids is not None else None,
            )

    with (
        raw.open("rb") as src,
        subprocess.Popen(
            [os.environ.get("FIGSCAN", "/app/figscan")],
            stdin=src,
            stdout=subprocess.PIPE,
            env={"GOMAXPROCS": "2", "GOMEMLIMIT": "32MiB"},
        ) as proc,
    ):
        try:
            db.executemany(
                "INSERT INTO nodes VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", rows(proc.stdout)
            )
        finally:
            proc.stdout.close()
        if proc.wait() or not meta or meta.get("version") != version or not count:
            raise ValueError("wrong version or incomplete file")
    if base:
        overrides = db.execute("SELECT count(*) FROM nodes").fetchone()[0]
        if overrides > max(64, count // 3):
            raise NewBase
        if structural:
            # Only IDs in layout belong to this version.
            meta.update(indexMode="structural", reusedNodes=count - overrides)
        else:
            if count != size:
                raise NewBase
            db.executemany(
                "INSERT INTO shifts VALUES(?,?)",
                (
                    (i, shifts[i])
                    for i in range(1, size + 1)
                    if shifts[i] != shifts[i - 1]
                ),
            )
            meta.update(indexMode="sparse", reusedNodes=count - overrides)
    else:
        meta.update(indexMode="full", reusedNodes=0)
    db.execute("CREATE UNIQUE INDEX node_ids ON nodes(id)")
    db.commit()
    return dict(meta, nodes=count, pages=pages)


def attributes(raw, row):
    # Legacy v4 indexes remain readable until replaced.
    if "data" in row.keys():  # noqa: SIM118 - sqlite3.Row iterates values
        return json.loads(row["data"])
    shift = row["displacement"] if "displacement" in row.keys() else 0  # noqa: SIM118
    raw.seek(row["start"] + shift)
    data = raw.read(row["prefix_end"] - row["start"])
    if row["suffix_start"] < row["stop"]:
        raw.seek(row["suffix_start"] + shift)
        data += raw.read(row["stop"] - row["suffix_start"])
    node = json.loads(data)
    if row["children"] is not None:
        node["children"] = json.loads(row["children"])
    return node


def build_index(tmp, version):
    """Link to one immutable full checkpoint, never to a chain of deltas."""
    raw = tmp / "file.json"
    index = tmp / "index.db"
    delta = tmp / "delta.db"
    bases = [
        v
        for v in tmp.parent.iterdir()
        if v.name.isdecimal() and (v / "index.db").is_file()
    ]
    if bases:
        candidate = max(bases, key=lambda v: v.stat().st_mtime_ns) / "index.db"
        try:
            os.link(candidate, index)
        except OSError:
            pass
        else:
            try:
                with (
                    contextlib.closing(sqlite3.connect(index)) as base,
                    contextlib.closing(sqlite3.connect(delta)) as db,
                ):
                    if "start" not in {
                        r[1] for r in base.execute("PRAGMA table_info(nodes)")
                    }:
                        raise NewBase
                    return index_file(raw, db, version, base)
            except NewBase:
                index.unlink()
                delta.unlink(missing_ok=True)
    with contextlib.closing(sqlite3.connect(index)) as db:
        return index_file(raw, db, version)


def snapshot(root, key, version, token, paths, progress):
    dest = root / version
    if dest.exists():
        os.utime(dest, None)
        return dest
    if shutil.disk_usage(root).free < RESERVE:
        raise ValueError("disk reserve")
    tmp = root / (version + ".partial")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir()
    try:
        progress("downloading", version)
        raw = tmp / "file.json"
        started = time.monotonic()
        sha = download(raw, key, version, token, paths)
        progress("indexing", version)
        indexing = time.monotonic()
        info = build_index(tmp, version)
        info.update(
            downloadMs=round((indexing - started) * 1000),
            indexMs=round((time.monotonic() - indexing) * 1000),
            sha256=sha,
            bytes=raw.stat().st_size,
            geometry=paths,
        )
        (tmp / "info.json").write_bytes(encode(info))
        tmp.rename(dest)
        return dest
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def has_layout(db, schema):
    return (
        db.execute(
            f"SELECT 1 FROM {schema}_edits.sqlite_master WHERE name='layout'"
        ).fetchone()
        is not None
    )


def overlay(db, path, schema, view):
    """Expose the same nodes to all readers, adjusting offsets only on lookup."""
    delta = path / "delta.db"
    if not delta.exists():
        db.execute(f"CREATE TEMP VIEW {view} AS SELECT * FROM {schema}.nodes")
        return
    edits = schema + "_edits"
    db.execute(
        f"ATTACH DATABASE ? AS {edits}", (delta.resolve().as_uri() + "?mode=ro",)
    )
    fields = (
        "name",
        "kind",
        "hash",
        "start",
        "prefix_end",
        "suffix_start",
        "stop",
        "children",
    )
    columns = ",".join(
        f"CASE WHEN e.pos IS NULL THEN n.{k} ELSE e.{k} END AS {k}" for k in fields
    )
    if has_layout(db, schema):
        db.execute(f"""CREATE TEMP VIEW {view} AS
            SELECT l.pos,l.endpos,l.id,l.parent,{columns},
                   CASE WHEN e.pos IS NULL THEN l.shift ELSE 0 END AS displacement
            FROM {edits}.layout l LEFT JOIN {schema}.nodes n ON n.pos=l.basepos
            LEFT JOIN {edits}.nodes e ON e.pos=l.pos""")
        return
    db.execute(f"""CREATE TEMP VIEW {view} AS SELECT n.pos,n.endpos,n.id,n.parent,{columns},
      CASE WHEN e.pos IS NULL THEN COALESCE((SELECT delta FROM {edits}.shifts
          WHERE pos<=n.pos ORDER BY pos DESC LIMIT 1),0) ELSE 0 END AS displacement
      FROM {schema}.nodes n LEFT JOIN {edits}.nodes e ON n.pos=e.pos""")


def connect(path):
    db = sqlite3.connect((path / "index.db").resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA cache_size=-4096")
    overlay(db, path, "main", "nodes")
    return db


def scope(db, ids):
    if not ids:
        return [(1, db.execute("SELECT endpos FROM nodes WHERE pos=1").fetchone()[0])]
    intervals = []
    for start, end in db.execute(
        "SELECT pos,endpos FROM nodes WHERE id IN ("
        + ",".join("?" for _ in ids)
        + ") ORDER BY pos",
        ids,
    ):
        # Subtrees are disjoint or nested. Count a nested selection only once.
        if not intervals or start > intervals[-1][1]:
            intervals.append((start, end))
    return intervals


def candidates(db, ranges, shared):
    edits = {
        r[1] for r in db.execute("PRAGMA database_list") if r[1].endswith("_edits")
    }
    layouts = {
        s for s in ("main", "other") if s + "_edits" in edits and has_layout(db, s)
    }

    def table(schema):
        return schema + "_edits.layout" if schema in layouts else schema + ".nodes"

    if shared and not layouts:
        # A shared checkpoint guarantees identical tree positions and IDs.
        # Read only positions overridden by one of the two sparse patches.
        if edits:
            query = " UNION ".join(
                f"SELECT pos FROM {schema}.nodes WHERE pos BETWEEN ?1 AND ?2"
                for schema in sorted(edits)
            )
            for interval in ranges[0]:
                for (pos,) in db.execute(query + " ORDER BY pos", interval):
                    yield (
                        db.execute(
                            "SELECT id FROM main.nodes WHERE pos=?", (pos,)
                        ).fetchone()[0],
                        False,
                    )
        return
    # Join physical tables to avoid SQLite materializing an entire nested view.
    for idx, (l, r) in enumerate([("main", "other"), ("other", "main")]):
        if idx and ranges[0] and ranges[0][0][0] == 1:
            sql = f"""SELECT a.id,b.pos,0 FROM {table(l)} a
                     LEFT JOIN {table(r)} b ON b.id=a.id
                     WHERE a.pos BETWEEN ? AND ? AND b.id IS NULL ORDER BY a.pos"""
        else:
            joins = ""
            hashes = []
            for schema, alias in ((l, "a"), (r, "b")):
                if schema in layouts:
                    joins += f" LEFT JOIN {schema}.nodes {alias}n ON {alias}n.pos={alias}.basepos"
                    joins += f" LEFT JOIN {schema}_edits.nodes {alias}e ON {alias}e.pos={alias}.pos"
                    hashes.append(f"COALESCE({alias}e.hash,{alias}n.hash)")
                elif schema + "_edits" in edits:
                    joins += f" LEFT JOIN {schema}_edits.nodes {alias}e ON {alias}e.pos={alias}.pos"
                    hashes.append(f"COALESCE({alias}e.hash,{alias}.hash)")
                else:
                    hashes.append(alias + ".hash")
            sql = f"""SELECT a.id,b.pos,p.id IS NOT q.id
                FROM {table(l)} a LEFT JOIN {table(r)} b ON b.id=a.id
                LEFT JOIN {table(l)} p ON p.pos=a.parent
                LEFT JOIN {table(r)} q ON q.pos=b.parent
                {joins}
                WHERE a.pos BETWEEN ? AND ? AND
                      (b.id IS NULL OR {hashes[0]} != {hashes[1]} OR p.id IS NOT q.id)
                ORDER BY a.pos"""
        for interval in ranges[idx]:
            for nid, other_pos, moved in db.execute(sql, interval):
                if (
                    idx
                    and other_pos
                    and any(start <= other_pos <= end for start, end in ranges[0])
                ):
                    continue
                yield nid, moved


def ancestors(db):
    @lru_cache(maxsize=4096)
    def get(pos):
        parent, nid, name = db.execute(
            "SELECT parent,id,name FROM nodes WHERE pos=?", (pos,)
        ).fetchone()
        return parent, [nid, name[:100]]

    return get


def summary(lookup, row):
    if row is None:
        return None
    path = []
    parent = row["parent"]
    while parent:
        parent, part = lookup(parent)
        path.append(part)
    return {"name": row["name"][:200], "type": row["kind"], "path": path[::-1]}


def brief(v):
    data = encode(v)
    return (
        v
        if len(data) < 512
        else {
            "bytes": len(data),
            "sha256": digest(data),
            "preview": data[:100].decode(errors="ignore"),
        }
    )


class Reader:
    def __init__(self, a, b):
        self.dbs = [connect(p) for p in (a, b)]
        self.files = [(p / "file.json").open("rb") for p in (a, b)]
        self.lookup = [ancestors(d) for d in self.dbs]

    def close(self):
        for obj in self.files + self.dbs:
            obj.close()

    def batch(self, items):
        results = []
        for nid, moved in items:
            old, new = [
                d.execute("SELECT * FROM nodes WHERE id=?", (nid,)).fetchone()
                for d in self.dbs
            ]
            kind = "added" if not old else "removed" if not new else "modified"
            item = {"id": nid, "change": kind}
            if old and new:
                u, v = attributes(self.files[0], old), attributes(self.files[1], new)
                if not moved and encode(u) == encode(v):
                    continue
                item["fields"] = {
                    k: [brief(u.get(k)), brief(v.get(k))]
                    for k in sorted(u.keys() | v.keys())
                    if k not in u or k not in v or u[k] != v[k]
                }
            item.update(
                before=summary(self.lookup[0], old), after=summary(self.lookup[1], new)
            )
            results.append((kind, encode(item)))
        return results


def start_reader(a, b):
    global reader
    reader = Reader(a, b)


def process_batch(items):
    return reader.batch(items)


def differences(a, b, items):
    # Bound in-flight batches, preserve candidate order, and never fork the HTTP server.
    batches = batched(items, 32)
    first = list(next(batched(batches, 8), ()))
    if len(first) < 8:
        with contextlib.closing(Reader(a, b)) as local:
            for batch in first:
                yield from local.batch(batch)
        return
    with ProcessPoolExecutor(
        max_workers=2,
        mp_context=multiprocessing.get_context("spawn"),
        initializer=start_reader,
        initargs=(a, b),
    ) as pool:
        from collections import deque
        from itertools import chain

        queue = deque()
        for batch in chain(first, batches):
            queue.append(pool.submit(process_batch, batch))
            if len(queue) >= 4:
                yield from queue.popleft().result()
        while queue:
            yield from queue.popleft().result()


def filtered(source, ids):
    selected = set(ids)
    with contextlib.closing(
        sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)
    ) as db:
        for (data,) in db.execute("SELECT data FROM changes ORDER BY seq"):
            item = json.loads(data)
            if item["id"] in selected or any(
                nid in selected
                for side in ("before", "after")
                if item[side]
                for nid, _ in item[side]["path"]
            ):
                yield item["change"], data


def compare(a, b, dest, ids=(), source=None):
    db = connect(a)
    db.execute(
        "ATTACH DATABASE ? AS other", ("file:" + str(b / "index.db") + "?mode=ro",)
    )
    db.execute("PRAGMA other.cache_size=-4096")
    overlay(db, b, "other", "rhs")
    right = connect(b)
    out = sqlite3.connect(dest)
    try:
        out.execute("CREATE TABLE changes(seq INTEGER PRIMARY KEY, data BLOB)")
        ranges = [scope(d, ids) for d in (db, right)]
        for i in ids:
            if not any(
                d.execute("SELECT 1 FROM nodes WHERE id=?", (i,)).fetchone()
                for d in (db, right)
            ):
                raise ValueError("unknown scope")
        counts = {"added": 0, "removed": 0, "modified": 0}
        coverage = [
            sum(end - start + 1 for start, end in intervals) for intervals in ranges
        ]
        items = candidates(db, ranges, (a / "index.db").samefile(b / "index.db"))
        rows = filtered(source, ids) if source else differences(a, b, items)
        for kind, data in rows:
            counts[kind] += 1
            out.execute("INSERT INTO changes(data) VALUES (?)", (data,))
        out.commit()
        return dict(counts, coverage=coverage, scope=list(ids), complete=True)
    finally:
        db.close()
        right.close()
        out.close()

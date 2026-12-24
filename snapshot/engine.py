"""Immutable, versioned snapshots. Never build a document tree in RAM."""

import atexit
import contextlib
import gzip
import hashlib
import json
import multiprocessing
import os
import shutil
import sqlite3
import struct
import subprocess
import threading
import time
import urllib.request
from array import array
from concurrent.futures import ProcessPoolExecutor
from functools import lru_cache
from itertools import batched

RESERVE = 3 << 30
MAX_FILE = 768 << 20
CHUNK = 128 << 10

_JSON_ENCODE = json.JSONEncoder(
    ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
).encode


def encode(obj):
    return _JSON_ENCODE(obj).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


class _FigscanClient:
    """Persistent Go figscan serve helper: eliminates subprocess spawn and index reload overhead."""

    def __init__(self):
        self._lock = threading.Lock()
        self._proc = None
        self._bin = None

    def _close_locked(self):
        if self._proc is not None:
            try:
                if self._proc.stdin:
                    self._proc.stdin.close()
                self._proc.wait(timeout=2)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
            self._bin = None

    def close(self):
        with self._lock:
            self._close_locked()

    def _ensure_locked(self):
        binary = os.environ.get("FIGSCAN", "/app/figscan")
        if (
            self._proc is not None
            and self._bin == binary
            and self._proc.poll() is None
        ):
            return self._proc
        self._close_locked()
        self._proc = subprocess.Popen(
            [binary, "serve"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env={"GOMAXPROCS": "2", "GOMEMLIMIT": "48MiB"},
        )
        self._bin = binary
        return self._proc

    def call(self, op, params):
        payload = (
            json.dumps({"op": op, "params": params}, separators=(",", ":")) + "\n"
        ).encode()
        with self._lock:
            for attempt in range(2):
                proc = self._ensure_locked()
                try:
                    proc.stdin.write(payload)
                    proc.stdin.flush()
                    line = proc.stdout.readline()
                    if not line:
                        raise BrokenPipeError("figscan serve closed")
                    resp = json.loads(line.decode())
                    return (
                        bool(resp.get("ok")),
                        int(resp.get("code", 1)),
                        resp.get("result"),
                        resp.get("error", ""),
                    )
                except (BrokenPipeError, OSError):
                    self._close_locked()
                    if attempt == 1:
                        raise


_figscan = _FigscanClient()
atexit.register(_figscan.close)


def _figscan_call(op, params):
    return _figscan.call(op, params)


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


_BIN_HDR = struct.Struct("<BBBBIIIQQQQIIII")  # 64 bytes


def _read_exact(pipe, n):
    data = pipe.read(n)
    if len(data) != n:
        return None
    return data


def index_file(raw, db, version, base=None):
    """Pipe compact binary postorder records into a single SQLite transaction."""
    db.executescript("""
        PRAGMA journal_mode=OFF;
        PRAGMA synchronous=OFF;
        PRAGMA cache_size=-4096;
        PRAGMA temp_store=FILE;
        CREATE TABLE nodes(pos INTEGER PRIMARY KEY, endpos INTEGER, id TEXT NOT NULL,
            parent INTEGER, name TEXT, kind TEXT, hash BLOB, start INTEGER,
            prefix_end INTEGER, suffix_start INTEGER, stop INTEGER, children BLOB);
    """)
    use_sha = False
    base_map = None
    if base:
        row_h = base.execute("SELECT length(hash) FROM nodes LIMIT 1").fetchone()
        use_sha = bool(row_h and row_h[0] == 32)
        size = base.execute("SELECT endpos FROM nodes WHERE pos=1").fetchone()[0]
        missing = -(1 << 63)
        shifts = array("q", [missing]) * (size + 1)
        shifts[0] = 0
        structural = False
        layout_rows = []
        db.execute("CREATE TABLE shifts(pos INTEGER PRIMARY KEY, delta INTEGER)")
        # Sequential scan once instead of N individual B-tree lookups.
        base_map = {
            r[0]: r[1:]
            for r in base.execute(
                "SELECT id,pos,endpos,parent,hash,start,prefix_end,suffix_start,stop FROM nodes"
            )
        }
    pages = []
    meta = None
    count = 0

    def rows(pipe):
        nonlocal meta, count, structural
        unpack = _BIN_HDR.unpack
        read_exact = _read_exact
        while True:
            tag = pipe.read(1)
            if not tag:
                return
            t = tag[0]
            if t == 2:
                raw_len = read_exact(pipe, 4)
                if not raw_len:
                    return
                mlen = struct.unpack("<I", raw_len)[0]
                mdata = read_exact(pipe, mlen)
                if mdata:
                    meta = json.loads(mdata.decode())
                return
            if t != 1:
                return
            hdr = read_exact(pipe, 63)
            if not hdr:
                return
            (
                _,
                hlen,
                has_ch,
                _,
                pos,
                last,
                parent,
                start,
                left,
                right,
                end,
                id_len,
                name_len,
                kind_len,
                ch_len,
            ) = unpack(tag + hdr)
            body = read_exact(pipe, hlen + id_len + name_len + kind_len + ch_len)
            if body is None:
                return
            o = hlen
            checksum = body[:o]
            nid = body[o : o + id_len].decode()
            o += id_len
            name = body[o : o + name_len].decode()
            o += name_len
            kind = body[o : o + kind_len].decode()
            o += kind_len
            children = body[o:] if has_ch else None

            if parent == 1:
                pages.append({"id": nid, "name": name, "nodes": last - pos + 1})
            count += 1
            if base:
                prior = base_map.get(nid)
                shift = start - prior[4] if prior else 0
                if not structural and (
                    not prior or prior[:3] != (pos, last, parent or None)
                ):
                    structural = True
                    db.execute(
                        """CREATE TABLE layout(pos INTEGER PRIMARY KEY,endpos INTEGER,
                           id TEXT,parent INTEGER,basepos INTEGER,shift INTEGER)"""
                    )
                    layout_rows.extend(
                        (p, e, i, parent_pos, p, shifts[p])
                        for p, e, i, parent_pos in base.execute(
                            "SELECT pos,endpos,id,parent FROM nodes"
                        )
                        if shifts[p] != missing
                    )
                if structural:
                    layout_rows.append(
                        (
                            pos,
                            last,
                            nid,
                            parent or None,
                            prior[0] if prior else None,
                            shift,
                        )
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
                children,
            )

    cmd = [os.environ.get("FIGSCAN", "/app/figscan"), "--bin"]
    if use_sha:
        cmd.append("--sha256")
    with (
        raw.open("rb") as src,
        subprocess.Popen(
            cmd,
            stdin=src,
            stdout=subprocess.PIPE,
            env={"GOMAXPROCS": "2", "GOMEMLIMIT": "64MiB"},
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
            db.executemany("INSERT INTO layout VALUES(?,?,?,?,?,?)", layout_rows)
            db.execute("CREATE UNIQUE INDEX layout_ids ON layout(id)")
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
        d = row["data"]
        return json.loads(d.decode() if isinstance(d, (bytes, bytearray)) else d)
    shift = row["displacement"] if "displacement" in row.keys() else 0  # noqa: SIM118
    raw.seek(row["start"] + shift)
    data = raw.read(row["prefix_end"] - row["start"])
    if row["suffix_start"] < row["stop"]:
        raw.seek(row["suffix_start"] + shift)
        data += raw.read(row["stop"] - row["suffix_start"])
    node = json.loads(data.decode())
    if row["children"] is not None:
        ch = row["children"]
        node["children"] = json.loads(
            ch.decode() if isinstance(ch, (bytes, bytearray)) else ch
        )
    return node


def build_index(tmp, version):
    """Link to one immutable full checkpoint, never to a chain of deltas."""
    raw = tmp / "file.json"
    index = tmp / "index.db"
    index_idx = tmp / "index.idx"
    delta = tmp / "delta.db"
    delta_idx = tmp / "delta.idx"
    bases = [
        v
        for v in tmp.parent.iterdir()
        if v.name.isdecimal() and (v / "index.db").is_file()
    ]
    if bases:
        # Prefer full checkpoints (matching file.json + index.idx) for zero-parse memcmp skip.
        full_bases = [
            v
            for v in bases
            if (v / "index.idx").is_file() and not (v / "delta.db").exists()
        ]
        idx_bases = [v for v in bases if (v / "index.idx").is_file()]
        if full_bases:
            cand_dir = max(full_bases, key=lambda v: v.stat().st_mtime_ns)
            use_base_raw = True
        elif idx_bases:
            cand_dir = max(idx_bases, key=lambda v: v.stat().st_mtime_ns)
            use_base_raw = False
        else:
            cand_dir = max(bases, key=lambda v: v.stat().st_mtime_ns)
            use_base_raw = False

        if (cand_dir / "index.idx").is_file():
            try:
                os.link(cand_dir / "index.db", index)
                os.link(cand_dir / "index.idx", index_idx)
            except OSError:
                index.unlink(missing_ok=True)
                index_idx.unlink(missing_ok=True)
            else:
                params = {
                    "raw": str(raw),
                    "outDb": str(delta),
                    "deltaIdx": str(delta_idx),
                    "baseIdx": str(cand_dir / "index.idx"),
                    "version": version,
                }
                if use_base_raw and (cand_dir / "file.json").is_file():
                    params["baseRaw"] = str(cand_dir / "file.json")
                ok, code, res, err = _figscan_call("index", params)
                if ok:
                    return res
                index.unlink(missing_ok=True)
                index_idx.unlink(missing_ok=True)
                delta.unlink(missing_ok=True)
                delta_idx.unlink(missing_ok=True)
                if code != 2:
                    raise ValueError(err or "wrong version or incomplete file")
        else:
            # Legacy v5 checkpoint without index.idx
            candidate = cand_dir / "index.db"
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
                    index.unlink(missing_ok=True)
                    delta.unlink(missing_ok=True)

    # Full index built directly in Go (writes both SQLite index.db and binary index.idx).
    ok, _, res, err = _figscan_call(
        "index",
        {
            "raw": str(raw),
            "outDb": str(index),
            "outIdx": str(index_idx),
            "version": version,
        },
    )
    if not ok:
        index.unlink(missing_ok=True)
        index_idx.unlink(missing_ok=True)
        raise ValueError(err or "wrong version or incomplete file")
    return res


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


def has_spans(db, schema):
    return (
        db.execute(
            f"SELECT 1 FROM {schema}_edits.sqlite_master WHERE name='spans'"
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
    if has_spans(db, schema):
        db.execute(
            f"""CREATE TEMP VIEW {view} AS
            SELECT pos,endpos,id,parent,name,kind,hash,start,prefix_end,
                   suffix_start,stop,children,0 AS displacement
            FROM {edits}.nodes
            UNION ALL
            SELECT n.pos+(s.pos-s.base_pos) AS pos,
                   n.endpos+(s.pos-s.base_pos) AS endpos,
                   n.id,
                   CASE WHEN n.pos=s.base_pos THEN s.root_parent
                        ELSE n.parent+(s.pos-s.base_pos) END AS parent,
                   n.name,n.kind,n.hash,n.start,n.prefix_end,
                   n.suffix_start,n.stop,n.children,s.shift AS displacement
            FROM {schema}.nodes n
            JOIN {edits}.spans s ON s.base_pos=(
                SELECT base_pos FROM {edits}.spans
                WHERE base_pos<=n.pos ORDER BY base_pos DESC LIMIT 1
            ) AND n.pos<=s.base_end"""
        )
        return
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
        db.execute(
            f"""CREATE TEMP VIEW {view} AS
            SELECT l.pos,l.endpos,l.id,l.parent,{columns},
                   CASE WHEN e.pos IS NULL THEN l.shift ELSE 0 END AS displacement
            FROM {edits}.layout l LEFT JOIN {schema}.nodes n ON n.pos=l.basepos
            LEFT JOIN {edits}.nodes e ON e.pos=l.pos"""
        )
        return
    db.execute(
        f"""CREATE TEMP VIEW {view} AS SELECT n.pos,n.endpos,n.id,n.parent,{columns},
      CASE WHEN e.pos IS NULL THEN COALESCE((SELECT delta FROM {edits}.shifts
          WHERE pos<=n.pos ORDER BY pos DESC LIMIT 1),0) ELSE 0 END AS displacement
      FROM {schema}.nodes n LEFT JOIN {edits}.nodes e ON n.pos=e.pos"""
    )


def connect(path):
    db = sqlite3.connect((path / "index.db").resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA cache_size=-4096")
    overlay(db, path, "main", "nodes")
    return db


def _db_has_main_spans(db):
    edits = any(r[1] == "main_edits" for r in db.execute("PRAGMA database_list"))
    return edits and has_spans(db, "main")


def lookup_pos_meta(db, pos, spans_mode=None):
    """O(log N) lookup of (parent, id, name) by pos, even on span-based structural deltas."""
    if spans_mode is None:
        spans_mode = _db_has_main_spans(db)
    if not spans_mode:
        return db.execute(
            "SELECT parent,id,name FROM nodes WHERE pos=?", (pos,)
        ).fetchone()
    row = db.execute(
        "SELECT parent,id,name FROM main_edits.nodes WHERE pos=?", (pos,)
    ).fetchone()
    if row is not None:
        return row
    sp = db.execute(
        "SELECT pos,endpos,base_pos,root_parent FROM main_edits.spans WHERE pos<=? ORDER BY pos DESC LIMIT 1",
        (pos,),
    ).fetchone()
    if sp is None or pos > sp[1]:
        return None
    bpos = sp[2] + (pos - sp[0])
    base_row = db.execute(
        "SELECT parent,id,name FROM main.nodes WHERE pos=?", (bpos,)
    ).fetchone()
    if base_row is None:
        return None
    parent = sp[3] if bpos == sp[2] else base_row[0] + (sp[0] - sp[2])
    return (parent, base_row[1], base_row[2])


def scope(db, ids):
    if not ids:
        if _db_has_main_spans(db):
            r = db.execute("SELECT endpos FROM main_edits.nodes WHERE pos=1").fetchone()
            if r is not None:
                return [(1, r[0])]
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
            sql = (
                f"SELECT n.id FROM ({query}) c JOIN main.nodes n ON n.pos=c.pos "
                "ORDER BY c.pos"
            )
            for interval in ranges[0]:
                for (nid,) in db.execute(sql, interval):
                    yield (nid, False)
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
    spans_mode = _db_has_main_spans(db)

    @lru_cache(maxsize=4096)
    def get(pos):
        parent, nid, name = lookup_pos_meta(db, pos, spans_mode)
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
    needles = [f'"{nid}"'.encode() for nid in selected]
    with contextlib.closing(
        sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)
    ) as db:
        for (data,) in db.execute("SELECT data FROM changes ORDER BY seq"):
            if needles and not any(nd in data for nd in needles):
                continue
            item = json.loads(data.decode())
            if item["id"] in selected or any(
                nid in selected
                for side in ("before", "after")
                if item[side]
                for nid, _ in item[side]["path"]
            ):
                yield item["change"], data


def compare(a, b, dest, ids=(), source=None):
    # Ultra-fast Go path when both versions have binary sidecar indexes.
    has_idx = (a / "index.idx").is_file() and (b / "index.idx").is_file()
    if source is not None and has_idx:
        ok, code, res, err = _figscan_call(
            "filter",
            {
                "a": str(a),
                "b": str(b),
                "source": str(source),
                "out": str(dest),
                "ids": list(ids),
            },
        )
        if ok:
            return res
        if code == 3:
            raise ValueError("unknown scope")
        raise RuntimeError(err or "filter failed")
    if source is None and has_idx:
        ok, code, res, err = _figscan_call(
            "diff",
            {
                "a": str(a),
                "b": str(b),
                "out": str(dest),
                "ids": list(ids),
            },
        )
        if ok:
            return res
        if code == 3:
            raise ValueError("unknown scope")
        raise RuntimeError(err or "diff failed")

    # Optimized SQLite/Python fallback for legacy v4/v5 indexes without index.idx.
    db = connect(a)
    right = connect(b)
    out = sqlite3.connect(dest)
    try:
        out.executescript(
            "PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; "
            "CREATE TABLE changes(seq INTEGER PRIMARY KEY, data BLOB);"
        )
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
        if source:
            rows = filtered(source, ids)
        else:
            db.execute(
                "ATTACH DATABASE ? AS other",
                ("file:" + str(b / "index.db") + "?mode=ro",),
            )
            db.execute("PRAGMA other.cache_size=-4096")
            overlay(db, b, "other", "rhs")
            items = candidates(db, ranges, (a / "index.db").samefile(b / "index.db"))
            rows = differences(a, b, items)

        def emit():
            for kind, data in rows:
                counts[kind] += 1
                yield (data,)

        out.executemany("INSERT INTO changes(data) VALUES (?)", emit())
        out.commit()
        return dict(counts, coverage=coverage, scope=list(ids), complete=True)
    finally:
        db.close()
        right.close()
        out.close()

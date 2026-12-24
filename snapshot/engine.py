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


INDEX_FORMAT_VERSION = 2
IDX_MAGIC = b"FGIDX002"
DLT_MAGIC = b"FGDLT002"
INDEX_GEN_FILE = "index.gen"
_UPGRADE_TMP_PREFIX = ".upgrade.tmp."
_GEN_DIR_PREFIX = ".idxgen."
_GEN_PTR_TMP_PREFIX = ".index.gen.tmp."
_MIRROR_TMP_PREFIX = ".mirror."
_INFO_TMP_PREFIX = ".info.json.tmp."
_upgrade_locks_guard = threading.Lock()
_upgrade_locks = {}


def _auto_migrate_enabled():
    return os.environ.get("FIGMA_AUTO_MIGRATE", "1") != "0"


def _read_magic(path, size=8):
    try:
        with path.open("rb") as f:
            return f.read(size)
    except OSError:
        return b""


def _write_file_durable(path, data):
    with path.open("wb") as f:
        f.write(data)
        f.flush()


def _read_index_gen(path):
    """Parse index.gen atomic pointer -> (gen_dir_name, has_delta) or None."""
    ptr = path / INDEX_GEN_FILE
    try:
        raw = ptr.read_bytes()
    except OSError:
        return None
    try:
        meta = json.loads(raw.decode())
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(meta, dict):
        return None
    gen_name = meta.get("dir")
    has_delta = meta.get("hasDelta")
    if (
        meta.get("format") != INDEX_FORMAT_VERSION
        or not isinstance(gen_name, str)
        or not gen_name.startswith(_GEN_DIR_PREFIX)
        or "/" in gen_name
        or "\\" in gen_name
        or ".." in gen_name
        or not isinstance(has_delta, bool)
    ):
        return None
    return (gen_name, has_delta)


def _gen_dir_valid(gen_dir, has_delta):
    """Verify a generation directory contains a complete, valid v2 index set."""
    if not gen_dir.is_dir():
        return False
    idx_db = gen_dir / "index.db"
    idx_bin = gen_dir / "index.idx"
    try:
        if not idx_db.is_file() or idx_db.stat().st_size <= 0:
            return False
    except OSError:
        return False
    if _read_magic(idx_bin) != IDX_MAGIC:
        return False
    dlt_db = gen_dir / "delta.db"
    dlt_bin = gen_dir / "delta.idx"
    if has_delta:
        try:
            if not dlt_db.is_file() or dlt_db.stat().st_size <= 0:
                return False
        except OSError:
            return False
        if _read_magic(dlt_bin) != DLT_MAGIC:
            return False
    elif dlt_db.exists():
        return False
    return True


def _resolve_index_dir(path, gen=None):
    """Resolve active index directory for a version directory given parsed index.gen."""
    if gen is not None:
        gen_dir = path / gen[0]
        if _gen_dir_valid(gen_dir, gen[1]):
            return gen_dir
    return path


def active_index_dir(path):
    """Return the active immutable index directory (generation subdir if upgraded, else path)."""
    return _resolve_index_dir(path, _read_index_gen(path))


def is_delta_dir(path):
    """Return True if the version directory's active index is a delta."""
    gen = _read_index_gen(path)
    if gen is not None and _gen_dir_valid(path / gen[0], gen[1]):
        return gen[1]
    return (path / "delta.db").exists()


def has_current_idx(path):
    """Return True iff path holds a complete, current-format (v2) sidecar index."""
    gen = _read_index_gen(path)
    if gen is not None:
        return _gen_dir_valid(path / gen[0], gen[1])
    idx_db = path / "index.db"
    idx = path / "index.idx"
    if not idx_db.is_file() or not idx.is_file() or _read_magic(idx) != IDX_MAGIC:
        return False
    if (path / "delta.db").exists():
        dlt = path / "delta.idx"
        if not dlt.is_file() or _read_magic(dlt) != DLT_MAGIC:
            return False
    return True


def needs_upgrade(path):
    """Return True if version directory is a legacy or incomplete cache upgradeable from file.json."""
    return (
        path.is_dir()
        and (path / "file.json").is_file()
        and (active_index_dir(path) / "index.db").is_file()
        and not has_current_idx(path)
    )


def _sync_top_level_links(path, gen_dir, has_delta):
    """Best-effort post-commit hard-link mirror from immutable gen_dir to top-level path.

    Always runs AFTER index.gen is atomically committed so any OSError (e.g. ENOSPC)
    or crash during mirroring cannot affect reader consistency: all readers resolve
    index.gen -> gen_dir. Mirroring reclaims superseded legacy inodes on disk and
    preserves top-level hard-link visibility between shared checkpoints.
    """
    files = ("index.db", "index.idx") + (("delta.db", "delta.idx") if has_delta else ())
    pid = os.getpid()
    tid = threading.get_ident()
    for fname in files:
        src = gen_dir / fname
        dst = path / fname
        if not src.is_file():
            continue
        try:
            if dst.exists() and dst.samefile(src):
                continue
        except OSError:
            pass
        tmp = path / f"{_MIRROR_TMP_PREFIX}{fname}.{pid}.{tid}"
        try:
            tmp.unlink(missing_ok=True)
            os.link(src, tmp)
            os.replace(tmp, dst)
        except OSError:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
    if not has_delta:
        for stale in ("delta.db", "delta.idx"):
            with contextlib.suppress(OSError):
                (path / stale).unlink(missing_ok=True)


def cleanup_upgrade_temps(path):
    """Remove leftover crash-interrupted temp files and unreferenced generation directories."""
    if not path.is_dir():
        return 0
    active_gen = None
    gen = _read_index_gen(path)
    if gen is not None and _gen_dir_valid(path / gen[0], gen[1]):
        active_gen = gen[0]
        # Finish any post-commit top-level hard-link sync interrupted by a prior crash/ENOSPC.
        _sync_top_level_links(path, path / active_gen, gen[1])
    elif (path / INDEX_GEN_FILE).exists() and (path / "index.db").is_file():
        # Corrupt or dangling index.gen with intact legacy index.db: discard invalid pointer.
        with contextlib.suppress(OSError):
            (path / INDEX_GEN_FILE).unlink(missing_ok=True)

    removed = 0
    try:
        entries = list(path.iterdir())
    except OSError:
        return 0
    for entry in entries:
        name = entry.name
        is_temp = (
            name.startswith(_UPGRADE_TMP_PREFIX)
            or name.startswith(_GEN_PTR_TMP_PREFIX)
            or name.startswith(_MIRROR_TMP_PREFIX)
            or name.startswith(_INFO_TMP_PREFIX)
        )
        is_stale_gen = name.startswith(_GEN_DIR_PREFIX) and name != active_gen
        if is_temp or is_stale_gen:
            try:
                if entry.is_dir():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink(missing_ok=True)
                removed += 1
            except OSError:
                pass
    return removed


def _get_upgrade_lock(path):
    key = os.fspath(path.resolve())
    with _upgrade_locks_guard:
        lk = _upgrade_locks.get(key)
        if lk is None:
            lk = threading.Lock()
            _upgrade_locks[key] = lk
        return lk


def _version_from_dir(path):
    info_path = path / "info.json"
    if info_path.is_file():
        try:
            ver = json.loads(info_path.read_bytes().decode()).get("version")
            if isinstance(ver, str) and ver:
                return ver
        except (ValueError, OSError):
            pass
    if path.name.isdecimal():
        return path.name
    return None


def upgrade_version_dir(path, base_dir=None, min_free=None):
    """Atomically and idempotently upgrade a legacy version dir from its local file.json.

    Uses generation-directory staging (.idxgen.*) + single POSIX-atomic os.replace()
    on index.gen so the entire index set (index.db, index.idx, delta.db, delta.idx)
    switches in one indivisible step:
    - Never touches Figma API.
    - Deduplicates concurrent upgrades of the same directory via per-path lock.
    - Never mutates existing legacy index files before index.gen commits; any error
      (ENOSPC, EIO, permission error, SIGKILL) leaves the legacy cache immediately
      readable without requiring a retry.
    - Preserves hard-link sharing with base checkpoints and existing legacy deltas.
    - Preserves original directory mtime so background migration does not skew LRU TTL.
    """
    if has_current_idx(path):
        gen = _read_index_gen(path)
        if gen is not None and os.access(path, os.W_OK):
            with _get_upgrade_lock(path):
                _sync_top_level_links(path, path / gen[0], gen[1])
        return {"upgraded": False, "alreadyCurrent": True}
    raw = path / "file.json"
    if not raw.is_file() or not (active_index_dir(path) / "index.db").is_file():
        return {"upgraded": False, "reason": "missing_source"}
    if not os.access(path, os.W_OK):
        return {"upgraded": False, "reason": "readonly"}

    lk = _get_upgrade_lock(path)
    with lk:
        if has_current_idx(path):
            gen = _read_index_gen(path)
            if gen is not None:
                _sync_top_level_links(path, path / gen[0], gen[1])
            return {"upgraded": False, "alreadyCurrent": True}
        cleanup_upgrade_temps(path)
        if not raw.is_file() or not (active_index_dir(path) / "index.db").is_file():
            return {"upgraded": False, "reason": "missing_source"}
        try:
            orig_dir_stat = path.stat()
            raw_size = raw.stat().st_size
            free_bytes = shutil.disk_usage(path).free
        except OSError as exc:
            return {"upgraded": False, "reason": "stat_failed", "error": str(exc)}

        need_free = max(min_free if min_free is not None else 0, raw_size + (8 << 20))
        if free_bytes < need_free:
            return {"upgraded": False, "reason": "low_disk"}

        version = _version_from_dir(path)
        if not version:
            return {"upgraded": False, "reason": "unknown_version"}

        is_delta = is_delta_dir(path)
        pid = os.getpid()
        tid = threading.get_ident()
        gen_name = f"{_GEN_DIR_PREFIX}{time.time_ns()}.{pid}.{tid}"
        gen_dir = path / gen_name
        tmp_ptr = path / f"{_GEN_PTR_TMP_PREFIX}{pid}.{tid}"
        tmp_info = path / f"{_INFO_TMP_PREFIX}{pid}.{tid}"
        committed = False
        shutil.rmtree(gen_dir, ignore_errors=True)
        try:
            gen_dir.mkdir()
            started = time.monotonic()
            res = None
            built_as_delta = False

            if is_delta:
                # Try upgrading legacy delta against an already-current v2 full checkpoint.
                cand = None
                if (
                    base_dir is not None
                    and base_dir != path
                    and has_current_idx(base_dir)
                    and not is_delta_dir(base_dir)
                ):
                    cand = base_dir
                elif path.parent.is_dir():
                    full_v2 = [
                        v
                        for v in path.parent.iterdir()
                        if v != path
                        and v.is_dir()
                        and v.name.isdecimal()
                        and not is_delta_dir(v)
                        and has_current_idx(v)
                    ]
                    if full_v2:
                        cand = max(full_v2, key=lambda v: v.stat().st_mtime_ns)
                if cand is not None:
                    cand_idx = active_index_dir(cand)
                    try:
                        os.link(cand_idx / "index.db", gen_dir / "index.db")
                        os.link(cand_idx / "index.idx", gen_dir / "index.idx")
                    except OSError:
                        (gen_dir / "index.db").unlink(missing_ok=True)
                        (gen_dir / "index.idx").unlink(missing_ok=True)
                    else:
                        params = {
                            "raw": str(raw),
                            "outDb": str(gen_dir / "delta.db"),
                            "deltaIdx": str(gen_dir / "delta.idx"),
                            "baseIdx": str(cand_idx / "index.idx"),
                            "version": version,
                        }
                        if (cand / "file.json").is_file():
                            params["baseRaw"] = str(cand / "file.json")
                        ok, code, r, err = _figscan_call("index", params)
                        if ok:
                            res = r
                            built_as_delta = True
                        else:
                            (gen_dir / "index.db").unlink(missing_ok=True)
                            (gen_dir / "index.idx").unlink(missing_ok=True)
                            (gen_dir / "delta.db").unlink(missing_ok=True)
                            (gen_dir / "delta.idx").unlink(missing_ok=True)
                            if code != 2:
                                return {
                                    "upgraded": False,
                                    "reason": "index_failed",
                                    "error": err,
                                }

            if res is None:
                ok, _, r, err = _figscan_call(
                    "index",
                    {
                        "raw": str(raw),
                        "outDb": str(gen_dir / "index.db"),
                        "outIdx": str(gen_dir / "index.idx"),
                        "version": version,
                    },
                )
                if not ok:
                    return {"upgraded": False, "reason": "index_failed", "error": err}
                res = r

            if not _gen_dir_valid(gen_dir, built_as_delta):
                return {
                    "upgraded": False,
                    "reason": "validation_failed",
                    "error": "staged generation incomplete",
                }

            # Single POSIX-atomic commit point: switches the entire index set at once.
            ptr_payload = encode(
                {
                    "format": INDEX_FORMAT_VERSION,
                    "dir": gen_name,
                    "hasDelta": built_as_delta,
                }
            )
            _write_file_durable(tmp_ptr, ptr_payload)
            os.replace(tmp_ptr, path / INDEX_GEN_FILE)
            committed = True

            # Update info.json atomically (best-effort after index.gen commit).
            upgrade_ms = round((time.monotonic() - started) * 1000)
            info_path = path / "info.json"
            existing = {}
            if info_path.is_file():
                with contextlib.suppress(ValueError, OSError):
                    existing = json.loads(info_path.read_bytes().decode())
            existing.update(
                version=res.get("version", version),
                lastModified=res.get("lastModified", existing.get("lastModified", "")),
                indexMode=res.get("indexMode", "full"),
                reusedNodes=res.get("reusedNodes", 0),
                nodes=res.get("nodes", existing.get("nodes", 0)),
                pages=res.get("pages", existing.get("pages", [])),
                indexFormat=INDEX_FORMAT_VERSION,
                upgradedFromLegacy=True,
                upgradeMs=upgrade_ms,
            )
            try:
                _write_file_durable(tmp_info, encode(existing))
                os.replace(tmp_info, info_path)
            except OSError:
                with contextlib.suppress(OSError):
                    tmp_info.unlink(missing_ok=True)

            # Mirror hard links to top level AFTER commit so old legacy inodes are freed
            # and external hard-link checks see shared inodes, without risking consistency.
            _sync_top_level_links(path, gen_dir, built_as_delta)
            cleanup_upgrade_temps(path)

            # Restore directory mtime AFTER cleanup so background upgrade does not distort LRU expiry.
            with contextlib.suppress(OSError):
                os.utime(path, ns=(orig_dir_stat.st_atime_ns, orig_dir_stat.st_mtime_ns))

            return {
                "upgraded": True,
                "indexMode": res.get("indexMode", "full"),
                "reusedNodes": res.get("reusedNodes", 0),
                "upgradeMs": upgrade_ms,
            }
        except OSError as exc:
            return {"upgraded": False, "reason": "os_error", "error": str(exc)}
        finally:
            with contextlib.suppress(OSError):
                tmp_ptr.unlink(missing_ok=True)
            with contextlib.suppress(OSError):
                tmp_info.unlink(missing_ok=True)
            if not committed and gen_dir.exists():
                shutil.rmtree(gen_dir, ignore_errors=True)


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
        if v.name.isdecimal() and (active_index_dir(v) / "index.db").is_file()
    ]
    if bases:
        # Prefer current v2 full checkpoints (matching file.json + index.idx) for zero-parse memcmp skip.
        full_v2 = [
            v
            for v in bases
            if has_current_idx(v) and not is_delta_dir(v)
        ]
        any_v2 = [v for v in bases if has_current_idx(v)]
        cand_dir = None
        use_base_raw = False
        if full_v2:
            cand_dir = max(full_v2, key=lambda v: v.stat().st_mtime_ns)
            use_base_raw = True
        elif any_v2:
            cand_dir = max(any_v2, key=lambda v: v.stat().st_mtime_ns)
            use_base_raw = False
        else:
            # No v2 base yet: try on-demand upgrading the newest writable legacy full checkpoint
            # so this and all subsequent incremental builds run on the fast v2 path.
            legacy_full = sorted(
                (v for v in bases if not is_delta_dir(v)),
                key=lambda v: v.stat().st_mtime_ns,
                reverse=True,
            )
            legacy_order = legacy_full + sorted(
                (v for v in bases if is_delta_dir(v)),
                key=lambda v: v.stat().st_mtime_ns,
                reverse=True,
            )
            cand_dir = legacy_order[0]
            if _auto_migrate_enabled():
                for v in legacy_order:
                    if needs_upgrade(v):
                        up = upgrade_version_dir(v)
                        if up.get("upgraded") or up.get("alreadyCurrent"):
                            cand_dir = v
                            use_base_raw = not is_delta_dir(v)
                            break

        if cand_dir is not None and has_current_idx(cand_dir):
            cand_idx = active_index_dir(cand_dir)
            try:
                os.link(cand_idx / "index.db", index)
                os.link(cand_idx / "index.idx", index_idx)
            except OSError:
                index.unlink(missing_ok=True)
                index_idx.unlink(missing_ok=True)
            else:
                params = {
                    "raw": str(raw),
                    "outDb": str(delta),
                    "deltaIdx": str(delta_idx),
                    "baseIdx": str(cand_idx / "index.idx"),
                    "version": version,
                }
                if use_base_raw and (cand_dir / "file.json").is_file():
                    params["baseRaw"] = str(cand_dir / "file.json")
                ok, code, res, err = _figscan_call("index", params)
                if ok:
                    res["indexFormat"] = INDEX_FORMAT_VERSION
                    return res
                index.unlink(missing_ok=True)
                index_idx.unlink(missing_ok=True)
                delta.unlink(missing_ok=True)
                delta_idx.unlink(missing_ok=True)
                if code != 2:
                    raise ValueError(err or "wrong version or incomplete file")
        elif cand_dir is not None and not _auto_migrate_enabled():
            # Explicit opt-out of auto-migration: keep legacy v5 incremental compatibility.
            candidate = active_index_dir(cand_dir) / "index.db"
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
    res["indexFormat"] = INDEX_FORMAT_VERSION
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
            indexFormat=info.get("indexFormat", INDEX_FORMAT_VERSION),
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


def has_offsets(db, schema):
    return (
        db.execute(
            f"SELECT 1 FROM {schema}_edits.sqlite_master WHERE name='offsets'"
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
    offsets = has_offsets(db, schema)
    if has_spans(db, schema):
        if offsets:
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
                       n.name,n.kind,n.hash,
                       COALESCE(o.start,n.start) AS start,
                       COALESCE(o.prefix_end,n.prefix_end) AS prefix_end,
                       COALESCE(o.suffix_start,n.suffix_start) AS suffix_start,
                       COALESCE(o.stop,n.stop) AS stop,
                       n.children,
                       CASE WHEN o.pos IS NULL THEN s.shift ELSE 0 END AS displacement
                FROM {schema}.nodes n
                JOIN {edits}.spans s ON s.base_pos=(
                    SELECT base_pos FROM {edits}.spans
                    WHERE base_pos<=n.pos ORDER BY base_pos DESC LIMIT 1
                ) AND n.pos<=s.base_end
                LEFT JOIN {edits}.offsets o ON o.pos=n.pos+(s.pos-s.base_pos)"""
            )
            return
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
    if offsets:
        db.execute(
            f"""CREATE TEMP VIEW {view} AS SELECT n.pos,n.endpos,n.id,n.parent,
          CASE WHEN e.pos IS NULL THEN n.name ELSE e.name END AS name,
          CASE WHEN e.pos IS NULL THEN n.kind ELSE e.kind END AS kind,
          CASE WHEN e.pos IS NULL THEN n.hash ELSE e.hash END AS hash,
          CASE WHEN e.pos IS NOT NULL THEN e.start WHEN o.pos IS NOT NULL THEN o.start ELSE n.start END AS start,
          CASE WHEN e.pos IS NOT NULL THEN e.prefix_end WHEN o.pos IS NOT NULL THEN o.prefix_end ELSE n.prefix_end END AS prefix_end,
          CASE WHEN e.pos IS NOT NULL THEN e.suffix_start WHEN o.pos IS NOT NULL THEN o.suffix_start ELSE n.suffix_start END AS suffix_start,
          CASE WHEN e.pos IS NOT NULL THEN e.stop WHEN o.pos IS NOT NULL THEN o.stop ELSE n.stop END AS stop,
          CASE WHEN e.pos IS NULL THEN n.children ELSE e.children END AS children,
          CASE WHEN e.pos IS NOT NULL OR o.pos IS NOT NULL THEN 0 ELSE COALESCE((SELECT delta FROM {edits}.shifts
              WHERE pos<=n.pos ORDER BY pos DESC LIMIT 1),0) END AS displacement
          FROM {schema}.nodes n LEFT JOIN {edits}.nodes e ON n.pos=e.pos
          LEFT JOIN {edits}.offsets o ON n.pos=o.pos"""
        )
        return
    db.execute(
        f"""CREATE TEMP VIEW {view} AS SELECT n.pos,n.endpos,n.id,n.parent,{columns},
      CASE WHEN e.pos IS NULL THEN COALESCE((SELECT delta FROM {edits}.shifts
          WHERE pos<=n.pos ORDER BY pos DESC LIMIT 1),0) ELSE 0 END AS displacement
      FROM {schema}.nodes n LEFT JOIN {edits}.nodes e ON n.pos=e.pos"""
    )


def connect(path):
    last_err = None
    for _ in range(3):
        gen_before = _read_index_gen(path)
        idx_dir = _resolve_index_dir(path, gen_before)
        db = None
        try:
            db = sqlite3.connect(
                (idx_dir / "index.db").resolve().as_uri() + "?mode=ro", uri=True
            )
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA cache_size=-4096")
            overlay(db, idx_dir, "main", "nodes")
        except (sqlite3.OperationalError, OSError) as exc:
            if db is not None:
                with contextlib.suppress(Exception):
                    db.close()
            last_err = exc
            if _read_index_gen(path) != gen_before:
                continue
            raise
        if _read_index_gen(path) == gen_before:
            return db
        db.close()
    if last_err is not None:
        raise last_err
    raise sqlite3.OperationalError("index generation changed concurrently")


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
    spans = {
        s for s in ("main", "other") if s + "_edits" in edits and has_spans(db, s)
    }
    span_tables = {}
    for schema, view in (("main", "nodes"), ("other", "rhs")):
        if schema in spans:
            tbl = f"_cand_{schema}"
            db.execute(f"DROP TABLE IF EXISTS temp.{tbl}")
            db.execute(
                f"CREATE TEMP TABLE {tbl}(pos INTEGER PRIMARY KEY, id TEXT NOT NULL, parent INTEGER, hash BLOB)"
            )
            db.execute(
                f"INSERT INTO {tbl}(pos,id,parent,hash) SELECT pos,id,parent,hash FROM {view}"
            )
            db.execute(f"CREATE UNIQUE INDEX temp.{tbl}_id ON {tbl}(id)")
            span_tables[schema] = tbl

    def table(schema):
        if schema in span_tables:
            return span_tables[schema]
        return schema + "_edits.layout" if schema in layouts else schema + ".nodes"

    if shared and not layouts and not spans:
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
                if schema in span_tables:
                    hashes.append(alias + ".hash")
                elif schema in layouts:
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
    # On-demand upgrade of writable legacy directories (full checkpoints first so deltas link cleanly).
    if _auto_migrate_enabled():
        upgrade_targets = [d for d in (a, b) if needs_upgrade(d)]
        if upgrade_targets:
            upgrade_targets.sort(key=is_delta_dir)
            for d in upgrade_targets:
                upgrade_version_dir(d)

    # Ultra-fast Go path when both versions have current v2 binary sidecar indexes.
    has_idx = has_current_idx(a) and has_current_idx(b)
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
            idx_a = active_index_dir(a)
            idx_b = active_index_dir(b)
            db.execute(
                "ATTACH DATABASE ? AS other",
                ((idx_b / "index.db").resolve().as_uri() + "?mode=ro",),
            )
            db.execute("PRAGMA other.cache_size=-4096")
            overlay(db, idx_b, "other", "rhs")
            items = candidates(
                db, ranges, (idx_a / "index.db").samefile(idx_b / "index.db")
            )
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

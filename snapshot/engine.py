"""Immutable, versioned snapshots. Never build a document tree in RAM."""

import atexit
import contextlib
import errno
import fcntl
import gzip
import hashlib
import json
import multiprocessing
import os
import shutil
import signal
import sqlite3
import stat
import struct
import subprocess
import threading
import time
import urllib.request
import weakref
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


class ScannerKilled(ConnectionError):
    """The OS killed the helper during a request. The cause is unknown."""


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
                    self._proc.wait(timeout=2)
                except Exception:
                    pass
            if self._proc.stdout:
                self._proc.stdout.close()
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
                    # Replaying the same build immediately after SIGKILL can
                    # compound memory pressure. Restart on the next request.
                    if proc.returncode == -signal.SIGKILL:
                        raise ScannerKilled from None
                    if attempt == 1:
                        raise


_figscan = _FigscanClient()
atexit.register(_figscan.close)


def _figscan_call(op, params):
    return _figscan.call(op, params)


def download(path, key, version, token, paths):
    url = f"https://api.figma.com/v1/files/{key}"
    query = [] if version is None else [f"version={version}"]
    if paths:
        query.append("geometry=paths")
    if query:
        url += "?" + "&".join(query)
    req = urllib.request.Request(
        url, headers={"X-Figma-Token": token, "Accept-Encoding": "gzip", "Cache-Control": "no-cache"}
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
_MIRROR_STATE_FILE = ".mirror.active"
_UPGRADE_LOCK_FILE = ".upgrade.lock"
_INFO_TMP_PREFIX = ".info.json.tmp."
_upgrade_locks_guard = threading.Lock()
_upgrade_locks = weakref.WeakValueDictionary()

# Distinct generation states so transient I/O/permission errors never masquerade as missing/corrupt.
_GEN_MISSING = "missing"
_GEN_VALID = "valid"
_GEN_PTR_UNREADABLE = "ptr_unreadable"
_GEN_PTR_CORRUPT = "ptr_corrupt"
_GEN_UNVERIFIABLE = "gen_unverifiable"
_GEN_INVALID = "gen_invalid"


def _auto_migrate_enabled():
    return os.environ.get("FIGMA_AUTO_MIGRATE", "1") != "0"


def _read_magic_strict(path, size=8):
    """Return (bytes, None) if readable, (None, None) if absent, or (None, OSError) on I/O/perm error."""
    try:
        with path.open("rb") as f:
            return f.read(size), None
    except FileNotFoundError:
        return None, None
    except IsADirectoryError:
        return b"", None
    except OSError as exc:
        return None, exc


def _read_magic(path, size=8):
    data, _ = _read_magic_strict(path, size)
    return data if data is not None else b""


def _stat_strict(path):
    """Return (stat_result, None) if present, (None, None) if ENOENT, or (None, OSError) otherwise."""
    try:
        return os.stat(path), None
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, exc


def _write_file_durable(path, data):
    with path.open("wb") as f:
        f.write(data)
        f.flush()


def _parse_pid_from_temp_name(name):
    """Extract embedded PID from names ending in '.<pid>.<tid>' if present."""
    parts = name.rsplit(".", 2)
    if len(parts) == 3 and parts[1].isdecimal() and parts[2].isdecimal():
        return int(parts[1])
    return None


def _pid_is_alive(pid):
    if pid is None or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _validate_gen_dir_state(gen_dir, has_delta):
    """Validate a generation directory -> (_GEN_VALID | _GEN_INVALID | _GEN_UNVERIFIABLE, err)."""
    st_dir, err = _stat_strict(gen_dir)
    if err is not None:
        return _GEN_UNVERIFIABLE, err
    if st_dir is None or not stat.S_ISDIR(st_dir.st_mode):
        return _GEN_INVALID, None

    st_db, err = _stat_strict(gen_dir / "index.db")
    if err is not None:
        return _GEN_UNVERIFIABLE, err
    if st_db is None or not stat.S_ISREG(st_db.st_mode) or st_db.st_size <= 0:
        return _GEN_INVALID, None

    magic, err = _read_magic_strict(gen_dir / "index.idx")
    if err is not None:
        return _GEN_UNVERIFIABLE, err
    if magic != IDX_MAGIC:
        return _GEN_INVALID, None

    st_dlt, err = _stat_strict(gen_dir / "delta.db")
    if err is not None:
        return _GEN_UNVERIFIABLE, err
    if has_delta:
        if st_dlt is None or not stat.S_ISREG(st_dlt.st_mode) or st_dlt.st_size <= 0:
            return _GEN_INVALID, None
        dmagic, err = _read_magic_strict(gen_dir / "delta.idx")
        if err is not None:
            return _GEN_UNVERIFIABLE, err
        if dmagic != DLT_MAGIC:
            return _GEN_INVALID, None
    elif st_dlt is not None:
        return _GEN_INVALID, None
    return _GEN_VALID, None


def _inspect_index_gen(path):
    """Inspect index.gen and its target generation with explicit error states.

    Returns (status, gen_name, has_delta, os_error).
    """
    ptr = path / INDEX_GEN_FILE
    try:
        raw = ptr.read_bytes()
    except FileNotFoundError:
        return _GEN_MISSING, None, None, None
    except OSError as exc:
        return _GEN_PTR_UNREADABLE, None, None, exc
    try:
        meta = json.loads(raw.decode())
    except (ValueError, UnicodeDecodeError):
        return _GEN_PTR_CORRUPT, None, None, None
    if not isinstance(meta, dict):
        return _GEN_PTR_CORRUPT, None, None, None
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
        return _GEN_PTR_CORRUPT, None, None, None
    gstate, gerr = _validate_gen_dir_state(path / gen_name, has_delta)
    return gstate, gen_name, has_delta, gerr


def _read_index_gen(path):
    """Parse index.gen atomic pointer -> (gen_dir_name, has_delta) or None if absent/corrupt.

    Raises OSError on transient/permission errors (EIO, EACCES, EMFILE, ...) so callers
    never confuse an unreadable pointer with a missing pointer.
    """
    state, gen_name, has_delta, err = _inspect_index_gen(path)
    if state == _GEN_VALID:
        return (gen_name, has_delta)
    if state in (_GEN_PTR_UNREADABLE, _GEN_UNVERIFIABLE):
        raise err
    return None


def _gen_dir_valid(gen_dir, has_delta):
    """Verify a generation directory contains a complete, valid v2 index set."""
    state, _ = _validate_gen_dir_state(gen_dir, has_delta)
    return state == _GEN_VALID


def _top_level_consistency(path, check_gens=False):
    """Check whether top-level index files in path are self-consistent and safe to read.

    Returns (kind, os_error) where kind is one of:
      - 'v2': consistent top-level v2 index (with optional matching delta.db+delta.idx)
      - 'legacy': consistent untouched legacy index.db (with optional legacy delta.db, no .idx)
      - 'missing': no top-level index.db
      - 'mixed': partially mirrored or mismatched index.db/index.idx/delta.db/delta.idx
      - 'unverifiable': non-ENOENT OSError while inspecting files
    """
    st_mirror, err = _stat_strict(path / _MIRROR_STATE_FILE)
    if err is not None:
        return "unverifiable", err
    if st_mirror is not None:
        return "mixed", None

    st_idx_db, err = _stat_strict(path / "index.db")
    if err is not None:
        return "unverifiable", err
    if st_idx_db is None or not stat.S_ISREG(st_idx_db.st_mode) or st_idx_db.st_size <= 0:
        return "missing", None

    st_dlt_db, err = _stat_strict(path / "delta.db")
    if err is not None:
        return "unverifiable", err
    has_dlt_db = st_dlt_db is not None and stat.S_ISREG(st_dlt_db.st_mode) and st_dlt_db.st_size > 0
    if st_dlt_db is not None and not has_dlt_db:
        return "mixed", None

    idx_magic, err = _read_magic_strict(path / "index.idx")
    if err is not None:
        return "unverifiable", err
    dlt_magic, err = _read_magic_strict(path / "delta.idx")
    if err is not None:
        return "unverifiable", err

    if idx_magic is not None:
        if idx_magic != IDX_MAGIC:
            return "mixed", None
        if has_dlt_db:
            if dlt_magic != DLT_MAGIC:
                return "mixed", None
        elif dlt_magic is not None:
            return "mixed", None
        kind = "v2"
    else:
        if dlt_magic is not None:
            return "mixed", None
        kind = "legacy"

    if check_gens:
        try:
            entries = list(path.iterdir())
        except OSError as exc:
            return "unverifiable", exc
        for entry in entries:
            if not entry.name.startswith(_GEN_DIR_PREFIX):
                continue
            g_idx, err = _stat_strict(entry / "index.db")
            if err is not None:
                return "unverifiable", err
            if g_idx is None:
                continue
            idx_shared = (
                g_idx.st_dev == st_idx_db.st_dev and g_idx.st_ino == st_idx_db.st_ino
            )
            g_dlt, err = _stat_strict(entry / "delta.db")
            if err is not None:
                return "unverifiable", err
            if g_dlt is not None and has_dlt_db:
                dlt_shared = (
                    g_dlt.st_dev == st_dlt_db.st_dev
                    and g_dlt.st_ino == st_dlt_db.st_ino
                )
                if idx_shared != dlt_shared:
                    return "mixed", None
            elif idx_shared and (g_dlt is not None) != has_dlt_db:
                return "mixed", None
    return kind, None


def _resolve_index_dir(path, gen=None):
    """Resolve active index directory for a version directory given parsed index.gen."""
    if gen is not None:
        gen_dir = path / gen[0]
        state, err = _validate_gen_dir_state(gen_dir, gen[1])
        if state == _GEN_VALID:
            return gen_dir
        if state == _GEN_UNVERIFIABLE:
            raise err
    st_mirror, err = _stat_strict(path / _MIRROR_STATE_FILE)
    if err is not None:
        raise err
    if st_mirror is not None:
        raise OSError(errno.EIO, "incomplete top-level index mirror", os.fspath(path))
    return path


def active_index_dir(path):
    """Return the active immutable index directory (generation subdir if upgraded, else path).

    Raises OSError if index.gen or its active generation cannot be read/verified or if
    falling back to top-level would expose a partially mirrored mixed generation.
    """
    state, gen_name, has_delta, err = _inspect_index_gen(path)
    if state == _GEN_VALID:
        return path / gen_name
    if state in (_GEN_PTR_UNREADABLE, _GEN_UNVERIFIABLE):
        raise err
    if state in (_GEN_PTR_CORRUPT, _GEN_INVALID):
        kind, fb_err = _top_level_consistency(path, check_gens=True)
        if kind == "unverifiable":
            raise fb_err
        if kind in ("v2", "legacy"):
            return path
        raise OSError(
            errno.EIO,
            f"inconsistent index generation ({state}) with {kind} top-level state",
            os.fspath(path),
        )
    # _GEN_MISSING: ensure top-level was not interrupted mid-mirror.
    st_mirror, merr = _stat_strict(path / _MIRROR_STATE_FILE)
    if merr is not None:
        raise merr
    if st_mirror is not None:
        raise OSError(errno.EIO, "incomplete top-level index mirror", os.fspath(path))
    return path


def is_delta_dir(path):
    """Return True if the version directory's active index is a delta."""
    state, gen_name, has_delta, err = _inspect_index_gen(path)
    if state == _GEN_VALID:
        return has_delta
    if state in (_GEN_PTR_UNREADABLE, _GEN_UNVERIFIABLE):
        raise err
    if state in (_GEN_PTR_CORRUPT, _GEN_INVALID):
        kind, fb_err = _top_level_consistency(path, check_gens=True)
        if kind == "unverifiable":
            raise fb_err
        if kind not in ("v2", "legacy"):
            raise OSError(
                errno.EIO,
                f"inconsistent index generation ({state}) with {kind} top-level state",
                os.fspath(path),
            )
    else:
        st_mirror, merr = _stat_strict(path / _MIRROR_STATE_FILE)
        if merr is not None:
            raise merr
        if st_mirror is not None:
            raise OSError(errno.EIO, "incomplete top-level index mirror", os.fspath(path))
    st_dlt, derr = _stat_strict(path / "delta.db")
    if derr is not None:
        raise derr
    return st_dlt is not None


def has_current_idx(path):
    """Return True iff path holds a complete, current-format (v2) sidecar index.

    Raises OSError if index.gen or its target generation is unreadable/unverifiable.
    """
    state, gen_name, has_delta, err = _inspect_index_gen(path)
    if state == _GEN_VALID:
        return True
    if state in (_GEN_PTR_UNREADABLE, _GEN_UNVERIFIABLE):
        raise err
    kind, fb_err = _top_level_consistency(
        path, check_gens=(state in (_GEN_PTR_CORRUPT, _GEN_INVALID))
    )
    if kind == "unverifiable":
        raise fb_err
    if kind == "v2":
        return True
    if kind == "mixed" and state in (_GEN_PTR_CORRUPT, _GEN_INVALID):
        raise OSError(
            errno.EIO,
            f"inconsistent index generation ({state}) with mixed top-level state",
            os.fspath(path),
        )
    return False


def needs_upgrade(path):
    """Return True if version directory is a legacy or incomplete cache upgradeable from file.json."""
    try:
        if not path.is_dir() or not (path / "file.json").is_file():
            return False
        if has_current_idx(path):
            return False
        return (active_index_dir(path) / "index.db").is_file()
    except OSError:
        return False


def _inspect_gen_metadata(gen_dir, has_delta):
    """Derive ground-truth index metadata directly from a committed generation directory."""
    info_in_gen = gen_dir / "info.json"
    try:
        data = json.loads(info_in_gen.read_bytes().decode())
        if isinstance(data, dict) and data.get("indexFormat") == INDEX_FORMAT_VERSION:
            mode = data.get("indexMode")
            if (not has_delta and mode == "full") or (
                has_delta and mode in ("sparse", "structural")
            ):
                return data, True
    except (ValueError, UnicodeDecodeError, OSError):
        pass

    # Reconstruct index metadata from the committed SQLite tables when gen_dir/info.json is absent.
    derived = {"indexFormat": INDEX_FORMAT_VERSION, "upgradedFromLegacy": True}
    with contextlib.closing(
        sqlite3.connect((gen_dir / "index.db").resolve().as_uri() + "?mode=ro", uri=True)
    ) as db:
        overlay(db, gen_dir, "main", "nodes")
        if not has_delta:
            derived["indexMode"] = "full"
            derived["reusedNodes"] = 0
        else:
            if has_spans(db, "main") or has_layout(db, "main"):
                derived["indexMode"] = "structural"
            else:
                derived["indexMode"] = "sparse"
        total_nodes = db.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
        derived["nodes"] = int(total_nodes)
        if has_delta:
            edited = db.execute("SELECT COUNT(*) FROM main_edits.nodes").fetchone()[0]
            derived["reusedNodes"] = max(0, int(total_nodes) - int(edited))
        pages = [
            {"id": nid, "name": name, "nodes": int(endpos) - int(pos) + 1}
            for nid, name, pos, endpos in db.execute(
                "SELECT id,name,pos,endpos FROM nodes WHERE parent=1 ORDER BY pos"
            )
        ]
        derived["pages"] = pages
    return derived, False


def read_version_info(path):
    """Read authoritative info.json for a version directory (prefers active generation info.json)."""
    idx_dir = active_index_dir(path)
    if idx_dir != path:
        gen_info = idx_dir / "info.json"
        try:
            data = json.loads(gen_info.read_bytes().decode())
            if isinstance(data, dict):
                return data
        except (FileNotFoundError, ValueError, UnicodeDecodeError):
            pass
    return json.loads((path / "info.json").read_bytes().decode())


def _info_matches_gen(top_info, gen_info, has_delta):
    if not isinstance(top_info, dict):
        return False
    expected_mode = gen_info.get("indexMode")
    if not has_delta and top_info.get("indexMode") != "full":
        return False
    if has_delta and top_info.get("indexMode") not in ("sparse", "structural"):
        return False
    if expected_mode and top_info.get("indexMode") != expected_mode:
        return False
    if top_info.get("indexFormat") != INDEX_FORMAT_VERSION:
        return False
    for key in ("nodes", "reusedNodes", "pages"):
        if key in gen_info and top_info.get(key) != gen_info[key]:
            return False
    return True


def _sync_top_level_info(path, gen_dir, has_delta):
    """Ensure top-level info.json matches the committed active generation.

    Preserves all business metadata (version, sha256, bytes, downloadMs, geometry, etc.)
    and directory mtime/atime so recovery never distorts LRU TTL. Best-effort on OSError.
    """
    top_info_path = path / "info.json"
    gen_info_path = gen_dir / "info.json"

    try:
        if gen_info_path.is_file() and top_info_path.is_file():
            if top_info_path.samefile(gen_info_path):
                return True
    except OSError:
        pass

    try:
        gen_meta, is_full_info = _inspect_gen_metadata(gen_dir, has_delta)
    except (OSError, sqlite3.Error):
        return False

    existing = {}
    try:
        raw_top = top_info_path.read_bytes()
        parsed = json.loads(raw_top.decode())
        if isinstance(parsed, dict):
            existing = parsed
    except (FileNotFoundError, ValueError, UnicodeDecodeError):
        existing = {}
    except OSError:
        return False

    if _info_matches_gen(existing, gen_meta, has_delta):
        return True

    pid = os.getpid()
    tid = threading.get_ident()
    tmp_info = path / f"{_INFO_TMP_PREFIX}{pid}.{tid}"
    orig_stat = None
    with contextlib.suppress(OSError):
        orig_stat = path.stat()

    try:
        if is_full_info and gen_info_path.is_file():
            # Preserve any extra keys present in top-level info.json that gen_info might lack.
            merged = dict(existing)
            merged.update(gen_meta)
            if merged == gen_meta:
                # Hard-link gen_dir/info.json -> tmp -> os.replace (zero extra blocks, immune to ENOSPC writes).
                try:
                    tmp_info.unlink(missing_ok=True)
                    os.link(gen_info_path, tmp_info)
                    os.replace(tmp_info, top_info_path)
                    return True
                except OSError:
                    with contextlib.suppress(OSError):
                        tmp_info.unlink(missing_ok=True)
            _write_file_durable(tmp_info, encode(merged))
            os.replace(tmp_info, top_info_path)
            return True
        merged = dict(existing)
        merged.update(gen_meta)
        _write_file_durable(tmp_info, encode(merged))
        os.replace(tmp_info, top_info_path)
        return True
    except OSError:
        with contextlib.suppress(OSError):
            tmp_info.unlink(missing_ok=True)
        return False
    finally:
        if orig_stat is not None:
            with contextlib.suppress(OSError):
                os.utime(path, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))


def _sync_top_level_links(path, gen_dir, has_delta):
    """Best-effort post-commit hard-link mirror from immutable gen_dir to top-level path.

    Always runs AFTER index.gen is atomically committed so any OSError (e.g. ENOSPC)
    or crash during mirroring cannot affect reader consistency: all readers resolve
    index.gen -> gen_dir. Writes .mirror.active before mutating top-level files and
    removes it only after every link/unlink succeeds so a crash mid-mirror is always
    detectable and can never cause silent mixed-generation fallback.
    """
    files = ("index.db", "index.idx") + (("delta.db", "delta.idx") if has_delta else ())
    stale_files = () if has_delta else ("delta.db", "delta.idx")

    # Fast check: already fully mirrored and no stale marker?
    marker = path / _MIRROR_STATE_FILE
    all_synced = not marker.exists()
    if all_synced:
        for fname in files:
            src = gen_dir / fname
            dst = path / fname
            try:
                if not (src.is_file() and dst.exists() and dst.samefile(src)):
                    all_synced = False
                    break
            except OSError:
                all_synced = False
                break
        if all_synced:
            for stale in stale_files:
                if (path / stale).exists():
                    all_synced = False
                    break
    if all_synced:
        return True

    pid = os.getpid()
    tid = threading.get_ident()
    try:
        _write_file_durable(marker, gen_dir.name.encode())
    except OSError:
        # Never mutate top-level files if we cannot record the in-flight mirror guard.
        return False

    ok = True
    for fname in files:
        src = gen_dir / fname
        dst = path / fname
        if not src.is_file():
            ok = False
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
            ok = False
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
    for stale in stale_files:
        try:
            (path / stale).unlink(missing_ok=True)
        except OSError:
            ok = False

    if ok:
        with contextlib.suppress(OSError):
            marker.unlink(missing_ok=True)
    return ok


class _PathUpgradeLock:
    """Re-entrant in-process RLock + kernel-enforced cross-process flock(2) on .upgrade.lock.

    - Kernel automatically releases flock on process exit or SIGKILL (zero stale locks).
    - Re-entrant within the same thread (upgrade_version_dir -> cleanup_upgrade_temps never deadlocks).
    - Never unlinks .upgrade.lock so concurrent processes always lock the same inode.
    - Preserves directory atime/mtime if creating .upgrade.lock for the first time.
    """

    def __init__(self, path):
        self._path = path
        self._rlock = threading.RLock()
        self._depth = 0
        self._fd = None

    def acquire(self, blocking=True):
        if not self._rlock.acquire(blocking=blocking):
            return False
        if self._depth > 0:
            self._depth += 1
            return True
        fd = None
        acquired = False
        try:
            lock_path = self._path / _UPGRADE_LOCK_FILE
            orig_stat = None
            with contextlib.suppress(OSError):
                if not lock_path.exists():
                    orig_stat = self._path.stat()
            open_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
            flock_flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
            for _ in range(4):
                fd = os.open(lock_path, open_flags, 0o600)
                fcntl.flock(fd, flock_flags)
                st_fd = os.fstat(fd)
                try:
                    st_path = os.stat(lock_path)
                except FileNotFoundError:
                    os.close(fd)
                    fd = None
                    continue
                if st_fd.st_dev == st_path.st_dev and st_fd.st_ino == st_path.st_ino:
                    break
                os.close(fd)
                fd = None
            else:
                raise OSError(
                    errno.EAGAIN,
                    "lock file replaced concurrently",
                    os.fspath(lock_path),
                )
            if orig_stat is not None:
                with contextlib.suppress(OSError):
                    os.utime(
                        self._path,
                        ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns),
                    )
            self._fd = fd
            self._depth = 1
            acquired = True
            return True
        except OSError:
            if not blocking:
                return False
            raise
        finally:
            if not acquired:
                if fd is not None:
                    with contextlib.suppress(OSError):
                        os.close(fd)
                self._rlock.release()

    def release(self):
        self._depth -= 1
        if self._depth == 0 and self._fd is not None:
            fd = self._fd
            self._fd = None
            with contextlib.suppress(OSError):
                os.close(fd)
        self._rlock.release()

    def __enter__(self):
        if not self.acquire(blocking=True):
            raise OSError(
                errno.EAGAIN,
                "failed to acquire upgrade lock",
                os.fspath(self._path / _UPGRADE_LOCK_FILE),
            )
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False


def _get_upgrade_lock(path):
    resolved = path.resolve()
    key = os.fspath(resolved)
    with _upgrade_locks_guard:
        lk = _upgrade_locks.get(key)
        if lk is None:
            lk = _PathUpgradeLock(resolved)
            _upgrade_locks[key] = lk
        return lk


def cleanup_upgrade_temps(path, keep_gen=None):
    """Remove leftover crash-interrupted temp files and unreferenced generation directories.

    Safety invariants:
    - Holds a non-blocking cross-process flock + in-process RLock so cleanup never races
      with any concurrent in-process or cross-process upgrade/mirror/sync on the same path.
    - On transient/permission errors reading index.gen or verifying its generation
      (EIO, EACCES, EMFILE, ...), preserves index.gen and ALL .idxgen.* directories.
    - Re-checks index.gen immediately before deleting any .idxgen.* directory as defense-in-depth.
    - Never unlinks a corrupt/dangling index.gen unless top-level files are confirmed
      consistent (never mixed/partially mirrored).
    - Never removes temp/generation entries belonging to another live process PID.
    - Restores directory mtime/atime so cleanup does not skew LRU TTL.
    """
    if not path.is_dir():
        return 0

    orig_stat = None
    with contextlib.suppress(OSError):
        orig_stat = path.stat()

    lk = _get_upgrade_lock(path)
    if not lk.acquire(blocking=False):
        return 0
    try:
        state, gen_name, has_delta, _ = _inspect_index_gen(path)
        if state in (_GEN_PTR_UNREADABLE, _GEN_UNVERIFIABLE):
            # Transient read/permission failure: preserve pointer and all generations.
            return 0

        active_gen = None
        allow_gen_prune = True
        if state == _GEN_VALID:
            active_gen = gen_name
            _sync_top_level_links(path, path / active_gen, has_delta)
            _sync_top_level_info(path, path / active_gen, has_delta)
        elif state in (_GEN_PTR_CORRUPT, _GEN_INVALID):
            kind, _ = _top_level_consistency(path, check_gens=True)
            if kind in ("v2", "legacy"):
                with contextlib.suppress(OSError):
                    (path / INDEX_GEN_FILE).unlink(missing_ok=True)
            else:
                # Top-level is mixed or unverifiable: do not destroy pointer or valid generations.
                allow_gen_prune = False
        else:
            # _GEN_MISSING: if a partial mirror marker exists, do not prune valid generations.
            st_m, merr = _stat_strict(path / _MIRROR_STATE_FILE)
            if merr is not None or st_m is not None:
                allow_gen_prune = False

        removed = 0
        try:
            entries = list(path.iterdir())
        except OSError:
            return 0
        my_pid = os.getpid()
        for entry in entries:
            name = entry.name
            if name in (_MIRROR_STATE_FILE, _UPGRADE_LOCK_FILE):
                continue
            is_temp = (
                name.startswith(_UPGRADE_TMP_PREFIX)
                or name.startswith(_GEN_PTR_TMP_PREFIX)
                or name.startswith(_MIRROR_TMP_PREFIX)
                or name.startswith(_INFO_TMP_PREFIX)
            )
            is_stale_gen = (
                allow_gen_prune
                and name.startswith(_GEN_DIR_PREFIX)
                and name != active_gen
                and name != keep_gen
            )
            if not (is_temp or is_stale_gen):
                continue
            pid = _parse_pid_from_temp_name(name)
            if pid is not None and pid != my_pid and _pid_is_alive(pid):
                continue
            if is_stale_gen:
                # Defense-in-depth: re-verify index.gen immediately before pruning any generation dir.
                re_state, re_gen, _, _ = _inspect_index_gen(path)
                if re_state in (_GEN_PTR_UNREADABLE, _GEN_UNVERIFIABLE) or re_gen == name:
                    continue
                if re_state == _GEN_MISSING:
                    st_m2, merr2 = _stat_strict(path / _MIRROR_STATE_FILE)
                    if merr2 is not None or st_m2 is not None:
                        continue
            try:
                if entry.is_dir():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink(missing_ok=True)
                removed += 1
            except OSError:
                pass
        if orig_stat is not None:
            with contextlib.suppress(OSError):
                os.utime(path, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
        return removed
    finally:
        lk.release()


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

    Uses generation-directory staging (.idxgen.*) + generation-scoped info.json + single
    POSIX-atomic os.replace() on index.gen under cross-process flock + in-process RLock
    so both the index set and its metadata switch in one indivisible step:
    - Never touches Figma API.
    - Deduplicates concurrent in-process and cross-process upgrades via _PathUpgradeLock.
    - Never mutates existing legacy index files before index.gen commits; any error
      (ENOSPC, EIO, permission error, SIGKILL) leaves the legacy cache immediately
      readable without requiring a retry.
    - On alreadyCurrent / post-crash recovery, automatically reconciles top-level hard
      links and info.json without distorting LRU mtime.
    """
    try:
        state, gen_name, has_delta, err = _inspect_index_gen(path)
    except OSError as exc:
        return {"upgraded": False, "reason": "os_error", "error": str(exc)}
    if state in (_GEN_PTR_UNREADABLE, _GEN_UNVERIFIABLE):
        return {"upgraded": False, "reason": "os_error", "error": str(err)}
    if state == _GEN_VALID:
        if os.access(path, os.W_OK):
            orig_stat = None
            with contextlib.suppress(OSError):
                orig_stat = path.stat()
            try:
                with _get_upgrade_lock(path):
                    cur_state, cur_gen, cur_delta, _ = _inspect_index_gen(path)
                    if cur_state == _GEN_VALID:
                        _sync_top_level_links(path, path / cur_gen, cur_delta)
                        _sync_top_level_info(path, path / cur_gen, cur_delta)
                        cleanup_upgrade_temps(path, keep_gen=cur_gen)
                    if orig_stat is not None:
                        with contextlib.suppress(OSError):
                            os.utime(
                                path, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns)
                            )
            except OSError:
                pass
        return {"upgraded": False, "alreadyCurrent": True}
    try:
        if has_current_idx(path):
            return {"upgraded": False, "alreadyCurrent": True}
    except OSError as exc:
        return {"upgraded": False, "reason": "os_error", "error": str(exc)}

    raw = path / "file.json"
    try:
        cur_idx_dir = active_index_dir(path)
    except OSError as exc:
        return {"upgraded": False, "reason": "os_error", "error": str(exc)}
    if not raw.is_file() or not (cur_idx_dir / "index.db").is_file():
        return {"upgraded": False, "reason": "missing_source"}
    if not os.access(path, os.W_OK):
        return {"upgraded": False, "reason": "readonly"}

    orig_pre_lock_stat = None
    with contextlib.suppress(OSError):
        orig_pre_lock_stat = path.stat()

    lk = _get_upgrade_lock(path)
    try:
        lk.acquire(blocking=True)
    except OSError as exc:
        return {"upgraded": False, "reason": "os_error", "error": str(exc)}
    try:
        state, gen_name, has_delta, err = _inspect_index_gen(path)
        if state in (_GEN_PTR_UNREADABLE, _GEN_UNVERIFIABLE):
            return {"upgraded": False, "reason": "os_error", "error": str(err)}
        if state == _GEN_VALID:
            _sync_top_level_links(path, path / gen_name, has_delta)
            _sync_top_level_info(path, path / gen_name, has_delta)
            cleanup_upgrade_temps(path, keep_gen=gen_name)
            if orig_pre_lock_stat is not None:
                with contextlib.suppress(OSError):
                    os.utime(
                        path,
                        ns=(orig_pre_lock_stat.st_atime_ns, orig_pre_lock_stat.st_mtime_ns),
                    )
            return {"upgraded": False, "alreadyCurrent": True}
        try:
            if has_current_idx(path):
                return {"upgraded": False, "alreadyCurrent": True}
        except OSError as exc:
            return {"upgraded": False, "reason": "os_error", "error": str(exc)}

        cleanup_upgrade_temps(path)
        try:
            cur_idx_dir = active_index_dir(path)
        except OSError as exc:
            return {"upgraded": False, "reason": "os_error", "error": str(exc)}
        if not raw.is_file() or not (cur_idx_dir / "index.db").is_file():
            return {"upgraded": False, "reason": "missing_source"}
        try:
            orig_dir_stat = orig_pre_lock_stat or path.stat()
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

        try:
            is_delta = is_delta_dir(path)
        except OSError as exc:
            return {"upgraded": False, "reason": "os_error", "error": str(exc)}

        pid = os.getpid()
        tid = threading.get_ident()
        gen_name = f"{_GEN_DIR_PREFIX}{time.time_ns()}.{pid}.{tid}"
        gen_dir = path / gen_name
        tmp_ptr = path / f"{_GEN_PTR_TMP_PREFIX}{pid}.{tid}"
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
                try:
                    if (
                        base_dir is not None
                        and base_dir != path
                        and has_current_idx(base_dir)
                        and not is_delta_dir(base_dir)
                    ):
                        cand = base_dir
                except OSError:
                    cand = None
                if cand is None and path.parent.is_dir():
                    full_v2 = []
                    for v in path.parent.iterdir():
                        if v == path or not v.is_dir() or not v.name.isdecimal():
                            continue
                        try:
                            if not is_delta_dir(v) and has_current_idx(v):
                                full_v2.append(v)
                        except OSError:
                            continue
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

            # Stage merged info.json INSIDE the immutable generation directory BEFORE committing
            # index.gen so index files and metadata become active in the same atomic rename.
            upgrade_ms = round((time.monotonic() - started) * 1000)
            info_path = path / "info.json"
            existing = {}
            if info_path.is_file():
                with contextlib.suppress(ValueError, OSError):
                    parsed_info = json.loads(info_path.read_bytes().decode())
                    if isinstance(parsed_info, dict):
                        existing = parsed_info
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
            _write_file_durable(gen_dir / "info.json", encode(existing))

            # Single POSIX-atomic commit point: switches the entire index set + metadata at once.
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

            # Sync top-level hard links and top-level info.json AFTER commit (best-effort;
            # any crash/ENOSPC here leaves the committed generation + gen_dir/info.json valid,
            # and cleanup_upgrade_temps / alreadyCurrent completes sync automatically).
            _sync_top_level_links(path, gen_dir, built_as_delta)
            _sync_top_level_info(path, gen_dir, built_as_delta)
            cleanup_upgrade_temps(path, keep_gen=gen_name)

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
            if not committed and gen_dir.exists():
                shutil.rmtree(gen_dir, ignore_errors=True)
    finally:
        lk.release()


def build_index(tmp, version, checkpoint=None):
    """Link to one immutable full checkpoint, never to a chain of deltas."""
    raw = tmp / "file.json"
    index = tmp / "index.db"
    index_idx = tmp / "index.idx"
    delta = tmp / "delta.db"
    delta_idx = tmp / "delta.idx"
    bases = []
    for v in ([checkpoint] if checkpoint else tmp.parent.iterdir()):
        if not v.name.isdecimal():
            continue
        try:
            idx_dir = active_index_dir(v)
            if not (idx_dir / "index.db").is_file():
                continue
            v2 = has_current_idx(v)
            dlt = is_delta_dir(v)
            mtime = v.stat().st_mtime_ns
        except OSError:
            continue
        bases.append((v, idx_dir, v2, dlt, mtime))
    if bases:
        # Prefer current v2 full checkpoints (matching file.json + index.idx) for zero-parse memcmp skip.
        full_v2 = [b for b in bases if b[2] and not b[3]]
        any_v2 = [b for b in bases if b[2]]
        cand_dir = None
        cand_idx = None
        cand_v2 = False
        use_base_raw = False
        if full_v2:
            cand_dir, cand_idx, cand_v2, _, _ = max(full_v2, key=lambda b: b[4])
            use_base_raw = True
        elif any_v2:
            cand_dir, cand_idx, cand_v2, _, _ = max(any_v2, key=lambda b: b[4])
            use_base_raw = False
        else:
            # No v2 base yet: try on-demand upgrading the newest writable legacy full checkpoint
            # so this and all subsequent incremental builds run on the fast v2 path.
            legacy_full = sorted((b for b in bases if not b[3]), key=lambda b: b[4], reverse=True)
            legacy_order = legacy_full + sorted(
                (b for b in bases if b[3]), key=lambda b: b[4], reverse=True
            )
            cand_dir, cand_idx, cand_v2, _, _ = legacy_order[0]
            if _auto_migrate_enabled():
                for v, _, _, _, _ in legacy_order:
                    if needs_upgrade(v):
                        up = upgrade_version_dir(v)
                        if up.get("upgraded") or up.get("alreadyCurrent"):
                            try:
                                cand_idx = active_index_dir(v)
                                cand_v2 = has_current_idx(v)
                                use_base_raw = not is_delta_dir(v)
                                cand_dir = v
                                break
                            except OSError:
                                continue

        if cand_dir is not None and cand_v2:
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


class RevisionMismatch(ValueError):
    """The Figma revision changed between probe and download."""


def snapshot(root, key, version, token, paths, progress, expected_modified=None, latest=False, checkpoint=None):
    if latest and not expected_modified:
        raise ValueError("latest snapshot requires a revision")
    dest = root / version
    if dest.exists():
        if expected_modified is not None:
            info = read_version_info(dest)
            if (info.get("version"), info.get("lastModified"), info.get("geometry")) != (
                version, expected_modified, paths
            ):
                raise RevisionMismatch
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
        # The observed ID validates the body but cannot select the live view.
        sha = download(raw, key, None if latest else version, token, paths)
        progress("indexing", version)
        indexing = time.monotonic()
        try:
            info = build_index(tmp, version, checkpoint)
        except ValueError as exc:
            if expected_modified is not None and "wrong version or incomplete file" in str(exc):
                raise RevisionMismatch from exc
            raise
        # The scanner reads the actual file envelope. Reject a racing save
        # before the atomic rename, so no reader can ever see the wrong index.
        if expected_modified is not None and (
            info.get("version") != version or info.get("lastModified") != expected_modified
        ):
            raise RevisionMismatch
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
        idx_before = active_index_dir(path)
        db = None
        try:
            db = sqlite3.connect(
                (idx_before / "index.db").resolve().as_uri() + "?mode=ro", uri=True
            )
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA cache_size=-4096")
            overlay(db, idx_before, "main", "nodes")
        except (sqlite3.OperationalError, OSError) as exc:
            if db is not None:
                with contextlib.suppress(Exception):
                    db.close()
            last_err = exc
            try:
                if active_index_dir(path) != idx_before:
                    continue
            except OSError:
                pass
            raise
        if active_index_dir(path) == idx_before:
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
    # Single-pass v2 check; only inspect/upgrade when an endpoint is not yet current v2.
    a_v2 = has_current_idx(a)
    b_v2 = has_current_idx(b)
    if _auto_migrate_enabled() and (not a_v2 or not b_v2):
        upgrade_targets = [
            d for d, ok in ((a, a_v2), (b, b_v2)) if not ok and needs_upgrade(d)
        ]
        if upgrade_targets:
            upgrade_targets.sort(key=is_delta_dir)
            for d in upgrade_targets:
                upgrade_version_dir(d)
            a_v2 = has_current_idx(a)
            b_v2 = has_current_idx(b)

    # Ultra-fast Go path when both versions have current v2 binary sidecar indexes.
    has_idx = a_v2 and b_v2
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

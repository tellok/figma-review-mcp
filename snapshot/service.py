"""Private Unix socket only. A bounded, single-worker queue keeps MCP calls short."""

import base64
import contextlib
import fcntl
import signal
import http.client
import http.server
import json
import os
import queue
import re
import secrets
import shutil
import socketserver
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import Future
from datetime import datetime
from collections import Counter, OrderedDict
from functools import lru_cache
from pathlib import Path

import quick
from aggregate import report
from engine import (
    RESERVE,
    _figscan,
    RevisionMismatch,
    _auto_migrate_enabled,
    _db_has_main_spans,
    active_index_dir,
    attributes,
    brief,
    cleanup_upgrade_temps,
    compare,
    connect,
    digest,
    encode,
    is_delta_dir,
    lookup_pos_meta,
    needs_upgrade,
    read_version_info,
    snapshot,
    upgrade_version_dir,
)
from prewarm import Scheduler, retry_seconds

ROOT = Path("/cache")
SOCKET = Path("/ipc/snapshot.sock")
TTL = 7 * 86400
UTIME_MIN_INTERVAL = 60.0
jobs = {}
scheduler = Scheduler() if os.getenv("FIGMA_PREWARM", "1") != "0" else None
tickets = {}
streams = Counter()
pending = queue.Queue(maxsize=8)
lock = threading.RLock()

_RE_NS = re.compile(r"[0-9a-f]{64}")
_RE_VERDIR = re.compile(r"[0-9]+(?:[.]partial)?")
_RE_KEY = re.compile(r"[A-Za-z0-9_-]{1,128}")
_RE_VER = re.compile(r"[0-9]{1,40}")
_RE_NID = re.compile(r"[0-9I:;_-]{1,160}")


class _BoundedLRU:
    __slots__ = ("_cap", "_max_bytes", "_bytes", "_data")

    def __init__(self, cap, max_bytes=None):
        self._cap = cap
        self._max_bytes = max_bytes
        self._bytes = 0
        self._data = OrderedDict()

    def get(self, key):
        entry = self._data.get(key)
        if entry is not None:
            self._data.move_to_end(key)
            return entry[0]
        return None

    def put(self, key, val, size=0):
        old = self._data.pop(key, None)
        if old is not None:
            self._bytes -= old[1]
        self._data[key] = (val, size)
        self._bytes += size
        while len(self._data) > self._cap or (
            self._max_bytes is not None
            and self._bytes > self._max_bytes
            and len(self._data) > 1
        ):
            _, (_, evicted_sz) = self._data.popitem(last=False)
            self._bytes -= evicted_sz

    def drop_prefix(self, prefix):
        for k in [k for k in self._data if isinstance(k, tuple) and k and str(k[0]).startswith(prefix)]:
            _, sz = self._data.pop(k)
            self._bytes -= sz

    def discard(self, key):
        old = self._data.pop(key, None)
        if old is not None:
            self._bytes -= old[1]

    def clear(self):
        self._data.clear()
        self._bytes = 0


_json_cache = _BoundedLRU(64, max_bytes=2 << 20)
_page_cache = _BoundedLRU(128, max_bytes=4 << 20)
_resp_cache = _BoundedLRU(128, max_bytes=4 << 20)
_dep_cache = _BoundedLRU(256, max_bytes=256 << 10)


@lru_cache(maxsize=64)
def _token_digest(token):
    return digest(token.encode())


@lru_cache(maxsize=256)
def _ns_name(token_hash, key, paths):
    return digest(encode([token_hash, key, paths]))


@lru_cache(maxsize=512)
def _job_hash(ns, key, versions, paths, ids):
    return digest(encode([ns, [key, list(versions), paths, list(ids)]]))


def _stat_or_none(path):
    try:
        return os.stat(path)
    except OSError:
        return None


def _touch_throttled(path, st=None, now=None):
    """Avoid redundant utime syscalls during warm bursts (TTL is 7 days)."""
    if st is None:
        st = _stat_or_none(path)
        if st is None:
            return None
    if now is None:
        now = time.time()
    if now - st.st_mtime >= UTIME_MIN_INTERVAL:
        try:
            os.utime(path, None)
            return os.stat(path)
        except OSError:
            return st
    return st


def _read_json_cached(path, st=None):
    if st is None:
        st = os.stat(path)
    ckey = (os.fspath(path), st.st_ino, st.st_size, st.st_mtime_ns)
    cached = _json_cache.get(ckey)
    if cached is not None:
        return cached
    with open(path, "rb") as f:
        raw = f.read()
    data = json.loads(raw.decode())
    _json_cache.put(ckey, data, size=len(raw) * 2)
    return data


def _read_version_info_cached(path):
    """Read authoritative version info.json (generation-scoped if upgraded, else top-level)."""
    idx_dir = active_index_dir(path)
    if idx_dir != path:
        gen_info = idx_dir / "info.json"
        st = _stat_or_none(gen_info)
        if st is not None:
            try:
                return _read_json_cached(gen_info, st)
            except (ValueError, UnicodeDecodeError, OSError):
                pass
    return _read_json_cached(path / "info.json")


def _read_page_cached(db_path, st, offset, limit):
    ckey = (os.fspath(db_path), st.st_ino, st.st_size, st.st_mtime_ns, offset, limit)
    cached = _page_cache.get(ckey)
    if cached is not None:
        return cached
    rows = []
    size = 0
    # Open a thread-owned read-only connection per cache miss and close immediately
    # so SQLite connections are never shared across threads or leak FDs.
    with contextlib.closing(
        sqlite3.connect("file:" + os.fspath(db_path) + "?mode=ro", uri=True)
    ) as db:
        for (data,) in db.execute(
            "SELECT data FROM changes WHERE seq>? ORDER BY seq LIMIT ?",
            (offset, limit),
        ):
            if rows and size + len(data) > 48000:
                break
            rows.append(json.loads(data.decode()))
            size += len(data)
    _page_cache.put(ckey, rows, size=size * 2)
    return rows


def cache_groups():
    """Version directories and paired result files share one global LRU."""
    for root in ROOT.iterdir():
        if (
            root.is_symlink()
            or not root.is_dir()
            or not _RE_NS.fullmatch(root.name)
        ):
            continue
        results = {}
        for entry in root.iterdir():
            if entry.is_symlink():
                continue
            if entry.is_dir() and _RE_VERDIR.fullmatch(entry.name):
                yield (entry,)
            elif entry.is_file() and entry.suffix in (".json", ".db", ".gz", ".quick", ".quick2", ".tmp"):
                results.setdefault(
                    entry.stem if entry.suffix != ".tmp" else entry.name, []
                ).append(entry)
        yield from results.values()


def remove_group(group):
    for entry in group:
        prefix = os.fspath(entry)
        stem_prefix = os.fspath(entry.with_suffix("")) if entry.suffix else prefix
        _json_cache.drop_prefix(prefix)
        _page_cache.drop_prefix(prefix)
        _resp_cache.drop_prefix(stem_prefix)
        _dep_cache.drop_prefix(prefix)
        try:
            if entry.is_dir():
                shutil.rmtree(entry)
            else:
                entry.unlink(missing_ok=True)
        except OSError as exc:
            print("eviction failed", exc.errno, flush=True)


def _dep_versions(p):
    st = _stat_or_none(p)
    if st is None:
        return ()
    ckey = (str(p), st.st_ino, st.st_size, st.st_mtime_ns)
    cached = _dep_cache.get(ckey)
    if cached is not None:
        return cached
    try:
        vers = tuple(
            info["version"] for info in json.loads(p.read_bytes().decode())["snapshots"]
        )
    except (ValueError, KeyError, TypeError, OSError):
        vers = ()
    _dep_cache.put(ckey, vers)
    return vers


def reclaim(required=(), pressure=False):
    """Called under lock by the single writer, before a download or between jobs."""
    expire()
    pinned = set(required) | set(streams) | {p.parent for _, p in tickets.values()}
    protected = {p for _, p in tickets.values()} | set(streams)
    cutoff = time.time() - TTL
    groups = sorted(cache_groups(), key=lambda g: max(p.stat().st_mtime_ns for p in g))
    dependencies = {}
    for group in groups:
        for p in group:
            if p.is_dir():
                cleanup_upgrade_temps(p)
            elif p.suffix == ".json":
                for ver in _dep_versions(p):
                    dependencies.setdefault(p.parent / ver, []).append(group)
    for group in groups:
        entry = group[0]
        if entry in pinned or protected.intersection(group) or not entry.exists():
            continue
        if pressure:
            if shutil.disk_usage(ROOT).free >= RESERVE:
                return
        elif max(p.stat().st_mtime for p in group) >= cutoff:
            break
        remove_group(group)
        if entry in dependencies and not entry.exists():
            for result in dependencies[entry]:
                if not protected.intersection(result):
                    remove_group(result)


def cleanup():
    reclaim()


MIGRATE_MAX_PER_SWEEP = 2


def migrate_legacy_cache(max_dirs=MIGRATE_MAX_PER_SWEEP):
    """Progressively upgrade legacy cache directories when the worker is idle.

    Upgrades full checkpoints before deltas, respects disk reserve, yields immediately
    to foreground jobs, and never holds the RPC lock during Go indexing.
    """
    if not _auto_migrate_enabled() or not ROOT.is_dir():
        return 0
    if not pending.empty():
        return 0
    try:
        if shutil.disk_usage(ROOT).free < RESERVE:
            return 0
    except OSError:
        return 0
    with lock:
        protected = set(streams) | {p.parent for _, p in tickets.values()}
        candidates = []
        for group in cache_groups():
            entry = group[0]
            if (
                entry.is_dir()
                and entry.name.isdecimal()
                and entry not in protected
                and needs_upgrade(entry)
            ):
                try:
                    mtime = entry.stat().st_mtime_ns
                    is_delta = is_delta_dir(entry)
                except OSError:
                    continue
                candidates.append((is_delta, -mtime, entry))
    if not candidates:
        return 0
    # Upgrade full checkpoints first (False < True), newest accessed first.
    candidates.sort()
    upgraded = 0
    for _, _, entry in candidates:
        if upgraded >= max_dirs or not pending.empty():
            break
        try:
            if shutil.disk_usage(ROOT).free < RESERVE:
                break
        except OSError:
            break
        res = upgrade_version_dir(entry, min_free=RESERVE)
        if res.get("upgraded"):
            upgraded += 1
            print(
                "migrate",
                entry.parent.name[:10],
                entry.name,
                res.get("indexMode"),
                res.get("upgradeMs"),
                flush=True,
            )
    return upgraded


# Only the single writer uses these hints. A missing/evicted checkpoint
# simply results in a fresh build. Never use the hint as a read target.
_design_bases = _BoundedLRU(128)


def prepare(root, key, versions, token, paths, progress, warm=False, modified=None, latest=False):
    required = {root / v for v in versions}
    dirs = []
    for v in versions:
        if not (root / v).exists() and shutil.disk_usage(ROOT).free < RESERVE:
            if warm:
                raise ValueError("disk reserve")
            with lock:
                reclaim(required, pressure=True)
        # snapshot rechecks actual free space before starting the download.
        if modified is None:
            dirs.append(snapshot(root, key, v, token, paths, progress))
            continue
        family = (ROOT, _ns_name(_token_digest(token), key, paths), latest)
        checkpoint = _design_bases.get(family)
        if checkpoint and not (checkpoint / "file.json").is_file():
            checkpoint = None
        dest = snapshot(root, key, v, token, paths, progress, modified, latest, checkpoint)
        if not is_delta_dir(dest):
            _design_bases.put(family, dest)
        dirs.append(dest)
    return dirs


def comparison(root, params, dirs, hits, started):
    key, versions, paths, ids = params
    job = digest(encode([root.name, params]))
    source = None
    reused = False
    if ids:
        full = [key, versions, paths, []]
        pair = digest(encode([root.name, full]))
        source = root / (pair + ".db")
        reused = source.is_file() and (root / (pair + ".json")).is_file()
        if not reused:
            comparison(root, full, dirs, hits, started)
    elif (root / (job + ".db")).is_file() and (root / (job + ".json")).is_file():
        return json.loads((root / (job + ".json")).read_bytes().decode())
    temp = root / (job + ".tmp")
    temp.unlink(missing_ok=True)
    begin = time.monotonic()
    result = compare(*dirs, temp, ids, source)
    (root / (job + ".quick2")).unlink(missing_ok=True)
    temp.replace(root / (job + ".db"))
    result.update(
        compareMs=round((time.monotonic() - begin) * 1000),
        pairCacheHit=reused,
        filteredFromPair=bool(ids),
        snapshots=[read_version_info(p) for p in dirs],
        state="ready",
        jobId=job,
        initialSnapshotHits=hits,
        jobMs=round((time.monotonic() - started) * 1000),
    )
    tmp = root / (job + ".json.tmp")
    tmp.write_bytes(encode(result))
    tmp.replace(root / (job + ".json"))
    return result


def active_pages(identity, versions, ids):
    """Map nested reads to their containing pages on either cached side."""
    token, key, paths = identity
    root = ROOT / _ns_name(_token_digest(token), key, paths)
    pages = {}
    with lock:
        for v in reversed(versions):
            path = root / v
            try:
                if not ids or not (active_index_dir(path) / "index.db").exists():
                    continue
                with contextlib.closing(connect(path)) as db:
                    spans_mode = _db_has_main_spans(db)
                    for nid in ids:
                        row = db.execute(
                            "SELECT id,parent FROM nodes WHERE id=?", (nid,)
                        ).fetchone()
                        while row and row[1] and row[1] != 1:
                            meta = lookup_pos_meta(db, row[1], spans_mode)
                            row = (meta[1], meta[0]) if meta else None
                        if row and row[1] == 1:
                            pages.setdefault(nid, []).append(row[0])
            except OSError:
                continue
    return list(dict.fromkeys([p for nid in ids for p in pages.get(nid, [])] + ids))


def warm_submit(token, args):
    with lock:
        if pending.qsize() >= 6 or shutil.disk_usage(ROOT).free < RESERVE:
            return "busy"
        return dispatch("figma_compare_versions", args, token, warm=True)["state"]


def _failure(exc):
    status = exc.code if isinstance(exc, urllib.error.HTTPError) else None
    transient = status in (408, 429, 500, 502, 503, 504) if status else isinstance(
        exc, (ConnectionError, TimeoutError, urllib.error.URLError, http.client.IncompleteRead, EOFError)
    )
    result = dict(error=type(exc).__name__, retryable=transient, complete=False)
    if status:
        result.update(status=status, error=f"HTTPError {status}")
    if transient:
        header = exc.headers.get("Retry-After") if status and exc.headers else None
        if header or status == 429:
            result["retryAfter"] = retry_seconds(header)
    return result


def worker(stopping=None):
    next_cleanup = 0
    next_migrate = 0
    while stopping is None or not stopping.is_set():
        now_m = time.monotonic()
        if now_m >= next_cleanup:
            with lock, contextlib.suppress(OSError):
                cleanup()
            next_cleanup = now_m + 300
        if now_m >= next_migrate and pending.empty():
            moved = 0
            with contextlib.suppress(OSError):
                moved = migrate_legacy_cache()
            next_migrate = time.monotonic() + (10 if moved else 300)
        if stopping is not None and pending.empty():
            _figscan.close()
        try:
            timeout = 10 if next_migrate <= time.monotonic() + 10 else 300
            job, root, params, token, warm = pending.get(timeout=0.5 if stopping is not None else timeout)
            if stopping is not None and stopping.is_set():
                pending.task_done()
                return
        except queue.Empty:
            continue

        started = time.monotonic()

        def progress(stage, version=None, job=job, warm=warm, token=token):
            if warm and stage == "downloading" and not scheduler.charge(token):
                raise RuntimeError("warm budget")
            jobs[job] = {
                "jobId": job,
                "state": stage,
                "version": version,
                "complete": False,
            }
            print(job[:10], stage, flush=True)

        try:
            key, versions, paths = params[:3]
            if len(params) > 4 and params[4] == "quick":
                progress("indexing_changes")
                result = json.loads((root / (job + ".json")).read_bytes())
                total = sum(result[k] for k in ("added", "modified", "removed"))
                quick.build([root / v for v in versions], root / (job + ".db"),
                            root / (job + ".quick2"), total)
                jobs.pop(job, None)
                continue
            if len(params) > 4 and params[4] == "aggregate":
                progress("summarizing")
                result = json.loads((root / (job + ".json")).read_bytes().decode())
                temp = root / (job + ".gz.tmp")
                total = sum(result[k] for k in ("added", "modified", "removed"))
                result["aggregate"] = report(
                    [root / v for v in versions], root / (job + ".db"), temp, total
                )
                temp.replace(root / (job + ".gz"))
                result["summaryMs"] = round((time.monotonic() - started) * 1000)
                tmp = root / (job + ".json.tmp")
                tmp.write_bytes(encode(result))
                tmp.replace(root / (job + ".json"))
                jobs.pop(job, None)
                print("summary", job[:10], total, result["summaryMs"], flush=True)
                continue
            hits = [(root / v).exists() for v in versions]
            root.mkdir(exist_ok=True)
            os.utime(root, None)
            if warm and (
                shutil.disk_usage(ROOT).free < RESERVE
                or scheduler.after.get(token, 0) > time.monotonic()
            ):
                raise RuntimeError("warm budget")
            modified = params[4] if len(params) > 4 else None
            latest = len(params) > 5 and params[5]
            dirs = prepare(root, key, versions, token, paths, progress, warm, modified, latest)
            if len(dirs) == 2:
                progress("comparing")
                result = comparison(root, params, dirs, hits, started)
            else:
                result = {
                    "snapshots": [read_version_info(dirs[0])],
                    "state": "ready",
                    "jobId": job,
                    "complete": True,
                    "initialSnapshotHits": hits,
                    "jobMs": round((time.monotonic() - started) * 1000),
                }
                tmp = root / (job + ".json.tmp")
                tmp.write_bytes(encode(result))
                tmp.replace(root / (job + ".json"))
            jobs.pop(job, None)
            print(job[:10], "ready", result["jobMs"], hits, flush=True)
        except Exception as err:  # noqa: BLE001 - isolate failures without exposing secrets
            failure = _failure(err)
            if failure["retryable"]:
                failure.setdefault("retryAfter", 2)
            if failure.get("status") == 429 and scheduler:
                scheduler.backoff(token, failure["retryAfter"])
            with lock:
                jobs[job] = dict(jobId=job, state="failed", **failure)
            print(job[:10], failure["error"], flush=True)
        finally:
            del progress
            token = None
            pending.task_done()


def expire():
    if not tickets:
        return
    now = time.time()
    for k, (deadline, _) in list(tickets.items()):
        if now >= deadline:
            tickets.pop(k, None)


def valid(s, pattern):
    if not isinstance(s, str):
        raise ValueError("invalid input")
    m = (
        pattern.fullmatch(s)
        if isinstance(pattern, re.Pattern)
        else re.fullmatch(pattern, s)
    )
    if not m:
        raise ValueError("invalid input")
    return s


# Only the resident cache may contact Figma for design reads. Network I/O
# never holds the snapshot/eviction lock or blocks unrelated metadata calls.
_variant_cache = _BoundedLRU(64, max_bytes=12 << 20)
_heads = _BoundedLRU(128, max_bytes=1 << 20)
_flights = {}
_network_slots = threading.BoundedSemaphore(3)


def _upstream(key, token, endpoint, params, limit):
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args):
            return None

    url = "https://api.figma.com/v1/files/" + key + endpoint + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"X-Figma-Token": token, "Cache-Control": "no-cache"})
    with urllib.request.build_opener(NoRedirect).open(req, timeout=15) as res:
        body = res.read(limit + 1)
        if len(body) > limit:
            raise OverflowError
        return json.loads(body)


def _modified(value):
    # Preserve the original precision. Never round different edits together.
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:[.][0-9]{1,9})?(?:Z|[+-][0-9]{2}:[0-9]{2})",
        value,
    ):
        raise ValueError("invalid lastModified")
    datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value


def _design_namespace(ns, version, modified, latest=False):
    # Separate revisions own .partial, job/status and delta files. Only
    # immutable full indexes can be hard-linked across these roots.
    # Every pre-1.3.2 snapshot was downloaded with an explicit version.
    return digest(encode(["design-live-v1" if latest else "design-v2", ns, version, modified]))


def _cache_fetch(name, a, token):
    key = valid(a["fileKey"], _RE_KEY)
    probe = name == "design_head"
    version = valid(a["version"], _RE_VER) if "version" in a else None
    endpoint = ""
    params = {}
    latest = version is None if probe else a.get("latest") is True
    if version and not latest:
        params["version"] = version
    if probe:
        params["depth"] = 1
        if a.get("paths"):
            params["geometry"] = "paths"
    else:
        if not version:
            raise ValueError("pin required")
        endpoint = "/nodes" if a["tool"] == "figma_get_file_nodes" else ""
        for field in ("ids", "depth", "geometry", "plugin_data", "branch_data"):
            if field in a:
                value = a[field]
                params[field] = str(value).lower() if isinstance(value, bool) else value
        if not any(k in params for k in ("plugin_data", "branch_data", "ids")):
            raise ValueError("not a variant")
    modified = None if probe else _modified(a.get("lastModified"))
    identity = (_token_digest(token), key, name, endpoint, encode(params), version, modified, latest)
    with lock:
        if probe and identity not in _flights:
            # An explicit zero always probes. Invalidate before I/O so failures
            # (including revoked access) can never fall back to a previous head.
            age_limit = min(3000, max(0, int(a.get("maxAgeMs", 0))))
            prior = _heads.get(identity)
            if prior:
                age = (time.monotonic() - prior[0]) * 1000
                if age < age_limit:
                    return dict(prior[1], cacheHit=True, headAgeMs=int(age))
                _heads.discard(identity)
        cached = None if probe else _variant_cache.get(identity)
        if cached is not None:
            return dict(json.loads(cached), cacheHit=True)
        future = _flights.get(identity)
        if future is None:
            if len(_flights) >= 16:
                return {"state": "busy"}
            _flights[identity] = future = Future()
            owner = True
        else:
            owner = False
    if not owner:
        return future.result(timeout=22)
    try:
        with _network_slots:
            checked = time.monotonic()
            try:
                data = _upstream(key, token, endpoint, params, (2 if probe else 6) << 20)
            except OverflowError:
                if not probe:
                    raise
                # Avoid large file-level component maps on very wide files.
                # The nodes endpoint returns file version even for a null entry.
                data = _upstream(key, token, "/nodes", dict(params, ids="0:1"), 2 << 20)
        observed = valid(data.get("version"), _RE_VER)
        if version and observed != version:
            if latest:
                raise RevisionMismatch
            raise ValueError("version mismatch")
        actual = _modified(data.get("lastModified"))
        if modified is not None and actual != modified:
            raise RevisionMismatch
        result = dict(state="ready", version=observed, lastModified=actual, latest=latest, cacheHit=False,
                      paths=params.get("geometry") == "paths")
        if probe:
            result["name"] = data.get("name")
            head_size = len(encode(result)) + 128
            result["checkedAt"] = time.time_ns() // 1000000
            result["headAgeMs"] = 0
        else:
            if ("nodes" if endpoint else "document") not in data:
                raise ValueError("unexpected response")
            result["data"] = data
            packed = encode(result)
            if len(packed) > 6 << 20:
                raise OverflowError
            with lock:
                _variant_cache.put(identity, packed, len(packed))
    except OverflowError:
        result = dict(state="too_large", truncated=True)
    except Exception as exc:
        result = dict(state="error", **_failure(exc))
        if result.get("status") == 429 and scheduler:
            scheduler.backoff(token, result["retryAfter"])
    with lock:
        if probe and result["state"] == "ready":
            if head_size <= 1 << 20:
                _heads.put(identity, (checked, result), head_size)
        future.set_result(result)
        _flights.pop(identity, None)
    return result


def _rest_snapshot(path, info, version, paths, a):
    if info.get("version") != version or info.get("geometry") is not paths:
        raise ValueError("snapshot mismatch")
    nodes = a["tool"] == "figma_get_file_nodes"
    depth = a.get("depth")
    if not nodes and depth is None and info["bytes"] <= 6 << 20:
        with (path / "file.json").open("rb") as f:
            payload = f.read(info["bytes"])
        try:
            data = json.loads(payload)
        except RecursionError:
            # Extremely deep small files still need indexed depth limiting.
            return _rest_snapshot(path, info, version, paths, dict(a, depth=64))
        if data.get("version") != version or data.get("lastModified") != info.get("lastModified"):
            raise RevisionMismatch
        return dict(state="ready", cacheHit=True, data=data, version=version, paths=paths)

    ids = list(dict.fromkeys(a["ids"].replace("-", ":").split(","))) if nodes else [None]
    data = {"version": version}
    if nodes:
        data["nodes"] = {}
    omitted = []
    truncated = False
    budget = (6 << 20) - 400000
    for index, nid in enumerate(ids):
        if index >= 32 or budget <= 0:
            truncated = True
            omitted.extend(ids[index:index + 32])
            break
        item = design_tree(path, info, version, nid, min(depth or 64, 64), paths, rest=True)
        truncated |= item.get("truncated", False)
        omitted.extend(item.get("omitted", []))
        meta = item["meta"]
        if nodes:
            if not index:
                data.update({k: v for k, v in meta.items() if k not in
                             ("document", "components", "componentSets", "styles")})
            value = item.get("data")
            budget -= len(encode(value)) + len(nid) + 4
            if budget < 0:
                omitted.append(nid)
                truncated = True
                continue
            data["nodes"][nid] = value
        else:
            data.update(meta)
            data.update(item["data"])
    data["version"] = version
    if "lastModified" in info:
        data["lastModified"] = info["lastModified"]
    if truncated:
        data.update(truncated=True, omittedNodeIds=omitted[:32],
                    hint="Use figma_get_file_nodes with smaller ids batches and depth.")
    return dict(state="ready", cacheHit=True, data=data, version=version,
                paths=paths, truncated=truncated)


def design_tree(path, info, version, node_id, depth, paths=False, rest=False):
    """Read only indexed attributes, using the same displacement view as comparisons."""
    if info.get("version") != version or info.get("geometry") is not paths:
        raise ValueError("snapshot mismatch")
    if node_id is not None:
        valid(node_id, _RE_NID)
    if type(depth) is not int or not 0 <= depth <= 64:
        raise ValueError("depth")
    truncated = False
    remaining = 480000
    references = set()
    with contextlib.closing(connect(path)) as db, (path / "file.json").open("rb") as raw:
        columns = {c[1] for c in db.execute("PRAGMA table_info(nodes)")}
        delta = "displacement" if "displacement" in columns else "0 AS displacement"
        root = db.execute(f"SELECT id,start,stop,{delta} FROM nodes WHERE pos=1").fetchone()
        # A canvas can have a very large children blob. Bound the SQLite
        # projection before crossing into Python, including at a depth boundary.
        query = f"""SELECT id,kind,substr(name,1,100) AS name,start,stop,
                    prefix_end,suffix_start,{delta},NULL AS children,
                    substr(children,1,42000) AS ids,length(children) AS nbytes
                    FROM nodes WHERE id=?"""
        shift = root["displacement"]
        start, stop = root["start"] + shift, root["stop"] + shift
        # The file envelope contains component and style dictionaries. Never
        # deserialize the intervening document or borrow another version's maps.
        meta = {}
        if 0 <= start < stop <= info["bytes"] and start + info["bytes"] - stop <= 320000:
            prefix = raw.read(start)
            raw.seek(stop)
            meta = json.loads(prefix + b'null' + raw.read(320001))
            if meta.get("version") != version or meta.get("lastModified") != info.get("lastModified"):
                raise RevisionMismatch
        else:
            truncated = True

        trees = []
        queue = [(node_id or root["id"], trees, 0)]
        omitted = []
        for nid, siblings, level in queue:
            row = db.execute(query, (nid,)).fetchone()
            if row is None:
                if level == 0:
                    return {"state": "missing", "version": version, "meta": meta if rest else {}}
                raise ValueError("broken child")
            size = row["prefix_end"] - row["start"] + row["stop"] - row["suffix_start"]
            if size > remaining:
                truncated = True
                omitted.append(nid)
                siblings.append(dict(id=nid, type=row["kind"], name=(row["name"] or "")[:100]))
                continue
            remaining -= size
            obj = attributes(raw, row)
            if obj["id"] != nid:
                raise ValueError("index mismatch")
            obj.pop("children", None)
            children = []
            if row["ids"] and (level < depth or level == 64):
                ids = row["ids"]
                if row["nbytes"] > 42000:
                    # Indexed IDs are JSON strings with no embedded commas.
                    comma, end = (b",", b"]") if isinstance(ids, bytes) else (",", "]")
                    ids = ids.rsplit(comma, 1)[0] + end
                    truncated = True
                children = json.loads(ids)
            if rest and row["ids"] and level < depth:
                obj["children"] = []
            if not rest and obj.get("visible") is False and level:
                continue
            siblings.append(obj)
            if obj.get("componentId"):
                references.add(obj["componentId"])
            if obj.get("type") in ("COMPONENT", "COMPONENT_SET"):
                references.add(nid)
            if children and level < depth:
                room = 1200 - len(queue)
                obj["children"] = []
                queue.extend((i, obj["children"], level + 1) for i in children[:room])
                if len(children) > room:
                    truncated = True
                    omitted.extend(children[room:room + 32])
            elif children and level == 64:
                truncated = True
                omitted.extend(children[:32])
        document = trees[0]
        if not node_id:
            document.setdefault("children", [])
        result = dict(document=document, styles=meta.get("styles", {}))
        for field in ("components", "componentSets"):
            entries = meta.get(field, {})
            if node_id:
                entries = {k: v for k, v in entries.items() if k in references}
                references.update(v.get("componentSetId") for v in entries.values())
            result[field] = entries
        return dict(state="ready", version=version, paths=paths, cacheHit=True, data=result,
                    meta=meta if rest else {},
                    truncated=truncated, omitted=omitted[:32])


def dispatch(name, a, token, warm=False):
    expire()
    if name == "figma_download_snapshot" and a.get("ticket"):
        entry = tickets.get(a["ticket"])
        if not entry:
            raise ValueError("expired ticket")
        p = entry[1]
        _touch_throttled(p.parent)
        offset = int(a.get("offset", 0))
        st_size = p.stat().st_size
        if not 0 <= offset <= st_size:
            raise ValueError("offset")
        with p.open("rb") as f:
            f.seek(offset)
            chunk = f.read(48 * 1024)
            return {
                "offset": offset,
                "nextOffset": f.tell(),
                "eof": f.tell() == st_size,
                "base64": base64.b64encode(chunk).decode(),
            }
    key = valid(a.get("fileKey"), _RE_KEY)
    paths = bool(a.get("paths", False))
    ns = _ns_name(_token_digest(token), key, paths)
    modified = None
    legacy = None
    if name in ("design_tree", "design_rest") or (
        name == "figma_prepare_snapshot" and "lastModified" in a
    ):
        version = valid(a.get("version"), _RE_VER)
        modified = _modified(a.get("lastModified"))
        latest = a.get("latest") is True
        if not latest:
            legacy = ROOT / ns / version
        ns = _design_namespace(ns, version, modified, latest)
    root_s = os.fspath(ROOT) + "/" + ns
    if name == "activity":
        if scheduler:
            if "retryAfter" in a:
                scheduler.backoff(token, a["retryAfter"])
            else:
                scheduler.record(
                    token, key, paths, a.get("nodeIds", [])[:32], a.get("head")
                )
        return {"state": "ok"}
    now = time.time()
    if not warm:
        st_root = _stat_or_none(root_s)
        if st_root is not None:
            _touch_throttled(root_s, st_root, now)
    if name in (
        "figma_prepare_snapshot",
        "figma_compare_versions",
        "figma_compare_result",
    ):
        keys = (
            ("version",)
            if name == "figma_prepare_snapshot"
            else ("fromVersion", "toVersion")
        )
        versions = tuple(valid(a.get(k), _RE_VER) for k in keys)
        raw_ids = a.get("nodeIds")
        ids = (
            tuple(sorted({valid(i, _RE_NID) for i in raw_ids})) if raw_ids else ()
        )
        if len(ids) > 32:
            raise ValueError("scope")
        view = a.get("view", "page")
        limit_val = a.get("limit", 10)
        offset_val = a.get("offset", 0)
        if view == "detail":
            selected = a.get("changeIds")
            if not isinstance(selected, list) or not 1 <= len(selected) <= 32:
                raise ValueError("changeIds")
            for nid in selected:
                valid(nid, _RE_NID)
        elif "changeIds" in a:
            raise ValueError("changeIds requires detail")
        if "groupBy" in a and (view not in ("overview", "compact") or a["groupBy"] not in quick.TABLES):
            raise ValueError("groupBy requires overview or compact")
        if (view not in ("page", "summary", "export", *quick.VIEWS)
                or type(limit_val) is not int or type(offset_val) is not int
                or not 1 <= limit_val <= 50 or not 0 <= offset_val < 1 << 63):
            raise ValueError("page")
        if (
            scheduler
            and not warm
            and name != "figma_compare_result"
            and not offset_val
        ):
            scheduler.record(token, key, paths, list(ids), a.get("observedHead"))
        job = _job_hash(ns, key, versions, paths, ids)
        base_job = root_s + "/" + job
        status_s = base_job + ".json"
        vpath_s = [root_s + "/" + v for v in versions]
        db_s = base_job + ".db" if len(versions) == 2 else None
        st_status = _stat_or_none(status_s)
        st_vers = [_stat_or_none(p) for p in vpath_s]
        st_db = _stat_or_none(db_s) if db_s is not None else True
        if st_status is None or any(s is None for s in st_vers) or st_db is None:
            root = Path(root_s)
            if (
                warm
                and ids
                and all(os.path.exists(p + "/info.json") for p in vpath_s)
            ):
                # Stale/deleted scopes are valid if present on either side.
                with contextlib.ExitStack() as stack:
                    trees = [
                        stack.enter_context(contextlib.closing(connect(Path(p))))
                        for p in vpath_s
                    ]
                    if not any(
                        d.execute(
                            "SELECT 1 FROM nodes WHERE id=?", (ids[0],)
                        ).fetchone()
                        for d in trees
                    ):
                        return {"state": "missing"}
            if name == "figma_compare_result":
                return jobs.get(job, {"state": "not_found", "complete": False})
            if warm and job in jobs and jobs[job]["state"] != "failed":
                return {"state": "pending"}
            if job not in jobs or jobs[job]["state"] == "failed":
                if pending.full():
                    return {"state": "busy", "complete": False}
                params = [key, list(versions), paths, list(ids)]
                if modified is not None:
                    params.extend([modified, latest])
                jobs[job] = {"state": "queued", "jobId": job, "complete": False}
                pending.put_nowait((job, root, params, token, warm))
            return jobs.get(job, {"state": "queued", "jobId": job, "complete": False})
        if warm:
            return {"state": "ready"}
        st_status = _touch_throttled(status_s, st_status, now)
        for p, s in zip(vpath_s, st_vers):
            _touch_throttled(p, s, now)
        if db_s is not None:
            st_db = _touch_throttled(db_s, st_db, now)

        cached_meta = _read_json_cached(status_s, st_status)
        if len(versions) != 2:
            return dict(cached_meta)

        total = (
            cached_meta["added"] + cached_meta["modified"] + cached_meta["removed"]
        )
        if view != "page":
            index = Path(base_job + ".quick2")
            gz = Path(base_job + ".gz")
            if view in quick.VIEWS:
                if (view == "compact" and "groupBy" not in a) or index.is_file():
                    return quick.read(Path(db_s), index, cached_meta, a, total)
                task = "quick"
            else:
                task = "aggregate"
            if task == "quick" or "aggregate" not in cached_meta or not gz.exists():
                if job not in jobs or (
                    name == "figma_compare_versions"
                    and jobs[job]["state"] == "failed"
                ):
                    if pending.full():
                        return {"state": "busy", "complete": False}
                    params = [key, list(versions), paths, list(ids)]
                    jobs[job] = {"state": "queued", "jobId": job, "complete": False}
                    pending.put_nowait(
                        (job, Path(root_s), params + [task], None, False)
                    )
                return jobs.get(
                    job, {"state": "summarizing", "complete": False, "jobId": job}
                )
            result = dict(cached_meta)
            result.update(view=view, total=total, cacheHit=True)
            info = result.pop("aggregate")
            if view == "summary":
                return dict(
                    result,
                    summary=info,
                    truncated=any(
                        info[x]["truncated"] for x in ("byFrame", "byComponent")
                    ),
                )
            if len(tickets) >= 128:
                raise ValueError("ticket capacity")
            ticket = secrets.token_urlsafe(32)
            tickets[ticket] = (time.time() + 900, gz)
            return dict(
                result,
                ticket=ticket,
                expiresIn=900,
                format="jsonl.gz",
                sha256=info["sha256"],
                bytes=info["bytes"],
                rows=info["rows"],
                truncated=False,
                transport="GET /snapshot with Bearer ticket over private worker socket or figma_download_snapshot(ticket, offset)",
            )

        offset = int(offset_val)
        limit = min(50, max(1, int(limit_val)))
        rows = _read_page_cached(db_s, st_db, offset, limit)
        result = dict(cached_meta)
        result.pop("aggregate", None)
        n_rows = len(rows)
        has_more = offset + n_rows < total
        result.update(
            view=view,
            total=total,
            cacheHit=True,
            changes=rows,
            offset=offset,
            returned=n_rows,
            limit=limit,
            maxLimit=50,
            pageBudgetBytes=48000,
            truncated=n_rows < total,
            hasMore=has_more,
            nextOffset=offset + n_rows if has_more else None,
        )
        return result

    version = valid(a.get("version"), _RE_VER)
    path = Path(root_s) / version
    if legacy is not None and not path.exists() and legacy.is_dir():
        # A matching legacy/prewarmed snapshot remains usable in place.
        # Never trust its version-only preparation or comparison status.
        with contextlib.suppress(OSError, ValueError):
            old = _read_version_info_cached(legacy)
            if (old.get("version") == version and old.get("geometry") is paths
                    and old.get("lastModified") == modified):
                path = legacy
    st_dir = _stat_or_none(path)
    if st_dir is None or not path.is_dir():
        if name in ("design_tree", "design_rest") and a.get("waiting"):
            job = jobs.get(_job_hash(ns, key, (version,), paths, ()))
            if job:
                if job["state"] == "failed":
                    return job
                return dict(state="not_found", stage=job["state"], jobId=job["jobId"], complete=False)
            # Lost queue state after a worker restart or eviction.
            return dict(state="error", error="SnapshotLost", retryable=True, retryAfter=1)
        return {"state": "not_found", "complete": False}
    if scheduler:
        scheduler.record(token, key, paths, a.get("nodeIds", [])[:32])
    _touch_throttled(path, st_dir, now)
    info = _read_version_info_cached(path)
    if name in ("design_tree", "design_rest"):
        if info.get("lastModified") != modified:
            raise RevisionMismatch
        if name == "design_rest":
            result = _rest_snapshot(path, info, version, paths, a)
        else:
            if paths:
                raise ValueError("geometry")
            result = design_tree(path, info, version, a.get("nodeId"), a["depth"])
        return dict(result, lastModified=modified, latest=latest)
    if name == "figma_get_snapshot_info":
        return dict(state="ready", **info)
    if name == "figma_download_snapshot":
        if len(tickets) >= 128:
            raise ValueError("ticket capacity")
        ticket = secrets.token_urlsafe(32)
        tickets[ticket] = (time.time() + 900, path / "file.json")
        return {
            "ticket": ticket,
            "expiresIn": 900,
            "sha256": info["sha256"],
            "bytes": info["bytes"],
            "transport": "GET /snapshot over private Unix socket with Bearer ticket, or call again with ticket and offset",
        }
    if name == "figma_read_nodes":
        ids = a["nodeIds"]
        if not 1 <= len(ids) <= 32:
            raise ValueError("nodeIds")
        result = {}
        # Track serialized JSON byte length incrementally (O(N) instead of O(N^2)).
        budget = 2  # "{}"
        with (
            contextlib.closing(connect(path)) as db,
            (path / "file.json").open("rb") as raw,
        ):
            # Single batch query instead of N separate lookups.
            placeholders = ",".join("?" for _ in ids)
            found = {
                row["id"]: row
                for row in db.execute(
                    f"SELECT * FROM nodes WHERE id IN ({placeholders})", ids
                )
            }
            for nid in ids:
                row = found.get(nid)
                val = (
                    {k: brief(v) for k, v in attributes(raw, row).items()}
                    if row
                    else None
                )
                if nid not in result:
                    entry_len = (
                        len(encode(nid)) + 1 + len(encode(val)) + (1 if result else 0)
                    )
                    budget += entry_len
                result[nid] = val
                if budget > 96000:
                    return {"state": "reduce_batch", "complete": False}
        return {"version": version, "nodes": result}
    raise ValueError("tool")


def _dispatch_encoded(name, a, token):
    """Fast path for Handler.do_POST: caches encoded JSON bytes for immutable cached page/summary reads."""
    if name == "figma_compare_result" and "changeIds" not in a and "groupBy" not in a:
        view = a.get("view", "page")
        if view in ("page", "summary"):
            key = a.get("fileKey")
            fv = a.get("fromVersion")
            tv = a.get("toVersion")
            if (
                isinstance(key, str)
                and isinstance(fv, str)
                and isinstance(tv, str)
                and _RE_KEY.fullmatch(key)
                and _RE_VER.fullmatch(fv)
                and _RE_VER.fullmatch(tv)
            ):
                paths = bool(a.get("paths", False))
                raw_ids = a.get("nodeIds")
                if not raw_ids:
                    ids = ()
                elif len(raw_ids) <= 32 and all(
                    isinstance(i, str) and _RE_NID.fullmatch(i) for i in raw_ids
                ):
                    ids = tuple(sorted(set(raw_ids)))
                else:
                    ids = None
                offset = a.get("offset", 0)
                limit = a.get("limit", 10)
                if (
                    ids is not None
                    and type(offset) is int
                    and type(limit) is int
                    and 1 <= limit <= 50
                    and offset >= 0
                ):
                    ns = _ns_name(_token_digest(token), key, paths)
                    root_s = os.fspath(ROOT) + "/" + ns
                    job = _job_hash(ns, key, (fv, tv), paths, ids)
                    base_job = root_s + "/" + job
                    status_s = base_job + ".json"
                    db_s = base_job + ".db"
                    fv_s = root_s + "/" + fv
                    tv_s = root_s + "/" + tv
                    st_status = _stat_or_none(status_s)
                    st_db = _stat_or_none(db_s)
                    st_fv = _stat_or_none(fv_s)
                    st_tv = _stat_or_none(tv_s)
                    if (
                        st_status is not None
                        and st_db is not None
                        and st_fv is not None
                        and st_tv is not None
                        and (view != "summary" or os.path.exists(base_job + ".gz"))
                    ):
                        now = time.time()
                        _touch_throttled(root_s, None, now)
                        st_status = _touch_throttled(status_s, st_status, now)
                        st_db = _touch_throttled(db_s, st_db, now)
                        _touch_throttled(fv_s, st_fv, now)
                        _touch_throttled(tv_s, st_tv, now)
                        fast_key = (
                            base_job,
                            st_status.st_ino,
                            st_status.st_size,
                            st_status.st_mtime_ns,
                            st_db.st_ino,
                            st_db.st_size,
                            st_db.st_mtime_ns,
                            view,
                            offset,
                            limit,
                        )
                        hit = _resp_cache.get(fast_key)
                        if hit is not None:
                            return hit
                        answer = dispatch(name, a, token)
                        data = encode(answer)
                        if answer.get("cacheHit"):
                            _resp_cache.put(fast_key, (answer, data), size=len(data))
                        return answer, data
    answer = dispatch(name, a, token)
    return answer, encode(answer)


class _FastHeaders:
    """Minimal case-insensitive HTTP header container avoiding email.parser overhead."""

    __slots__ = ("_d",)

    def __init__(self, d):
        self._d = d

    def __getitem__(self, key):
        return self._d[key.lower()]

    def get(self, key, default=None):
        return self._d.get(key.lower(), default)


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def parse_request(self):
        """Fast HTTP/1.1 request & header parser bypassing email.parser for common RPC requests."""
        self.command = None
        self.request_version = self.default_request_version
        self.close_connection = True
        raw_req = self.raw_requestline
        if not raw_req:
            return False
        try:
            req_line = raw_req.rstrip(b"\r\n").decode("iso-8859-1")
            self.requestline = req_line
            parts = req_line.split(" ")
        except Exception:  # noqa: BLE001 - safe before reading any header line from rfile
            return super().parse_request()
        if len(parts) != 3 or parts[2] != "HTTP/1.1":
            return super().parse_request()
        cmd, path, ver = parts
        self.command = cmd
        self.path = path
        self.request_version = ver
        hdrs = {}
        rfile = self.rfile
        for _ in range(64):
            line = rfile.readline(65537)
            if line in (b"\r\n", b"\n", b""):
                break
            if len(line) > 65536:
                self.send_error(431)
                return False
            colon = line.find(b":")
            if colon <= 0:
                self.send_error(400, "Bad header syntax")
                return False
            k = line[:colon].decode("iso-8859-1").strip().lower()
            v = line[colon + 1 :].decode("iso-8859-1").strip()
            if k in hdrs:
                hdrs[k] = hdrs[k] + ", " + v
            else:
                hdrs[k] = v
        else:
            self.send_error(431)
            return False
        self.headers = _FastHeaders(hdrs)
        conn_tokens = {
            tok.strip().lower()
            for tok in hdrs.get("connection", "").split(",")
            if tok.strip()
        }
        self.close_connection = "close" in conn_tokens
        return True

    def do_POST(self):
        start = time.monotonic()
        body_read = False
        try:
            length = int(self.headers["Content-Length"])
            if not 0 < length <= 16384:
                raise ValueError("request size")
            body = self.rfile.read(length)
            body_read = len(body) == length
            req = json.loads(body.decode())
            token = self.headers["X-Figma-Token"]
            if not token:
                raise ValueError("missing token")
            if req["name"] in ("design_head", "design_variant"):
                answer = _cache_fetch(req["name"], req["args"], token)
                data = encode(answer)
            else:
                with lock:
                    answer, data = _dispatch_encoded(req["name"], req["args"], token)
        except Exception as err:  # noqa: BLE001 - isolate failures without exposing secrets
            if not body_read:
                self.close_connection = True
            answer = dict(state="error", **_failure(err))
            data = encode(answer)
        conn_hdr = "Connection: close\r\n" if self.close_connection else ""
        resp = (
            f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(data)}\r\n{conn_hdr}\r\n".encode(
                "ascii"
            )
            + data
        )
        self.wfile.write(resp)
        cache_hit = answer.get("cacheHit", False)
        print(
            "rpc",
            answer.get("state", "ok"),
            answer.get("error", "-"),
            "cache",
            cache_hit,
            "ms",
            round((time.monotonic() - start) * 1000),
            flush=not cache_hit,
        )

    def do_GET(self):
        with lock:
            expire()
            auth = self.headers.get("Authorization", "")
            entry = tickets.get(auth[7:]) if auth.startswith("Bearer ") else None
            if self.path == "/snapshot" and entry:
                version = entry[1] if entry[1].suffix == ".gz" else entry[1].parent
                _touch_throttled(version)
                streams[version] += 1
            else:
                entry = None
        if not entry:
            self.send_error(403)
            return
        try:
            with entry[1].open("rb") as f:
                self.send_response(200)
                self.send_header("Content-Length", str(os.fstat(f.fileno()).st_size))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                shutil.copyfileobj(f, self.wfile, 128 * 1024)
        finally:
            with lock:
                streams[version] -= 1
                if not streams[version]:
                    del streams[version]


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def serve():
    os.umask(0o077)
    stopping = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stopping.set())
    # The lock survives stale socket files, and is released on abrupt exit.
    cache_fd = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY)
    fcntl.flock(cache_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if not os.access(ROOT, os.W_OK) or not os.access("/app/figscan", os.X_OK):
        raise RuntimeError("Snapshot cache or scanner unavailable")
    SOCKET.unlink(missing_ok=True)
    writer = threading.Thread(target=worker, args=(stopping,), daemon=True)
    try:
        with Server(str(SOCKET), Handler) as server:
            server.timeout = 0.25
            writer.start()
            if scheduler:
                threading.Thread(
                    target=scheduler.run, args=(warm_submit, active_pages), daemon=True
                ).start()
            if "FIGMA_READY_FD" in os.environ:
                fd = int(os.environ.pop("FIGMA_READY_FD"))
                os.write(fd, b"1")
                os.close(fd)
            while not stopping.is_set():
                if not writer.is_alive():
                    raise RuntimeError("Snapshot writer exited")
                server.handle_request()
    finally:
        stopping.set()
        SOCKET.unlink(missing_ok=True)
        if writer.is_alive():
            writer.join()
        _figscan.close()
        os.close(cache_fd)


if __name__ == "__main__":
    serve()

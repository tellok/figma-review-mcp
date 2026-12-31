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
import stat
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import Future
from datetime import datetime
from collections import Counter, OrderedDict, namedtuple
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

    def keys(self):
        return tuple(self._data)

    def clear(self):
        self._data.clear()
        self._bytes = 0


_json_cache = _BoundedLRU(64, max_bytes=2 << 20)
_page_cache = _BoundedLRU(128, max_bytes=4 << 20)
_resp_cache = _BoundedLRU(128, max_bytes=4 << 20)
_dep_cache = _BoundedLRU(256, max_bytes=256 << 10)

# Process-local, like download tickets. A fresh first page is the only issuer.
# A session also serves as a revocation fence for outstanding first-page probes.
_page_sessions = _BoundedLRU(128)
_PAGE_SECONDS = 900
_PageGrant = namedtuple("_PageGrant", "expires deadline revisions db index counts")
_PAGE_VIEWS = ("page", "overview", "compact")


def _deny_pages(token_hash, key, status):
    def affected(identity):
        return identity[0] == token_hash and (status == 401 or identity[1] == key)

    for domain in _page_sessions.keys():
        if affected(domain):
            _page_sessions.discard(domain)
    # A new first page may join a probe that started before the denial.
    for identity, flight in _flights.items():
        if affected(identity):
            flight.denied = status


def _history_denied(token, key, status):
    with lock:
        _deny_pages(_token_digest(token), key, status)


scheduler = Scheduler(on_denied=_history_denied) if os.getenv("FIGMA_PREWARM", "1") != "0" else None


def _restart_page():
    return dict(state="error", error="comparison_revision_mismatch", complete=False,
                hint="Restart at offset 0 without jobId and pass the new jobId on subsequent calls.")


def _stamp(st):
    return st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _counts(meta):
    return meta["added"], meta["removed"], meta["modified"], tuple(meta["coverage"])


@lru_cache(maxsize=64)
def _token_digest(token):
    return digest(token.encode())


@lru_cache(maxsize=256)
def _ns_name(token_hash, key, paths):
    return digest(encode([token_hash, key, paths]))


@lru_cache(maxsize=512)
def _job_hash(ns, key, versions, paths, ids, revisions=()):
    params = [key, versions, paths, ids]
    if revisions:
        params.append(revisions)
    return digest(encode([ns, params]))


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
    ckey = (os.fspath(path), *_stamp(st))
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
    ckey = (os.fspath(db_path), *_stamp(st), offset, limit)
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
        if entry.suffix == ".json":
            try:
                _retain_legacy_pair(entry)
            except OSError as exc:
                # Leave the evidence in place if the guard cannot be persisted.
                print("eviction deferred", exc.errno, flush=True)
                return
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
        vers = []
        meta = json.loads(p.read_bytes())
        snapshots = meta["snapshots"]
        for info in snapshots:
            v = valid(info["version"], _RE_VER)
            source = p.parent / v
            if len(snapshots) == 1:
                if "_sourceNamespace" in meta:
                    source = ROOT / valid(meta["_sourceNamespace"], _RE_NS) / v
            elif info.get("lastModified"):
                candidate = ROOT / _design_namespace(p.parent.name, v, info["lastModified"]) / v
                if candidate.exists():
                    source = candidate
            vers.append(source)
        vers = tuple(vers)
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
    revision_dirs = set()

    def evict(group):
        for p in group:
            if p.is_dir() and (p / "info.json").is_file():
                revision_dirs.add(p.parent)
            elif p.suffix == ".json":
                sources = _dep_versions(p)
                if len(sources) == 1 and sources[0].parent != p.parent:
                    revision_dirs.add(p.parent)
        remove_group(group)

    for group in groups:
        for p in group:
            if p.is_dir():
                cleanup_upgrade_temps(p)
            elif p.suffix == ".json":
                for ver in _dep_versions(p):
                    dependencies.setdefault(ver, []).append(group)
    for group in groups:
        entry = group[0]
        if entry in pinned or protected.intersection(group) or not entry.exists():
            continue
        if pressure:
            if shutil.disk_usage(ROOT).free >= RESERVE:
                break
        elif max(p.stat().st_mtime for p in group) >= cutoff:
            break
        evict(group)
        if entry in dependencies and not entry.exists():
            for result in dependencies[entry]:
                if not protected.intersection(result):
                    evict(result)
    # Only prune known snapshot parents, never arbitrary cache roots. A new
    # download can already have created its empty destination under pressure.
    for root in revision_dirs - pinned - {p.parent for p in pinned}:
        with contextlib.suppress(OSError):
            root.rmdir()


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


def prepare(root, key, versions, token, paths, progress, warm_job=None, modified=None, latest=False,
            required=None):
    if required is None:
        required = {root / v for v in versions}
    dirs = []
    for v in versions:
        if not (root / v).exists() and shutil.disk_usage(ROOT).free < RESERVE:
            with lock:
                if warm_job is not None:
                    _defer_background(warm_job)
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


def _matches(info, version, modified, paths):
    return (info.get("version") == version and info.get("geometry") is paths
            and info.get("lastModified") == modified)


@lru_cache(maxsize=512)
def _revision_path(root, version, modified, latest):
    return root.parent / _design_namespace(root.name, version, modified, latest) / version


@lru_cache(maxsize=512)
def _revision_path_str(root_parent_s, ns, version, modified, latest):
    return root_parent_s + "/" + _design_namespace(ns, version, modified, latest) + "/" + version


def _snapshot_path(root, version, modified, paths, latest=False):
    dest = _revision_path(root, version, modified, latest)
    # Legacy snapshots were explicitly pinned. Reuse only verified bytes, never
    # version-only preparation status or derived results.
    if not latest and not dest.exists():
        legacy = root / version
        if legacy.is_dir():
            with lock, contextlib.suppress(OSError, ValueError):
                if _matches(_read_version_info_cached(legacy), version, modified, paths):
                    return legacy
    return dest


def _snapshot_path_stat(root_s, root_parent_s, ns, version, modified, paths, latest=False):
    """Locked fast path combining revision path lookup and existence stat."""
    dest_s = _revision_path_str(root_parent_s, ns, version, modified, latest)
    st = _stat_or_none(dest_s)
    if st is not None:
        return dest_s, st
    if not latest:
        legacy_s = root_s + "/" + version
        st_leg = _stat_or_none(legacy_s)
        if st_leg is not None and stat.S_ISDIR(st_leg.st_mode):
            with contextlib.suppress(OSError, ValueError):
                if _matches(_read_version_info_cached(Path(legacy_s)), version, modified, paths):
                    return legacy_s, st_leg
    return dest_s, None


def _pair_matches(meta, versions, revisions, paths):
    snapshots = meta.get("snapshots", [])
    return len(snapshots) == 2 and all(
        _matches(s, v, m, paths) for s, v, m in zip(snapshots, versions, revisions)
    )


@lru_cache(maxsize=256)
def _revisions_digest(revisions):
    return digest(encode(revisions))


def _read_guard(path):
    try:
        return path.read_text()
    except FileNotFoundError:
        return None


def _read_guard_str(path_s):
    try:
        with open(path_s, "r", encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return None


def _write_guard(path, revision):
    # Only the queue writer publishes or evicts results.
    previous = _read_guard(path)
    if previous in (revision, "changed"):
        return
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text("changed" if previous is not None else revision)
    tmp.replace(path)


def _prior_path(root, versions):
    # The namespace already isolates credential, file and geometry. Eviction
    # doesn't have the original file key needed to reconstruct a legacy job ID.
    return root / (digest(encode(versions)) + ".prior")


def _retain_legacy_pair(status):
    try:
        snapshots = json.loads(status.read_bytes())["snapshots"]
        if len(snapshots) != 2:
            return
        versions = tuple(valid(s["version"], _RE_VER) for s in snapshots)
        revisions = tuple(s.get("lastModified") for s in snapshots)
    except (FileNotFoundError, ValueError, KeyError, TypeError, AttributeError):
        return
    # A legacy source may already have been replaced with a revision-specific
    # snapshot. Never infer the provenance of a result from today's layout.
    _write_guard(_prior_path(status.parent, versions), digest(encode(revisions)))


@lru_cache(maxsize=128)
def _legacy_pair(root, versions, legacy):
    # A scope can outlive the full legacy result. Scan outside the service lock
    # only on migration. No legacy jobs are created by the running service.
    previous = None
    for status in root.iterdir():
        if status.suffix != ".json" or status.is_symlink():
            continue
        try:
            snapshots = json.loads(status.read_bytes())["snapshots"]
            if tuple(s["version"] for s in snapshots) != versions:
                continue
            observed = digest(encode([s.get("lastModified") for s in snapshots]))
        except FileNotFoundError:
            # Concurrent eviction records the revision before removing it.
            continue
        except (ValueError, KeyError, TypeError, AttributeError):
            if status.stem == legacy:
                return "changed"
            continue
        if previous is not None and previous != observed:
            return "changed"
        previous = observed
    return previous


def _pair_guard(root, versions, legacy):
    marker = root / (legacy + ".pin")
    previous = _read_guard(marker)
    if previous is not None:
        return previous
    try:
        previous = _legacy_pair(root, versions, legacy)
    except FileNotFoundError:
        previous = None
    except OSError:
        # A status we cannot inspect must never authorize an unbound page.
        return "changed"
    retired = _read_guard(_prior_path(root, versions))
    if retired is not None and previous is not None and retired != previous:
        return "changed"
    return retired if retired is not None else previous


def _record_pair(root, key, versions, paths, revisions):
    # A numeric offset carries no revision. A second generation makes unpinned
    # continuations ambiguous, even after eviction and restart.
    versions = tuple(versions)
    legacy = _job_hash(root.name, key, versions, paths, ())
    current = digest(encode(revisions))
    previous = _pair_guard(root, versions, legacy)
    _write_guard(root / (legacy + ".pin"), current if previous in (None, current) else "changed")


def comparison(root, params, dirs, hits, started):
    key, versions, paths, ids = params[:4]
    revisions = tuple(params[4]) if len(params) > 4 else ()
    job = _job_hash(root.name, key, tuple(versions), paths, tuple(ids), revisions)
    source = None
    reused = False
    if ids:
        full = [key, versions, paths, [], *params[4:]]
        pair = _job_hash(root.name, key, tuple(versions), paths, (), revisions)
        source = root / (pair + ".db")
        reused = source.is_file() and (root / (pair + ".json")).is_file()
        comparison(root, full, dirs, hits, started)
    elif (root / (job + ".db")).is_file() and (root / (job + ".json")).is_file():
        result = json.loads((root / (job + ".json")).read_bytes())
        if revisions and not _pair_matches(result, versions, revisions, paths):
            raise RevisionMismatch
        return result
    temp = root / (job + ".tmp")
    temp.unlink(missing_ok=True)
    begin = time.monotonic()
    result = compare(*dirs, temp, ids, source)
    if revisions and not ids:
        _record_pair(root, key, versions, paths, revisions)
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
    if not ids:
        return []
    revisions, failure = _probe_versions(token, key, paths, versions, warm=True)
    if failure:
        return list(ids)
    with lock:
        for v, stamp in reversed(list(zip(versions, revisions))):
            path = _snapshot_path(root, v, stamp, paths)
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
    result = dict(error=type(exc).__name__, retryable=transient or isinstance(exc, RevisionMismatch),
                  complete=False)
    if status:
        result.update(status=status, error=f"HTTPError {status}")
    if transient:
        header = exc.headers.get("Retry-After") if status and exc.headers else None
        if header or status == 429:
            result["retryAfter"] = retry_seconds(header)
    return result


class _WarmStatus(dict):
    """Still background-only. The first foreground reader promotes it to a plain dict."""


class _WarmDeferred(Exception):
    """A new scheduler window or a foreground submission can resume the work."""


def _defer_background(job):
    # Call under lock. No foreground reader can adopt the job between the
    # decision to defer and its removal.
    if isinstance(jobs.get(job), _WarmStatus):
        jobs.pop(job)
        raise _WarmDeferred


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

        def progress(stage, version=None, job=job, token=token):
            with lock:
                background = isinstance(jobs.get(job), _WarmStatus)
                if background and stage == "downloading" and not scheduler.charge(token):
                    _defer_background(job)
                status = _WarmStatus if background else dict
                jobs[job] = status(jobId=job, state=stage, version=version, complete=False)
            print(job[:10], stage, flush=True)

        try:
            key, versions, paths = params[:3]
            revisions = params[4]
            if len(versions) == 2:
                dirs = [_snapshot_path(root, v, m, paths) for v, m in zip(versions, revisions)]
            else:
                base = ROOT / _ns_name(_token_digest(token), key, paths)
                dirs = [_snapshot_path(base, versions[0], revisions[0], paths, params[5])]
            if len(params) > 5 and params[5] == "quick":
                progress("indexing_changes")
                result = json.loads((root / (job + ".json")).read_bytes())
                total = sum(result[k] for k in ("added", "modified", "removed"))
                quick.build(dirs, root / (job + ".db"),
                            root / (job + ".quick2"), total)
                with lock:
                    jobs.pop(job, None)
                continue
            if len(params) > 5 and params[5] == "aggregate":
                progress("summarizing")
                result = json.loads((root / (job + ".json")).read_bytes().decode())
                temp = root / (job + ".gz.tmp")
                total = sum(result[k] for k in ("added", "modified", "removed"))
                result["aggregate"] = report(
                    dirs, root / (job + ".db"), temp, total
                )
                temp.replace(root / (job + ".gz"))
                result["summaryMs"] = round((time.monotonic() - started) * 1000)
                tmp = root / (job + ".json.tmp")
                tmp.write_bytes(encode(result))
                tmp.replace(root / (job + ".json"))
                with lock:
                    jobs.pop(job, None)
                print("summary", job[:10], total, result["summaryMs"], flush=True)
                continue
            hits = [d.exists() for d in dirs]
            if warm and (
                shutil.disk_usage(ROOT).free < RESERVE
                or scheduler.after.get(token, 0) > time.monotonic()
            ):
                with lock:
                    _defer_background(job)
            root.mkdir(exist_ok=True)
            os.utime(root, None)
            latest = len(params) > 5 and params[5] is True
            for d, stamp in zip(dirs, revisions):
                d.parent.mkdir(exist_ok=True)
                prepare(d.parent, key, [d.name], token, paths, progress, job if warm else None, stamp, latest,
                        {*dirs, root})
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
                if dirs[0].parent != root:
                    result["_sourceNamespace"] = dirs[0].parent.name
                tmp = root / (job + ".json.tmp")
                tmp.write_bytes(encode(result))
                tmp.replace(root / (job + ".json"))
            with lock:
                jobs.pop(job, None)
            print(job[:10], "ready", result["jobMs"], hits, flush=True)
        except _WarmDeferred:
            # Removed under lock. A new submission may already own the same id.
            pass
        except Exception as err:  # noqa: BLE001 - isolate failures without exposing secrets
            failure = _failure(err)
            if failure["retryable"]:
                failure.setdefault("retryAfter", 2)
            if failure.get("status") == 429 and scheduler:
                scheduler.backoff(token, failure["retryAfter"])
            with lock:
                if token and failure.get("status") in (401, 403):
                    _deny_pages(_token_digest(token), key, failure["status"])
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
class _SlotLimiter:
    """Bounded concurrency limiter backed by C-implemented SimpleQueue."""

    __slots__ = ("_slots",)

    def __init__(self, limit):
        self._slots = queue.SimpleQueue()
        for _ in range(limit):
            self._slots.put(None)

    def __enter__(self):
        self._slots.get()

    def __exit__(self, *args):
        self._slots.put(None)


class _Flight:
    """Lightweight single-result flight allocating a waiter lock only on contention."""

    __slots__ = ("warm", "denied", "_done", "_result", "_waiter", "_waiters")

    def __init__(self, warm):
        self.warm = warm
        self.denied = None
        self._done = False
        self._result = None
        self._waiter = None
        self._waiters = None

    def _complete_locked(self, result):
        if self._done:
            return None, None
        self._result = result
        self._done = True
        waiter = self._waiter
        waiters = self._waiters
        self._waiter = None
        self._waiters = None
        return waiter, waiters

    @staticmethod
    def _wake(waiter, waiters):
        if waiter is not None:
            waiter.release()
        if waiters is not None:
            for w in waiters:
                w.release()

    def set_result(self, result):
        with lock:
            waiter, waiters = self._complete_locked(result)
        self._wake(waiter, waiters)

    def result(self, timeout=None):
        if self._done:
            return self._result
        w = threading.Lock()
        w.acquire()
        with lock:
            if self._done:
                return self._result
            if self._waiter is None:
                self._waiter = w
            elif self._waiters is None:
                self._waiters = [w]
            else:
                self._waiters.append(w)
        if timeout is None:
            w.acquire()
        elif not w.acquire(timeout=timeout):
            with lock:
                if self._done:
                    return self._result
                if self._waiter is w:
                    self._waiter = None
                elif self._waiters is not None:
                    with contextlib.suppress(ValueError):
                        self._waiters.remove(w)
            raise TimeoutError
        return self._result


def _pop_flight_locked(identity, future):
    if _flights.get(identity) is future:
        del _flights[identity]


def _fail_orphan_flight(args, exc):
    flight = None
    for item in args:
        if isinstance(item, _Flight):
            flight = item
            break
    if flight is None:
        return
    identity = args[0] if args and isinstance(args[0], tuple) and len(args[0]) == 8 else None
    failure = dict(state="error", **_failure(exc))
    with lock:
        if identity is not None:
            _pop_flight_locked(identity, flight)
        else:
            for k, v in list(_flights.items()):
                if v is flight:
                    del _flights[k]
                    break
        waiter, waiters = flight._complete_locked(failure)
    _Flight._wake(waiter, waiters)


class _ProbeQueue(OrderedDict):
    """FIFO with constant-time removal of a particular submission under the pool lock."""

    def qsize(self):
        return len(self)


class _ProbePool:
    """Lightweight lazily-scaled worker pool avoiding per-probe Future/_WorkItem overhead."""

    def __init__(self, max_workers=3):
        self._max_workers = max_workers
        self._queue = _ProbeQueue()
        self._ready = threading.Condition(threading.Lock())
        self._closed = False
        self._pending = 0
        self._next_id = 0
        self._threads = []

    def _start_worker_locked(self):
        t = threading.Thread(
            target=self._run,
            name=f"revision_{self._next_id}",
            daemon=True,
        )
        t.start()
        self._next_id += 1
        self._threads.append(t)

    def _finish(self):
        with self._ready:
            self._pending -= 1
            if self._closed and not self._pending:
                self._ready.notify_all()

    def _execute(self, fn, args):
        try:
            fn(*args)
        except Exception as exc:  # isolate worker faults and keep the pool alive
            _fail_orphan_flight(args, exc)
            print("probe worker error", type(exc).__name__, flush=True)
        except BaseException as exc:
            _fail_orphan_flight(args, exc)
            raise
        finally:
            self._finish()

    def _run(self):
        abandoned = ()
        try:
            while True:
                with self._ready:
                    while not self._queue:
                        if self._closed:
                            return
                        self._ready.wait()
                    _, item = self._queue.popitem(last=False)
                self._execute(*item)
                del item
        finally:
            with self._ready:
                self._threads.remove(threading.current_thread())
                if self._queue and not self._closed:
                    with contextlib.suppress(RuntimeError, OSError):
                        self._start_worker_locked()
                # Last worker died during shutdown or failed to restart. Do not
                # leave accepted flights waiting forever or replay them later.
                if self._queue and not self._threads:
                    abandoned = list(self._queue.values())
                    self._queue.clear()
            for _, args in abandoned:
                _fail_orphan_flight(args, ConnectionError("probe worker stopped"))
                self._finish()

    def submit(self, fn, *args, ticket=None):
        with self._ready:
            if self._closed:
                raise RuntimeError("cannot schedule new futures after shutdown")
            if len(self._queue) >= 16:
                raise RuntimeError("probe pool full")
            if self._pending >= len(self._threads) and len(self._threads) < self._max_workers:
                self._start_worker_locked()
            self._queue[object() if ticket is None else ticket] = (fn, args)
            self._pending += 1
            self._ready.notify()

    def run_if_queued(self, ticket):
        # Removal is the only ownership transfer. A worker may already own
        # the submission even before it enters _fetch_owner.
        with self._ready:
            if self._closed:
                return
            item = self._queue.pop(ticket, None)
        if item is not None:
            self._execute(*item)

    def shutdown(self, wait=True):
        with self._ready:
            threads = list(self._threads)
            self._closed = True
            self._ready.notify_all()
            if wait:
                # An inline owner is not in _threads.
                while self._pending:
                    self._ready.wait()
        if wait:
            for t in threads:
                t.join()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


_variant_cache = _BoundedLRU(64, max_bytes=12 << 20)
_heads = _BoundedLRU(128, max_bytes=1 << 20)
_flights = {}
_network_slots = _SlotLimiter(3)
_opener_lock = threading.Lock()
_upstream_opener = None


def _get_upstream_opener():
    global _upstream_opener
    opener = _upstream_opener
    if opener is None:
        with _opener_lock:
            opener = _upstream_opener
            if opener is None:
                opener = urllib.request.build_opener(_NoRedirect)
                _upstream_opener = opener
    return opener


def _upstream(key, token, endpoint, params, limit):
    url = "https://api.figma.com/v1/files/" + key + endpoint + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"X-Figma-Token": token, "Cache-Control": "no-cache"})
    with _get_upstream_opener().open(req, timeout=15) as res:
        body = res.read(limit + 1)
        if len(body) > limit:
            raise OverflowError
        return json.loads(body)


@lru_cache(maxsize=256)
def _modified(value):
    # Preserve the original precision. Never round different edits together.
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:[.][0-9]{1,9})?(?:Z|[+-][0-9]{2}:[0-9]{2})",
        value,
    ):
        raise ValueError("invalid lastModified")
    datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value


@lru_cache(maxsize=512)
def _design_namespace(ns, version, modified, latest=False):
    # Separate revisions own .partial, job/status and delta files. Only
    # immutable full indexes can be hard-linked across these roots.
    # Every pre-1.3.2 snapshot was downloaded with an explicit version.
    return digest(encode(["design-live-v1" if latest else "design-v2", ns, version, modified]))


def _cache_fetch(name, a, token, warm=False, pool=None):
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
    variant = bool(a.get("paths")) if probe else encode(params)
    identity = (_token_digest(token), key, name, endpoint, variant, version, modified, latest)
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
            if len(_flights) >= 16 or (warm and not scheduler.charge(token, reserve=2)):
                return {"state": "busy"}
            _flights[identity] = future = _Flight(warm)
            owner = True
        else:
            if not warm:
                future.warm = False
            owner = False
    if not owner:
        return future if pool else future.result(timeout=32)
    # Register the in-flight request before submitting it. A burst of identical
    # callers shares one future without queuing extra tasks behind the owner.
    if pool:
        try:
            pool.submit(_fetch_owner, identity, token, params, future)
        except (RuntimeError, OSError):
            with lock:
                _pop_flight_locked(identity, future)
                waiter, waiters = future._complete_locked({"state": "busy"})
            _Flight._wake(waiter, waiters)
        return future
    return _fetch_owner(identity, token, params, future)


def _probe_head(token_hash, token, key, paths, version, warm=False, pool=None, ticket=None):
    params = {"version": version, "depth": 1, "geometry": "paths"} if paths else {"version": version, "depth": 1}
    identity = (token_hash, key, "design_head", "", paths, version, None, False)
    with lock:
        future = _flights.get(identity)
        if future is None:
            # Explicit revision probes always have maxAgeMs=0. Invalidate before
            # I/O so failures (including revoked access) never fall back to cache.
            _heads.discard(identity)
            if len(_flights) >= 16 or (warm and not scheduler.charge(token, reserve=2)):
                return {"state": "busy"}
            _flights[identity] = future = _Flight(warm)
            owner = True
        else:
            if not warm:
                future.warm = False
            owner = False
    if not owner:
        return future if pool else future.result(timeout=32)
    if pool:
        try:
            if ticket is None:
                pool.submit(_fetch_owner, identity, token, params, future)
            else:
                pool.submit(_fetch_owner, identity, token, params, future, ticket=ticket)
        except (RuntimeError, OSError):
            with lock:
                _pop_flight_locked(identity, future)
                waiter, waiters = future._complete_locked({"state": "busy"})
            _Flight._wake(waiter, waiters)
        return future
    return _fetch_owner(identity, token, params, future)


def _fetch_owner(identity, token, params, future):
    _, key, name, endpoint, _, version, modified, latest = identity
    probe = name == "design_head"
    try:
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
                    deferred = False
                    waiter = waiters = None
                    with lock:
                        if future.warm and not scheduler.charge(token, reserve=2):
                            # Foreground join and budget deferral are mutually exclusive.
                            _pop_flight_locked(identity, future)
                            waiter, waiters = future._complete_locked({"state": "busy"})
                            deferred = True
                    if deferred:
                        _Flight._wake(waiter, waiters)
                        return {"state": "busy"}
                    data = _upstream(key, token, "/nodes", dict(params, ids="0:1"), 2 << 20)
            observed = data.get("version")
            if not (version is not None and type(observed) is str and observed == version):
                observed = valid(observed, _RE_VER)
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
                name_val = data.get("name")
                result["name"] = name_val
                # The other fields are bounded scalars. Avoid serializing a head
                # just to size the optional design-read TTL cache.
                head_size = 512 if name_val is None else 512 + len(str(name_val).encode())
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
            if result.get("status") in (401, 403):
                _deny_pages(identity[0], key, result["status"])
            elif future.denied and result["state"] == "ready":
                result = dict(state="error", status=future.denied, error="access_denied", retryable=False)
            if probe and result["state"] == "ready":
                if head_size <= 1 << 20:
                    _heads.put(identity, (checked, result), head_size)
            waiter, waiters = future._complete_locked(result)
            _pop_flight_locked(identity, future)
        _Flight._wake(waiter, waiters)
        return result
    finally:
        if not future._done:
            with lock:
                _pop_flight_locked(identity, future)
                waiter, waiters = future._complete_locked(
                    dict(state="error", error="WorkerError", retryable=True, complete=False)
                )
            _Flight._wake(waiter, waiters)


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


_COMPARE_VIEWS = frozenset(("page", "summary", "export", *quick.VIEWS))


def _probe_versions(token, key, paths, versions, warm=False, pool=None, token_hash=None):
    if token_hash is None:
        token_hash = _token_digest(token)
    # Only the scheduler reuses observations across scopes, for a single tick.
    def probe(v, executor=None, ticket=None):
        if not warm:
            return _probe_head(token_hash, token, key, paths, v, pool=executor, ticket=ticket)
        identity = (token, key, paths, v)
        if identity not in scheduler.revisions:
            scheduler.revisions[identity] = _probe_head(token_hash, token, key, paths, v, warm=True)
        return scheduler.revisions[identity]

    # Socket handlers overlap independent endpoints. The same network slots
    # and in-flight map bound and deduplicate probes with design reads.
    first = versions[0]
    distinct = len(versions) == 2 and first != versions[1]
    # Only this call's own submission can match. Joining an existing flight
    # never publishes the new ticket, even if it is still queued.
    ticket = object() if distinct and not warm and isinstance(pool, _ProbePool) else None
    right = probe(versions[1], pool, ticket) if distinct and pool else None
    left = probe(first)
    if ticket is not None:
        pool.run_if_queued(ticket)
    heads = [left]
    if distinct:
        if right is None:
            right = probe(versions[1])
        heads.append(right.result(timeout=32) if isinstance(right, (_Flight, Future)) else right)
    elif len(versions) == 2:
        heads.append(left)
    for head in heads:
        if head["state"] != "ready":
            return (), dict(head, complete=False)
    return tuple(head["lastModified"] for head in heads), None


def dispatch(name, a, token, warm=False, encoded=None, pool=None):
    revisions = ()
    prior = None
    session = None
    key = None
    paths = False
    token_hash = None
    if name in ("figma_compare_result", "figma_compare_versions"):
        versions = (valid(a["fromVersion"], _RE_VER), valid(a["toVersion"], _RE_VER))
    elif (name in ("figma_get_snapshot_info", "figma_read_nodes")
          or (name == "figma_download_snapshot" and not a.get("ticket"))
          or (name == "figma_prepare_snapshot" and "lastModified" not in a)):
        # design_tree/rest already checked their private preparation request.
        versions = (valid(a["version"], _RE_VER),)
    else:
        versions = ()
    if versions:
        key = valid(a["fileKey"], _RE_KEY)
        paths = bool(a.get("paths"))
        token_hash = _token_digest(token)
        if len(versions) == 2 and not warm and a.get("view", "page") in _PAGE_VIEWS:
            offset = a.get("offset", 0)
            domain = (token_hash, key)
            with lock:
                session = _page_sessions.get(domain)
                if type(offset) is int and offset > 0 and "jobId" in a:
                    try:
                        job = valid(a["jobId"], _RE_NS)
                        grant = session.get(job) if session else None
                        # Bound elapsed time across both clock rollback and host suspend.
                        if grant and (time.time() >= grant.expires or time.monotonic() >= grant.deadline):
                            session.discard(job)
                            return _restart_page()
                        if (not grant or type(a.get("paths", False)) is not bool
                                or not isinstance(a.get("nodeIds", []), list)):
                            return _restart_page()
                        return _dispatch_locked(
                            name, a, token, warm, grant.revisions, encoded, prior,
                            key, paths, token_hash, versions, frozen=grant
                        )
                    except (ValueError, TypeError, KeyError, IndexError, AttributeError,
                            OSError, sqlite3.Error, RecursionError):
                        return _restart_page()
                if offset:
                    session = None
                elif session is None:
                    session = _BoundedLRU(64)
                    _page_sessions.put(domain, session)
        revisions, failure = _probe_versions(
            token, key, paths, versions, warm, pool, token_hash
        )
        if failure:
            return failure
        if len(versions) == 1:
            a = dict(a, lastModified=revisions[0], latest=False)
        elif a.get("offset") and "jobId" not in a:
            ns = _ns_name(token_hash, key, paths)
            legacy = _job_hash(ns, key, versions, paths, ())
            try:
                if not os.path.exists(os.fspath(ROOT) + "/" + ns + "/" + legacy + ".pin"):
                    prior = _pair_guard(ROOT / ns, versions, legacy)
            except OSError:
                prior = "changed"
    with lock:
        if session is not None and _page_sessions.get(domain) is not session:
            return _restart_page()
        return _dispatch_locked(
            name, a, token, warm, revisions, encoded, prior, key, paths, token_hash, versions,
            session=session
        )


def _dispatch_locked(
    name, a, token, warm, revisions, encoded, prior, key=None, paths=False, token_hash=None, versions=(),
    session=None, frozen=None,
):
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
    if key is None:
        key = valid(a.get("fileKey"), _RE_KEY)
        paths = bool(a.get("paths", False))
        token_hash = _token_digest(token)
    ns = _ns_name(token_hash, key, paths)
    root_parent_s = os.fspath(ROOT)
    modified = None
    path = None
    path_s = None
    st_path = None
    if name in ("design_tree", "design_rest", "figma_prepare_snapshot",
                "figma_get_snapshot_info", "figma_read_nodes", "figma_download_snapshot"):
        version = versions[0] if versions else valid(a.get("version"), _RE_VER)
        modified = _modified(a.get("lastModified"))
        latest = a.get("latest") is True
        path_s, st_path = _snapshot_path_stat(
            root_parent_s + "/" + ns, root_parent_s, ns, version, modified, paths, latest
        )
        path = Path(path_s)
        ns = _design_namespace(ns, version, modified, latest)
        revisions = (modified,)
    root_s = root_parent_s + "/" + ns
    if name == "activity":
        if a.get("accessDenied") in (401, 403):
            _deny_pages(token_hash, key, a["accessDenied"])
        elif scheduler:
            if "retryAfter" in a:
                scheduler.backoff(token, a["retryAfter"])
            else:
                scheduler.record(
                    token, key, paths, a.get("nodeIds", [])[:32], a.get("head")
                )
        return {"state": "ok"}
    now = time.time()
    if not warm and not frozen:
        st_root = _stat_or_none(root_s)
        if st_root is not None:
            _touch_throttled(root_s, st_root, now)
    if name in (
        "figma_prepare_snapshot",
        "figma_compare_versions",
        "figma_compare_result",
    ):
        if not versions:
            if name == "figma_prepare_snapshot":
                versions = (version,)
            else:
                versions = (valid(a.get("fromVersion"), _RE_VER), valid(a.get("toVersion"), _RE_VER))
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
        if (view not in _COMPARE_VIEWS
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
        pair = len(versions) == 2
        job = _job_hash(ns, key, versions, paths, ids, revisions if pair else ())
        if pair:
            if "jobId" in a and a["jobId"] != job:
                return _restart_page()
            if offset_val and "jobId" not in a:
                marker = root_s + "/" + _job_hash(ns, key, versions, paths, ()) + ".pin"
                try:
                    previous = _read_guard_str(marker)
                except OSError:
                    previous = "changed"
                if previous is None:
                    previous = prior
                if previous not in (None, _revisions_digest(revisions)):
                    return dict(state="error", error="pin_job_id_for_pagination", complete=False,
                                hint="Restart at offset 0 and pass the returned jobId on subsequent calls.")
        base_job = root_s + "/" + job
        status_s = base_job + ".json"
        if pair:
            v0_s, st_v0 = _snapshot_path_stat(root_s, root_parent_s, ns, versions[0], revisions[0], paths)
            if versions[1] == versions[0] and revisions[1] == revisions[0]:
                v1_s, st_v1 = v0_s, st_v0
            else:
                v1_s, st_v1 = _snapshot_path_stat(root_s, root_parent_s, ns, versions[1], revisions[1], paths)
            vpath_s = (v0_s, v1_s)
            st_vers = (st_v0, st_v1)
        else:
            vpath_s = (path_s,)
            st_vers = (st_path,)
        db_s = base_job + ".db" if pair else None
        st_status = _stat_or_none(status_s)
        st_db = _stat_or_none(db_s) if db_s is not None else True
        if st_status is None or any(s is None for s in st_vers) or st_db is None:
            if frozen:
                return _restart_page()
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
            if not warm and isinstance(jobs.get(job), _WarmStatus):
                jobs[job] = dict(jobs[job])
            if name == "figma_compare_result":
                return jobs.get(job, {"state": "not_found", "complete": False})
            if warm and job in jobs and jobs[job]["state"] != "failed":
                return {"state": "pending"}
            if job not in jobs or jobs[job]["state"] == "failed":
                if pending.full():
                    return {"state": "busy", "complete": False}
                params = [key, list(versions), paths, list(ids), revisions]
                if not pair:
                    params.append(latest)
                status = _WarmStatus if warm else dict
                jobs[job] = status(state="queued", jobId=job, complete=False)
                pending.put_nowait((job, root, params, token, warm))
            return jobs.get(job, {"state": "queued", "jobId": job, "complete": False})
        if warm:
            if not _pair_matches(_read_json_cached(status_s, st_status), versions, revisions, paths):
                raise RevisionMismatch
            return {"state": "ready"}
        grouped = view == "overview" or (view == "compact" and "groupBy" in a)
        if frozen:
            # Validate against the recomputed job before any encoded/page cache hit.
            # Never touch, queue, rebuild or switch generations on a continuation.
            if (any(s.st_mtime <= now - TTL for s in (st_status, st_db, *st_vers))
                    or not stat.S_ISREG(st_status.st_mode) or not stat.S_ISREG(st_db.st_mode)
                    or _stamp(st_db) != frozen.db
                    or any(os.path.islink(p) for p in (root_s, status_s, db_s, *vpath_s))):
                return _restart_page()
            meta = _read_json_cached(status_s, st_status)
            if (meta.get("jobId") != job or meta.get("state") != "ready"
                    or meta.get("complete") is not True or meta.get("scope") != list(ids)
                    or _counts(meta) != frozen.counts
                    or not _pair_matches(meta, versions, revisions, paths)):
                return _restart_page()
            for p, v, m, snapshot_meta in zip(vpath_s, versions, revisions, meta["snapshots"]):
                info = _read_version_info_cached(Path(p))
                if (not _matches(info, v, m, paths) or info.get("sha256") != snapshot_meta.get("sha256")
                        or not os.path.isfile(p + "/file.json")):
                    return _restart_page()
            if grouped and _stamp(os.lstat(base_job + ".quick2")) != frozen.index:
                return _restart_page()
        else:
            st_status = _touch_throttled(status_s, st_status, now)
            for p, s in zip(vpath_s, st_vers):
                _touch_throttled(p, s, now)
            if db_s is not None:
                touched = _touch_throttled(db_s, st_db, now)
                if touched is not st_db:
                    grants = _page_sessions.get((token_hash, key))
                    previous = grants.get(job) if grants else None
                    # A live summary may touch the same database without granting more time.
                    if previous and previous.db == _stamp(st_db) and touched.st_ino == st_db.st_ino:
                        grants.put(job, previous._replace(db=_stamp(touched)))
                    st_db = touched

        def deliver(result):
            if session is not None and result.get("complete") is True and result.get("jobId") == job:
                idx = _stat_or_none(base_job + ".quick2")
                session.put(job, _PageGrant(
                    now + _PAGE_SECONDS, time.monotonic() + _PAGE_SECONDS,
                    revisions, _stamp(st_db), _stamp(idx) if idx else None, _counts(result)
                ))
            return result

        if (encoded is not None and name == "figma_compare_result" and view in ("page", "summary")
                and (view == "page" or os.path.exists(base_job + ".gz"))):
            fast_key = (base_job, *_stamp(st_status), *_stamp(st_db), view, offset_val, limit_val)
            hit = _resp_cache.get(fast_key)
            if hit is not None:
                encoded["body"] = hit[1]
                return deliver(hit[0])
            encoded["key"] = fast_key

        cached_meta = _read_json_cached(status_s, st_status)
        if not pair:
            if not _matches(cached_meta["snapshots"][0], version, modified, paths):
                raise RevisionMismatch
            result = dict(cached_meta)
            result.pop("_sourceNamespace", None)
            return result
        if not _pair_matches(cached_meta, versions, revisions, paths):
            raise RevisionMismatch

        total = (
            cached_meta["added"] + cached_meta["modified"] + cached_meta["removed"]
        )
        if view != "page":
            index = Path(base_job + ".quick2")
            gz = Path(base_job + ".gz")
            if view in quick.VIEWS:
                if (view == "compact" and "groupBy" not in a) or index.is_file():
                    return deliver(quick.read(Path(db_s), index, cached_meta, a, total))
                if frozen:
                    return _restart_page()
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
                    params = [key, list(versions), paths, list(ids), revisions]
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
        return deliver(result)

    if modified is None:
        raise ValueError("tool")
    st_dir = st_path
    if st_dir is None or not stat.S_ISDIR(st_dir.st_mode):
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
    if not _matches(info, version, modified, paths):
        raise RevisionMismatch
    if name in ("design_tree", "design_rest"):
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


def _dispatch_encoded(name, a, token, pool=None):
    """Share validation and revision selection with unencoded and background reads."""
    encoded = {}
    answer = dispatch(name, a, token, encoded=encoded, pool=pool)
    if "body" in encoded:
        return answer, encoded["body"]
    data = encode(answer)
    if "key" in encoded and answer.get("cacheHit"):
        with lock:
            _resp_cache.put(encoded["key"], (answer, data), size=len(data))
    return answer, data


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
                answer, data = _dispatch_encoded(req["name"], req["args"], token, self.server.probes)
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

    def __init__(self, *args, **kwargs):
        self.probes = _ProbePool(max_workers=3)
        super().__init__(*args, **kwargs)

    def server_close(self):
        super().server_close()
        self.probes.shutdown()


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

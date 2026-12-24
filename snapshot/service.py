"""Private Unix socket only. A bounded, single-worker queue keeps MCP calls short."""

import base64
import contextlib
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
from collections import Counter
from pathlib import Path

from aggregate import report
from engine import (
    RESERVE,
    attributes,
    brief,
    compare,
    connect,
    digest,
    encode,
    snapshot,
)
from prewarm import Scheduler, retry_seconds

ROOT = Path("/cache")
SOCKET = Path("/ipc/snapshot.sock")
TTL = 7 * 86400
jobs = {}
scheduler = Scheduler() if os.getenv("FIGMA_PREWARM", "1") != "0" else None
tickets = {}
streams = Counter()
pending = queue.Queue(maxsize=8)
lock = threading.RLock()


def cache_groups():
    """Version directories and paired result files share one global LRU."""
    for root in ROOT.iterdir():
        if (
            root.is_symlink()
            or not root.is_dir()
            or not re.fullmatch("[0-9a-f]{64}", root.name)
        ):
            continue
        results = {}
        for entry in root.iterdir():
            if entry.is_symlink():
                continue
            if entry.is_dir() and re.fullmatch(r"[0-9]+(?:[.]partial)?", entry.name):
                yield (entry,)
            elif entry.is_file() and entry.suffix in (".json", ".db", ".gz", ".tmp"):
                results.setdefault(
                    entry.stem if entry.suffix != ".tmp" else entry.name, []
                ).append(entry)
        yield from results.values()


def remove_group(group):
    for entry in group:
        try:
            if entry.is_dir():
                shutil.rmtree(entry)
            else:
                entry.unlink(missing_ok=True)
        except OSError as exc:
            print("eviction failed", exc.errno, flush=True)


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
            if p.suffix == ".json":
                try:
                    for info in json.loads(p.read_bytes())["snapshots"]:
                        dependencies.setdefault(p.parent / info["version"], []).append(
                            group
                        )
                except (ValueError, KeyError, TypeError, OSError):
                    continue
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


def prepare(root, key, versions, token, paths, progress, warm=False):
    required = {root / v for v in versions}
    dirs = []
    for v in versions:
        if not (root / v).exists() and shutil.disk_usage(ROOT).free < RESERVE:
            if warm:
                raise ValueError("disk reserve")
            with lock:
                reclaim(required, pressure=True)
        # snapshot rechecks actual free space before starting the download.
        dirs.append(snapshot(root, key, v, token, paths, progress))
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
        return json.loads((root / (job + ".json")).read_bytes())
    temp = root / (job + ".tmp")
    temp.unlink(missing_ok=True)
    begin = time.monotonic()
    result = compare(*dirs, temp, ids, source)
    temp.replace(root / (job + ".db"))
    result.update(
        compareMs=round((time.monotonic() - begin) * 1000),
        pairCacheHit=reused,
        filteredFromPair=bool(ids),
        snapshots=[json.loads((p / "info.json").read_bytes()) for p in dirs],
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
    root = ROOT / digest(encode([digest(token.encode()), key, paths]))
    pages = {}
    with lock:
        for v in reversed(versions):
            path = root / v
            if not ids or not (path / "index.db").exists():
                continue
            with contextlib.closing(connect(path)) as db:
                for nid in ids:
                    row = db.execute(
                        "SELECT id,parent FROM nodes WHERE id=?", (nid,)
                    ).fetchone()
                    while row and row[1] and row[1] != 1:
                        row = db.execute(
                            "SELECT id,parent FROM nodes WHERE pos=?", (row[1],)
                        ).fetchone()
                    if row and row[1] == 1:
                        pages.setdefault(nid, []).append(row[0])
    return list(dict.fromkeys([p for nid in ids for p in pages.get(nid, [])] + ids))


def warm_submit(token, args):
    with lock:
        if pending.qsize() >= 6 or shutil.disk_usage(ROOT).free < RESERVE:
            return "busy"
        return dispatch("figma_compare_versions", args, token, warm=True)["state"]


def worker():
    next_cleanup = 0
    while True:
        if time.monotonic() >= next_cleanup:
            with lock, contextlib.suppress(OSError):
                cleanup()
            next_cleanup = time.monotonic() + 300
        try:
            job, root, params, token, warm = pending.get(timeout=300)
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
            if len(params) > 4:
                progress("summarizing")
                result = json.loads((root / (job + ".json")).read_bytes())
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
            dirs = prepare(root, key, versions, token, paths, progress, warm)
            if len(dirs) == 2:
                progress("comparing")
                result = comparison(root, params, dirs, hits, started)
            else:
                result = {
                    "snapshots": [json.loads((dirs[0] / "info.json").read_bytes())],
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
            code = type(err).__name__
            if isinstance(err, urllib.error.HTTPError):
                code += " " + str(err.code)
                if err.code == 429 and scheduler:
                    scheduler.backoff(token, err.headers.get("Retry-After"))
            jobs[job] = {
                "jobId": job,
                "state": "failed",
                "complete": False,
                "error": code,
                "retryAfter": retry_seconds(err.headers.get("Retry-After"))
                if isinstance(err, urllib.error.HTTPError) and err.code == 429
                else None,
            }
            print(job[:10], code, flush=True)
        finally:
            del progress
            token = None
            pending.task_done()


def expire():
    for k, (deadline, _) in list(tickets.items()):
        if time.time() >= deadline:
            tickets.pop(k, None)


def valid(s, pattern):
    if not isinstance(s, str) or not re.fullmatch(pattern, s):
        raise ValueError("invalid input")
    return s


def dispatch(name, a, token, warm=False):
    expire()
    if name == "figma_download_snapshot" and a.get("ticket"):
        entry = tickets.get(a["ticket"])
        if not entry:
            raise ValueError("expired ticket")
        p = entry[1]
        os.utime(p.parent, None)
        offset = int(a.get("offset", 0))
        if not 0 <= offset <= p.stat().st_size:
            raise ValueError("offset")
        with p.open("rb") as f:
            f.seek(offset)
            chunk = f.read(48 * 1024)
            return {
                "offset": offset,
                "nextOffset": f.tell(),
                "eof": f.tell() == p.stat().st_size,
                "base64": base64.b64encode(chunk).decode(),
            }
    key = valid(a.get("fileKey"), r"[A-Za-z0-9_-]{1,128}")
    paths = bool(a.get("paths", False))
    root = ROOT / digest(encode([digest(token.encode()), key, paths]))
    if name == "activity":
        if scheduler:
            if "retryAfter" in a:
                scheduler.backoff(token, a["retryAfter"])
            else:
                scheduler.record(
                    token, key, paths, a.get("nodeIds", [])[:32], a.get("head")
                )
        return {"state": "ok"}
    if root.exists() and not warm:
        os.utime(root, None)
    if name in (
        "figma_prepare_snapshot",
        "figma_compare_versions",
        "figma_compare_result",
    ):
        keys = (
            ["version"]
            if name == "figma_prepare_snapshot"
            else ["fromVersion", "toVersion"]
        )
        versions = [valid(a.get(k), r"[0-9]{1,40}") for k in keys]
        ids = sorted({valid(i, r"[0-9I:;_-]{1,160}") for i in a.get("nodeIds", [])})
        if len(ids) > 32:
            raise ValueError("scope")
        params = [key, versions, paths, ids]
        view = a.get("view", "page")
        if (
            view not in ("page", "summary", "export")
            or not 1 <= a.get("limit", 10) <= 50
            or a.get("offset", 0) < 0
        ):
            raise ValueError("page")
        if (
            scheduler
            and not warm
            and name != "figma_compare_result"
            and not a.get("offset")
        ):
            scheduler.record(token, key, paths, ids, a.get("observedHead"))
        job = digest(encode([root.name, params]))
        status = root / (job + ".json")
        cache_files = [status, *[root / v for v in versions]]
        if len(versions) == 2:
            cache_files.append(root / (job + ".db"))
        if not all(p.exists() for p in cache_files):
            if (
                warm
                and ids
                and all((root / v / "info.json").exists() for v in versions)
            ):
                # Stale/deleted scopes are valid if present on either side.
                with contextlib.ExitStack() as stack:
                    trees = [
                        stack.enter_context(contextlib.closing(connect(root / v)))
                        for v in versions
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
                jobs[job] = {"state": "queued", "jobId": job, "complete": False}
                pending.put_nowait((job, root, params, token, warm))
            return jobs.get(job, {"state": "queued", "jobId": job, "complete": False})
        if warm:
            return {"state": "ready"}
        for p in cache_files:
            os.utime(p, None)
        result = json.loads(status.read_bytes())
        if len(versions) == 2:
            total = sum(result[k] for k in ("added", "modified", "removed"))
            result.update(view=view, total=total, cacheHit=True)
            if view != "page":
                gz = root / (job + ".gz")
                if "aggregate" not in result or not gz.exists():
                    if job not in jobs or (
                        name == "figma_compare_versions"
                        and jobs[job]["state"] == "failed"
                    ):
                        if pending.full():
                            return {"state": "busy", "complete": False}
                        jobs[job] = {"state": "queued", "jobId": job, "complete": False}
                        pending.put_nowait(
                            (job, root, params + ["aggregate"], None, False)
                        )
                    return jobs.get(
                        job, {"state": "summarizing", "complete": False, "jobId": job}
                    )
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
            result.pop("aggregate", None)
            offset = int(a.get("offset", 0))
            limit = min(50, max(1, int(a.get("limit", 10))))
            rows = []
            size = 0
            with contextlib.closing(
                sqlite3.connect(
                    "file:" + str(root / (job + ".db")) + "?mode=ro", uri=True
                )
            ) as db:
                for (data,) in db.execute(
                    "SELECT data FROM changes WHERE seq>? ORDER BY seq LIMIT ?",
                    (offset, limit),
                ):
                    if rows and size + len(data) > 48000:
                        break
                    rows.append(json.loads(data))
                    size += len(data)

            result.update(
                changes=rows,
                offset=offset,
                returned=len(rows),
                limit=limit,
                maxLimit=50,
                pageBudgetBytes=48000,
                truncated=len(rows) < total,
                hasMore=offset + len(rows) < total,
                nextOffset=offset + len(rows) if offset + len(rows) < total else None,
            )
        return result
    version = valid(a.get("version"), r"[0-9]{1,40}")
    path = root / version
    if not path.is_dir():
        return {"state": "not_found", "complete": False}
    if scheduler:
        scheduler.record(token, key, paths, a.get("nodeIds", [])[:32])
    os.utime(path, None)
    info = json.loads((path / "info.json").read_bytes())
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
        with (
            contextlib.closing(connect(path)) as db,
            (path / "file.json").open("rb") as raw,
        ):
            for nid in ids:
                row = db.execute("SELECT * FROM nodes WHERE id=?", (nid,)).fetchone()
                result[nid] = (
                    {k: brief(v) for k, v in attributes(raw, row).items()}
                    if row
                    else None
                )
                if len(encode(result)) > 96000:
                    return {"state": "reduce_batch", "complete": False}
        return {"version": version, "nodes": result}
    raise ValueError("tool")


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        start = time.monotonic()
        try:
            length = int(self.headers["Content-Length"])
            if not 0 < length <= 16384:
                raise ValueError("request size")
            req = json.loads(self.rfile.read(length))
            token = self.headers["X-Figma-Token"]
            if not token:
                raise ValueError("missing token")
            with lock:
                answer = dispatch(req["name"], req["args"], token)
        except Exception as err:  # noqa: BLE001 - isolate failures without exposing secrets
            answer = {"state": "error", "error": type(err).__name__, "complete": False}
        print(
            "rpc",
            answer.get("state", "ok"),
            answer.get("error", "-"),
            "cache",
            answer.get("cacheHit", False),
            "ms",
            round((time.monotonic() - start) * 1000),
            flush=True,
        )
        data = encode(answer)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        with lock:
            expire()
            auth = self.headers.get("Authorization", "")
            entry = tickets.get(auth[7:]) if auth.startswith("Bearer ") else None
            if self.path == "/snapshot" and entry:
                version = entry[1] if entry[1].suffix == ".gz" else entry[1].parent
                os.utime(version, None)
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


if __name__ == "__main__":
    os.umask(0o077)
    SOCKET.unlink(missing_ok=True)
    threading.Thread(target=worker, daemon=True).start()
    if scheduler:
        threading.Thread(
            target=scheduler.run, args=(warm_submit, active_pages), daemon=True
        ).start()
    Server(str(SOCKET), Handler).serve_forever()

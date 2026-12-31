"""In-process, bounded demand history. No credentials or activity on disk."""

import datetime as dt
import json
import re
import threading
import time
import urllib.request
from email.utils import parsedate_to_datetime

INTERVAL = 300
IDLE = 86400
MAX_FILES = 4
MAX_PAGES = 6
MAX_CALLS = 8
MAX_JOBS = 16


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def latest(key, token):
    req = urllib.request.Request(
        f"https://api.figma.com/v1/files/{key}/versions?page_size=30",
        headers={"X-Figma-Token": token},
    )
    with urllib.request.build_opener(NoRedirect).open(req, timeout=30) as reply:
        return json.loads(reply.read(2 << 20))["versions"]


def pairs(versions):
    tz = dt.timezone(dt.timedelta(hours=8))
    dated = {}
    for v in versions:
        vid = str(v["id"])
        if not re.fullmatch("[0-9]{1,40}", vid):
            raise ValueError("invalid version")
        dated[vid] = dt.datetime.fromisoformat(v["created_at"]).astimezone(tz)
    ordered = sorted(dated, key=dated.get, reverse=True)
    if len(ordered) < 2:
        return []
    head = ordered[0]
    targets = [(ordered[1], head)]
    for earlier in ordered[1:]:
        if dated[earlier].date() != dated[head].date():
            if earlier != ordered[1]:
                targets.append((earlier, head))
            break
    return targets


def retry_seconds(value):
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        try:
            return max(
                1, int(parsedate_to_datetime(value).timestamp() - time.time()) + 1
            )
        except (TypeError, ValueError, OverflowError, AttributeError):
            return 3600


class Scheduler:
    def __init__(self, on_denied=None):
        self._on_denied = on_denied
        self.lock = threading.RLock()
        self.activity = {}
        self.after = {}
        self.heads = {}
        self.calls = 0
        self.remaining = MAX_JOBS
        self.wake = threading.Event()
        self.checked = {}
        self.revisions = {}
        self.rotation = 0

    def record(self, token, key, paths, ids=(), head=None):
        now = time.monotonic()
        with self.lock:
            k = (token, key, paths)
            entries = self.activity.setdefault(k, {})
            for nid in ["", *sorted(set(ids))]:
                if nid and not re.fullmatch(r"[0-9I:;_-]{1,160}", nid):
                    continue
                score, last = entries.get(nid, (0, now))
                entries[nid] = (1 + score * 2 ** ((last - now) / 3600), now)
            if len(entries) > 65:
                for nid in sorted(
                    (i for i in entries if i), key=lambda i: entries[i][1]
                )[:-64]:
                    del entries[nid]
            if len(self.activity) > 64:
                self.drop(min(self.activity, key=lambda x: self.activity[x][""][1]))
            if head and self.heads.get(k) != head:
                self.heads[k] = head
                self.wake.set()

    def drop(self, k):
        self.activity.pop(k, None)
        self.heads.pop(k, None)
        self.checked.pop(k, None)

    def rank(self, entries, now):
        return sorted(
            (i for i in entries if i and now - entries[i][1] < IDLE),
            key=lambda i: entries[i][0] * 2 ** ((entries[i][1] - now) / 3600),
            reverse=True,
        )

    def active(self):
        now = time.monotonic()
        with self.lock:
            for k, entries in list(self.activity.items()):
                if now - entries[""][1] >= IDLE:
                    self.drop(k)
                else:
                    for nid, (_, last) in list(entries.items()):
                        if now - last >= IDLE:
                            del entries[nid]
            self.after = {t: v for t, v in self.after.items() if v > now}
            scores = {
                k: e[""][0] * 2 ** ((e[""][1] - now) / 3600)
                for k, e in self.activity.items()
                if k[0] not in self.after
            }
            return [
                (k, self.rank(self.activity[k], now)[:MAX_PAGES])
                for k in sorted(scores, key=scores.get, reverse=True)[:MAX_FILES]
            ]

    def backoff(self, token, value):
        with self.lock:
            self.after[token] = max(
                self.after.get(token, 0), time.monotonic() + retry_seconds(value)
            )

    def charge(self, token, reserve=0):
        with self.lock:
            if self.calls >= MAX_CALLS - reserve or self.after.get(token, 0) > time.monotonic():
                return False
            self.calls += 1
            return True

    def tick(self, submit, notified=False, resolve=None):
        self.revisions.clear()
        try:
            self._tick(submit, notified, resolve)
        finally:
            self.revisions.clear()

    def _tick(self, submit, notified, resolve):
        with self.lock:
            if not notified:
                self.calls = 0
                self.remaining = MAX_JOBS

        denied = set()

        def enqueue(identity, pair, scope):
            token, key, paths = identity
            if (token, None) in denied or (token, key) in denied:
                return True
            if self.remaining <= 0:
                return False
            if self.after.get(token, 0) > time.monotonic():
                return True
            state = submit(token, dict(fileKey=key, paths=paths, fromVersion=pair[0],
                                       toVersion=pair[1], nodeIds=scope))
            if state == "queued":
                self.remaining -= 1
            return state != "busy"

        work = []
        active = self.active()
        if active and not notified:
            # History and two revision probes can consume most of a window.
            # Rotate the active list so a cold lower-ranked pair gets a turn.
            start = self.rotation % len(active)
            active = active[start:] + active[:start]
            self.rotation = start + 1
        for k, ids in active:
            token, key, paths = k
            if (token, None) in denied or (token, key) in denied:
                continue
            with self.lock:
                if notified and (
                    not self.heads.get(k) or self.heads[k] == self.checked.get(k)
                ):
                    continue
                hint = self.heads.get(k)
            if not self.charge(token, reserve=2):
                continue
            try:
                versions = latest(key, token)
                targets = pairs(versions)
                with self.lock:
                    self.checked[k] = hint
                if not targets:
                    continue
                if resolve:
                    ids = resolve(k, targets[0], ids)[:MAX_PAGES]
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403) and self._on_denied:
                    # Outside self.lock. Skip previously observed scopes for this tick.
                    denied.add((token, None if exc.code == 401 else key))
                    self._on_denied(token, key, exc.code)
                if exc.code == 429:
                    self.backoff(token, exc.headers.get("Retry-After"))
                print("warm history HTTP", exc.code, flush=True)
            except Exception as exc:  # noqa: BLE001 - isolate background work and log types only
                print("warm history", type(exc).__name__, flush=True)
            else:
                # Probe the newest pair before spending the window on more
                # histories. Even two /nodes fallbacks leave two downloads.
                if not enqueue(k, targets[0], []):
                    break
                work.append((k, targets, ids))

        # A later file can exhaust its probe budget. Already-probed scopes
        # can still use this tick's observations without additional calls.
        for index in range(2):
            for page in range(1 if index == 0 else 0, MAX_PAGES + 1):
                for k, targets, ids in work:
                    if index < len(targets) and page <= len(ids):
                        scope = [ids[page - 1]] if page else []
                        if not enqueue(k, targets[index], scope):
                            return

    def run(self, submit, resolve=None):
        deadline = time.monotonic()
        while True:
            self.wake.wait(max(0, deadline - time.monotonic()))
            self.wake.clear()
            notified = time.monotonic() < deadline
            if not notified:
                deadline = time.monotonic() + INTERVAL
            try:
                self.tick(submit, notified, resolve)
                print(
                    "warm check",
                    "hint" if notified else "timer",
                    "calls",
                    self.calls,
                    "jobs",
                    MAX_JOBS - self.remaining,
                    flush=True,
                )
            except Exception as exc:  # noqa: BLE001 - isolate background work and log types only
                print("warm check", type(exc).__name__, flush=True)

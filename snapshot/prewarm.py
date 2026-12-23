"""One scheduled check. Read the Figma token from stdin, never from argv."""

import datetime as dt
import http.client
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from engine import digest, encode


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


class Local(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(30)
        self.sock.connect("/ipc/snapshot.sock")


def submit(token, params, poll=False):
    conn = Local("localhost")
    try:
        conn.request(
            "POST",
            "/",
            encode(
                {
                    "name": "figma_compare_result"
                    if poll
                    else "figma_compare_versions",
                    "args": params,
                }
            ),
            {"X-Figma-Token": token},
        )
        return json.loads(conn.getresponse().read())
    finally:
        conn.close()


def run(key, scope, token, root=Path("/cache")):
    if not token or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", key):
        raise ValueError("configuration")
    state = root / (".warm-" + digest(encode([digest(token.encode()), key, scope])))
    saved = json.loads(state.read_bytes()) if state.exists() else {}
    if saved.get("after", 0) > time.time():
        print("backoff")
        return

    def save(data):
        tmp = state.with_suffix(".tmp")
        tmp.write_bytes(encode(data))
        tmp.replace(state)

    try:
        targets = pairs(latest(key, token))
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            save(
                dict(
                    saved,
                    after=time.time() + int(exc.headers.get("Retry-After") or 3600),
                )
            )
        raise
    if not targets:
        print("insufficient history")
        return
    signature = digest(encode(targets))
    if saved.get("ready") == signature:
        print("unchanged")
        return
    requests = [
        {"fileKey": key, "fromVersion": a, "toVersion": b, "nodeIds": ids}
        for a, b in targets
        for ids in ([[], scope] if scope else [[]])
    ]
    deadline = time.monotonic() + 1200
    for params in requests:
        poll = False
        while time.monotonic() < deadline:
            result = submit(token, params, poll)
            status = result["state"]
            if status == "ready" and result["complete"]:
                print("ready", result["coverage"], result["modified"], flush=True)
                break
            if status == "failed" and result.get("retryAfter"):
                save(dict(saved, after=time.time() + int(result["retryAfter"])))
            if status not in {
                "busy",
                "queued",
                "downloading",
                "indexing",
                "comparing",
                "not_found",
            }:
                raise RuntimeError("snapshot job unavailable")
            poll = status not in {"busy", "not_found"}
            time.sleep(15)
        else:
            raise TimeoutError()
    save({"ready": signature})


if __name__ == "__main__":
    os.umask(0o077)
    try:
        run(sys.argv[1], sorted(set(sys.argv[2:])), sys.stdin.readline().strip())
    except Exception as err:  # noqa: BLE001 - never print credentials or upstream bodies
        print("prewarm failed", type(err).__name__, getattr(err, "code", ""))
        sys.exit(1)

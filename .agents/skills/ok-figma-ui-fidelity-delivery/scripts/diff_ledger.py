"""Single-writer local ledger. Inputs are normalized records, never MCP parameters."""
import json
import os
from pathlib import Path
import tempfile


def require(ok, message):
    if not ok:
        raise ValueError(message)


def save(path, state):
    path = Path(path)
    folder = path.parent
    require(folder.owner() == Path.home().owner() and not folder.stat().st_mode & 0o077,
            "use a private directory")
    with tempfile.NamedTemporaryFile("w", dir=folder, delete=False, encoding="utf-8") as f:
        try:
            json.dump(state, f, ensure_ascii=False, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


def create(identity):
    require(all(identity.get(k) for k in ("file", "base", "target", "scope")), "pin versions and scope")
    root = (Path.home() / ".cache" / "figma-diff").resolve()
    require(not any((p / ".git").exists() for p in (root, *root.parents)), "cache inside repository")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = Path(tempfile.mkdtemp(dir=root)) / "ledger.json"
    streams = {k: dict(cursor=None, seen=[], done=False, total=None, rows={})
               for k in ("overview", "compact")}
    save(path, dict(identity=identity, streams=streams, interactions={}, scope_evidence=[], unresolved=[]))
    return path


def resume(path, identity):
    state = json.loads(Path(path).read_text(encoding="utf-8"))
    require(state["identity"] == identity, "version, scope or capability mismatch")
    return state


def group_key(value):
    # Tag every real ID, including a literal "ungrouped".
    return "ungrouped" if value is None else "id:" + json.dumps(value, ensure_ascii=False)


def grouped_page(path, identity, mode, group_by, offset, rows, meta):
    """For complete-scope overview/compact queries only. Rows already have local module labels."""
    require(group_by in ("frame", "page", "module") and group_by == identity.get("groupBy"),
            "groupBy mismatch")
    require(mode in ("overview", "compact"), "unexpected view")
    require(all(k in meta for k in ("nextOffset", "total", "totalChanges")), "missing metadata")
    nxt = meta["nextOffset"]
    require(type(offset) is int and offset >= 0, "invalid offset")
    require(nxt is None or (type(nxt) is int and nxt > offset), "invalid nextOffset")
    normalized = []
    for raw in rows:
        field = "id" if mode == "overview" else "groupId"
        require(field in raw, "missing grouping field")
        row = dict(raw)
        row["id" if mode == "overview" else "group"] = group_key(raw[field])
        normalized.append(row)
    batch(path, identity, mode, offset or None, normalized, nxt, meta["total"],
          terminal=nxt is None, total_changes=meta["totalChanges"])


def batch(path, identity, mode, cursor, rows, next_cursor, total, *, terminal, total_changes=None):
    state = resume(path, identity)
    streams = state["streams"]
    stream = streams[mode]
    if total_changes is not None:
        require(type(total_changes) is int and total_changes >= 0, "invalid totalChanges")
        require(state.setdefault("totalChanges", total_changes) == total_changes, "totalChanges drift")
    if mode == "compact" and "totalChanges" in state:
        require(total == state["totalChanges"], "full compact scope mismatch")
    if mode == "compact":
        require(streams["overview"]["done"], "finish overview first")
    require(not stream["done"] and stream["cursor"] == cursor, "stale checkpoint")
    require(type(total) is int and total >= 0 and stream["total"] in (None, total), "total drift")
    require(terminal == (next_cursor is None), "missing cursor or conflicting end marker")
    require(terminal or (next_cursor != cursor and next_cursor not in stream["seen"]), "cursor loop")
    if type(next_cursor) is int:
        require(next_cursor > (cursor if cursor is not None else 0), "offset did not advance")
    for row in rows:
        key = row["id"]
        require(isinstance(key, str) and key and row.get("module"), "missing ID or module")
        if mode == "compact":
            require(row["group"] in streams["overview"]["rows"], "unknown group")
        old = stream["rows"].get(key)
        require(old is None or old["record"] == row, "conflicting duplicate")
        if old is None:
            stream["rows"][key] = dict(record=row, status="listed", evidence=[])
    size = len(stream["rows"])
    require(size <= total and (not terminal or size == total), "unique count mismatch")
    stream["seen"].append(cursor)
    stream.update(cursor=next_cursor, total=total, done=terminal)
    save(path, state)


def pending(state):
    issues = list(state["unresolved"])
    if not any(state["scope_evidence"]):
        issues.append("scope review")
    for name, stream in state["streams"].items():
        if not stream["done"] or len(stream["rows"]) != stream["total"]:
            issues.append(name)
        for key, item in stream["rows"].items():
            if item["record"].get("rowTruncated") and not any(item.get("detailEvidence", [])):
                issues.append("rowTruncated:" + name + ":" + key)
    for table in (state["streams"]["compact"]["rows"], state["interactions"]):
        for key, item in table.items():
            if item["status"] not in ("verified", "excluded") or not any(item["evidence"]):
                issues.append(key)
    return issues

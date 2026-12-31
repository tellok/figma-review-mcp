"""Bounded views over immutable comparison rows, including pre-existing caches."""

import contextlib
import json
import sqlite3
from functools import lru_cache

from engine import connect, encode

VIEWS = ("overview", "compact", "detail")
BUDGET = 48000
TABLES = {"frame": "frames", "page": "pages", "module": "modules"}
CATEGORIES = {
    "位置": "x y rotation relativeTransform absoluteTransform absoluteBoundingBox absoluteRenderBounds size width height",
    "样式": "fills strokes strokeWeight strokeAlign strokeCap strokeJoin individualStrokeWeights strokeDashes effects opacity blendMode styles cornerRadius rectangleCornerRadii cornerSmoothing backgrounds backgroundColor visible",
    "文案": "characters characterStyleOverrides styleOverrideTable lineTypes lineIndentations",
    "排版": "style fontName fontSize fontWeight letterSpacing lineHeight textAlignHorizontal textAlignVertical textAutoResize",
    "结构": "children type parent componentId componentProperties componentPropertyReferences",
    "布局": "constraints layoutMode layoutAlign layoutGrow layoutPositioning layoutSizingHorizontal layoutSizingVertical itemSpacing paddingLeft paddingRight paddingTop paddingBottom primaryAxisAlignItems counterAxisAlignItems clipsContent",
    "命名": "name",
}
LABEL = {field: label for label, fields in CATEGORIES.items() for field in fields.split()}


def compact(row):
    old, new = row["before"], row["after"]
    fields = sorted(row.get("fields", {}))
    labels = {LABEL.get(k, "其他") for k in fields}
    if not old or not new or [p[0] for p in old["path"][-1:]] != [p[0] for p in new["path"][-1:]]:
        labels.add("结构")
    result = dict(id=row["id"], name=(new or old)["name"][:80], change=row["change"],
                  fields=fields, categories=sorted(labels or {"其他"}))
    if old and new and "name" in fields:
        result["oldName"] = old["name"][:80]
    return result


def build(dirs, source, dest, expected):
    """One worker pass builds all rankings and the ID lookup. Publish only after close."""
    tmp = dest.with_suffix(".quick.tmp")
    tmp.unlink(missing_ok=True)
    try:
        with contextlib.ExitStack() as stack:
            def opened(db):
                return stack.enter_context(contextlib.closing(db))

            trees = [opened(connect(d)) for d in dirs]
            src = opened(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True))
            db = opened(sqlite3.connect(tmp))
            db.executescript("""
                PRAGMA journal_mode=OFF;
                PRAGMA synchronous=OFF;
                PRAGMA temp_store=FILE;
                CREATE TABLE lookup(id TEXT PRIMARY KEY, seq INTEGER, frame TEXT, page TEXT,
                                    module TEXT) WITHOUT ROWID;
                CREATE TABLE counts(kind TEXT, id TEXT, name TEXT, n INTEGER, side INTEGER,
                                    PRIMARY KEY(kind,id)) WITHOUT ROWID;
            """)

            @lru_cache(maxsize=8192)
            def kind(side, nid):
                return trees[side].execute("SELECT kind FROM nodes WHERE id=?", (nid,)).fetchone()[0]

            seen = 0
            for seq, raw in src.execute("SELECT seq,data FROM changes ORDER BY seq"):
                row = json.loads(raw)
                seen += 1
                side = int(row["after"] is not None)
                node = row["after"] or row["before"]
                # Walk from root to leaf. A section takes precedence over
                # the outermost frame, while frame grouping uses the nearest.
                groups = {}
                for nid, name in [*node["path"], (row["id"], node["name"])]:
                    typ = node["type"] if nid == row["id"] else kind(side, nid)
                    if typ == "CANVAS":
                        groups["page"] = (nid, name)
                    elif typ == "SECTION":
                        groups.setdefault("module", (nid, name))
                    elif typ == "FRAME":
                        groups.setdefault("outer", (nid, name))
                        groups["frame"] = (nid, name)
                groups.setdefault("module", groups.get("outer", groups.get("page", ("", ""))))
                db.execute("INSERT INTO lookup VALUES (?,?,?,?,?)",
                           (row["id"], seq, *(groups.get(k, ("", ""))[0] for k in TABLES)))
                for key in TABLES:
                    nid, name = groups.get(key, ("", ""))
                    db.execute("""INSERT INTO counts VALUES (?,?,?,1,?)
                                  ON CONFLICT(kind,id) DO UPDATE SET n=n+1,
                                  name=CASE WHEN excluded.side>side THEN excluded.name ELSE name END,
                                  side=max(side,excluded.side)""", (key, nid, name[:100], side))
            if seen != expected:
                raise ValueError("comparison row count mismatch")
            for key, table in TABLES.items():
                db.execute(f"""CREATE TABLE {table} AS SELECT id,name,n FROM counts
                               WHERE kind=? ORDER BY n DESC,id""", (key,))
            db.execute("DROP TABLE counts")
            db.commit()
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)


def _bounded(row, remaining):
    # Individual paths or field lists can exceed a complete page. Keep the ID
    # addressable and signal that the export is required for the original row.
    result = {k: row[k] for k in ("id", "change")}
    result["rowTruncated"] = True
    for key in ("name", "oldName", "groupId", "categories", "before", "after"):
        if key in row:
            val = row[key]
            if key in ("before", "after") and val:
                val = dict(val, path=val["path"][-3:])
            result[key] = val
    if "fields" in row:
        fields = row["fields"]
        result["fieldCount"] = len(fields)
        result["fields"] = {} if isinstance(fields, dict) else []
        room = remaining - len(encode(result))
        for k in fields:
            cost = len(encode(k)) + 2
            if isinstance(fields, dict):
                cost += len(encode(fields[k]))
            if cost > room:
                break
            room -= cost
            if isinstance(fields, dict):
                result["fields"][k] = fields[k]
            else:
                result["fields"].append(k)
    return result


def read(source, index, meta, args, total):
    view = args["view"]
    offset, limit = args.get("offset", 0), args.get("limit", 10)
    result = {k: meta[k] for k in ("jobId", "coverage", "scope", "added", "removed", "modified")}
    result.update(state="ready", complete=True, cacheHit=True, view=view, totalChanges=total,
                  snapshots=[{k: s[k] for k in ("version", "lastModified", "geometry") if k in s}
                             for s in meta["snapshots"]],
                  offset=offset, limit=limit, pageBudgetBytes=BUDGET)
    rows = []
    result["groups" if view == "overview" else "changes"] = rows
    with contextlib.ExitStack() as stack:
        def open_db(path):
            return stack.enter_context(contextlib.closing(
                sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)))

        if view != "compact" or "groupBy" in args:
            db = open_db(index)
        if view == "overview":
            group = args.get("groupBy", "frame")
            result["groupBy"] = group
            table = TABLES[group]
            total = db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            cursor = db.execute(f"SELECT id,name,n FROM {table} WHERE rowid>? ORDER BY rowid LIMIT ?",
                                (offset, limit))
            items = (dict(id=nid or None, name=name if nid else None, count=n) for nid, name, n in cursor)
        else:
            src = open_db(source)
            if view == "detail":
                seqs, missing = [], []
                for nid in dict.fromkeys(args["changeIds"]):
                    match = db.execute("SELECT seq FROM lookup WHERE id=?", (nid,)).fetchone()
                    if match:
                        seqs.append(match[0])
                    else:
                        missing.append(nid)
                result["missingChangeIds"] = missing
                total = len(seqs)
                items = (json.loads(src.execute("SELECT data FROM changes WHERE seq=?", (seq,)).fetchone()[0])
                         for seq in seqs[offset:offset+limit])
            else:
                cursor = src.execute("SELECT data FROM changes WHERE seq>? ORDER BY seq LIMIT ?", (offset, limit))
                items = (compact(json.loads(raw)) for raw, in cursor)
                if "groupBy" in args:
                    result["groupBy"] = args["groupBy"]
                    # Only a fixed column name may enter the SQL expression.
                    column = {"frame": "frame", "page": "page", "module": "module"}[args["groupBy"]]
                    def grouped(rows):
                        for item in rows:
                            gid, = db.execute(f"SELECT {column} FROM lookup WHERE id=?", (item["id"],)).fetchone()
                            yield dict(item, groupId=gid or None)
                    items = grouped(items)

        remaining = BUDGET - len(encode(result)) - 256
        for item in items:
            size = len(encode(item)) + 1
            if size > remaining:
                if not rows:
                    rows.append(_bounded(item, remaining))
                break
            rows.append(item)
            remaining -= size
    end = offset + len(rows)
    result.update(total=total, returned=len(rows), nextOffset=end if end < total else None,
                  hasMore=end < total, truncated=len(rows) < total or any(r.get("rowTruncated") for r in rows))
    return result

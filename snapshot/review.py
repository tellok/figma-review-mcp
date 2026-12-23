"""Match two independently selected subtrees, keeping the pairing table on disk."""

import contextlib
import json
import sqlite3
from engine import attributes, brief, connect, encode, summary


def lookup(db, nid):
    r = db.execute("SELECT * FROM nodes WHERE id=?", (nid,)).fetchone()
    if not r:
        raise ValueError("unknown node")
    return r


def geom(attrs, origin):
    box = attrs.get("absoluteBoundingBox")
    if not box:
        return None
    return [round(box[k] - origin.get(k, 0), 3) for k in ("x", "y")] + [
        round(box[k], 3) for k in ("width", "height")
    ]


def classify(fields):
    tags = []
    boxes = fields.get("absoluteBoundingBox")

    def differs(keys):
        return boxes and any(
            (boxes[0] or {}).get(k) != (boxes[1] or {}).get(k) for k in keys
        )

    if set(fields) & {"position", "parent", "order", "relativeTransform"} or differs(
        ("x", "y")
    ):
        tags.append("moved")
    if differs(("width", "height")):
        tags.append("style")
    if "characters" in fields:
        tags.append("text")
    if "style" not in tags and fields.keys() - {
        "position",
        "parent",
        "order",
        "absoluteBoundingBox",
        "relativeTransform",
        "characters",
        "name",
        "children",
        "absoluteRenderBounds",
        "id",
    }:
        tags.append("style")
    return tags or ["structure"]


def nodes(a, b, dest, roots):
    with contextlib.ExitStack() as stack:
        dbs = [stack.enter_context(contextlib.closing(connect(p))) for p in (a, b)]
        files = [stack.enter_context((p / "file.json").open("rb")) for p in (a, b)]
        out = stack.enter_context(contextlib.closing(sqlite3.connect(dest)))
        out.executescript("""
          PRAGMA cache_size=-4096;
          PRAGMA temp_store=FILE;
          CREATE TABLE changes(seq INTEGER PRIMARY KEY,data BLOB);
          CREATE TABLE pairs(l INTEGER PRIMARY KEY,r INTEGER UNIQUE,method);
        """)
        origins = []
        coverage = []
        for table, db, f, nid in zip(("x", "y"), dbs, files, roots):
            root = lookup(db, nid)
            coverage.append(root["endpos"] - root["pos"] + 1)
            origins.append(attributes(f, root).get("absoluteBoundingBox") or {})
            out.execute(
                f"CREATE TABLE {table}(p INTEGER PRIMARY KEY,id TEXT UNIQUE,parent,kind,name,ord)"
            )

            def stage():
                for row in db.execute(
                    "SELECT * FROM nodes WHERE pos BETWEEN ? AND ? ORDER BY pos",
                    (root["pos"], root["endpos"]),
                ):
                    name = row["name"]
                    if row["kind"] == "TEXT":
                        name = attributes(f, row).get("characters", name)
                    yield (
                        row["pos"],
                        row["id"],
                        row["parent"],
                        row["kind"],
                        name[:512],
                        0,
                    )

            # Avoid sorting the source database (its mount can be read-only).
            out.executemany(f"INSERT INTO {table} VALUES (?,?,?,?,?,?)", stage())
            out.execute(f"CREATE INDEX {table}_siblings ON {table}(parent,p)")
            out.execute(f"""WITH ordinals AS MATERIALIZED (SELECT p,row_number() over(partition by parent order by p) n FROM {table})
                 UPDATE {table} SET ord=(SELECT n FROM ordinals WHERE ordinals.p={table}.p)""")
        out.execute(
            "INSERT INTO pairs SELECT min(x.p),(SELECT min(p) FROM y),'root' FROM x"
        )
        out.execute(
            "INSERT OR IGNORE INTO pairs SELECT x.p,y.p,'id' FROM x JOIN y USING(id)"
        )
        if roots[0] != roots[1]:
            # Only pair equal-size groups. Repeated labels match in document order.
            out.execute("""WITH
              a AS (SELECT p,kind,name,row_number() OVER w AS n,count(*) OVER (PARTITION BY kind,name) AS c FROM x WHERE p NOT IN (SELECT l FROM pairs) WINDOW w AS (PARTITION BY kind,name ORDER BY p)),
              b AS (SELECT p,kind,name,row_number() OVER w AS n,count(*) OVER (PARTITION BY kind,name) AS c FROM y WHERE p NOT IN (SELECT r FROM pairs) WINDOW w AS (PARTITION BY kind,name ORDER BY p))
              INSERT INTO pairs SELECT a.p,b.p,CASE WHEN a.c=1 THEN 'label' ELSE 'label-order' END FROM a JOIN b USING(kind,name,n,c)""")
        counts = dict(added=0, removed=0, modified=0)
        query = """SELECT x.id,y.id,p.method,x.ord,y.ord,q.r IS NOT NULL
         FROM x LEFT JOIN pairs p ON p.l=x.p LEFT JOIN y ON p.r=y.p
         LEFT JOIN pairs q ON q.l=x.parent AND q.r=y.parent
         UNION ALL SELECT NULL,id,NULL,NULL,NULL,NULL FROM y WHERE p NOT IN (SELECT r FROM pairs)"""
        for left, right, method, i, j, parent in out.execute(query):
            rows = [lookup(db, n) if n else None for db, n in zip(dbs, (left, right))]
            attrs = [attributes(f, r) if r else {} for f, r in zip(files, rows)]
            boxes = [geom(v, o) for v, o in zip(attrs, origins)]
            kind = "added" if not left else "removed" if not right else "modified"
            item = dict(
                id=right or left,
                fromId=left,
                toId=right,
                match=method,
                change=kind,
                boxes=boxes,
            )
            if left and right:
                u, v = attrs
                ignore = {
                    "id",
                    "children",
                    "absoluteBoundingBox",
                    "absoluteRenderBounds",
                }
                fields = {
                    k: [brief(u.get(k)), brief(v.get(k))]
                    for k in sorted((u.keys() | v.keys()) - ignore)
                    if k not in u or k not in v or u[k] != v[k]
                }
                if method != "root" and not parent:
                    fields["parent"] = [r["parent"] for r in rows]
                if i != j:
                    fields["order"] = [i, j]
                if all(boxes):
                    for key, s in (("position", slice(2)), ("size", slice(2, 4))):
                        if boxes[0][s] != boxes[1][s]:
                            fields[key] = [box[s] for box in boxes]
                elif boxes[0] != boxes[1]:
                    fields["absoluteBoundingBox"] = boxes
                if not fields:
                    continue
                item.update(fields=fields, tags=classify(fields))
            else:
                item["tags"] = [kind]
            for side, db, row, data in zip(("before", "after"), dbs, rows, attrs):
                item[side] = summary(db, row)
                if row and "characters" in data:
                    item[side]["text"] = brief(data["characters"])
            counts[kind] += 1
            out.execute("INSERT INTO changes(data) VALUES (?)", (encode(item),))
        for table in ("x", "y", "pairs"):
            out.execute(f"DROP TABLE {table}")
        out.commit()
        out.execute("VACUUM")
        return dict(
            counts,
            coverage=coverage,
            scope=roots,
            mode="same-snapshot" if a == b else "cross-snapshot",
            matching="id" if roots[0] == roots[1] else "heuristic",
        )

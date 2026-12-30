"""Local, resumable review state. Accept only complete compact pages on stdin."""
import argparse
import contextlib
import json
import os
import sqlite3
import sys


def ingest(db, page):
    if (page.get("state") != "ready" or not page.get("complete")
            or page.get("view") != "compact" or page.get("groupBy") != "module"):
        raise ValueError("expected a ready compact page grouped by module")
    identity = json.dumps({k: page[k] for k in ("jobId", "snapshots", "scope", "coverage", "total")},
                          sort_keys=True)
    prior = db.execute("SELECT identity, cursor FROM progress").fetchone()
    if prior and (prior[0] != identity or prior[1] is None):
        raise ValueError("comparison changed or import already complete")
    rows = page["changes"]
    end = page["offset"] + len(rows)
    if (page["offset"] != (prior[1] if prior else 0) or len(rows) != page["returned"]
            or end > page["total"] or page["total"] != page["totalChanges"]
            or page["nextOffset"] != (end if end < page["total"] else None)
            or (not rows and page["total"])):
        raise ValueError("non-contiguous or inconsistent page")
    db.executemany("INSERT INTO items(id,module) VALUES (?,?)",
                   ((r["id"], r["groupId"]) for r in rows))
    db.execute("INSERT OR REPLACE INTO progress VALUES (1,?,?)", (identity, page["nextOffset"]))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("database")
    parser.add_argument("action", choices=("ingest", "mark", "status", "groups"))
    parser.add_argument("ids", nargs="*")
    args = parser.parse_args()
    os.umask(0o077)
    with contextlib.closing(sqlite3.connect(args.database)) as db, db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS progress(k INTEGER PRIMARY KEY,identity TEXT,cursor INTEGER);
            CREATE TABLE IF NOT EXISTS items(id TEXT PRIMARY KEY NOT NULL,module TEXT,evidence TEXT);
        """)
        if args.action == "ingest":
            ingest(db, json.load(sys.stdin))
        elif args.action == "mark":
            note = sys.stdin.read().strip()
            if not note or not args.ids:
                parser.error("provide IDs and evidence on stdin")
            for nid in args.ids:
                if not db.execute("UPDATE items SET evidence=? WHERE id=?", (note, nid)).rowcount:
                    raise ValueError("unknown change ID")
        progress = db.execute("SELECT identity,cursor FROM progress").fetchone()
        if not progress:
            parser.error("import the first page")
        info = json.loads(progress[0])
        count, done = db.execute("SELECT count(*),count(evidence) FROM items").fetchone()
        if args.action == "groups":
            for group in db.execute("""SELECT module,count(*),count(evidence) FROM items
                                       GROUP BY module ORDER BY module"""):
                print(json.dumps(dict(module=group[0], count=group[1], reviewed=group[2])))
            return
        next_ids = db.execute("""SELECT id,module FROM items WHERE evidence IS NULL
                                 ORDER BY module,id LIMIT 32""")
        print(json.dumps(dict(**info, nextOffset=progress[1], imported=count, reviewed=done,
                              finished=progress[1] is None and count == done == info["total"],
                              pendingSample=list(next_ids) if args.action == "status" else [])))


if __name__ == "__main__":
    main()

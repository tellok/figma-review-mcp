"""Self-contained report. Only authenticated requests to Figma receive the token."""

import base64, contextlib, json, sqlite3, urllib.request, urllib.parse
from pathlib import Path
from engine import connect, attributes, encode, digest
from review import lookup, classify


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def renders(key, token, version, ids):
    if not ids:
        return {}
    params = urllib.parse.urlencode(
        dict(
            ids=",".join(ids),
            version=version,
            format="png",
            scale=1,
            use_absolute_bounds="true",
        )
    )
    op = urllib.request.build_opener(NoRedirect)
    req = urllib.request.Request(
        f"https://api.figma.com/v1/images/{key}?{params}",
        headers={"X-Figma-Token": token},
    )
    with op.open(req, timeout=35) as response:
        urls = json.loads(response.read(256 * 1024))["images"]
    images = {}
    for nid, url in urls.items():
        if not url:
            continue
        u = urllib.parse.urlsplit(url)
        if (
            u.scheme != "https"
            or not (u.hostname or "").startswith("figma-")
            or not u.hostname.endswith((".amazonaws.com", ".figma.com"))
        ):
            continue
        with op.open(url, timeout=20) as res:
            data = res.read(1024 * 1024 + 1)
        if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) <= 1024 * 1024:
            images[nid] = base64.b64encode(data).decode()
    return images


def generate(key, token, dirs, dest, roots, result, variants=None):
    with contextlib.closing(sqlite3.connect(dest)) as out:
        changes = []
        budget = 1 << 20
        for (data,) in out.execute("SELECT data FROM changes ORDER BY seq LIMIT 500"):
            budget -= len(data)
            if budget < 0:
                break
            row = json.loads(data)
            if not roots:
                row["tags"] = (
                    classify(row.get("fields", {}))
                    if row["change"] == "modified"
                    else [row["change"]]
                )
            changes.append(row)
        sides = []
        for i, p in enumerate(dirs):
            ids = (
                [roots[i]]
                if roots
                else [r["id"] for r in changes if r[("before", "after")[i]]][:6]
            )
            if i and variants:
                ticker = variants.get("ticker", {})
                ids.extend(
                    choice["id"]
                    for choice in variants.get("states", []) + ticker.get("items", [])
                )
            with (
                contextlib.closing(connect(p)) as db,
                (p / "file.json").open("rb") as f,
            ):
                meta = {}
                for nid in ids:
                    r = lookup(db, nid)
                    box = attributes(f, r).get("absoluteBoundingBox") or {}
                    meta[nid] = dict(name=r["name"], box=box)
                if i and variants and ticker:
                    anchor = lookup(db, ticker["anchor"])
                    root = lookup(db, roots[1])
                    if not root["pos"] <= anchor["pos"] <= root["endpos"]:
                        raise ValueError("anchor")
                    ticker["box"] = attributes(f, anchor)["absoluteBoundingBox"]
            try:
                images = renders(key, token, p.name, ids)
            except (OSError, ValueError, KeyError):
                images = {}
            sides.append(
                dict(
                    version=p.name,
                    date=result["snapshots"][i]["lastModified"],
                    meta=meta,
                    images=images,
                )
            )
        total = sum(result[k] for k in ("added", "removed", "modified"))
        model = dict(
            variants=variants,
            key=key,
            sides=sides,
            roots=roots,
            changes=changes,
            total=total,
            coverage=result["coverage"],
        )
        html = (
            Path(__file__)
            .with_name("report.html")
            .read_text()
            .replace("__DATA__", encode(model).decode().replace("<", r"\u003c"))
        )
        out.execute("CREATE TABLE report(html TEXT)")
        out.execute("INSERT INTO report VALUES (?)", (html,))
        out.commit()
        return dict(
            characters=len(html),
            sha256=digest(html.encode()),
            rendered=[len(s["images"]) for s in sides],
            shown=len(changes),
            truncated=len(changes) < total,
        )

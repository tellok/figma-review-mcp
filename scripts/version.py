"""Generate one Changesets plan for both images and reproduce its entire tree."""

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

PACKAGE = "@tellok/figma-review-mcp"
RECORD = ".changeset/release.json"
CLI = Path("node_modules/.bin/changeset").absolute()
TEMP = Path(".release-tmp")


def git(*args, cwd="."):
    return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def output(key, value):
    line = f"{key}={value}"
    require(len(line.splitlines()) == 1, "Invalid workflow output")
    if "GITHUB_OUTPUT" in os.environ:
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            print(line, file=f)
    else:
        print(line)


def plan(root):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "plan.json"
        subprocess.run([CLI, "status", "--output", path], cwd=root, check=True)
        status = json.loads(path.read_text())
    if not status["releases"]:
        return None
    (release,) = status["releases"]
    old, new = release["oldVersion"], release["newVersion"]
    require(release["name"] == PACKAGE and old != new, "One release expected")
    for version in [old, new]:
        require(
            re.fullmatch(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)", version),
            "Expected stable SemVer",
        )
    ids = sorted(release["changesets"])
    require(
        ids and all(re.fullmatch(r"[a-zA-Z0-9_-]+", i) for i in ids),
        "Invalid changesets",
    )
    return {
        "base": git("rev-parse", "HEAD", cwd=root),
        "package": PACKAGE,
        "old": old,
        "version": new,
        "changesets": ids,
        "bump": release["type"],
        "images": [
            "ghcr.io/tellok/figma-review-mcp",
            "ghcr.io/tellok/figma-review-worker",
        ],
    }


def title(record):
    return f"release: version update {record['old']} -> {record['version']}"


def notes(root, record):
    version = record["version"]
    sections = re.split(r"^## ", (root / "CHANGELOG.md").read_text(), flags=re.M)
    (section,) = [s for s in sections if s.startswith(version + "\n")]
    parts = re.split(r"^### (Major|Minor|Patch) Changes\s*$", section, flags=re.M)
    entries = dict(zip(parts[1::2], parts[2::2]))
    require(
        entries
        and len(entries) * 2 + 1 == len(parts)
        and all(s.strip() for s in entries.values()),
        "Invalid change groups",
    )
    text = f"# {PACKAGE}: `{record['old']} -> {version}`\n"
    for level in ("Major", "Minor", "Patch"):
        if level in entries:
            text += f"\n## {level.lower()}\n\n{entries[level].strip()}\n"
    return text


def prepare(root):
    record = plan(root)
    require(record, "No pending release")
    old, new = record["old"], record["version"]
    subprocess.run([CLI, "version"], cwd=root, check=True)
    require(
        json.loads((root / "package.json").read_text())["version"] == new,
        "Wrong CLI result",
    )
    for name in record["changesets"]:
        require(
            not (root / ".changeset" / (name + ".md")).exists(), "Unconsumed change"
        )
    # Only the two root fields in npm lockfile v3 change for a private single package.
    path = root / "package-lock.json"
    lock = json.loads(path.read_text())
    for obj in (lock, lock["packages"][""]):
        require(
            obj["version"] == old and obj["name"] == PACKAGE, "Unexpected lock identity"
        )
        obj["version"] = new
    path.write_text(json.dumps(lock, indent=2, ensure_ascii=False) + "\n")
    for name, prefix in (
        ("index.ts", 'version: "'),
        ("ops/build.sh", ":"),
        ("snapshot/compose.yaml", ":"),
    ):
        path = root / name
        data = path.read_text()
        require(prefix + old in data, f"Missing version in {name}")
        path.write_text(data.replace(prefix + old, prefix + new))
    (root / RECORD).write_text(json.dumps(record, indent=2) + "\n")
    return record, notes(root, record)


def verify():
    base = git("rev-parse", "HEAD^1")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "source"
        git("worktree", "add", "--quiet", "--detach", str(root), base)
        try:
            record, body = prepare(root)
            git("add", "-A", cwd=root)
            require(
                git("write-tree", cwd=root) == git("rev-parse", "HEAD^{tree}"),
                "Version tree mismatch",
            )
            if "PR_TITLE" in os.environ:
                require(os.environ["PR_TITLE"] == title(record), "Unexpected title")
            return record, body
        finally:
            git("worktree", "remove", "--force", str(root))


if __name__ == "__main__":
    TEMP.mkdir(exist_ok=True)
    cmd = sys.argv[1]
    if cmd == "plan":
        record = plan(Path("."))
        output("ready", str(bool(record)).lower())
        if record:
            output("title", title(record))
    elif cmd == "prepare":
        record, body = prepare(Path("."))
        (TEMP / "body.md").write_text(
            f"Pending release from `{record['base']}`.\n\n" + body
        )
    elif cmd == "verify":
        record, body = verify()
        (TEMP / "notes.md").write_text(body)
        output("version", record["version"])
    else:
        raise SystemExit("Unknown command")

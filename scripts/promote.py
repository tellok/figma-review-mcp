"""Advance the stable channel after verified publication, including recovery."""

import json
import os
import re
import subprocess
from pathlib import Path

REPO = "tellok/figma-review-mcp"
IMAGE = "ghcr.io/tellok/figma-review-mcp"


def stable(tag):
    """This project publishes only canonical vMAJOR.MINOR.PATCH versions."""
    m = re.fullmatch(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", tag)
    return tuple(map(int, m.groups())) if m else None


def require(ok, message):
    if not ok:
        raise ValueError(message)


def winner(releases):
    return max(
        (
            stable(r["tag_name"])
            for r in releases
            if not r["draft"] and not r["prerelease"] and stable(r["tag_name"])
        ),
        default=None,
    )


def run(*args):
    return subprocess.check_output(args, text=True).strip()


def api(path, *args):
    return json.loads(run("gh", "api", f"repos/{REPO}/{path}", *args))


def eligible(tag, source):
    pages = api("releases?per_page=100", "--paginate", "--slurp")
    releases = [item for page in pages for item in page]
    version = stable(tag)
    if not version or winner(releases) != version:
        print(f"Skipping Latest for {tag}: not the highest published stable version")
        return None
    (release,) = [r for r in releases if r["tag_name"] == tag]
    require(
        release["target_commitish"] == source
        and api(f"git/ref/tags/{tag}")["object"]["sha"] == source,
        "Release or Git tag no longer matches verified source",
    )
    return release["id"]


def digest(ref):
    descriptor = json.loads(run("oras", "manifest", "fetch", "--descriptor", ref))
    value = descriptor["digest"]
    require(re.fullmatch(r"sha256:[a-f0-9]{64}", value), "Invalid registry digest")
    return value


def needs_update(image, tag, expected):
    require(digest(f"{image}:{tag}") == expected, "Versioned index moved")
    tags = run("oras", "repo", "tags", image).splitlines()
    require(tag in tags, "Incomplete registry tag list")
    if "latest" not in tags:
        return True
    current = digest(image + ":latest")
    if current == expected:
        return False
    # A newer index might already be live even if its Release is missing.
    versions = sorted((t for t in tags if stable(t)), key=stable, reverse=True)
    for other in versions:
        if digest(f"{image}:{other}") == current:
            require(stable(other) < stable(tag), "Refusing registry downgrade")
            return True
    raise ValueError("Cannot identify the current latest image")


def promote(record, tag, source):
    require(
        record["source"] == source and "v" + record["version"] == tag,
        "Unexpected delivery manifest",
    )
    require(
        len(record["images"]) == 1 and record["images"][0]["reference"] == f"{IMAGE}:{tag}",
        "Expected one combined image",
    )
    release_id = eligible(tag, source)
    if release_id is None:
        return
    value = record["images"][0]["digest"]
    if needs_update(IMAGE, tag, value):
        require(eligible(tag, source) == release_id, "Newer release appeared")
        if needs_update(IMAGE, tag, value):
            run("oras", "tag", f"{IMAGE}@{value}", "latest")
    require(
        digest(IMAGE + ":latest") == digest(f"{IMAGE}:{tag}") == value,
        "Registry alias verification failed",
    )
    print(f"{IMAGE}:latest = {tag} @ {value}")
    require(eligible(tag, source) == release_id, "Newer release appeared")
    current = subprocess.run(
        ["gh", "api", f"repos/{REPO}/releases/latest"], capture_output=True, text=True
    )
    if current.returncode and "(HTTP 404)" not in current.stderr:
        raise RuntimeError("Cannot read GitHub Latest")
    if current.returncode or json.loads(current.stdout)["id"] != release_id:
        api(f"releases/{release_id}", "--method", "PATCH", "-f", "make_latest=true")
    require(api("releases/latest")["id"] == release_id, "GitHub Latest mismatch")
    print(f"GitHub Latest = {tag}")


if __name__ == "__main__":
    version = os.environ["VERSION"]
    path = Path(f".release-tmp/figma-review_{version}_images.json")
    promote(json.loads(path.read_text()), "v" + version, os.environ["SOURCE"])

"""Assemble an OCI index only from the two verified platform digests."""

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

from version import TEMP, git, output, require

SOURCE = os.environ.get("SOURCE")
VERSION = os.environ.get("VERSION")


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True)


def lookup(ref):
    result = subprocess.run(
        ["docker", "buildx", "imagetools", "inspect", ref],
        capture_output=True,
        text=True,
    )
    if result.returncode:
        require(
            re.search(
                "not found|manifest unknown|manifest_unknown", result.stderr, re.I
            ),
            "Registry lookup failed",
        )
        return None
    match = re.search(r"^Digest:\s+(sha256:[0-9a-f]{64})$", result.stdout, re.M)
    require(match, "Missing registry digest")
    return match[1]


def check(index, expected, sha):
    require(
        index["annotations"]["org.opencontainers.image.revision"] == sha,
        "Index source mismatch",
    )
    children = index["manifests"]
    platforms = {
        m["platform"]["os"] + "/" + m["platform"]["architecture"]: m["digest"]
        for m in children
    }
    require(len(children) == 2 and platforms == expected, "Platform digest mismatch")


def assemble(image, expected, source):
    # Docker schema 2 child manifests are valid OCI descriptors. Keep their
    # exact bytes and digests, and annotate only the new parent index.
    index = json.loads(
        docker(
            "buildx",
            "imagetools",
            "create",
            "--dry-run",
            *[image + "@" + d for d in expected.values()],
        )
    )
    index["mediaType"] = "application/vnd.oci.image.index.v1+json"
    index["annotations"] = {"org.opencontainers.image.revision": source}
    check(index, expected, source)
    return index


def deliver(component):
    image = "ghcr.io/tellok/figma-review-" + component
    ref = image + ":v" + VERSION
    expected = {
        "linux/" + arch: (TEMP / f"{component}-{arch}.digest").read_text().strip()
        for arch in ("amd64", "arm64")
    }
    digest = lookup(ref)
    if not digest:
        index = assemble(image, expected, SOURCE)
        path = TEMP / f"{component}-index.json"
        path.write_text(json.dumps(index, separators=(",", ":")))
        subprocess.run(
            [
                "oras",
                "manifest",
                "push",
                "--media-type",
                index["mediaType"],
                ref,
                str(path),
            ],
            check=True,
        )
        digest = lookup(ref)
        require(
            digest == "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest(),
            "Index upload mismatch",
        )
    require(digest, "Missing index")
    index = json.loads(
        docker("buildx", "imagetools", "inspect", image + "@" + digest, "--raw")
    )
    check(index, expected, SOURCE)
    for platform, child in expected.items():
        pinned = image + "@" + child
        docker("pull", "--platform", platform, pinned)
        (info,) = json.loads(docker("image", "inspect", pinned))
        labels = info["Config"]["Labels"]
        require(
            info["Os"] + "/" + info["Architecture"] == platform
            and labels["org.opencontainers.image.revision"] == SOURCE
            and labels["org.opencontainers.image.version"] == VERSION,
            "Pull mismatch",
        )
        print("Verified", ref, digest, platform, child, flush=True)
    require(lookup(ref) == digest, "Index changed")
    with (TEMP / "notes.md").open("a") as f:
        print(
            f"\n### {ref}\n\nLinux AMD64 and ARM64 · `{digest}`\n\n```sh\ndocker pull --platform linux/arm64 {image}@{digest}\n```",
            file=f,
        )
    return {"reference": ref, "digest": digest, "platforms": expected}


if __name__ == "__main__":
    require(SOURCE == git("rev-parse", "HEAD"), "Wrong checkout")
    images = [deliver(c) for c in ("mcp", "worker")]
    path = TEMP / f"figma-review_{VERSION}_images.json"
    path.write_text(
        json.dumps({"source": SOURCE, "version": VERSION, "images": images}, indent=2)
        + "\n"
    )
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    (TEMP / "assets.json").write_text(
        json.dumps([{"path": str(path), "name": path.name, "hash": "sha256:" + digest}])
    )
    tags = git("tag", "--list", "v*").splitlines()
    latest = all(
        tuple(map(int, t[1:].split("."))) <= tuple(map(int, VERSION.split(".")))
        for t in tags
        if re.fullmatch(r"v\d+\.\d+\.\d+", t)
    )
    output("latest", str(latest and os.environ["GITHUB_EVENT_NAME"] == "push").lower())

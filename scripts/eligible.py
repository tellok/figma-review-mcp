"""Read-only release provenance checks. No PR-controlled shell strings."""

import json
import os
import re
import subprocess
from pathlib import Path
from version import RECORD, git, output, require, title

REPO = "tellok/figma-review-mcp"
BRANCH = "release/version-update"


def api(path):
    return json.loads(subprocess.check_output(["gh", "api", f"repos/{REPO}/{path}"]))


def candidates(before, after):
    chain = git(
        "rev-list", "--first-parent", "--reverse", f"{before}..{after}"
    ).splitlines()
    require(chain and git("rev-parse", chain[0] + "^1") == before, "Invalid push range")
    return [
        sha
        for sha in chain
        if git("diff", "--name-only", sha + "^1", sha, "--", RECORD)
    ]


def check(sha, number=None):
    require(re.fullmatch("[0-9a-f]{40}", sha), "Full SHA required")
    subprocess.run(["git", "merge-base", "--is-ancestor", sha, "HEAD"], check=True)
    record = json.loads(git("show", sha + ":" + RECORD))
    base = git("rev-parse", sha + "^1")
    require(record["base"] == base, "Stale version record")
    if not number:
        (number,) = [
            pr["number"]
            for pr in api(f"commits/{sha}/pulls?per_page=100")
            if pr["merge_commit_sha"] == sha
        ]
    require(str(number).isdigit(), "Invalid PR")
    pr = api(f"pulls/{number}")
    require(
        pr["merged"] and pr["merge_commit_sha"] == sha and pr["title"] == title(record),
        "Wrong version PR",
    )
    for key, ref in (("head", BRANCH), ("base", "main")):
        require(
            pr[key]["repo"]["full_name"] == REPO and pr[key]["ref"] == ref,
            "Wrong PR source or target",
        )
    require(
        f"<!-- ci-toolkit:version-pr -->\nSource: {base}\n" in (pr["body"] or ""),
        "Missing ownership marker",
    )
    head = api("git/commits/" + pr["head"]["sha"])
    require(
        [p["sha"] for p in head["parents"]] == [base],
        "Version branch must be one fresh commit",
    )
    require(
        head["tree"]["sha"] == git("rev-parse", sha + "^{tree}"),
        "Unexpected merge result",
    )
    return sha


def select(event):
    require(
        event["repository"]["full_name"] == REPO
        and event["repository"]["default_branch"] == "main",
        "Unexpected repository",
    )
    if "inputs" in event:
        require(event["inputs"]["pr"].isdigit(), "Original PR required")
        return [check(event["inputs"]["merge_sha"], event["inputs"]["pr"])]
    if event["created"] or event["deleted"] or event["forced"]:
        return []
    return [check(sha) for sha in candidates(event["before"], event["after"])]


if __name__ == "__main__":
    require(os.environ["GITHUB_REF"] == "refs/heads/main", "Only main may release")
    output(
        "sources",
        json.dumps(
            select(json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text()))
        ),
    )

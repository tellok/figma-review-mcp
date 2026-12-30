import json
import unittest
from unittest.mock import patch

import promote as p


def release(tag, **extra):
    return (
        dict(tag_name=tag, draft=False, prerelease=False, target_commitish="sha", id=42)
        | extra
    )


class ChannelTests(unittest.TestCase):
    def setUp(self):
        self.releases = [[release("v1.2.2")], [release("v1.2.10")]]
        self.record = {
            "source": "sha",
            "version": "1.2.10",
            "images": [
                {"reference": p.IMAGE + ":v1.2.10", "digest": "sha256:" + "1" * 64}
            ],
        }

    def test_numeric_and_stable_only(self):
        items = [
            release("v1.2.10"),
            release("v1.2.9"),
            release("v10.0.0", draft=True),
            release("v5.0.0", prerelease=True),
            release("v4.0.0-alpha.1"),
            release("v02.1.0"),
        ]
        self.assertEqual(p.winner(items), (1, 2, 10))
        self.assertEqual(p.winner(items + [release("v2.0.0")]), (2, 0, 0))

    def test_older_recovery_writes_nothing(self):
        with (
            patch.object(
                p, "api", return_value=self.releases + [[release("v1.3.0")]]
            ) as api,
            patch.object(p, "run") as run,
        ):
            p.promote(self.record, "v1.2.10", "sha")
            api.assert_called_once()
            run.assert_not_called()

    def test_partial_repair_then_idempotent(self):
        aliases = {}
        writes = []

        def run(*args):
            image = args[-1].split(":")[0]
            if args[1] == "repo":
                return "v1.2.10\n" + ("latest" if image in aliases else "")
            if args[1] == "tag":
                image, digest = args[2].split("@")
                writes.append(image)
                aliases[image] = digest
                return ""
            return json.dumps(
                {
                    "digest": aliases[image]
                    if args[-1].endswith(":latest")
                    else self.record["images"][0]["digest"]
                }
            )

        def api(path, *args):
            if path.startswith("releases?"):
                return self.releases
            if path.startswith("git/"):
                return {"object": {"sha": "sha"}}
            if "PATCH" in args:
                writes.append("github")
            return {"id": 42}

        with (
            patch.object(p, "api", side_effect=api),
            patch.object(p, "run", side_effect=run),
            patch.object(p.subprocess, "run") as gh,
        ):
            gh.return_value.returncode = 0
            for current in (1, 42):
                gh.return_value.stdout = json.dumps({"id": current})
                p.promote(self.record, "v1.2.10", "sha")
        self.assertEqual(writes, [p.IMAGE, "github"])

    def test_newer_or_unknown_registry_ref_blocks(self):
        with patch.object(p, "run", return_value="v1.2.10\nv2.0.0\nlatest"):
            for newer in ("other", "unrelated"):
                with (
                    patch.object(
                        p,
                        "digest",
                        side_effect=["expected", "other", newer, "expected"],
                    ),
                    self.assertRaises(ValueError),
                ):
                    p.needs_update("image", "v1.2.10", "expected")

    def test_reject_multiple_images(self):
        self.record["images"] *= 2
        with self.assertRaises(ValueError):
            p.promote(self.record, "v1.2.10", "sha")

    def test_source_conflict_blocks_promotion(self):
        with (
            patch.object(
                p, "api", side_effect=[self.releases, {"object": {"sha": "moved"}}]
            ),
            self.assertRaises(ValueError),
        ):
            p.promote(self.record, "v1.2.10", "sha")

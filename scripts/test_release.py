import unittest
from unittest.mock import patch

import eligible
import manifest
import version


class ReleaseTests(unittest.TestCase):
    def test_unrelated_push(self):
        with patch.object(eligible, "git", side_effect=["abc", "start", ""]):
            self.assertEqual(eligible.candidates("start", "abc"), [])

    def test_mixed_push(self):
        with patch.object(
            eligible, "git", side_effect=["one\ntwo", "start", version.RECORD, ""]
        ):
            self.assertEqual(eligible.candidates("start", "two"), ["one"])

    def test_bad_recovery(self):
        for sha in ["main", "abc", "0" * 39]:
            with self.assertRaises(ValueError):
                eligible.check(sha, "42")

    def test_provenance(self):
        sha = "a" * 40
        base = "b" * 40
        record = {"base": base, "old": "1.0.0", "version": "1.0.1"}
        pr = {
            "merged": True,
            "merge_commit_sha": sha,
            "title": version.title(record),
            "head": {
                "repo": {"full_name": eligible.REPO},
                "ref": eligible.BRANCH,
                "sha": "c" * 40,
            },
            "base": {"repo": {"full_name": eligible.REPO}, "ref": "main"},
            "body": f"<!-- ci-toolkit:version-pr -->\nSource: {base}\n",
        }

        def run(data):
            import json

            with (
                patch.object(eligible.subprocess, "run"),
                patch.object(
                    eligible, "git", side_effect=[json.dumps(record), base, "tree"]
                ),
                patch.object(
                    eligible,
                    "api",
                    side_effect=[
                        data,
                        {"parents": [{"sha": base}], "tree": {"sha": "tree"}},
                    ],
                ),
            ):
                return eligible.check(sha, "42")

        self.assertEqual(run(pr), sha)
        for edit in [
            {"body": ""},
            {"merge_commit_sha": base},
            {"merged": False},
            {"head": pr["base"]},
        ]:
            with self.assertRaises(ValueError):
                run(pr | edit)

    def test_index(self):
        expected = {"linux/amd64": "a", "linux/arm64": "b"}
        index = {
            "annotations": {"org.opencontainers.image.revision": "source"},
            "manifests": [
                {
                    "platform": {"os": "linux", "architecture": p.split("/")[1]},
                    "digest": d,
                }
                for p, d in expected.items()
            ],
        }
        import json

        with patch.object(
            manifest,
            "docker",
            return_value=json.dumps(
                {"schemaVersion": 2, "manifests": index["manifests"]}
            ),
        ):
            built = manifest.assemble("example", expected, "source")
            self.assertEqual(
                built["mediaType"], "application/vnd.oci.image.index.v1+json"
            )
            self.assertEqual(built["manifests"], index["manifests"])
        manifest.check(index, expected, "source")
        with self.assertRaises(ValueError):
            manifest.check(index, expected, "other")
        index["manifests"].pop()
        with self.assertRaises(ValueError):
            manifest.check(index, expected, "source")

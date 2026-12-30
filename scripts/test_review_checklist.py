import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class ReviewChecklist(unittest.TestCase):
    def test_resume_and_reconcile(self):
        script = Path(__file__).resolve().parents[1] / ".agents/skills/figma-diff-review/checklist.py"
        with tempfile.TemporaryDirectory() as tmp:
            def run(*args, data="", ok=True):
                result = subprocess.run([sys.executable, script, Path(tmp) / "review.db", *args],
                                        input=data, capture_output=True, text=True)
                self.assertEqual(result.returncode == 0, ok, result.stderr)
                if ok:
                    return json.loads(result.stdout)

            page = dict(view="compact", state="ready", complete=True, groupBy="module",
                        scope=[], jobId="job", snapshots=[{"version": "1"}, {"version": "2"}],
                        total=2, totalChanges=2, coverage=[3, 3], offset=0, nextOffset=1, returned=1,
                        changes=[dict(id="1:1", groupId="2:1")])
            self.assertEqual(run("ingest", data=json.dumps(page))["nextOffset"], 1)
            run("ingest", data=json.dumps(page), ok=False)
            page.update(offset=1, nextOffset=None, changes=[dict(id="1:2", groupId="2:1")])
            run("ingest", data=json.dumps(dict(page, jobId="other")), ok=False)
            self.assertEqual(run("status")["imported"], 1)
            self.assertFalse(run("ingest", data=json.dumps(page))["finished"])
            run("mark", "1:1", "missing", data="check", ok=False)
            self.assertEqual(run("status")["reviewed"], 0)
            self.assertFalse(run("mark", "1:1", data="verified icon")["finished"])
            self.assertEqual(run("groups"), dict(module="2:1", count=2, reviewed=1))
            self.assertTrue(run("mark", "1:2", data="checked dialog")["finished"])
            self.assertTrue(run("status")["finished"])

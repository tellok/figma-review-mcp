"""Exercise the published helper with synthetic data outside the working tree."""
import os
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class LedgerTest(unittest.TestCase):
    def test_resume_and_missing_evidence(self):
        source = (Path(__file__).resolve().parents[1] / ".agents/skills"
                  / "ok-figma-ui-fidelity-delivery/scripts/diff_ledger.py")
        ledger = runpy.run_path(str(source))
        scope = dict(file="fixture", base="1", target="2", scope=["a"], groupBy="module")
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home):
            path = ledger["create"](scope)
            page = ledger["grouped_page"]
            page(path, scope, "overview", "module", 0, [dict(id=None, module="a")],
                 dict(total=1, totalChanges=2, nextOffset=None))
            row = dict(id="1", groupId=None, module="a", rowTruncated=True)
            page(path, scope, "compact", "module", 0, [row],
                 dict(total=2, totalChanges=2, nextOffset=1))
            with self.assertRaises(ValueError):
                ledger["resume"](path, dict(scope, target="3"))
            with self.assertRaises(ValueError):
                page(path, scope, "compact", "module", 1, [],
                     dict(total=2, totalChanges=2, nextOffset=None))
            self.assertEqual(ledger["resume"](path, scope)["streams"]["compact"]["cursor"], 1)
            page(path, scope, "compact", "module", 1, [dict(row, id="2", rowTruncated=False)],
                 dict(total=2, totalChanges=2, nextOffset=None))
            state = ledger["resume"](path, scope)
            self.assertIn("rowTruncated:compact:1", ledger["pending"](state))
            state["interactions"]["button"] = dict(status="listed", evidence=[])
            self.assertIn("button", ledger["pending"](state))

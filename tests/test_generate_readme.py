"""Tests for scripts/generate_readme.py. Reads and writes temporary files only.

Run with: python -m unittest discover -s tests
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import generate_readme as gr  # noqa: E402


class GenerateReadmeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.tracker_path = os.path.join(self.tmp, "tracker.json")
        self.readme_path = os.path.join(self.tmp, "README.md")

    def generate(self, tracker):
        with open(self.tracker_path, "w", encoding="utf-8") as f:
            json.dump(tracker, f)
        with mock.patch.object(gr, "TRACKER_PATH", self.tracker_path), \
             mock.patch.object(gr, "README_PATH", self.readme_path), \
             mock.patch("sys.stdout"):
            gr.main()
        with open(self.readme_path, encoding="utf-8") as f:
            return f.read()

    def test_last_updated_is_the_fetch_date(self):
        readme = self.generate({"_meta": {"last_updated": "2026-11-09"}, "entries": []})
        self.assertIn("> Last updated: **09/11/2026**", readme)

    def test_missing_or_unknown_vendor_is_listed_under_other(self):
        entries = [
            {"id": "a", "name": "No Vendor SDK", "versions": {}},
            {"id": "b", "name": "Unknown Vendor SDK", "vendor": "acme", "versions": {}},
        ]
        readme = self.generate({"_meta": {"last_updated": "2026-11-09"}, "entries": entries})
        other = readme.split("Other\n", 1)[1]
        self.assertIn("**No Vendor SDK**", other)
        self.assertIn("**Unknown Vendor SDK**", other)


if __name__ == "__main__":
    unittest.main()

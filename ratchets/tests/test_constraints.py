"""Unit tests for ratchets/constraints.py."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ratchets"))
import constraints  # noqa: E402


class ConstraintsUnitTests(unittest.TestCase):
    def test_workflow_loosening_detected(self):
        base = """
name: Checks
on:
  pull_request:
  push:
jobs:
  offline:
    runs-on: ubuntu-latest
    steps:
      - run: make check-core
"""
        self.assertEqual(constraints.check_workflow(".github/workflows/check.yml", base, base), [])
        for mutated, expected in [
            (base.replace("make check-core", "make check-core || true"), "lost gate step"),
            (base.replace("runs-on: ubuntu-latest", "runs-on: ubuntu-latest\n    continue-on-error: true"), "continue-on-error"),
            (base.replace("pull_request:\n", "pull_request:\n    paths-ignore: ['src/**']\n"), "paths-ignore"),
            (base.replace("offline:\n", "renamed:\n"), "was removed"),
        ]:
            with self.subTest(expected=expected):
                problems = constraints.check_workflow(".github/workflows/check.yml", base, mutated)
                self.assertTrue(any(expected in p for p in problems), problems)

    def test_ruff_config_ratchet(self):
        base = '[tool.ruff.lint]\nselect = ["E9", "F82"]\nignore = []\n'
        self.assertEqual(constraints.check_ruff_config(base, base), [])
        shrank = '[tool.ruff.lint]\nselect = ["E9"]\nignore = []\n'
        self.assertTrue(constraints.check_ruff_config(base, shrank))
        grew_ignore = '[tool.ruff.lint]\nselect = ["E9", "F82"]\nignore = ["F821"]\n'
        self.assertTrue(constraints.check_ruff_config(base, grew_ignore))

    def test_pyright_baseline_ratchet(self):
        base = json.dumps({"files": {"a.py": [{"code": "e1"}, {"code": "e2"}]}})
        smaller = json.dumps({"files": {"a.py": [{"code": "e1"}]}})
        larger = json.dumps({"files": {"a.py": [{"code": "e1"}, {"code": "e2"}, {"code": "e3"}]}})
        self.assertEqual(constraints.check_pyright_baseline(base, smaller), [])
        self.assertTrue(constraints.check_pyright_baseline(base, larger))
        self.assertTrue(constraints.check_pyright_baseline(base, None))

    def test_fault_floor_ratchet(self):
        pattern = r'^\s*"([a-z0-9-]+)"\s*:\s*\('
        base = 'FAULTS = {\n    "one": ("a",),\n    "two": ("b",),\n}\n'
        fewer = 'FAULTS = {\n    "one": ("a",),\n}\n'
        more = 'FAULTS = {\n    "one": ("a",),\n    "two": ("b",),\n    "three": ("c",),\n}\n'
        self.assertEqual(constraints.check_fault_floor("script/verify-runtime.py", pattern, base, more), [])
        self.assertTrue(constraints.check_fault_floor("script/verify-runtime.py", pattern, base, fewer))

    def test_tla_hash_monotonic_detection(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "-C", td, "init", "-q"], check=True)
            subprocess.run(["git", "-C", td, "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", td, "config", "user.name", "Test"], check=True)
            (repo / "src.py").write_text("v = 1\n")
            sha = hashlib.sha256(b"v = 1\n").hexdigest()
            (repo / "check.py").write_text(f'REVIEWED = {{"src.py": "{sha}"}}\n')
            subprocess.run(["git", "-C", td, "add", "."], check=True)
            subprocess.run(["git", "-C", td, "commit", "-q", "-m", "base"], check=True)
            self.assertEqual(constraints.check_tla_reviewed_hashes(repo, "HEAD", ["check.py"]), [])
            (repo / "src.py").write_text("v = 2\n")
            problems = constraints.check_tla_reviewed_hashes(repo, "HEAD", ["check.py"])
            self.assertTrue(any("src.py" in p for p in problems), problems)


if __name__ == "__main__":
    unittest.main()

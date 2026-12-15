"""Unit tests for OpenRSI Python/SQLite/Starlette/argparse/evidence extractors in pr_intel.py."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "pr_intel", ROOT / ".agents" / "skills" / "create-pr" / "scripts" / "pr_intel.py"
)
assert SPEC and SPEC.loader
pr_intel = importlib.util.module_from_spec(SPEC)
sys.modules["pr_intel"] = pr_intel
SPEC.loader.exec_module(pr_intel)


class OpenRSIPrIntelTests(unittest.TestCase):
    def test_loads_repo_local_pr_intel_json(self):
        cfg = pr_intel.load_repo_config("layr-labs/dungeness", repo=ROOT)
        self.assertIsNotNone(cfg)
        assert cfg is not None
        self.assertIn("dungeness", cfg["area_paths"]["CLI / SDK"])

    def test_extracts_starlette_routes_argparse_and_sqlite_columns(self):
        sample = '''#!/usr/bin/env -S uv run --script
from starlette.routing import Route

routes = [
    Route("/health", health, methods=["GET"]),
    Route("/model/openai", proxy, methods=["POST"]),
]

def setup(db):
    db.execute("""CREATE TABLE IF NOT EXISTS baseline_runs (
        bundle_sha256 TEXT NOT NULL,
        trial_index INTEGER NOT NULL
    )""")
    db.execute("ALTER TABLE baseline_runs ADD COLUMN note TEXT")

def cli(sub):
    sub.add_parser("run-package")
'''
        arch = pr_intel.extract_file_arch("dungeness", sample)
        self.assertIn("GET /health", arch["routes"])
        self.assertIn("POST /model/openai", arch["routes"])
        self.assertIn("dungeness:run-package", arch["cli_commands"])
        self.assertIn("baseline_runs", arch["tables"])
        self.assertEqual(arch["tables"]["baseline_runs"]["columns"], {
            "bundle_sha256": "TEXT",
            "trial_index": "INTEGER",
        })
        self.assertTrue(any(op["op"] == "ALTER TABLE ADD COLUMN" for op in arch["sql_ops"]))

    def test_extracts_pyproject_requirements_and_dockerfile_pins(self):
        py_arch = pr_intel.extract_file_arch(
            "pyproject.toml",
            '[project]\ndependencies = ["PyYAML==6.0.3"]\n[dependency-groups]\ngateway = ["starlette==1.9.0"]\n',
        )
        self.assertEqual(py_arch["deps"]["pyproject:PyYAML"], "PyYAML==6.0.3")
        self.assertEqual(py_arch["deps"]["group:gateway:starlette"], "starlette==1.9.0")

        req_arch = pr_intel.extract_file_arch("services/gateway/requirements.txt", "uvicorn==0.35.0\n# comment\n")
        self.assertEqual(req_arch["deps"]["services/gateway/requirements.txt:uvicorn"], "uvicorn==0.35.0")

        dock_arch = pr_intel.extract_file_arch(
            "services/gateway/Dockerfile",
            "FROM python:3.12-slim@sha256:abcdef\n",
        )
        self.assertEqual(dock_arch["deps"]["docker:services/gateway/Dockerfile:L1"], "python:3.12-slim@sha256:abcdef")

    def test_evidence_summary_matches_and_flags_stale_commit(self):
        with tempfile.TemporaryDirectory() as td:
            ev_path = Path(td) / "evidence.json"
            ev_path.write_text(json.dumps({
                "commit": "abcdef1234567890",
                "dirty": False,
                "mode": "prove",
                "status": "passed",
                "faults": {"a": "ok", "b": "ok"},
            }))
            good = pr_intel.summarize_evidence_file(ev_path, "abcdef1234567890deadbeef")
            self.assertTrue(good["matches_head"])
            self.assertEqual(good["fault_count"], 2)
            stale = pr_intel.summarize_evidence_file(ev_path, "999999999999999999999999")
            self.assertFalse(stale["matches_head"])


if __name__ == "__main__":
    unittest.main()

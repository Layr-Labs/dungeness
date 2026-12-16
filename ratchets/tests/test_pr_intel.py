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

    def test_critical_tier_covers_scoring_and_gate_files(self):
        cfg = pr_intel.load_repo_config("layr-labs/dungeness", repo=ROOT)
        assert cfg is not None
        empty_arch = pr_intel.diff_architecture(ROOT, "HEAD", "HEAD", [])
        empty_tests = pr_intel.extract_tests_inventory(ROOT, "HEAD", "HEAD", [], repo_config=cfg)
        for target in (
            "services/gateway/gateway_evaluator.py",
            "Makefile",
            "ratchets/versions.json",
            "script/verify-runtime.py",
            "script/check.py",
            ".agents/pr-intel.json",
            "pyproject.toml",
        ):
            with self.subTest(target=target):
                self.assertFalse(pr_intel.is_test_path(target, cfg))
                cf = pr_intel.ChangedFile(
                    path=target,
                    old_path=None,
                    status="M",
                    added=2,
                    deleted=1,
                    is_binary=False,
                    is_generated=False,
                    area="Scripts / Tooling",
                )
                tier = pr_intel.classify_magnitude_and_tier(
                    [cf],
                    empty_arch,
                    empty_tests,
                    obs={"deployables": [], "codeowners": {"area_owners": []}},
                    commit_subjects=["fix: tiny edit"],
                    repo_config=cfg,
                )
                self.assertEqual(tier["importance"], "Critical", tier)
                self.assertEqual(tier["script_floor_tier"], 3, tier)

    def test_dotenv_changes_redacted_without_fingerprints(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            import subprocess
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            (repo / ".env.example").write_text("API_KEY=old-val\n")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "base"], check=True)
            base_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
            (repo / ".env.example").write_text("API_KEY=new-secret\n")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "head"], check=True)
            head_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
            cf = pr_intel.ChangedFile(
                path=".env.example",
                old_path=None,
                status="M",
                added=1,
                deleted=1,
                is_binary=False,
                is_generated=False,
                area="Env / Secrets",
            )
            delta = pr_intel.diff_architecture(repo, base_sha, head_sha, [cf])
            self.assertEqual(len(delta["env_config_changes"]), 1)
            change = delta["env_config_changes"][0]
            self.assertEqual(change["change"], "modified")
            self.assertEqual(change["before"], "<redacted>")
            self.assertEqual(change["after"], "<redacted>")
            self.assertNotIn("sha256:", json.dumps(change))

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

    def test_evidence_summary_matches_and_flags_stale_commit_and_worktree_dirty(self):
        with tempfile.TemporaryDirectory() as td:
            ev_path = Path(td) / "evidence.json"
            ev_path.write_text(json.dumps({
                "commit": "abcdef1234567890",
                "worktree_dirty": True,
                "mode": "prove",
                "status": "passed",
                "faults": {"a": "ok", "b": "ok"},
            }))
            good = pr_intel.summarize_evidence_file(ev_path, "abcdef1234567890deadbeef")
            self.assertTrue(good["matches_head"])
            self.assertTrue(good["dirty"])
            self.assertEqual(good["fault_count"], 2)
            stale = pr_intel.summarize_evidence_file(ev_path, "999999999999999999999999")
            self.assertFalse(stale["matches_head"])

    def test_verify_body_checks_current_head_tier_and_tldr_scope_table(self):
        report = {
            "base_ref": "origin/main",
            "head_commit": "abcdef1234567890abcdef1234567890abcdef12",
            "related_docs": [],
            "files": [],
            "ui_surface_files": [],
            "env_reads_critical": False,
            "architecture_delta": {
                "env_required_added": [],
                "flagged_env_added": [],
                "env_config_changes": [],
                "env_added": [],
            },
            "churn": {"hand_total": 42},
            "tier": {
                "magnitude": "S",
                "importance": "Critical",
                "script_floor_tier": 3,
            },
        }
        meta = json.dumps({
            "base": "origin/main",
            "head": "abcdef123456",
            "magnitude": "S",
            "importance": "Critical",
            "hand_churn": 42,
            "script_floor_tier": 3,
            "final_tier": 3,
        })
        valid = (
            "## TL;DR\n\nSummary.\n\n**Review tier:** **Tier 3 — High-Impact**\n\n"
            "| Area | Changed? | Files | Hand +/- | Generated +/- |\n| --- | :---: | ---: | ---: | ---: |\n\n"
            f"## Blast radius & review tier\n\n<!-- pr-review-meta: {meta} -->\n"
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "body.md"
            p.write_text(valid, encoding="utf-8")
            self.assertEqual(pr_intel.verify_pr_body(p, report), [])

            # Obsolete HEAD must fail.
            p.write_text(valid.replace("abcdef123456", "000000000000"), encoding="utf-8")
            self.assertTrue(any("does not match current HEAD" in e for e in pr_intel.verify_pr_body(p, report)))

            # Visible Tier 1 text for Tier 3 metadata must fail.
            p.write_text(valid.replace("Tier 3 — High-Impact", "Tier 1 — Auto-merge"), encoding="utf-8")
            self.assertTrue(any("Visible `**Review tier:**`" in e for e in pr_intel.verify_pr_body(p, report)))

            # Scope table placed outside ## TL;DR must fail.
            moved_table = (
                "## TL;DR\n\nSummary.\n\n**Review tier:** **Tier 3 — High-Impact**\n\n"
                "## Notes\n\n| Area | Changed? | Files | Hand +/- | Generated +/- |\n\n"
                f"## Blast radius & review tier\n\n<!-- pr-review-meta: {meta} -->\n"
            )
            p.write_text(moved_table, encoding="utf-8")
            self.assertTrue(any("inside `## TL;DR`" in e for e in pr_intel.verify_pr_body(p, report)))

            # Scope table hidden inside <details> inside ## TL;DR must fail.
            hidden_table = (
                "## TL;DR\n\nSummary.\n\n**Review tier:** **Tier 3 — High-Impact**\n\n"
                "<details><summary>Details</summary>\n| Area | Changed? |\n</details>\n\n"
                f"## Blast radius & review tier\n\n<!-- pr-review-meta: {meta} -->\n"
            )
            p.write_text(hidden_table, encoding="utf-8")
            self.assertTrue(any("not hidden inside `<details>`" in e for e in pr_intel.verify_pr_body(p, report)))


if __name__ == "__main__":
    unittest.main()

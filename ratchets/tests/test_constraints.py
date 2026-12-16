"""Unit tests for ratchets/constraints.py."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ratchets"))
import constraints  # noqa: E402


def _init_git_repo(repo: Path) -> None:
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)


def _git_commit_all(repo: Path, msg: str) -> None:
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", msg], check=True)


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
    strategy:
      matrix:
        python: ["3.11", "3.12"]
    steps:
      - run: make check-core
      - name: Harbor
        if: matrix.python == '3.12'
        run: make check-harbor
  runtime-verification:
    if: vars.RUNTIME_VERIFY_CACHE_KEY != ''
    runs-on: ubuntu-latest
    steps:
      - run: make verify PROVE=1
"""
        self.assertEqual(constraints.check_workflow(".github/workflows/check.yml", base, base), [])
        # Widening pull_request types (keeping default triggers + adding labeled/unlabeled) is allowed.
        widened_types = base.replace(
            "  pull_request:\n",
            "  pull_request:\n    types: [opened, synchronize, reopened, labeled, unlabeled]\n",
        )
        self.assertEqual(constraints.check_workflow(".github/workflows/check.yml", base, widened_types), [])

        for mutated, expected in [
            (base.replace("make check-core", "make check-core || true"), "lost or altered gate step"),
            (base.replace("      - name: Harbor\n        if: matrix.python == '3.12'\n        run: make check-harbor\n", ""), "make check-harbor"),
            (base.replace("if: matrix.python == '3.12'", "if: false"), "make check-harbor"),
            (base.replace("if: vars.RUNTIME_VERIFY_CACHE_KEY != ''", "if: false"), "condition changed"),
            (base.replace("runs-on: ubuntu-latest", "runs-on: ubuntu-latest\n    continue-on-error: true", 1), "continue-on-error"),
            (base.replace("pull_request:\n", "pull_request:\n    paths-ignore: ['src/**']\n"), "paths-ignore"),
            (base.replace("pull_request:\n", "pull_request:\n    branches: [main]\n"), "branches filter"),
            (base.replace("pull_request:\n", "pull_request:\n    types: [labeled]\n"), "dropped types"),
            (base.replace('python: ["3.11", "3.12"]', 'python: ["3.12"]'), "shrank matrix.python"),
            (base.replace("offline:\n", "renamed:\n"), "was removed"),
        ]:
            with self.subTest(expected=expected):
                problems = constraints.check_workflow(".github/workflows/check.yml", base, mutated)
                self.assertTrue(any(expected in p for p in problems), problems)

    def test_real_check_workflow_protects_conditional_steps(self):
        real_wf = (ROOT / ".github" / "workflows" / "check.yml").read_text(encoding="utf-8")
        self.assertEqual(constraints.check_workflow(".github/workflows/check.yml", real_wf, real_wf), [])
        no_harbor = real_wf.replace("run: make check-harbor", "run: echo skipped")
        self.assertTrue(constraints.check_workflow(".github/workflows/check.yml", real_wf, no_harbor))
        disabled_rt = real_wf.replace("if: vars.RUNTIME_VERIFY_CACHE_KEY != ''", "if: false")
        self.assertTrue(constraints.check_workflow(".github/workflows/check.yml", real_wf, disabled_rt))

    def test_ruff_and_pyright_config_ratchets(self):
        base = (
            '[tool.ruff]\nexclude = []\n'
            '[tool.ruff.lint]\nselect = ["E9", "F82"]\nignore = []\n'
            '[tool.basedpyright]\ninclude = ["src", "services/gateway"]\n'
            'exclude = ["**/tests"]\ntypeCheckingMode = "standard"\n'
            'baselineFile = ".basedpyright/baseline.json"\n'
        )
        self.assertEqual(constraints.check_ruff_config(base, base), [])
        self.assertEqual(constraints.check_pyright_config(base, base), [])
        self.assertTrue(constraints.check_ruff_config(base, base.replace('["E9", "F82"]', '["E9"]')))
        self.assertTrue(constraints.check_ruff_config(base, base.replace("ignore = []", 'ignore = ["F821"]')))
        self.assertTrue(constraints.check_ruff_config(base, base.replace("exclude = []", 'exclude = ["src"]')))
        self.assertTrue(constraints.check_pyright_config(base, base.replace('"standard"', '"off"')))
        self.assertTrue(constraints.check_pyright_config(base, base.replace('["src", "services/gateway"]', '["src"]')))
        self.assertTrue(constraints.check_pyright_config(base, base + 'reportArgumentType = "none"\n'))

    def test_pyright_baseline_ratchet_per_file_and_code(self):
        base = json.dumps({"files": {"a.py": [{"code": "e1"}, {"code": "e2"}]}})
        smaller = json.dumps({"files": {"a.py": [{"code": "e1"}]}})
        larger = json.dumps({"files": {"a.py": [{"code": "e1"}, {"code": "e2"}, {"code": "e3"}]}})
        swapped = json.dumps({"files": {"a.py": [{"code": "e1"}], "b.py": [{"code": "e1"}]}})
        self.assertEqual(constraints.check_pyright_baseline(base, smaller), [])
        self.assertTrue(constraints.check_pyright_baseline(base, larger))
        self.assertTrue(constraints.check_pyright_baseline(base, swapped))
        self.assertTrue(constraints.check_pyright_baseline(base, None))

    def test_fault_floor_ratchet_checks_real_faults_registry(self):
        cfg = constraints.load_ratchet_config(ROOT)
        fault_file = cfg["fault_file"]
        fault_dict = cfg["fault_dict"]
        pattern = cfg["fault_pattern"]
        real_src = (ROOT / fault_file).read_text(encoding="utf-8")
        self.assertEqual(
            constraints.check_fault_floor(fault_file, pattern, real_src, real_src, fault_dict=fault_dict),
            [],
        )
        # Removing from FAULTS dict while leaving seed() intact must fail.
        removed_from_dict = real_src.replace(
            '    "unguarded-finalization": "AssertionError: VERIFY: interrupted finalization left the run without a terminal status",\n',
            "",
        )
        self.assertTrue(
            constraints.check_fault_floor(fault_file, pattern, real_src, removed_from_dict, fault_dict=fault_dict)
        )
        # Swapping a fault name in FAULTS (same count) must fail.
        swapped_in_dict = real_src.replace('"unguarded-finalization":', '"noop-fault":')
        self.assertTrue(
            constraints.check_fault_floor(fault_file, pattern, real_src, swapped_in_dict, fault_dict=fault_dict)
        )
        # Disabling seed() branch while leaving FAULTS intact must fail.
        missing_seed = real_src.replace('elif name == "unguarded-finalization":', 'elif name_disabled == "unguarded-finalization":')
        self.assertTrue(
            constraints.check_fault_floor(fault_file, pattern, real_src, missing_seed, fault_dict=fault_dict)
        )
        # Missing dict fails closed.
        self.assertTrue(
            constraints.check_fault_floor(fault_file, pattern, real_src, real_src, fault_dict="NO_SUCH_DICT")
        )

    def test_forbidden_imports_ratchet_and_symlink_containment(self):
        cfg = constraints.load_ratchet_config(ROOT)
        self.assertEqual(constraints.check_forbidden_imports(ROOT, cfg["forbidden_imports"]), [])
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            outside = Path(td) / "outside.py"
            outside.write_text("x = 1\n")
            (repo / "src" / "tests").mkdir(parents=True)
            (repo / "adapters" / "harbor").mkdir(parents=True)
            (repo / "dungeness").write_text("#!/usr/bin/env python3\nimport openrsi_space\n")
            (repo / "src" / "bad.py").write_text("import yukon\nfrom openrsi_space.contracts import x\n")
            (repo / "adapters" / "harbor" / "agent.py").write_text("import openrsi_space\n")
            (repo / "src" / "tests" / "test_ok.py").write_text("import yukon\n")
            (repo / "src" / "escape.py").symlink_to(outside)
            problems = constraints.check_forbidden_imports(
                repo,
                [{"roots": ["dungeness", "src", "adapters"], "modules": ["openrsi_space", "yukon"]}],
            )
            self.assertEqual(len(problems), 5, problems)
            self.assertTrue(any("dungeness:" in p for p in problems), problems)
            self.assertTrue(any("adapters/harbor/agent.py:" in p for p in problems), problems)
            self.assertTrue(any("escapes repository root" in p for p in problems), problems)

    def test_tla_hash_real_check_py_and_modified_stale_file(self):
        real_check_rel = ".agents/skills/gateway-restarts-keep-spend-ledger/check.py"
        parsed = constraints._extract_tla_reviewed_map((ROOT / real_check_rel).read_text(encoding="utf-8"))
        self.assertEqual(
            set(parsed.keys()),
            {"services/gateway/gateway_usage.py", "services/gateway/gateway_runtime.py"},
        )
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _init_git_repo(repo)
            for rel in (
                real_check_rel,
                "services/gateway/gateway_usage.py",
                "services/gateway/gateway_runtime.py",
            ):
                dst = repo / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / rel, dst)
            _git_commit_all(repo, "base")
            # Unmodified checkout passes even if base has pre-existing drift.
            self.assertEqual(constraints.check_tla_reviewed_hashes(repo, "HEAD", [real_check_rel]), [])
            # Touching a reviewed file without updating REVIEWED must fail.
            usage_path = repo / "services/gateway/gateway_usage.py"
            usage_path.write_text(usage_path.read_text(encoding="utf-8") + "\n# touch\n", encoding="utf-8")
            problems = constraints.check_tla_reviewed_hashes(repo, "HEAD", [real_check_rel])
            self.assertTrue(any("gateway_usage.py" in p for p in problems), problems)

    def test_tla_hash_clean_base_becomes_stale(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _init_git_repo(repo)
            (repo / "src.py").write_text("v = 1\n")
            sha = hashlib.sha256(b"v = 1\n").hexdigest()
            (repo / "check.py").write_text(f'TARGET = "src.py"\nREVIEWED = {{TARGET: "{sha}"}}\n')
            _git_commit_all(repo, "base")
            self.assertEqual(constraints.check_tla_reviewed_hashes(repo, "HEAD", ["check.py"]), [])
            (repo / "src.py").write_text("v = 2\n")
            problems = constraints.check_tla_reviewed_hashes(repo, "HEAD", ["check.py"])
            self.assertTrue(any("src.py" in p for p in problems), problems)

    def test_policy_tampering_and_unresolvable_base_ref(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _init_git_repo(repo)
            (repo / ".agents").mkdir()
            (repo / "src").mkdir()
            (repo / "src" / "app.py").write_text("x = 1\n")
            (repo / ".agents" / "pr-intel.json").write_text(
                json.dumps(
                    {
                        "importance": {"critical": [{"label": "gw", "patterns": ["services/gateway/**"]}]},
                        "ratchets": {
                            "guarded_files": [".agents/pr-intel.json"],
                            "forbidden_imports": [{"roots": ["src"], "modules": ["openrsi_space"]}],
                        },
                    }
                )
            )
            _git_commit_all(repo, "base")
            # Unresolvable ref exits 2 even with --allow-loosening.
            self.assertEqual(constraints.main(["--repo", str(repo), "--allow-loosening", "no-such-ref"]), 2)
            self.assertEqual(constraints.main(["--repo", str(repo), ""]), 2)
            # Emptying .agents/pr-intel.json AND adding a forbidden import fails both policy and hard import wall.
            (repo / ".agents" / "pr-intel.json").write_text("{}\n")
            (repo / "src" / "app.py").write_text("import openrsi_space\n")
            hard, loose = constraints.evaluate_split(repo, "HEAD")
            self.assertTrue(any("openrsi_space" in p for p in hard), hard)
            self.assertTrue(any("ratchets section was removed" in p for p in loose), loose)
            self.assertTrue(any("importance.critical removed" in p for p in loose), loose)
            # Hard errors are not bypassed by --allow-loosening.
            self.assertEqual(constraints.main(["--repo", str(repo), "--allow-loosening", "HEAD"]), 1)


if __name__ == "__main__":
    unittest.main()

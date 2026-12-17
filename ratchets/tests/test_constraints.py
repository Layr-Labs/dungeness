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
        widened_types = base.replace(
            "  pull_request:\n",
            "  pull_request:\n    types: [opened, synchronize, reopened, labeled, unlabeled]\n",
        )
        self.assertEqual(constraints.check_workflow(".github/workflows/check.yml", base, widened_types), [])

        for mutated, expected in [
            (base.replace("make check-core", "make check-core || true"), "lost or altered gate step"),
            (base.replace("make check-core", "echo make check-core"), "lost or altered gate step"),
            (base.replace("      - name: Harbor\n        if: matrix.python == '3.12'\n        run: make check-harbor\n", ""), "make check-harbor"),
            (base.replace("if: matrix.python == '3.12'", "if: false"), "make check-harbor"),
            (base.replace("if: vars.RUNTIME_VERIFY_CACHE_KEY != ''", "if: false"), "condition changed"),
            (base.replace("runs-on: ubuntu-latest", "runs-on: ubuntu-latest\n    continue-on-error: true", 1), "continue-on-error"),
            (base.replace("pull_request:\n", "pull_request:\n    paths-ignore: ['src/**']\n"), "paths-ignore"),
            (base.replace("pull_request:\n", "pull_request:\n    branches: [main]\n"), "branches filter"),
            (base.replace("pull_request:\n", "pull_request:\n    types: [labeled]\n"), "dropped types"),
            (base.replace('python: ["3.11", "3.12"]', 'python: ["3.12"]'), "shrank matrix.python"),
            (base.replace('python: ["3.11", "3.12"]', 'python: ["3.11", "3.12"]\n        exclude:\n          - python: "3.12"'), "matrix.exclude"),
            (base.replace("offline:\n", "renamed:\n"), "was removed"),
        ]:
            with self.subTest(expected=expected):
                problems = constraints.check_workflow(".github/workflows/check.yml", base, mutated)
                self.assertTrue(any(expected in p for p in problems), problems)

    def test_real_workflows_protect_conditional_and_ratchet_steps(self):
        real_check = (ROOT / ".github" / "workflows" / "check.yml").read_text(encoding="utf-8")
        self.assertEqual(constraints.check_workflow(".github/workflows/check.yml", real_check, real_check), [])
        self.assertTrue(
            constraints.check_workflow(".github/workflows/check.yml", real_check, real_check.replace("run: make check-harbor", "run: echo skipped"))
        )
        self.assertTrue(
            constraints.check_workflow(".github/workflows/check.yml", real_check, real_check.replace("if: vars.RUNTIME_VERIFY_CACHE_KEY != ''", "if: false"))
        )
        # Real ratchet.yml main constraints step must itself be protected (not treated as neutralized).
        real_ratchet = (ROOT / ".github" / "workflows" / "ratchet.yml").read_text(encoding="utf-8")
        self.assertEqual(constraints.check_workflow(".github/workflows/ratchet.yml", real_ratchet, real_ratchet), [])
        neutralised = real_ratchet.replace(
            'uv run --locked --group gateway python ratchets/constraints.py "$BASE" "${FLAGS[@]}"',
            'uv run --locked --group gateway python ratchets/constraints.py "$BASE" "${FLAGS[@]}" || true',
        )
        self.assertTrue(constraints.check_workflow(".github/workflows/ratchet.yml", real_ratchet, neutralised))
        removed_step = real_ratchet.replace(
            'uv run --locked --group gateway python ratchets/constraints.py "$BASE" "${FLAGS[@]}"',
            'true',
        )
        self.assertTrue(constraints.check_workflow(".github/workflows/ratchet.yml", real_ratchet, removed_step))

    def test_non_ascii_workflow_path_is_checked(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _init_git_repo(repo)
            wf_dir = repo / ".github" / "workflows"
            wf_dir.mkdir(parents=True)
            wf = wf_dir / "déploy.yml"
            wf.write_text(
                "name: Deploy\non:\n  pull_request:\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - run: make lint\n",
                encoding="utf-8",
            )
            _git_commit_all(repo, "base")
            wf.write_text(
                "name: Deploy\non:\n  pull_request:\njobs:\n  gate:\n    runs-on: ubuntu-latest\n    steps:\n      - run: true\n",
                encoding="utf-8",
            )
            _, loose = constraints.evaluate_split(repo, "HEAD")
            self.assertTrue(any("déploy.yml" in p for p in loose), loose)

    def test_ruff_and_pyright_config_ratchets_and_shadow_configs(self):
        base = (
            '[tool.ruff]\nexclude = []\n'
            '[tool.ruff.lint]\nselect = ["E9", "F82"]\nignore = []\n'
            '[tool.basedpyright]\ninclude = ["src", "services/gateway"]\n'
            'exclude = ["**/tests"]\ntypeCheckingMode = "standard"\n'
            'baselineFile = ".basedpyright/baseline.json"\n'
        )
        self.assertEqual(constraints.check_ruff_config(base, base), [])
        self.assertEqual(constraints.check_pyright_config(base, base), [])
        # Tightening by adding a new error rule is allowed; below-error (warning/none) suppresses under --level error.
        self.assertEqual(constraints.check_pyright_config(base, base + 'reportUnusedImport = "error"\n'), [])
        # Ruff loosenings must fail.
        for mutated in (
            base.replace('["E9", "F82"]', '["E9"]'),
            base.replace("ignore = []", 'ignore = ["F821"]'),
            base.replace("ignore = []", 'ignore = []\nextend-ignore = ["F821"]'),
            base.replace("exclude = []", 'exclude = ["src"]'),
            base.replace("ignore = []", 'ignore = []\nexclude = ["src"]'),
            base.replace("exclude = []", 'exclude = []\ninclude = ["nothing/**"]'),
        ):
            self.assertTrue(constraints.check_ruff_config(base, mutated), mutated)
        # Basedpyright loosenings must fail (including warning under --level error).
        for mutated in (
            base.replace('"standard"', '"off"'),
            base.replace('["src", "services/gateway"]', '["src"]'),
            base + 'ignore = ["src/**"]\n',
            base + 'reportArgumentType = "none"\n',
            base + 'reportAttributeAccessIssue = "warning"\n',
            base + 'executionEnvironments = [{ root = "src", reportArgumentType = "none" }]\n',
        ):
            self.assertTrue(constraints.check_pyright_config(base, mutated), mutated)

        # Shadow config files, nested pyproject.toml, .ignore, and .gitignore hiding tracked (including non-ASCII) .py must fail.
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _init_git_repo(repo)
            (repo / "src").mkdir()
            (repo / "src" / "a.py").write_text("x = 1\n")
            (repo / "src" / "café.py").write_text("y = 2\n")
            _git_commit_all(repo, "base")
            self.assertEqual(constraints.check_shadow_lint_configs(repo, "HEAD"), [])
            (repo / "src" / "ruff.toml").write_text('include = []\n')
            (repo / "src" / "pyproject.toml").write_text('[tool.ruff.lint]\nselect = ["E9"]\n')
            (repo / "pyrightconfig.json").write_text('{"ignore": ["**"]}\n')
            (repo / ".ignore").write_text("src/\n")
            (repo / ".gitignore").write_text("src/café.py\n")
            shadow = constraints.check_shadow_lint_configs(repo, "HEAD")
            self.assertEqual(len(shadow), 5, shadow)
            self.assertTrue(any("src/ruff.toml" in s for s in shadow), shadow)
            self.assertTrue(any("src/pyproject.toml" in s for s in shadow), shadow)
            self.assertTrue(any("pyrightconfig.json" in s for s in shadow), shadow)
            self.assertTrue(any(".ignore" in s for s in shadow), shadow)
            self.assertTrue(any("café.py" in s for s in shadow), shadow)

    def test_pyright_baseline_ratchet_per_file_and_code(self):
        base = json.dumps({"files": {"a.py": [{"code": "e1"}, {"code": "e2"}]}})
        smaller = json.dumps({"files": {"a.py": [{"code": "e1"}]}})
        larger = json.dumps({"files": {"a.py": [{"code": "e1"}, {"code": "e2"}, {"code": "e3"}]}})
        swapped = json.dumps({"files": {"a.py": [{"code": "e1"}], "b.py": [{"code": "e1"}]}})
        self.assertEqual(constraints.check_pyright_baseline(base, smaller), [])
        self.assertTrue(constraints.check_pyright_baseline(base, larger))
        self.assertTrue(constraints.check_pyright_baseline(base, swapped))
        self.assertTrue(constraints.check_pyright_baseline(base, None))

    def test_fault_floor_ratchet_checks_real_faults_registry_and_seed_ast(self):
        cfg = constraints.load_ratchet_config(ROOT)
        fault_file = cfg["fault_file"]
        fault_dict = cfg["fault_dict"]
        pattern = cfg["fault_pattern"]
        real_src = (ROOT / fault_file).read_text(encoding="utf-8")
        self.assertEqual(
            constraints.check_fault_floor(fault_file, pattern, real_src, real_src, fault_dict=fault_dict),
            [],
        )
        removed_from_dict = real_src.replace(
            '    "unguarded-finalization": "AssertionError: VERIFY: interrupted finalization left the run without a terminal status",\n',
            "",
        )
        self.assertTrue(
            constraints.check_fault_floor(fault_file, pattern, real_src, removed_from_dict, fault_dict=fault_dict)
        )
        swapped_in_dict = real_src.replace('"unguarded-finalization":', '"noop-fault":')
        self.assertTrue(
            constraints.check_fault_floor(fault_file, pattern, real_src, swapped_in_dict, fault_dict=fault_dict)
        )
        # Moving the branch into an unrelated function must still fail (seed() AST check).
        moved_branch = real_src.replace(
            'elif name == "unguarded-finalization":',
            'elif name_disabled == "unguarded-finalization":',
        ) + '\ndef decoy(name):\n    if name == "unguarded-finalization":\n        pass\n'
        self.assertTrue(
            constraints.check_fault_floor(fault_file, pattern, real_src, moved_branch, fault_dict=fault_dict)
        )
        self.assertTrue(
            constraints.check_fault_floor(fault_file, pattern, real_src, real_src, fault_dict="NO_SUCH_DICT")
        )

    def test_forbidden_imports_ratchet_and_symlink_containment(self):
        cfg = constraints.load_ratchet_config(ROOT)
        self.assertEqual(constraints.check_forbidden_imports(ROOT, cfg["forbidden_imports"]), [])
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            outside_dir = Path(td) / "outside_dir"
            outside_dir.mkdir()
            outside = outside_dir / "outside.py"
            outside.write_text("x = 1\n")
            (repo / "src" / "tests").mkdir(parents=True)
            (repo / "adapters" / "harbor").mkdir(parents=True)
            (repo / "dungeness").write_text("#!/usr/bin/env python3\nimport openrsi_space\n")
            (repo / "src" / "bad.py").write_text("import yukon\nfrom openrsi_space.contracts import x\n")
            (repo / "adapters" / "harbor" / "agent.py").write_text("import openrsi_space\n")
            (repo / "src" / "tests" / "test_ok.py").write_text("import yukon\n")
            (repo / "src" / "escape.py").symlink_to(outside)
            (repo / "src" / "linked_dir").symlink_to(outside_dir, target_is_directory=True)
            problems = constraints.check_forbidden_imports(
                repo,
                [{"roots": ["dungeness", "src", "adapters"], "modules": ["openrsi_space", "yukon"]}],
            )
            self.assertEqual(len(problems), 6, problems)
            self.assertTrue(any("dungeness:" in p for p in problems), problems)
            self.assertTrue(any("adapters/harbor/agent.py:" in p for p in problems), problems)
            self.assertTrue(any("directory symlink escapes" in p for p in problems), problems)

    def test_tla_hash_real_check_py_and_named_reviewed_only(self):
        real_check_rel = ".agents/skills/gateway-restarts-keep-spend-ledger/check.py"
        parsed = constraints._extract_tla_reviewed_map((ROOT / real_check_rel).read_text(encoding="utf-8"))
        self.assertEqual(
            set(parsed.keys()),
            {"services/gateway/gateway_usage.py", "services/gateway/gateway_runtime.py"},
        )
        # An empty REVIEWED map must NOT pick up unrelated dicts.
        decoy_sha = "a" * 64
        self.assertEqual(
            constraints._extract_tla_reviewed_map(f'OTHER = {{"src.py": "{decoy_sha}"}}\nREVIEWED = {{}}\n'),
            {},
        )
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            outside = Path(td) / "outside.py"
            outside.write_text("x = 1\n")
            repo.mkdir()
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
            hard, loose = constraints.check_tla_reviewed_hashes(repo, "HEAD", [real_check_rel])
            self.assertEqual((hard, loose), ([], []))
            usage_path = repo / "services/gateway/gateway_usage.py"
            usage_path.write_text(usage_path.read_text(encoding="utf-8") + "\n# touch\n", encoding="utf-8")
            hard, loose = constraints.check_tla_reviewed_hashes(repo, "HEAD", [real_check_rel])
            self.assertEqual(hard, [])
            self.assertTrue(any("gateway_usage.py" in p for p in loose), loose)
            # Escaping symlink for TLA check file must route to hard_errors.
            (repo / "escape_check.py").symlink_to(outside)
            hard, _ = constraints.check_tla_reviewed_hashes(repo, "HEAD", ["escape_check.py"])
            self.assertTrue(any("escapes repository root" in p for p in hard), hard)

    def test_tla_hash_clean_base_becomes_stale(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _init_git_repo(repo)
            (repo / "src.py").write_text("v = 1\n")
            sha = hashlib.sha256(b"v = 1\n").hexdigest()
            (repo / "check.py").write_text(f'TARGET = "src.py"\nREVIEWED = {{TARGET: "{sha}"}}\n')
            _git_commit_all(repo, "base")
            self.assertEqual(constraints.check_tla_reviewed_hashes(repo, "HEAD", ["check.py"]), ([], []))
            (repo / "src.py").write_text("v = 2\n")
            hard, loose = constraints.check_tla_reviewed_hashes(repo, "HEAD", ["check.py"])
            self.assertEqual(hard, [])
            self.assertTrue(any("src.py" in p for p in loose), loose)

    def test_policy_tampering_test_paths_and_unresolvable_base_ref(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            outside = Path(td) / "outside.txt"
            outside.write_text("secret\n")
            repo.mkdir()
            _init_git_repo(repo)
            (repo / ".agents").mkdir()
            (repo / "src").mkdir()
            (repo / "src" / "app.py").write_text("x = 1\n")
            base_cfg = {
                "test_paths": ["tests/**"],
                "generated_globs": [],
                "generated_basenames": ["uv.lock"],
                "importance": {
                    "critical": [{"label": "gw", "patterns": ["services/gateway/**"]}],
                    "env_reads_critical": True,
                },
                "ratchets": {
                    "guarded_files": [".agents/pr-intel.json"],
                    "forbidden_imports": [{"roots": ["src"], "modules": ["openrsi_space"]}],
                },
            }
            (repo / ".agents" / "pr-intel.json").write_text(json.dumps(base_cfg))
            _git_commit_all(repo, "base")
            self.assertEqual(constraints.main(["--repo", str(repo), "--allow-loosening", "no-such-ref"]), 2)
            self.assertEqual(constraints.main(["--repo", str(repo), ""]), 2)
            # Growing test_paths, adding top-level repos override, or flipping env_reads_critical must fail.
            tampered = json.loads(json.dumps(base_cfg))
            tampered["test_paths"].append("services/gateway/**")
            tampered["repos"] = {"layr-labs/dungeness": {"test_paths": ["**"]}}
            tampered["importance"]["env_reads_critical"] = False
            pol_errs = constraints.check_ratchet_policy(json.dumps(base_cfg), json.dumps(tampered))
            self.assertTrue(any("test_paths grew" in p for p in pol_errs), pol_errs)
            self.assertTrue(any("'repos' override" in p for p in pol_errs), pol_errs)
            self.assertTrue(any("env_reads_critical" in p for p in pol_errs), pol_errs)
            # Newly added guarded path escaping repo root must fail as a hard error even when absent on base.
            with_escape = json.loads(json.dumps(base_cfg))
            with_escape["ratchets"]["guarded_files"].append("new_escape.txt")
            (repo / ".agents" / "pr-intel.json").write_text(json.dumps(with_escape))
            (repo / "new_escape.txt").symlink_to(outside)
            hard_esc, _ = constraints.evaluate_split(repo, "HEAD")
            self.assertTrue(any("new_escape.txt: path escapes" in p for p in hard_esc), hard_esc)
            (repo / "new_escape.txt").unlink()
            # Emptying .agents/pr-intel.json AND adding forbidden import fails both policy and hard import wall.
            (repo / ".agents" / "pr-intel.json").write_text("{}\n")
            (repo / "src" / "app.py").write_text("import openrsi_space\n")
            hard, loose = constraints.evaluate_split(repo, "HEAD")
            self.assertTrue(any("openrsi_space" in p for p in hard), hard)
            self.assertTrue(any("ratchets section was removed" in p for p in loose), loose)
            self.assertTrue(any("importance.critical removed" in p for p in loose), loose)
            self.assertEqual(constraints.main(["--repo", str(repo), "--allow-loosening", "HEAD"]), 1)


if __name__ == "__main__":
    unittest.main()

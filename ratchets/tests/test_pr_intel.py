"""Unit tests for OpenRSI Python/SQLite/Starlette/argparse/evidence extractors in pr_intel.py."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import re
import subprocess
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

    def test_critical_tier_covers_scoring_gate_and_renames(self):
        cfg = pr_intel.load_repo_config("layr-labs/dungeness", repo=ROOT)
        assert cfg is not None
        empty_arch = pr_intel.diff_architecture(ROOT, "HEAD", "HEAD", [])
        empty_tests = pr_intel.extract_tests_inventory(ROOT, "HEAD", "HEAD", [], repo_config=cfg)
        cases = [
            ("services/gateway/gateway_evaluator.py", None),
            ("CODEOWNERS", None),
            ("Makefile", None),
            ("ratchets/versions.json", None),
            ("script/verify-runtime.py", None),
            ("script/verify-extra.py", None),
            ("script/check.py", None),
            ("script/check_extra.py", None),
            (".agents/pr-intel.json", None),
            ("pyproject.toml", None),
            ("tests/test_evaluator.py", "services/gateway/gateway_evaluator.py"),
        ]
        for target, old_path in cases:
            with self.subTest(target=target, old_path=old_path):
                cf = pr_intel.ChangedFile(
                    path=target,
                    old_path=old_path,
                    status="R" if old_path else "M",
                    added=2,
                    deleted=1,
                    is_binary=False,
                    is_generated=False,
                    area=pr_intel.classify_area(target, cfg),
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

    def test_dotenv_changes_redacted_including_colon_paths(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            (repo / "fixtures:v1").mkdir()
            (repo / "fixtures:v1" / ".env.example").write_text("API_KEY=old-val\n")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "base"], check=True)
            base_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
            (repo / "fixtures:v1" / ".env.example").write_text("API_KEY=new-secret\n")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "head"], check=True)
            head_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
            cf = pr_intel.ChangedFile(
                path="fixtures:v1/.env.example",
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

    def test_verify_body_end_to_end_with_real_analyze_pr(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            (repo / ".agents").mkdir(parents=True)
            (repo / "services" / "gateway").mkdir(parents=True)
            (repo / ".agents" / "pr-intel.json").write_text(
                (ROOT / ".agents" / "pr-intel.json").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            (repo / "services" / "gateway" / "gateway_evaluator.py").write_text("SCORE = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "base"], check=True)
            base_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
            (repo / "services" / "gateway" / "gateway_evaluator.py").write_text("SCORE = 2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "feat: tweak score"], check=True)

            report = pr_intel.analyze_pr(repo, base_ref=base_sha, allow_stale_base=True)
            self.assertEqual(report["tier"]["final_tier"], 3)
            meta_match = re.search(r"<!-- pr-review-meta: .* -->", report["markdown"]["blast_radius"])
            assert meta_match is not None
            meta_line = meta_match.group(0)
            area_table = report["markdown"]["area_table"]
            tldr_tier = report["markdown"]["tldr_tier"]
            docs_block = "\n".join(f"- {d['path']}" for d in report["related_docs"])

            valid = (
                f"## TL;DR\n\n{tldr_tier}\n\n{area_table}\n\nSummary.\n\n"
                f"## Related docs\n\n{docs_block}\n\n"
                f"## Blast radius & review tier\n\n{meta_line}\n"
            )
            p = Path(td) / "body.md"
            p.write_text(valid, encoding="utf-8")
            self.assertEqual(pr_intel.verify_pr_body(p, report), [])

            # Obsolete HEAD must fail.
            p.write_text(valid.replace(report["head_commit"][:12], "000000000000"), encoding="utf-8")
            self.assertTrue(any("does not match current HEAD" in e for e in pr_intel.verify_pr_body(p, report)))

            # Wrong base_commit must fail.
            p.write_text(valid.replace(report["base_commit"][:12], "111111111111"), encoding="utf-8")
            self.assertTrue(any("base_commit" in e for e in pr_intel.verify_pr_body(p, report)))

            # Bare table header without full generated table must fail.
            p.write_text(valid.replace(area_table, "| Area | Changed? |"), encoding="utf-8")
            self.assertTrue(any("scope table must appear verbatim" in e for e in pr_intel.verify_pr_body(p, report)))

            # 4-space or space+tab indented table, missing blank separator, NBSP/U+2028 tricks,
            # forged extra row, and hidden Blast radius heading (fence/comment/details) must fail.
            for bad_body, needle in [
                (valid.replace(area_table, "\n".join("    " + row for row in area_table.splitlines())), "scope table must appear verbatim"),
                (valid.replace(area_table, "\n".join(" \t" + row for row in area_table.splitlines())), "scope table must appear verbatim"),
                (valid.replace(f"{tldr_tier}\n\n{area_table}", f"{tldr_tier}\n{area_table}"), "blank line"),
                (valid.replace(f"{tldr_tier}\n\n{area_table}", f"{tldr_tier}\n\u00a0\n{area_table}"), "blank line"),
                (valid.replace(area_table, "\u2028".join(area_table.splitlines())), "scope table must appear verbatim"),
                (valid.replace(f"{area_table}\n\n", f"{area_table}\n| Forged | ✅ | 0 | 0 | — |\n\n"), "blank line (or end of file) directly after"),
                (
                    f"## TL;DR\n\n{tldr_tier}\n\n{area_table}\n\n```markdown\n## Blast radius & review tier\n```\n\n{meta_line}\n",
                    "Missing `## Blast radius & review tier`",
                ),
                (
                    f"## TL;DR\n\n{tldr_tier}\n\n{area_table}\n\n<!--\n## Blast radius & review tier\n-->\n\n{meta_line}\n",
                    "Missing `## Blast radius & review tier`",
                ),
                (
                    f"## TL;DR\n\n{tldr_tier}\n\n{area_table}\n\n<details><summary>x</summary>\n## Blast radius & review tier\n</details>\n\n{meta_line}\n",
                    "Missing `## Blast radius & review tier`",
                ),
            ]:
                p.write_text(bad_body, encoding="utf-8")
                errs = pr_intel.verify_pr_body(p, report)
                self.assertTrue(any(needle in e for e in errs), (needle, errs))

            # Honest CRLF body must PASS.
            p.write_bytes(valid.replace("\n", "\r\n").encode("utf-8"))
            self.assertEqual(pr_intel.verify_pr_body(p, report), [])

            # Table inside HTML comment must fail.
            p.write_text(valid.replace(area_table, f"<!--\n{area_table}\n-->"), encoding="utf-8")
            self.assertTrue(any("scope table must appear verbatim" in e for e in pr_intel.verify_pr_body(p, report)))

            # Hidden/obfuscated TL;DR blocks (comments, CDATA, PI, nested details, DOCTYPE, stray backticks,
            # tab-indented fence, escaped comment/details, comment with unmatched fence) must ALL fail.
            block = f"## TL;DR\n\n{tldr_tier}\n\n{area_table}"
            tail = f"\n## Blast radius & review tier\n\n{meta_line}\n"
            for label, hidden_body in [
                ("comment", f"<!--\n{block}\n-->{tail}"),
                ("comment-with-fence", f"<!--\n```\n-->\n{block}{tail}"),
                ("cdata", f"<![CDATA[\n{block}\n]]>{tail}"),
                ("pi", f"<?xml\n{block}\n?>{tail}"),
                ("doctype", f"<!DOCTYPE\n{block}\n>{tail}"),
                ("stray-backtick-comment", f"Intro with stray ` backtick.\n\n<!--\n`\n{block}\n-->{tail}"),
                ("tab-fence-comment", f"\t~~~\n<!--\n~~~\n{block}\n-->{tail}"),
                ("stray-backtick-details", f"Intro with stray ` backtick.\n\n<details><summary>More ` </summary>\n\n{block}\n\n</details>{tail}"),
                ("escaped-comment-details", f"\\<!--\n<details>\n\\-->\n{block}\n</details>{tail}"),
                ("escaped-close-details", f"<details>\n\\</details>\n{block}\n</details>{tail}"),
                ("indented-close-details", f"<details>\n    </details>\n{block}\n</details>{tail}"),
                (
                    "nested-details",
                    f"<details><summary>Outer</summary>\n<details><summary>Inner</summary>x</details>\n{block}\n</details>{tail}",
                ),
            ]:
                with self.subTest(hidden=label):
                    p.write_text(hidden_body, encoding="utf-8")
                    errs = pr_intel.verify_pr_body(p, report)
                    self.assertTrue(any("must begin directly with `## TL;DR`" in e for e in errs), errs)

            # Table and tier inside fenced code block must fail.
            fenced = (
                f"## TL;DR\n\n```markdown\n{tldr_tier}\n\n{area_table}\n```\n\n"
                f"## Blast radius & review tier\n\n{meta_line}\n"
            )
            p.write_text(fenced, encoding="utf-8")
            errs = pr_intel.verify_pr_body(p, report)
            self.assertTrue(any("First non-blank line under `## TL;DR`" in e for e in errs), errs)

            # Honest prose AFTER the table with unbalanced backtick, `<details>`, `<!--`, and longer closing fence must PASS.
            honest_prose = (
                f"## TL;DR\n\n- {tldr_tier}\n\n{area_table}\n\n"
                "Summary mentioning `<!--` and one stray ` backtick in prose.\n\n"
                "## Limitations\n\nKeep bulky tables inside `<details>` blocks.\n\n"
                "```markdown\n<!-- example comment\n````\n\n"
                f"## Related docs\n\n{docs_block}\n\n"
                f"## Blast radius & review tier\n\n{meta_line}\n"
            )
            p.write_text(honest_prose, encoding="utf-8")
            self.assertEqual(pr_intel.verify_pr_body(p, report), [])

            # Visible Tier 1 alongside collapsed Tier 3 must fail.
            contradictory = valid.replace(
                tldr_tier,
                "**Review tier:** **Tier 1 — Auto-merge**",
            ) + f"\n<details><summary>Tier</summary>\n{tldr_tier}\n</details>\n"
            p.write_text(contradictory, encoding="utf-8")
            self.assertTrue(any("declares `Tier 1`" in e for e in pr_intel.verify_pr_body(p, report)))

    def test_non_ascii_and_quoted_paths_classify_critical(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            (repo / ".agents").mkdir(parents=True)
            (repo / "services" / "gateway").mkdir(parents=True)
            (repo / ".agents" / "pr-intel.json").write_text(
                (ROOT / ".agents" / "pr-intel.json").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            (repo / "README.md").write_text("base\n", encoding="utf-8")
            (repo / "services" / "gateway" / "a.py").write_text("L1\nL2\nL3\n", encoding="utf-8")
            (repo / "services" / "gateway" / 'b"c.py').write_text("\n".join(f"v{i}" for i in range(1, 25)) + "\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "base"], check=True)
            base_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
            # Edit a.py at line 2 and b"c.py at line 20 simultaneously, plus add non-ASCII café.py.
            (repo / "services" / "gateway" / "a.py").write_text("L1\nL2_EDITED\nL3\n", encoding="utf-8")
            lines_bc = [f"v{i}" for i in range(1, 25)]
            lines_bc[19] = "v20_EDITED"
            (repo / "services" / "gateway" / 'b"c.py').write_text("\n".join(lines_bc) + "\n", encoding="utf-8")
            (repo / "services" / "gateway" / "café.py").write_text("X = 1\n", encoding="utf-8")
            (repo / "services" / "gateway" / "my file.py").write_text("Y = 2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "edit non-ascii and quoted"], check=True)
            rep = pr_intel.analyze_pr(repo, base_ref=base_sha, allow_stale_base=True)
            self.assertEqual(rep["tier"]["importance"], "Critical", rep["tier"])
            self.assertEqual(rep["tier"]["final_tier"], 3, rep["tier"])
            by_path = {f["path"]: f["ranges"] for f in rep["files"]}
            self.assertEqual(by_path["services/gateway/a.py"], "L2")
            self.assertEqual(by_path['services/gateway/b"c.py'], "L20")
            self.assertEqual(by_path["services/gateway/café.py"], "L1")
            self.assertEqual(by_path["services/gateway/my file.py"], "L1")

    def test_verify_body_handles_escalated_tier_both_ways(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            (repo / ".agents").mkdir(parents=True)
            (repo / "docs").mkdir()
            (repo / ".agents" / "pr-intel.json").write_text(
                (ROOT / ".agents" / "pr-intel.json").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            (repo / "docs" / "note.md").write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "base"], check=True)
            base_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
            (repo / "docs" / "note.md").write_text("v2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "docs: update note"], check=True)

            base_rep = pr_intel.analyze_pr(repo, base_ref=base_sha, allow_stale_base=True)
            esc_rep = pr_intel.analyze_pr(
                repo, base_ref=base_sha, allow_stale_base=True, escalate_to=3, escalate_reason="security-sensitive docs"
            )
            self.assertEqual(base_rep["tier"]["final_tier"], 1)
            self.assertEqual(esc_rep["tier"]["final_tier"], 3)

            def compose(rep):
                meta = re.search(r"<!-- pr-review-meta: .* -->", rep["markdown"]["blast_radius"]).group(0)
                docs = "\n".join(f"- {d['path']}" for d in rep["related_docs"])
                return (
                    f"## TL;DR\n\n{rep['markdown']['tldr_tier']}\n\n{rep['markdown']['area_table']}\n\nSummary.\n\n"
                    f"## Related docs\n\n{docs}\n\n"
                    f"## Blast radius & review tier\n\n{meta}\n"
                )

            p = Path(td) / "body.md"
            # Generated escalated Tier 1 -> Tier 3 body must PASS (rationale naming Tier 1 is allowed).
            p.write_text(compose(esc_rep), encoding="utf-8")
            self.assertEqual(pr_intel.verify_pr_body(p, esc_rep), [])

            # Unescalated Tier 1 body must FAIL against an escalated Tier 3 report.
            p.write_text(compose(base_rep), encoding="utf-8")
            errs = pr_intel.verify_pr_body(p, esc_rep)
            self.assertTrue(any("does not match escalated report tier" in e for e in errs), errs)


if __name__ == "__main__":
    unittest.main()

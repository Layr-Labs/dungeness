#!/usr/bin/env python3
"""Monotonic posture ratchets for OpenRSI repositories.

Checks that CI workflows, lint/type baselines, seeded fault floors, guarded gate
files, and TLA+ reviewed file hashes only tighten against a base git ref.
Deliberate loosenings pass `--allow-loosening` (wired to the PR label
`constraints-loosened`).
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tomllib
from typing import Any

import yaml

NEUTRALISED_RUN_RE = re.compile(r"\|\|\s*(?:true|:)\b|;\s*exit\s+0\b|^\s*echo\b", re.M)
GATE_STEP_RE = re.compile(
    r"\b(make\s+(?:check|lint|verify)|pytest|unittest|ruff|basedpyright|pyright|mypy|constraints\.py|pr_intel\.py|check-[a-z0-9-]+\.py)\b"
)


def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        text=True,
        capture_output=True,
        check=check,
    )


def git_show(root: Path, ref: str, rel_path: str) -> str | None:
    proc = _git(root, "show", f"{ref}:{rel_path}", check=False)
    return proc.stdout if proc.returncode == 0 else None


def working(root: Path, rel_path: str) -> str | None:
    path = root / rel_path
    return path.read_text(encoding="utf-8") if path.is_file() else None


def load_ratchet_config(root: Path) -> dict[str, Any]:
    cfg_path = root / ".agents" / "pr-intel.json"
    if not cfg_path.is_file():
        return {}
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    ratchets = data.get("ratchets") if isinstance(data, dict) else None
    return ratchets if isinstance(ratchets, dict) else {}


def _truthy_flag(value: Any) -> bool:
    return str(value).strip().lower() in ("true", "${{ true }}", "1", "yes")


def _effective_gate_runs(job: Any) -> set[str]:
    if not isinstance(job, dict) or _truthy_flag(job.get("continue-on-error")):
        return set()
    runs: set[str] = set()
    for step in job.get("steps") or []:
        if not isinstance(step, dict) or not isinstance(step.get("run"), str):
            continue
        run = step["run"]
        if not GATE_STEP_RE.search(run) or NEUTRALISED_RUN_RE.search(run):
            continue
        if step.get("if") is not None or _truthy_flag(step.get("continue-on-error")):
            continue
        runs.add(" ".join(run.split()))
    return runs


def check_workflow(path: str, base: str | None, head: str | None) -> list[str]:
    problems: list[str] = []
    if base is None:
        return problems
    if head is None:
        return [f"{path}: workflow was deleted"]
    try:
        before = yaml.safe_load(base) or {}
        after = yaml.safe_load(head) or {}
    except yaml.YAMLError as exc:
        return [f"{path}: could not parse YAML ({exc})"]
    before_on = before.get("on", before.get(True))
    after_on = after.get("on", after.get(True))
    before_on = before_on if isinstance(before_on, dict) else {}
    after_on = after_on if isinstance(after_on, dict) else {}
    if "pull_request" in before_on and "pull_request" not in after_on:
        problems.append(f"{path}: no longer runs on pull_request")
    elif "pull_request" in after_on:
        before_pr = before_on.get("pull_request") if isinstance(before_on.get("pull_request"), dict) else {}
        after_pr = after_on.get("pull_request") if isinstance(after_on.get("pull_request"), dict) else {}
        for key in ("paths", "paths-ignore"):
            b_set = set(map(str, before_pr.get(key) or [])) if isinstance(before_pr.get(key), list) else set()
            a_set = set(map(str, after_pr.get(key) or [])) if isinstance(after_pr.get(key), list) else set()
            if key == "paths-ignore" and a_set - b_set:
                problems.append(f"{path}: pull_request gained paths-ignore: {', '.join(sorted(a_set - b_set))}")
            if key == "paths" and not b_set and a_set:
                problems.append(f"{path}: pull_request gained a paths filter: {', '.join(sorted(a_set))}")
            if key == "paths" and b_set and a_set and not b_set <= a_set:
                problems.append(f"{path}: pull_request narrowed paths: {', '.join(sorted(b_set - a_set))}")
    before_jobs = before.get("jobs") if isinstance(before.get("jobs"), dict) else {}
    after_jobs = after.get("jobs") if isinstance(after.get("jobs"), dict) else {}
    for job_id, job in before_jobs.items():
        where = f"{path}: job {job_id}"
        if job_id not in after_jobs:
            problems.append(f"{where} was removed")
            continue
        head_job = after_jobs[job_id] if isinstance(after_jobs[job_id], dict) else {}
        job = job if isinstance(job, dict) else {}
        if job.get("if") is None and head_job.get("if") is not None:
            problems.append(f"{where} gained a condition: if: {str(head_job.get('if')).strip()}")
        if not _truthy_flag(job.get("continue-on-error")) and _truthy_flag(head_job.get("continue-on-error")):
            problems.append(f"{where} gained continue-on-error: true")
        before_gates = _effective_gate_runs(job)
        after_gates = _effective_gate_runs(head_job)
        if len(after_gates) < len(before_gates):
            problems.append(f"{where} lost gate step(s): {len(before_gates)} -> {len(after_gates)}")
        for run in sorted(before_gates - after_gates):
            if len(after_gates) >= len(before_gates):
                problems.append(f"{where} gate step changed or neutralized: {run[:120]}")
    return problems


def check_ruff_config(base: str | None, head: str | None) -> list[str]:
    if base is None or head is None:
        return []
    before = tomllib.loads(base).get("tool", {}).get("ruff", {})
    after = tomllib.loads(head).get("tool", {}).get("ruff", {})
    if not before:
        return []
    problems: list[str] = []
    b_lint = before.get("lint", before)
    a_lint = after.get("lint", after)
    b_select = set(b_lint.get("select") or [])
    a_select = set(a_lint.get("select") or [])
    if b_select - a_select:
        problems.append(f"pyproject.toml: ruff select shrank: removed {', '.join(sorted(b_select - a_select))}")
    b_ignore = set(b_lint.get("ignore") or [])
    a_ignore = set(a_lint.get("ignore") or [])
    if a_ignore - b_ignore:
        problems.append(f"pyproject.toml: ruff ignore grew: added {', '.join(sorted(a_ignore - b_ignore))}")
    b_pfi = b_lint.get("per-file-ignores") or {}
    a_pfi = a_lint.get("per-file-ignores") or {}
    for pat, rules in a_pfi.items():
        added = set(rules or []) - set(b_pfi.get(pat) or [])
        if added:
            problems.append(f"pyproject.toml: ruff per-file-ignores grew for {pat}: {', '.join(sorted(added))}")
    return problems


def _baseline_error_count(raw: str) -> int:
    data = json.loads(raw)
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, dict):
        return 0
    return sum(len(entries) for entries in files.values() if isinstance(entries, list))


def check_pyright_baseline(base: str | None, head: str | None) -> list[str]:
    if base is None:
        return []
    if head is None:
        return [".basedpyright/baseline.json: baseline file was deleted"]
    b_count = _baseline_error_count(base)
    a_count = _baseline_error_count(head)
    if a_count > b_count:
        return [f".basedpyright/baseline.json: type error baseline grew ({b_count} -> {a_count})"]
    return []


def check_fault_floor(path: str, pattern: str, base: str | None, head: str | None) -> list[str]:
    if base is None:
        return []
    if head is None:
        return [f"{path}: verification fault file was deleted"]
    rx = re.compile(pattern, re.M)
    b_faults = set(rx.findall(base))
    if not b_faults:
        return [f"{path}: fault_pattern matched 0 faults on base"]
    a_faults = set(rx.findall(head))
    if len(a_faults) < len(b_faults):
        removed = sorted(b_faults - a_faults)
        return [f"{path}: seeded fault count decreased ({len(b_faults)} -> {len(a_faults)}; removed: {', '.join(removed)})"]
    return []


def _stale_tla_files(check_text: str | None, read_file) -> set[str]:
    if not check_text:
        return set()
    stale: set[str] = set()
    pair_re = re.compile(r'["\']([^"\']+\.py)["\']\s*:\s*["\']([0-9a-f]{64})["\']')
    for target_rel, expected_sha in pair_re.findall(check_text):
        raw = read_file(target_rel)
        if raw is None or hashlib.sha256(raw.encode("utf-8")).hexdigest() != expected_sha:
            stale.add(target_rel)
    return stale


def check_tla_reviewed_hashes(root: Path, base_ref: str, check_files: list[str]) -> list[str]:
    problems: list[str] = []
    for rel in check_files:
        base_stale = _stale_tla_files(git_show(root, base_ref, rel), lambda p: git_show(root, base_ref, p))
        head_stale = _stale_tla_files(working(root, rel), lambda p: working(root, p))
        newly_stale = sorted(head_stale - base_stale)
        for target_rel in newly_stale:
            problems.append(f"{rel}: reviewed hash became stale for {target_rel}")
    return problems


def check_forbidden_imports(root: Path, rules: list[dict[str, Any]]) -> list[str]:
    problems: list[str] = []
    for rule in rules:
        banned = set(rule.get("modules") or [])
        for rel_root in rule.get("roots") or []:
            base_dir = root / rel_root
            for py in sorted(base_dir.rglob("*.py")) if base_dir.is_dir() else []:
                rel = py.relative_to(root)
                if "tests" in rel.parts:
                    continue
                tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
                for node in ast.walk(tree):
                    names = [a.name for a in node.names] if isinstance(node, ast.Import) else ([node.module] if isinstance(node, ast.ImportFrom) and node.module else [])
                    for name in names:
                        if name.split(".")[0] in banned:
                            problems.append(f"{rel}:{node.lineno}: forbidden import '{name}'")
    return problems


def evaluate(root: Path, base_ref: str) -> list[str]:
    problems: list[str] = []
    cfg = load_ratchet_config(root)

    # 1. Guarded files cannot be deleted
    for rel in cfg.get("guarded_files") or []:
        if git_show(root, base_ref, rel) is not None and working(root, rel) is None:
            problems.append(f"{rel}: guarded gate file was deleted")

    # 2. GitHub workflows cannot loosen
    wf_list = _git(root, "ls-tree", "-r", "--name-only", base_ref, ".github/workflows", check=False).stdout.splitlines()
    for wf in sorted(set(wf_list)):
        if wf.endswith((".yml", ".yaml")):
            problems.extend(check_workflow(wf, git_show(root, base_ref, wf), working(root, wf)))

    # 3. Ruff and basedpyright baselines cannot loosen
    problems.extend(check_ruff_config(git_show(root, base_ref, "pyproject.toml"), working(root, "pyproject.toml")))
    problems.extend(
        check_pyright_baseline(
            git_show(root, base_ref, ".basedpyright/baseline.json"),
            working(root, ".basedpyright/baseline.json"),
        )
    )

    # 4. Seeded fault floor cannot decrease
    if cfg.get("fault_file") and cfg.get("fault_pattern"):
        ff = cfg["fault_file"]
        problems.extend(check_fault_floor(ff, cfg["fault_pattern"], git_show(root, base_ref, ff), working(root, ff)))

    # 5. TLA+ reviewed SHA-256 hashes may not newly drift
    problems.extend(check_tla_reviewed_hashes(root, base_ref, list(cfg.get("tla_checks") or [])))

    # 6. Repo boundary imports (e.g. execution engine stays decoupled from openrsi_space/yukon)
    problems.extend(check_forbidden_imports(root, list(cfg.get("forbidden_imports") or [])))

    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base_ref", help="Git ref to compare against (e.g. origin/main)")
    parser.add_argument("--repo", default=".", help="Repository root (default: .)")
    parser.add_argument("--allow-loosening", action="store_true", help="Report loosenings as warnings and exit 0")
    args = parser.parse_args(argv)
    root = Path(args.repo).resolve()
    problems = evaluate(root, args.base_ref)
    if not problems:
        print(f"ratchets/constraints.py: OK against {args.base_ref}")
        return 0
    header = "WARN (allowed via --allow-loosening):" if args.allow_loosening else "FAIL: constraint loosenings detected:"
    print(header, file=sys.stderr)
    for item in problems:
        print(f"  - {item}", file=sys.stderr)
    return 0 if args.allow_loosening else 1


if __name__ == "__main__":
    raise SystemExit(main())

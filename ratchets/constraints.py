#!/usr/bin/env python3
"""Monotonic posture ratchets for OpenRSI repositories.

Checks that CI workflows, lint/type configs and baselines, seeded fault floors,
guarded gate files, ratchet policy, TLA+ reviewed file hashes, and repo-boundary
imports only tighten against a resolved base commit. Deliberate loosenings pass
`--allow-loosening` (wired to the PR label `constraints-loosened`).
"""
from __future__ import annotations

import argparse
import ast
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tomllib
from typing import Any

import yaml

NEUTRALISED_RUN_RE = re.compile(r"\|\|\s*(?:true|:)\b|;\s*exit\s+0\b")
GATE_STEP_RE = re.compile(
    r"\b(make\s+(?:check|lint|verify)|pytest|unittest|ruff|basedpyright|pyright|mypy|constraints\.py|pr_intel\.py|check-[a-z0-9-]+\.py)\b"
)
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
DEFAULT_PR_TYPES = frozenset({"opened", "synchronize", "reopened"})
PYRIGHT_MODE_RANK = {"off": 0, "basic": 1, "standard": 2, "strict": 3, "recommended": 3, "all": 4}
PYRIGHT_DIAG_RANK = {"none": 0, "false": 0, "information": 1, "hint": 1, "warning": 2, "error": 3, "true": 3}
SHADOW_LINT_CONFIGS = frozenset({"ruff.toml", ".ruff.toml", "pyrightconfig.json", ".ignore", ".ruffignore"})
RUFF_ALLOWED_KEYS = frozenset({"target-version", "line-length", "include", "extend-include", "exclude", "extend-exclude", "lint"})
RUFF_LINT_ALLOWED_KEYS = frozenset({
    "select", "extend-select", "ignore", "extend-ignore", "exclude", "extend-exclude",
    "per-file-ignores", "extend-per-file-ignores",
})
PYRIGHT_ALLOWED_KEYS = frozenset({
    "pythonVersion", "include", "exclude", "ignore", "extraPaths",
    "typeCheckingMode", "baselineFile", "executionEnvironments",
})


def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        text=True,
        capture_output=True,
        check=check,
    )


def _git_bytes(root: Path, *args: str) -> bytes | None:
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        check=False,
    )
    return proc.stdout if proc.returncode == 0 else None


def resolve_commit(root: Path, ref: str) -> str | None:
    if not ref or not ref.strip():
        return None
    proc = _git(root, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}", check=False)
    commit = proc.stdout.strip()
    return commit if proc.returncode == 0 and commit else None


def git_show(root: Path, ref: str, rel_path: str) -> str | None:
    proc = _git(root, "show", f"{ref}:{rel_path}", check=False)
    return proc.stdout if proc.returncode == 0 else None


def git_show_bytes(root: Path, ref: str, rel_path: str) -> bytes | None:
    return _git_bytes(root, "show", f"{ref}:{rel_path}")


def _safe_checkout_path(root: Path, rel_path: str) -> tuple[Path | None, str | None]:
    root_resolved = root.resolve()
    raw = root_resolved / rel_path
    try:
        resolved = raw.resolve()
    except OSError as exc:
        return None, f"{rel_path}: could not resolve path ({exc})"
    if not resolved.is_relative_to(root_resolved):
        return None, f"{rel_path}: path escapes repository root"
    return resolved, None


def working_checked(root: Path, rel_path: str) -> tuple[str | None, str | None]:
    path, err = _safe_checkout_path(root, rel_path)
    if err:
        return None, err
    if path is None or not path.is_file():
        return None, None
    return path.read_text(encoding="utf-8"), None


def working(root: Path, rel_path: str) -> str | None:
    text, _ = working_checked(root, rel_path)
    return text


def _parse_intel_json(raw: str | None) -> tuple[dict[str, Any] | None, str | None]:
    if raw is None:
        return None, None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, f".agents/pr-intel.json: invalid JSON ({exc})"
    if not isinstance(data, dict):
        return None, ".agents/pr-intel.json: top-level JSON must be an object"
    return data, None


def load_ratchet_config(root: Path) -> dict[str, Any]:
    raw = working(root, ".agents/pr-intel.json")
    data, _ = _parse_intel_json(raw)
    ratchets = data.get("ratchets") if isinstance(data, dict) else None
    return ratchets if isinstance(ratchets, dict) else {}


def _critical_patterns(doc: dict[str, Any] | None) -> set[str]:
    if not isinstance(doc, dict):
        return set()
    imp = doc.get("importance")
    if not isinstance(imp, dict):
        return set()
    out: set[str] = set()
    for group in imp.get("critical") or []:
        if isinstance(group, dict):
            for pat in group.get("patterns") or []:
                if isinstance(pat, str) and pat:
                    out.add(pat)
    return out


def _forbidden_import_pairs(cfg: dict[str, Any]) -> set[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()
    for rule in cfg.get("forbidden_imports") or []:
        if not isinstance(rule, dict):
            continue
        for rel_root in rule.get("roots") or []:
            for mod in rule.get("modules") or []:
                if isinstance(rel_root, str) and isinstance(mod, str):
                    pairs.add((rel_root, mod))
    return pairs


def _merge_ratchet_configs(base_cfg: dict[str, Any], head_cfg: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    merged["guarded_files"] = sorted(
        set(map(str, base_cfg.get("guarded_files") or [])) | set(map(str, head_cfg.get("guarded_files") or []))
    )
    for key in ("fault_file", "fault_dict", "fault_pattern"):
        merged[key] = base_cfg.get(key) or head_cfg.get(key)
    merged["tla_checks"] = sorted(
        set(map(str, base_cfg.get("tla_checks") or [])) | set(map(str, head_cfg.get("tla_checks") or []))
    )
    by_mod: dict[str, set[str]] = {}
    for rel_root, mod in _forbidden_import_pairs(base_cfg) | _forbidden_import_pairs(head_cfg):
        by_mod.setdefault(mod, set()).add(rel_root)
    merged["forbidden_imports"] = [
        {"roots": sorted(roots), "modules": [mod]} for mod, roots in sorted(by_mod.items())
    ]
    return merged


def check_ratchet_policy(base_raw: str | None, head_raw: str | None) -> list[str]:
    problems: list[str] = []
    base_doc, base_err = _parse_intel_json(base_raw)
    head_doc, head_err = _parse_intel_json(head_raw)
    if head_err:
        return [head_err]
    if base_err:
        return [f"base {base_err}"]
    if base_doc is None:
        return []
    if head_doc is None:
        return [".agents/pr-intel.json: policy file was deleted"]

    base_r = base_doc.get("ratchets") if isinstance(base_doc.get("ratchets"), dict) else {}
    head_r = head_doc.get("ratchets") if isinstance(head_doc.get("ratchets"), dict) else {}
    if base_r and not head_r:
        problems.append(".agents/pr-intel.json: ratchets section was removed or emptied")

    for list_key in ("guarded_files", "tla_checks"):
        b_set = set(map(str, base_r.get(list_key) or []))
        h_set = set(map(str, head_r.get(list_key) or []))
        removed = sorted(b_set - h_set)
        if removed:
            problems.append(f".agents/pr-intel.json: ratchets.{list_key} removed {', '.join(removed)}")

    for scalar_key in ("fault_file", "fault_dict", "fault_pattern"):
        b_val = base_r.get(scalar_key)
        h_val = head_r.get(scalar_key)
        if b_val and h_val != b_val:
            problems.append(f".agents/pr-intel.json: ratchets.{scalar_key} changed or removed")

    b_imp = _forbidden_import_pairs(base_r)
    h_imp = _forbidden_import_pairs(head_r)
    if b_imp - h_imp:
        dropped = ", ".join(f"{r}:{m}" for r, m in sorted(b_imp - h_imp))
        problems.append(f".agents/pr-intel.json: ratchets.forbidden_imports removed {dropped}")

    b_crit = _critical_patterns(base_doc)
    h_crit = _critical_patterns(head_doc)
    if b_crit - h_crit:
        problems.append(
            f".agents/pr-intel.json: importance.critical removed {', '.join(sorted(b_crit - h_crit))}"
        )

    if "repos" in head_doc and "repos" not in base_doc:
        problems.append(".agents/pr-intel.json: top-level 'repos' override key added")

    b_imp_cfg = base_doc.get("importance") if isinstance(base_doc.get("importance"), dict) else {}
    h_imp_cfg = head_doc.get("importance") if isinstance(head_doc.get("importance"), dict) else {}
    if b_imp_cfg.get("env_reads_critical") is True and h_imp_cfg.get("env_reads_critical") is not True:
        problems.append(".agents/pr-intel.json: importance.env_reads_critical was disabled")

    for exempt_key in ("test_paths", "generated_globs", "generated_basenames"):
        b_ex = set(map(str, base_doc.get(exempt_key) or []))
        h_ex = set(map(str, head_doc.get(exempt_key) or []))
        added = sorted(h_ex - b_ex)
        if added:
            problems.append(f".agents/pr-intel.json: {exempt_key} grew: added {', '.join(added)}")

    return problems


def _truthy_flag(value: Any) -> bool:
    return str(value).strip().lower() in ("true", "${{ true }}", "1", "yes")


def _falsy_expr(value: Any) -> bool:
    return value is False or (isinstance(value, str) and value.strip().lower() in ("false", "${{ false }}"))


def _norm_expr(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    text = " ".join(str(value).split())
    return text or None


def _is_neutralised_run(run: str) -> bool:
    if NEUTRALISED_RUN_RE.search(run):
        return True
    gate_lines = [line.strip() for line in run.splitlines() if GATE_STEP_RE.search(line)]
    if not gate_lines:
        return True
    return all(re.match(r"^(?:#|echo\b|printf\b)", line) for line in gate_lines)


def _effective_gate_steps(job: Any) -> list[tuple[str, str | None]]:
    if not isinstance(job, dict) or _truthy_flag(job.get("continue-on-error")) or _falsy_expr(job.get("if")):
        return []
    steps: list[tuple[str, str | None]] = []
    for step in job.get("steps") or []:
        if not isinstance(step, dict) or not isinstance(step.get("run"), str):
            continue
        run = step["run"]
        if not GATE_STEP_RE.search(run) or _is_neutralised_run(run):
            continue
        if _truthy_flag(step.get("continue-on-error")) or _falsy_expr(step.get("if")):
            continue
        steps.append((" ".join(run.split()), _norm_expr(step.get("if"))))
    return steps


def _pr_types_set(pr_cfg: dict[str, Any]) -> set[str]:
    raw = pr_cfg.get("types")
    if isinstance(raw, list) and raw:
        return {str(t) for t in raw}
    if isinstance(raw, str) and raw.strip():
        return {raw.strip()}
    return set(DEFAULT_PR_TYPES)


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
    elif "pull_request" in after_on and "pull_request" in before_on:
        before_pr = before_on.get("pull_request") if isinstance(before_on.get("pull_request"), dict) else {}
        after_pr = after_on.get("pull_request") if isinstance(after_on.get("pull_request"), dict) else {}
        for key in ("paths", "paths-ignore", "branches", "branches-ignore"):
            b_set = set(map(str, before_pr.get(key) or [])) if isinstance(before_pr.get(key), list) else set()
            a_set = set(map(str, after_pr.get(key) or [])) if isinstance(after_pr.get(key), list) else set()
            if key.endswith("-ignore") and a_set - b_set:
                problems.append(f"{path}: pull_request gained {key}: {', '.join(sorted(a_set - b_set))}")
            if not key.endswith("-ignore") and not b_set and a_set:
                problems.append(f"{path}: pull_request gained a {key} filter: {', '.join(sorted(a_set))}")
            if not key.endswith("-ignore") and b_set and a_set and not b_set <= a_set:
                problems.append(f"{path}: pull_request narrowed {key}: {', '.join(sorted(b_set - a_set))}")
        dropped_types = sorted(_pr_types_set(before_pr) - _pr_types_set(after_pr))
        if dropped_types:
            problems.append(f"{path}: pull_request dropped types: {', '.join(dropped_types)}")

    before_jobs = before.get("jobs") if isinstance(before.get("jobs"), dict) else {}
    after_jobs = after.get("jobs") if isinstance(after.get("jobs"), dict) else {}
    for job_id, job in before_jobs.items():
        where = f"{path}: job {job_id}"
        if job_id not in after_jobs:
            problems.append(f"{where} was removed")
            continue
        head_job = after_jobs[job_id] if isinstance(after_jobs[job_id], dict) else {}
        job = job if isinstance(job, dict) else {}
        b_if = _norm_expr(job.get("if"))
        h_if = _norm_expr(head_job.get("if"))
        if b_if is None and h_if is not None:
            problems.append(f"{where} gained a condition: if: {h_if}")
        elif b_if is not None and h_if is not None and b_if != h_if:
            problems.append(f"{where} condition changed: {b_if} -> {h_if}")
        if not _truthy_flag(job.get("continue-on-error")) and _truthy_flag(head_job.get("continue-on-error")):
            problems.append(f"{where} gained continue-on-error: true")

        b_matrix = (job.get("strategy") or {}).get("matrix") if isinstance(job.get("strategy"), dict) else None
        h_matrix = (head_job.get("strategy") or {}).get("matrix") if isinstance(head_job.get("strategy"), dict) else None
        if isinstance(b_matrix, dict):
            if not isinstance(h_matrix, dict):
                problems.append(f"{where} removed strategy.matrix")
            else:
                for mkey, b_vals in b_matrix.items():
                    if mkey in ("include", "exclude") or not isinstance(b_vals, list):
                        continue
                    h_vals = h_matrix.get(mkey)
                    if not isinstance(h_vals, list):
                        problems.append(f"{where} removed matrix dimension '{mkey}'")
                    else:
                        missing = [str(v) for v in b_vals if v not in h_vals]
                        if missing:
                            problems.append(f"{where} shrank matrix.{mkey}: removed {', '.join(missing)}")
                b_excl = b_matrix.get("exclude") if isinstance(b_matrix.get("exclude"), list) else []
                h_excl = h_matrix.get("exclude") if isinstance(h_matrix.get("exclude"), list) else []
                for entry in h_excl:
                    if entry not in b_excl:
                        problems.append(f"{where} added strategy.matrix.exclude entry: {entry}")

        before_gates = _effective_gate_steps(job)
        after_gates = list(_effective_gate_steps(head_job))
        for run, step_if in before_gates:
            match_idx = next(
                (
                    idx
                    for idx, (h_run, h_step_if) in enumerate(after_gates)
                    if h_run == run and (h_step_if == step_if or (step_if is not None and h_step_if is None))
                ),
                None,
            )
            if match_idx is None:
                cond = f" [if: {step_if}]" if step_if else ""
                problems.append(f"{where} lost or altered gate step{cond}: {run[:120]}")
            else:
                after_gates.pop(match_idx)
    return problems


def check_ruff_config(base: str | None, head: str | None) -> list[str]:
    if base is None or head is None:
        return []
    before = tomllib.loads(base).get("tool", {}).get("ruff", {})
    after = tomllib.loads(head).get("tool", {}).get("ruff", {})
    if not before:
        return []
    if not after:
        return ["pyproject.toml: [tool.ruff] section was removed"]
    problems: list[str] = []

    for key, val in after.items():
        if key not in RUFF_ALLOWED_KEYS and before.get(key) != val:
            problems.append(f"pyproject.toml: ruff added or changed unguarded setting '{key}'")

    b_inc = set(before.get("include") or [])
    a_inc = set(after.get("include") or [])
    if "include" in after and (not b_inc or b_inc - a_inc):
        problems.append(f"pyproject.toml: ruff include narrowed or restricted: {sorted(a_inc)}")
    for excl_key in ("exclude", "extend-exclude"):
        b_ex = set(before.get(excl_key) or [])
        a_ex = set(after.get(excl_key) or [])
        if a_ex - b_ex:
            problems.append(f"pyproject.toml: ruff {excl_key} grew: added {', '.join(sorted(a_ex - b_ex))}")

    b_lint = before.get("lint", {}) if isinstance(before.get("lint"), dict) else {}
    a_lint = after.get("lint", {}) if isinstance(after.get("lint"), dict) else {}
    for key, val in a_lint.items():
        if key not in RUFF_LINT_ALLOWED_KEYS and b_lint.get(key) != val:
            problems.append(f"pyproject.toml: ruff.lint added or changed unguarded setting '{key}'")

    for sel_key in ("select", "extend-select"):
        b_sel = set(b_lint.get(sel_key) or [])
        a_sel = set(a_lint.get(sel_key) or [])
        if b_sel - a_sel:
            problems.append(f"pyproject.toml: ruff.lint.{sel_key} shrank: removed {', '.join(sorted(b_sel - a_sel))}")
    for ign_key in ("ignore", "extend-ignore", "exclude", "extend-exclude"):
        b_ig = set(b_lint.get(ign_key) or [])
        a_ig = set(a_lint.get(ign_key) or [])
        if a_ig - b_ig:
            problems.append(f"pyproject.toml: ruff.lint.{ign_key} grew: added {', '.join(sorted(a_ig - b_ig))}")
    for pfi_key in ("per-file-ignores", "extend-per-file-ignores"):
        b_pfi = b_lint.get(pfi_key) or {}
        a_pfi = a_lint.get(pfi_key) or {}
        for pat, rules in a_pfi.items():
            added = set(rules or []) - set(b_pfi.get(pat) or [])
            if added:
                problems.append(f"pyproject.toml: ruff.lint.{pfi_key} grew for {pat}: {', '.join(sorted(added))}")
    return problems


def check_pyright_config(base: str | None, head: str | None) -> list[str]:
    if base is None or head is None:
        return []
    before = tomllib.loads(base).get("tool", {}).get("basedpyright", {})
    after = tomllib.loads(head).get("tool", {}).get("basedpyright", {})
    if not before:
        return []
    if not after:
        return ["pyproject.toml: [tool.basedpyright] section was removed"]
    problems: list[str] = []
    b_mode = str(before.get("typeCheckingMode", "standard")).lower()
    a_mode = str(after.get("typeCheckingMode", "standard")).lower()
    if PYRIGHT_MODE_RANK.get(a_mode, -1) < PYRIGHT_MODE_RANK.get(b_mode, 2):
        problems.append(f"pyproject.toml: basedpyright typeCheckingMode weakened ({b_mode} -> {a_mode})")
    b_inc = set(before.get("include") or [])
    a_inc = set(after.get("include") or [])
    if b_inc - a_inc:
        problems.append(f"pyproject.toml: basedpyright include shrank: removed {', '.join(sorted(b_inc - a_inc))}")
    for excl_key in ("exclude", "ignore"):
        b_exc = set(before.get(excl_key) or [])
        a_exc = set(after.get(excl_key) or [])
        if a_exc - b_exc:
            problems.append(f"pyproject.toml: basedpyright {excl_key} grew: added {', '.join(sorted(a_exc - b_exc))}")
    if before.get("baselineFile") and after.get("baselineFile") != before.get("baselineFile"):
        problems.append("pyproject.toml: basedpyright baselineFile changed or removed")
    if after.get("executionEnvironments") != before.get("executionEnvironments"):
        problems.append("pyproject.toml: basedpyright executionEnvironments changed")
    for key, a_val in after.items():
        if key.startswith("report"):
            a_rank = PYRIGHT_DIAG_RANK.get(str(a_val).lower(), 3)
            if key in before:
                b_rank = PYRIGHT_DIAG_RANK.get(str(before[key]).lower(), 3)
                if a_rank < b_rank:
                    problems.append(f"pyproject.toml: basedpyright {key} weakened ({before[key]} -> {a_val})")
            elif a_rank < 3:
                problems.append(
                    f"pyproject.toml: basedpyright added below-error diagnostic setting {key} = {a_val}"
                )
        elif key not in PYRIGHT_ALLOWED_KEYS and before.get(key) != a_val:
            problems.append(f"pyproject.toml: basedpyright added or changed unguarded setting '{key}'")
    return problems


def check_shadow_lint_configs(root: Path, base_commit: str) -> list[str]:
    base_tracked = {
        p for p in _git(root, "ls-tree", "-r", "-z", "--name-only", base_commit, check=False).stdout.split("\0") if p
    }
    problems: list[str] = []
    root_res = root.resolve()
    for dirpath, dirnames, filenames in os.walk(root_res, followlinks=False):
        dirnames[:] = [d for d in sorted(dirnames) if d not in (".git", ".venv", "__pycache__")]
        for fname in sorted(filenames):
            fpath = Path(dirpath) / fname
            rel = fpath.relative_to(root_res).as_posix()
            if fname in SHADOW_LINT_CONFIGS:
                if rel not in base_tracked:
                    problems.append(f"{rel}: shadow lint/type config file overrides pyproject.toml")
            elif fname == "pyproject.toml" and rel != "pyproject.toml" and rel not in base_tracked:
                try:
                    tool = tomllib.loads(fpath.read_text(encoding="utf-8")).get("tool", {})
                except (OSError, tomllib.TOMLDecodeError):
                    tool = {}
                if isinstance(tool, dict) and any(k in tool for k in ("ruff", "basedpyright", "pyright")):
                    problems.append(f"{rel}: nested pyproject.toml overrides ruff/pyright config")
    ignored_tracked = [
        p for p in _git(root, "ls-files", "-z", "-ci", "--exclude-standard", check=False).stdout.split("\0")
        if p.endswith(".py")
    ]
    if ignored_tracked:
        problems.append(f".gitignore hides tracked Python file(s) from ruff: {', '.join(ignored_tracked[:5])}")
    return problems


def _baseline_counts(raw: str) -> Counter[tuple[str, str]]:
    data = json.loads(raw)
    files = data.get("files") if isinstance(data, dict) else None
    counts: Counter[tuple[str, str]] = Counter()
    if not isinstance(files, dict):
        return counts
    for file_path, entries in files.items():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, dict):
                code = str(entry.get("code") or entry.get("name") or "")
                counts[(str(file_path), code)] += 1
    return counts


def check_pyright_baseline(base: str | None, head: str | None) -> list[str]:
    if base is None:
        return []
    if head is None:
        return [".basedpyright/baseline.json: baseline file was deleted"]
    try:
        b_counts = _baseline_counts(base)
        a_counts = _baseline_counts(head)
    except json.JSONDecodeError as exc:
        return [f".basedpyright/baseline.json: invalid JSON ({exc})"]
    problems: list[str] = []
    for (file_path, code), a_val in sorted(a_counts.items()):
        b_val = b_counts.get((file_path, code), 0)
        if a_val > b_val:
            label = f"{file_path} ({code})" if code else file_path
            problems.append(f".basedpyright/baseline.json: baseline grew for {label} ({b_val} -> {a_val})")
    return problems


def _top_level_assignments(tree: ast.Module) -> tuple[dict[str, str], dict[str, ast.expr]]:
    str_constants: dict[str, str] = {}
    exprs: dict[str, ast.expr] = {}
    for node in tree.body:
        target_name: str | None = None
        value_node: ast.expr | None = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target_name, value_node = node.targets[0].id, node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target_name, value_node = node.target.id, node.value
        if target_name and value_node is not None:
            exprs[target_name] = value_node
            if isinstance(value_node, ast.Constant) and isinstance(value_node.value, str):
                str_constants[target_name] = value_node.value
    return str_constants, exprs


def _resolve_ast_str(node: ast.expr | None, constants: dict[str, str]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name) and node.id in constants:
        return constants[node.id]
    return None


def _extract_dict_string_keys(source: str, var_name: str) -> set[str]:
    tree = ast.parse(source)
    constants, exprs = _top_level_assignments(tree)
    value_node = exprs.get(var_name)
    if not isinstance(value_node, ast.Dict):
        return set()
    keys: set[str] = set()
    for key_node in value_node.keys:
        resolved = _resolve_ast_str(key_node, constants)
        if resolved:
            keys.add(resolved)
    return keys


def _extract_seed_fault_names(source: str) -> set[str] | None:
    """Return string fault names matched in `def seed(...)` `if/elif` branches, or None if no `seed()` exists."""
    tree = ast.parse(source)
    seed_fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "seed"), None)
    if seed_fn is None:
        return None
    names: set[str] = set()
    for node in ast.walk(seed_fn):
        if isinstance(node, ast.Compare) and isinstance(node.left, ast.Name) and node.left.id == "name":
            if len(node.ops) == 1 and isinstance(node.ops[0], ast.Eq) and len(node.comparators) == 1:
                comp = node.comparators[0]
                if isinstance(comp, ast.Constant) and isinstance(comp.value, str):
                    names.add(comp.value)
            elif len(node.ops) == 1 and isinstance(node.ops[0], ast.In) and len(node.comparators) == 1:
                comp = node.comparators[0]
                if isinstance(comp, (ast.Set, ast.Tuple, ast.List)):
                    for elt in comp.elts:
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                            names.add(elt.value)
    return names


def check_fault_floor(
    path: str,
    pattern: str | None,
    base: str | None,
    head: str | None,
    *,
    fault_dict: str | None = None,
) -> list[str]:
    problems: list[str] = []
    if head is None:
        return [f"{path}: verification fault file was deleted"] if base is not None else []
    if fault_dict:
        try:
            a_registered = _extract_dict_string_keys(head, fault_dict)
            seed_names = _extract_seed_fault_names(head)
        except SyntaxError as exc:
            return [f"{path}: could not parse Python AST ({exc})"]
        if not a_registered:
            return [f"{path}: {fault_dict} registered 0 faults on head"]
        if base is not None:
            try:
                b_registered = _extract_dict_string_keys(base, fault_dict)
            except SyntaxError as exc:
                return [f"{path}: could not parse base Python AST ({exc})"]
            if not b_registered:
                return [f"{path}: {fault_dict} registered 0 faults on base"]
            removed = sorted(b_registered - a_registered)
            if removed:
                problems.append(
                    f"{path}: {fault_dict} removed fault(s) ({len(b_registered)} -> {len(a_registered)}; removed: {', '.join(removed)})"
                )
        if seed_names is not None:
            unseeded = sorted(a_registered - seed_names)
            if unseeded:
                problems.append(f"{path}: {fault_dict} fault(s) missing branch in seed(): {', '.join(unseeded)}")
        elif pattern:
            seeded = set(re.compile(pattern, re.M).findall(head))
            unseeded = sorted(a_registered - seeded)
            if unseeded:
                problems.append(f"{path}: {fault_dict} fault(s) missing seed branch: {', '.join(unseeded)}")
        return problems

    if base is None or not pattern:
        return []
    rx = re.compile(pattern, re.M)
    b_faults = set(rx.findall(base))
    if not b_faults:
        return [f"{path}: fault_pattern matched 0 faults on base"]
    a_faults = set(rx.findall(head))
    removed = sorted(b_faults - a_faults)
    if removed:
        return [
            f"{path}: seeded fault(s) removed ({len(b_faults)} -> {len(a_faults)}; removed: {', '.join(removed)})"
        ]
    return []


def _extract_tla_reviewed_map(check_text: str | None) -> dict[str, str]:
    if not check_text:
        return {}
    tree = ast.parse(check_text)
    constants, exprs = _top_level_assignments(tree)
    reviewed_node = exprs.get("REVIEWED")
    if not isinstance(reviewed_node, ast.Dict):
        return {}
    reviewed: dict[str, str] = {}
    for k_node, v_node in zip(reviewed_node.keys, reviewed_node.values):
        k = _resolve_ast_str(k_node, constants)
        v = _resolve_ast_str(v_node, constants)
        if k and k.endswith(".py") and v and SHA256_HEX_RE.match(v):
            reviewed[k] = v
    return reviewed


def _sha256_bytes(data: bytes | None) -> str | None:
    if data is None:
        return None
    return hashlib.sha256(data).hexdigest()


def check_tla_reviewed_hashes(root: Path, base_ref: str, check_files: list[str]) -> tuple[list[str], list[str]]:
    """Return `(hard_errors, loosenings)` for TLA+ reviewed file hashes."""
    hard_errors: list[str] = []
    loosenings: list[str] = []
    for rel in check_files:
        base_text = git_show(root, base_ref, rel)
        head_path, path_err = _safe_checkout_path(root, rel)
        if path_err:
            hard_errors.append(path_err)
            continue
        head_text = head_path.read_text(encoding="utf-8") if head_path and head_path.is_file() else None
        if base_text is not None and head_text is None:
            loosenings.append(f"{rel}: TLA+ check file was deleted")
            continue
        if base_text is None and head_text is None:
            continue
        try:
            base_map = _extract_tla_reviewed_map(base_text)
            head_map = _extract_tla_reviewed_map(head_text)
        except SyntaxError as exc:
            loosenings.append(f"{rel}: could not parse Python AST ({exc})")
            continue
        if base_text is not None and not base_map:
            loosenings.append(f"{rel}: parsed 0 REVIEWED file hashes on base (fail closed)")
            continue
        if head_text is not None and not head_map:
            loosenings.append(f"{rel}: parsed 0 REVIEWED file hashes on head (fail closed)")
            continue
        for removed in sorted(set(base_map) - set(head_map)):
            loosenings.append(f"{rel}: REVIEWED entry removed for {removed}")
        for target_rel, head_expected in sorted(head_map.items()):
            target_path, t_err = _safe_checkout_path(root, target_rel)
            if t_err:
                hard_errors.append(f"{rel}: {t_err}")
                continue
            head_raw = target_path.read_bytes() if target_path and target_path.is_file() else None
            base_raw = git_show_bytes(root, base_ref, target_rel)
            head_actual = _sha256_bytes(head_raw)
            base_actual = _sha256_bytes(base_raw)
            base_expected = base_map.get(target_rel)
            if head_actual != head_expected:
                was_clean = base_expected is not None and base_actual == base_expected
                target_changed = head_actual != base_actual
                if was_clean or target_changed or base_expected is None:
                    loosenings.append(f"{rel}: reviewed hash is stale for {target_rel}")
    return hard_errors, loosenings


def _iter_python_targets(root: Path, rel_root: str) -> tuple[list[Path], list[str]]:
    path, err = _safe_checkout_path(root, rel_root)
    if err:
        return [], [err]
    if path is None or not path.exists():
        return [], []
    root_res = root.resolve()
    if path.is_file():
        return [path], []
    files: list[Path] = []
    errors: list[str] = []
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        current = Path(dirpath)
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            if d in ("__pycache__", ".git", ".venv"):
                continue
            sub = current / d
            if sub.is_symlink():
                try:
                    resolved = sub.resolve()
                except OSError as exc:
                    errors.append(f"{sub}: broken symlink ({exc})")
                    continue
                if not resolved.is_relative_to(root_res):
                    errors.append(f"{sub}: directory symlink escapes repository root")
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for fname in sorted(filenames):
            if not fname.endswith(".py"):
                continue
            py = current / fname
            try:
                resolved = py.resolve()
            except OSError as exc:
                errors.append(f"{py}: broken symlink ({exc})")
                continue
            if not resolved.is_relative_to(root_res):
                errors.append(f"{py}: symlink escapes repository root")
                continue
            rel = resolved.relative_to(root_res)
            if "tests" in rel.parts:
                continue
            files.append(resolved)
    return files, errors


def check_forbidden_imports(root: Path, rules: list[dict[str, Any]]) -> list[str]:
    problems: list[str] = []
    root_res = root.resolve()
    for rule in rules:
        banned = set(rule.get("modules") or [])
        for rel_root in rule.get("roots") or []:
            targets, path_errors = _iter_python_targets(root, rel_root)
            problems.extend(path_errors)
            for py in targets:
                rel = py.relative_to(root_res)
                tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        names = [a.name for a in node.names]
                    elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                        names = [node.module]
                    else:
                        names = []
                    for name in names:
                        if name.split(".")[0] in banned:
                            problems.append(f"{rel}:{node.lineno}: forbidden import '{name}'")
    return problems


def evaluate_split(root: Path, base_ref: str) -> tuple[list[str], list[str]]:
    """Return `(hard_errors, loosenings)`.

    `hard_errors` (unresolvable base ref, path escapes, forbidden cross-repo imports)
    are never downgraded by `--allow-loosening`.
    """
    hard_errors: list[str] = []
    loosenings: list[str] = []

    base_commit = resolve_commit(root, base_ref)
    if base_commit is None:
        return [f"base ref '{base_ref}' could not be resolved to a commit"], []

    def read_working(rel: str) -> str | None:
        text, err = working_checked(root, rel)
        if err:
            hard_errors.append(err)
            return None
        return text

    base_intel_raw = git_show(root, base_commit, ".agents/pr-intel.json")
    head_intel_raw = read_working(".agents/pr-intel.json")

    loosenings.extend(check_ratchet_policy(base_intel_raw, head_intel_raw))
    base_doc, _ = _parse_intel_json(base_intel_raw)
    head_doc, _ = _parse_intel_json(head_intel_raw)
    base_cfg = base_doc.get("ratchets") if isinstance(base_doc, dict) and isinstance(base_doc.get("ratchets"), dict) else {}
    head_cfg = head_doc.get("ratchets") if isinstance(head_doc, dict) and isinstance(head_doc.get("ratchets"), dict) else {}
    cfg = _merge_ratchet_configs(base_cfg, head_cfg)

    # 1. Guarded files cannot escape checkout root or be deleted
    for rel in cfg.get("guarded_files") or []:
        head_guarded = read_working(rel)
        if git_show(root, base_commit, rel) is not None and head_guarded is None:
            loosenings.append(f"{rel}: guarded gate file was deleted")

    # 2. GitHub workflows cannot loosen
    wf_list = [
        p
        for p in _git(
            root, "ls-tree", "-r", "-z", "--name-only", base_commit, ".github/workflows", check=False
        ).stdout.split("\0")
        if p
    ]
    for wf in sorted(set(wf_list)):
        if wf.endswith((".yml", ".yaml")):
            loosenings.extend(check_workflow(wf, git_show(root, base_commit, wf), read_working(wf)))

    # 3. Ruff and basedpyright configs, shadow configs, & baselines cannot loosen
    base_pyproj = git_show(root, base_commit, "pyproject.toml")
    head_pyproj = read_working("pyproject.toml")
    loosenings.extend(check_ruff_config(base_pyproj, head_pyproj))
    loosenings.extend(check_pyright_config(base_pyproj, head_pyproj))
    loosenings.extend(check_shadow_lint_configs(root, base_commit))
    loosenings.extend(
        check_pyright_baseline(
            git_show(root, base_commit, ".basedpyright/baseline.json"),
            read_working(".basedpyright/baseline.json"),
        )
    )

    # 4. Seeded fault floor cannot decrease
    if cfg.get("fault_file") and (cfg.get("fault_dict") or cfg.get("fault_pattern")):
        ff = cfg["fault_file"]
        loosenings.extend(
            check_fault_floor(
                ff,
                cfg.get("fault_pattern"),
                git_show(root, base_commit, ff),
                read_working(ff),
                fault_dict=cfg.get("fault_dict"),
            )
        )

    # 5. TLA+ reviewed SHA-256 hashes may not newly drift or drift on modified reviewed files
    tla_hard, tla_loose = check_tla_reviewed_hashes(root, base_commit, list(cfg.get("tla_checks") or []))
    hard_errors.extend(tla_hard)
    loosenings.extend(tla_loose)

    # 6. Repo boundary imports (execution engine stays decoupled from openrsi_space/yukon)
    hard_errors.extend(check_forbidden_imports(root, list(cfg.get("forbidden_imports") or [])))

    return hard_errors, loosenings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base_ref", help="Git ref to compare against (e.g. origin/main)")
    parser.add_argument("--repo", default=".", help="Repository root (default: .)")
    parser.add_argument("--allow-loosening", action="store_true", help="Report loosenings as warnings and exit 0")
    args = parser.parse_args(argv)
    root = Path(args.repo).resolve()
    if resolve_commit(root, args.base_ref) is None:
        print(f"ERROR: base ref '{args.base_ref}' could not be resolved to a commit", file=sys.stderr)
        return 2
    hard_errors, loosenings = evaluate_split(root, args.base_ref)
    if not hard_errors and not loosenings:
        print(f"ratchets/constraints.py: OK against {args.base_ref}")
        return 0
    if loosenings:
        header = "WARN (allowed via --allow-loosening):" if args.allow_loosening else "FAIL: constraint loosenings detected:"
        print(header, file=sys.stderr)
        for item in loosenings:
            print(f"  - {item}", file=sys.stderr)
    if hard_errors:
        print("FAIL: non-overridable constraint errors:", file=sys.stderr)
        for item in hard_errors:
            print(f"  - {item}", file=sys.stderr)
        return 1
    return 0 if args.allow_loosening else 1


if __name__ == "__main__":
    raise SystemExit(main())

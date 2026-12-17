#!/usr/bin/env python3
# Adapted for OpenRSI / Dungeness from Layr-Labs/yukon .agents/skills/create-pr/scripts/pr_intel.py
"""Zero-config PR architecture diff, scope inventory, and review-tier classifier CLI."""
from __future__ import annotations

import argparse
from collections import defaultdict
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import subprocess
import sys
from typing import Any

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from pr_intel_git import (
    AREA_ORDER,
    AREA_PRECEDENCE,
    ChangedFile,
    DEFAULT_REPOS_CONFIG_PATH,
    META_MARKER_PREFIX,
    META_MARKER_SUFFIX,
    PrIntelError,
    SCHEMA_VERSION,
    build_blob_url,
    check_stale_base,
    classify_area,
    collect_changed_files,
    detect_default_base,
    github_repo_slug,
    is_generated_path,
    is_test_path,
    is_ui_surface_path,
    load_repo_config,
    match_any,
    resolve_github_pr,
    run_git,
)
from pr_intel_arch import (
    diff_architecture,
    extract_file_arch,
    extract_sql_ops,
)
from pr_intel_classify import (
    classify_magnitude_and_tier,
    detect_related_docs,
    extract_tests_inventory,
    inspect_repo_observatory,
)
from pr_intel_body import (
    _strip_hidden_markdown,
    build_arch_delta_markdown,
    build_area_table_markdown,
    build_blast_radius_markdown,
    build_tests_markdown,
    build_tldr_tier_markdown,
    extract_markdown_section,
    summarize_pr_tier_overrides,
    verify_pr_body,
)

# ── Orchestration & CLI ──────────────────────────────────────────────────────


def analyze_pr(
    repo: Path,
    base_ref: str | None = None,
    head_ref: str = "HEAD",
    single_commit: str | None = None,
    pr_number: str | None = None,
    allow_stale_base: bool = False,
    escalate_to: int | None = None,
    escalate_reason: str | None = None,
    repos_config_path: Path | None = None,
) -> dict[str, Any]:
    repo = Path(
        run_git(repo, "rev-parse", "--show-toplevel").stdout.strip()
    )

    if pr_number:
        pr_info = resolve_github_pr(repo, pr_number)
        resolved_base_label = base_ref or pr_info["base_ref"]
        head_commit = run_git(repo, "rev-parse", f"{pr_info['head_oid']}^{{commit}}").stdout.strip()
        base_target = base_ref or pr_info["base_oid"]
        base_commit = run_git(repo, "merge-base", base_target, head_commit).stdout.strip()
        branch = pr_info["head_ref"]
    elif single_commit:
        head_commit = run_git(repo, "rev-parse", f"{single_commit}^{{commit}}").stdout.strip()
        base_commit = run_git(repo, "rev-parse", f"{head_commit}^1").stdout.strip()
        resolved_base_label = f"{single_commit}^1"
        branch = single_commit
    else:
        resolved_base_label = base_ref or detect_default_base(repo)
        is_sha_base = bool(re.fullmatch(r"[0-9a-fA-F]{7,40}", resolved_base_label))
        if not allow_stale_base and not is_sha_base:
            check_stale_base(repo, resolved_base_label)
        head_commit = run_git(repo, "rev-parse", f"{head_ref}^{{commit}}").stdout.strip()
        base_commit = run_git(repo, "merge-base", resolved_base_label, head_commit).stdout.strip()
        abbrev = run_git(repo, "rev-parse", "--abbrev-ref", head_ref, check=False).stdout.strip()
        branch = head_commit[:12] if (head_ref != "HEAD" and abbrev in ("", "HEAD")) else (abbrev or head_commit[:12])

    commits_out = run_git(repo, "log", "--no-merges", "--format=%s", f"{base_commit}..{head_commit}").stdout.splitlines()
    inspect_local_worktree = head_ref == "HEAD" and not single_commit and not pr_number
    dirty_out = run_git(repo, "status", "--porcelain", check=False).stdout.splitlines() if inspect_local_worktree else []

    slug = github_repo_slug(repo)
    repo_config = load_repo_config(slug, repos_config_path, repo=repo)
    files = collect_changed_files(repo, base_commit, head_commit, repo_config)
    arch = diff_architecture(repo, base_commit, head_commit, files, repo_config)
    obs = inspect_repo_observatory(repo, base_commit, head_commit, files, repo_config)
    tests_inv = extract_tests_inventory(repo, base_commit, head_commit, files, repo_config)
    related_docs = detect_related_docs(repo, head_commit, files)
    tier_info = classify_magnitude_and_tier(
        files=files,
        arch=arch,
        tests_inv=tests_inv,
        obs=obs,
        commit_subjects=commits_out,
        escalate_to=escalate_to,
        escalate_reason=escalate_reason,
        repo_config=repo_config,
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "repository": str(repo),
        "repo_slug": slug,
        "repo_config_matched": slug if repo_config else None,
        "env_reads_critical": bool((repo_config or {}).get("importance", {}).get("env_reads_critical", False)),
        "ui_surface_files": [cf.path for cf in files if is_ui_surface_path(cf.path, repo_config)],
        "branch": branch,
        "base_ref": resolved_base_label,
        "base_commit": base_commit,
        "head_commit": head_commit,
        "commit_count": len(commits_out),
        "commit_subjects": commits_out,
        "dirty_worktree_entries": len(dirty_out),
        "files": [
            {
                "path": cf.path,
                "old_path": cf.old_path,
                "status": cf.status,
                "added": cf.added,
                "deleted": cf.deleted,
                "is_binary": cf.is_binary,
                "is_generated": cf.is_generated,
                "area": cf.area,
                "ranges": cf.format_ranges(),
                "blob_url": build_blob_url(
                    slug,
                    base_commit if cf.status == "D" else head_commit,
                    cf.old_path or cf.path if cf.status == "D" else cf.path,
                    None if cf.status == "D" or not cf.line_ranges else cf.line_ranges[0],
                ),
            }
            for cf in files
        ],
        "architecture_delta": arch,
        "observatory": obs,
        "tests_inventory": tests_inv,
        "related_docs": related_docs,
        "tier": tier_info,
        "markdown": {
            "area_table": build_area_table_markdown(files, arch),
            "tldr_tier": build_tldr_tier_markdown(tier_info),
            "arch_delta": build_arch_delta_markdown(arch, obs),
            "blast_radius": build_blast_radius_markdown(tier_info, obs, head_commit, resolved_base_label, base_commit),
            "tests": build_tests_markdown(tests_inv),
        },
    }


def format_full_markdown_report(report: dict[str, Any]) -> str:
    out: list[str] = [
        f"# PR Intelligence Report (`{report['base_ref']}...{report['branch']}`)",
        "",
        f"- **Base merge-base:** `{report['base_commit'][:10]}` · **Head:** `{report['head_commit'][:10]}` · **Commits:** `{report['commit_count']}`",
    ]
    if report["dirty_worktree_entries"]:
        out.append(f"- ⚠️ **Uncommitted worktree changes:** `{report['dirty_worktree_entries']}` file(s) not in `HEAD`")
    if report["tier"]["bundled_suspect"]:
        out.append(f"- ⚠️ **Bundled scope detected:** {'; '.join(report['tier']['bundled_reasons'])} (use `## N · <change>` blocks)")
    out.extend([
        "",
        "## 1. Scope Table & Tier Callout (paste into `## TL;DR`)",
        "",
        report["markdown"]["area_table"],
        "",
        report["markdown"]["tldr_tier"],
        "",
        "## 2. Architecture & Backend Delta (paste/adapt into `## Architecture & backend delta`)",
        "",
        report["markdown"]["arch_delta"],
        "",
        "## 3. Blast Radius & Review Tier (paste into `## Blast radius & review tier`)",
        "",
        report["markdown"]["blast_radius"],
        "",
        "## 4. Test Inventory (paste/complete into `## Tests`)",
        "",
        report["markdown"]["tests"],
        "",
        "## 5. Verified File & Line Citations (for `## Files touched`)",
        "",
    ])
    if not report["files"]:
        out.append("_No files changed between base and head._")
    else:
        by_area: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for f in report["files"]:
            by_area[f["area"]].append(f)
        for area in AREA_ORDER:
            items = by_area.get(area)
            if not items:
                continue
            out.append(f"**{area}**")
            for f in items:
                gen_tag = " _(generated)_" if f["is_generated"] else ""
                rng = f" (`{f['ranges']}`)" if f["ranges"] else ""
                blob_url = f.get("blob_url") or ""
                link = f"[{f['path']}]({blob_url})" if blob_url.startswith("https://") else f"`{f['path']}`"
                out.append(f"- {link}{rng} (`+{f['added']} / -{f['deleted']}`){gen_tag}")
            out.append("")

    if report["related_docs"]:
        out.append("## 6. Mandatory Related Docs Links")
        out.append("")
        for doc in report["related_docs"]:
            out.append(f"- **[{doc['category']}]** [{doc['path']}]({doc['url']})")
        out.append("")

    return "\n".join(out)


def summarize_evidence_file(path: Path, head_commit: str) -> dict[str, Any]:
    """Read a pstack `.verify/evidence.json` file and check whether it matches `head_commit`."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"path": str(path), "error": str(exc), "matches_head": False}
    if not isinstance(data, dict):
        return {"path": str(path), "error": "evidence JSON is not an object", "matches_head": False}
    commit = str(data.get("commit") or data.get("git_head") or data.get("head") or "")
    dirty = bool(data.get("dirty") or data.get("worktree_dirty"))
    mode = str(data.get("mode") or ("prove" if data.get("faults") else "verify"))
    faults = data.get("faults") or data.get("seeded_faults")
    fault_count = len(faults) if isinstance(faults, (list, dict)) else 0
    matches_head = bool(commit) and (head_commit.startswith(commit) or commit.startswith(head_commit))
    return {
        "path": str(path),
        "commit": commit[:12],
        "matches_head": matches_head,
        "dirty": dirty,
        "mode": mode,
        "status": str(data.get("status") or data.get("outcome") or "recorded"),
        "fault_count": fault_count,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=".", help="Path inside the target git repository (default: .)")
    parser.add_argument("--base", default=None, help="Base branch or commit ref (default: auto-detect origin/master or origin/main)")
    parser.add_argument("--head", default="HEAD", help="Head commit/branch ref (default: HEAD)")
    parser.add_argument("--pr", default=None, help="Inspect an existing GitHub PR by number/URL using its exact base and head SHAs")
    parser.add_argument("--commit", default=None, help="Inspect a single commit/merge (<commit>^1..<commit>)")
    parser.add_argument("--allow-stale-base", action="store_true", help="Do not fail if a local base ref is behind origin/<base>")
    parser.add_argument("--escalate-to", type=int, choices=(1, 2, 3), default=None, help="Escalate Review Tier above the script floor (upward-only)")
    parser.add_argument("--escalate-reason", default=None, help="Reason for upward tier escalation")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown", help="Output format")
    parser.add_argument("--verify-body", default=None, help="Verify a composed PR body markdown file against hard gates")
    parser.add_argument("--repos-config", default=None, help="Optional JSON file overriding per-repo rules (default: references/openrsi/repos.json)")
    parser.add_argument("--evidence", default=None, help="Optional `.verify/evidence.json` file to verify against HEAD and include in report")
    parser.add_argument("--audit-overrides", default=None, help="Summarize reviewer `tier-override:` disagreements from a `gh pr list --json number,body,comments,reviews` file")
    args = parser.parse_args(argv)

    try:
        if args.audit_overrides:
            prs_data = json.loads(Path(args.audit_overrides).read_text(encoding="utf-8"))
            summary = summarize_pr_tier_overrides(prs_data if isinstance(prs_data, list) else [prs_data])
            print(json.dumps(summary, indent=2, sort_keys=True))
            return 0

        report = analyze_pr(
            repo=Path(args.repo),
            base_ref=args.base,
            head_ref=args.head,
            single_commit=args.commit,
            pr_number=args.pr,
            allow_stale_base=args.allow_stale_base,
            escalate_to=args.escalate_to,
            escalate_reason=args.escalate_reason,
            repos_config_path=Path(args.repos_config) if args.repos_config else None,
        )
        if args.evidence:
            ev = summarize_evidence_file(Path(args.evidence), report["head_commit"])
            report["evidence"] = ev
            if "error" not in ev:
                match_note = "matches HEAD" if ev["matches_head"] else f"STALE (evidence {ev['commit'] or 'unknown'} != HEAD {report['head_commit'][:12]})"
                dirty_note = ", dirty tree" if ev["dirty"] else ""
                fault_note = f", {ev['fault_count']} faults" if ev["fault_count"] else ""
                line = f"\n- Verification evidence (`{ev['path']}`): `{ev['mode']}` `{ev['status']}` ({match_note}{dirty_note}{fault_note})"
                report["markdown"]["tests"] = report["markdown"]["tests"] + line
        if args.verify_body:
            problems = verify_pr_body(Path(args.verify_body), report)
            if problems:
                print("pr_intel --verify-body: REFUSE TO OPEN", file=sys.stderr)
                for p in problems:
                    print(f"  - {p}", file=sys.stderr)
                return 1
            print(
                f"pr_intel --verify-body: OK (Tier {report['tier']['final_tier']}, "
                f"Magnitude {report['tier']['magnitude']}, Importance {report['tier']['importance']})"
            )
            return 0

        if args.format == "json":
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            print(format_full_markdown_report(report))
        return 0
    except PrIntelError as exc:
        print(f"pr_intel error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

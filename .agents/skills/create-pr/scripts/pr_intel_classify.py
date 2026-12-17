"""Observatory/CODEOWNERS enrichment, test inventory, and review-tier classifier for pr_intel."""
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
from pr_intel_git import (
    CRITICAL_AUTH_PATTERNS,
    CRITICAL_GOVERNANCE_OR_DEPLOY_PATTERNS,
    CRITICAL_SCORING_OR_REWARDS_PATTERNS,
    ChangedFile,
    DOC_LINK_PATTERNS,
    HIGH_AGENT_OR_MONITORING_PATTERNS,
    PrIntelError,
    SHARED_CROSS_SURFACE_PATTERNS,
    build_blob_url,
    git_show_text,
    github_repo_slug,
    is_dev_only_config,
    is_generated_path,
    is_test_path,
    match_any,
)

# ── Optional `architecture/` Observatory & CODEOWNERS Enrichment ─────────────


def inspect_repo_observatory(
    repo: Path,
    base_commit: str,
    head_commit: str,
    files: list[ChangedFile],
    repo_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Enrich PR intel when `architecture/config.json` or `CODEOWNERS` exists."""
    info: dict[str, Any] = {
        "has_architecture_compiler": False,
        "touched_components": [],
        "touched_layers": [],
        "deployables": [],
        "stale_semantic_warnings": [],
        "codeowners": {"area_owners": [], "backup_owners": [], "by_pattern": []},
    }
    changed_paths = [cf.path for cf in files]
    changed_set = set(changed_paths)

    # 1. Deployables inference (generic + config-enriched)
    deployables: set[str] = set()
    mapped_app_roots: set[str] = set()
    config_text = git_show_text(repo, head_commit, "architecture/config.json")
    if config_text:
        info["has_architecture_compiler"] = bool(git_show_text(repo, head_commit, "architecture/compiler/build.py"))
        try:
            cfg = json.loads(config_text)
            comp_matched: list[str] = []
            layers_matched: set[str] = set()
            for cf in files:
                for comp in cfg.get("components", []):
                    pats = tuple(comp.get("patterns") or [])
                    if match_any(cf.path, pats):
                        label = f"{comp.get('id')} ({comp.get('label')})"
                        if label not in comp_matched:
                            comp_matched.append(label)
                        if comp.get("layer"):
                            layers_matched.add(str(comp["layer"]))
                        break
            info["touched_components"] = comp_matched
            info["touched_layers"] = sorted(layers_matched)

            vercel_projects = (cfg.get("infra") or {}).get("vercel_projects") or []
            for vp in vercel_projects:
                root_dir = str(
                    vp.get("source")
                    or vp.get("root")
                    or vp.get("root_directory")
                    or vp.get("source_path")
                    or ""
                ).strip("/")
                proj_name = vp.get("project") or vp.get("id")
                domain = vp.get("domain") or ""
                if root_dir and root_dir != ".":
                    if any(p.startswith(root_dir + "/") or p == root_dir for p in changed_paths):
                        deployables.add(f"Vercel: {proj_name}" + (f" ({domain})" if domain else ""))
                        mapped_app_roots.add(root_dir)
                elif root_dir == "." and any(p.startswith("apps/rewards-admin-ui/") for p in changed_paths):
                    deployables.add(f"Vercel: {proj_name}" + (f" ({domain})" if domain else ""))
                    mapped_app_roots.add("apps/rewards-admin-ui")
        except json.JSONDecodeError:
            pass

        # Check semantic citation staleness if source files changed without semantic JSON refresh
        stale_seen: list[str] = []
        for sem_path in ("architecture/semantic/constructs.json", "architecture/semantic/flows.json"):
            if sem_path not in changed_set:
                sem_raw = git_show_text(repo, head_commit, sem_path)
                if sem_raw:
                    for warn in check_semantic_citations(repo, base_commit, head_commit, sem_raw, changed_set):
                        if warn not in stale_seen:
                            stale_seen.append(warn)
        info["stale_semantic_warnings"].extend(stale_seen[:8])

    # Generic or repo-configured deployables detection
    configured_deployables = (repo_config or {}).get("deployables")
    if isinstance(configured_deployables, list):
        for p in changed_paths:
            norm = p.lstrip("/")
            if is_test_path(norm, repo_config) or is_generated_path(norm, repo_config) or norm.endswith(".md"):
                continue
            for entry in configured_deployables:
                if not isinstance(entry, dict):
                    continue
                d_name = str(entry.get("name") or "").strip()
                d_pats = tuple(entry.get("patterns") or ())
                if d_name and d_pats and match_any(norm, d_pats):
                    deployables.add(d_name)
    else:
        for p in changed_paths:
            norm = p.lstrip("/")
            if norm.startswith(("src/", "drizzle/")) or norm in ("Dockerfile", "fly.prod.toml", "fly.dev.toml"):
                if norm.startswith("src/rewards/") or norm == "src/cli/rewardsd.ts":
                    deployables.add("Backend daemon: rewardsd")
                elif norm == "src/cli/tokensd.ts":
                    deployables.add("Backend daemon: tokensd")
                elif norm.startswith("src/provisioner/") or norm in ("src/cli/provisionerd.ts", "fly.provisioner.prod.toml", "fly.provisioner.dev.toml"):
                    deployables.add("Backend daemon: provisionerd")
                elif norm.startswith("src/dashboard/") or norm in ("src/cli/dashboardd.ts", "Dockerfile.dashboard", "fly.dashboard.prod.toml"):
                    deployables.add("Backend daemon: dashboardd")
                else:
                    deployables.add("Backend service / API")
            m_app = re.match(r"^apps/([^/]+)/", norm)
            if m_app and m_app.group(1) != "cli":
                app_root = f"apps/{m_app.group(1)}"
                if app_root not in mapped_app_roots and not any(m_app.group(1) in d for d in deployables):
                    deployables.add(f"App: {app_root}")
            if norm.startswith(("apps/cli/", "src/cli/")):
                deployables.add("CLI bundle")
            if norm.startswith("observatory/") and "observatory" not in mapped_app_roots and not any("observatory" in d for d in deployables):
                deployables.add("App: observatory")
    info["deployables"] = sorted(deployables)

    # 2. CODEOWNERS resolution
    co_text = git_show_text(repo, head_commit, ".github/CODEOWNERS") or git_show_text(repo, head_commit, "CODEOWNERS")
    if co_text:
        info["codeowners"] = evaluate_codeowners(co_text, changed_paths)

    return info


def check_semantic_citations(
    repo: Path,
    base_commit: str,
    head_commit: str,
    semantic_raw: str,
    changed_set: set[str],
) -> list[str]:
    warnings: list[str] = []
    try:
        doc = json.loads(semantic_raw)
    except json.JSONDecodeError:
        return warnings
    if not isinstance(doc, dict):
        return warnings

    entries: list[Any] = []
    if isinstance(doc.get("records"), list):
        entries.extend(doc["records"])
    if isinstance(doc.get("flows"), list):
        entries.extend(doc["flows"])

    base_cache: dict[str, str] = {}
    head_cache: dict[str, str] = {}
    for rec in entries:
        if not isinstance(rec, dict):
            continue
        rec_id = rec.get("key") or rec.get("id") or "?"
        cites: list[Any] = []
        if isinstance(rec.get("evidence"), list):
            cites.extend(rec["evidence"])
        elif isinstance(rec.get("citations"), list):
            cites.extend(rec["citations"])
        if isinstance(rec.get("steps"), list):
            for step in rec["steps"]:
                if isinstance(step, dict) and isinstance(step.get("cites"), list):
                    cites.extend(step["cites"])

        for cite in cites:
            if not isinstance(cite, dict):
                continue
            cpath = cite.get("path")
            ctext = cite.get("text")
            if not cpath or not ctext or cpath not in changed_set:
                continue
            needle = ctext.strip()
            if not needle:
                continue
            if cpath not in base_cache:
                base_cache[cpath] = git_show_text(repo, base_commit, cpath) or ""
            if cpath not in head_cache:
                head_cache[cpath] = git_show_text(repo, head_commit, cpath) or ""
            # Only flag citations that existed on base_commit and were edited/removed in head_commit
            # (matching ratchets/constraints.py's tolerated pre-existing stale baseline).
            if needle in base_cache[cpath] and needle not in head_cache[cpath]:
                warnings.append(f"`{rec_id}` cites edited/removed text in `{cpath}`")
                break
    return warnings


def evaluate_codeowners(co_text: str, paths: list[str]) -> dict[str, Any]:
    rules: list[tuple[str, list[str]]] = []
    owner_rule_counts: dict[str, int] = defaultdict(int)
    star_owners: set[str] = set()
    for raw in co_text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        pat, owners = parts[0], [o for o in parts[1:] if o.startswith("@")]
        rules.append((pat, owners))
        if pat == "*":
            star_owners.update(owners)
        for o in owners:
            owner_rule_counts[o] += 1

    backup_owners = {
        o for o in star_owners if len(rules) >= 5 and owner_rule_counts[o] >= int(len(rules) * 0.85)
    }

    matched_by_pattern: dict[str, list[str]] = {}
    all_matched_owners: set[str] = set()
    for p in paths:
        norm = "/" + p.lstrip("/")
        last_pat = None
        last_owners: list[str] = []
        for pat, owners in rules:
            if codeowners_match(norm, pat):
                last_pat = pat
                last_owners = owners
        if last_pat is not None:
            matched_by_pattern[last_pat] = last_owners
            all_matched_owners.update(last_owners)

    area_owners = sorted(all_matched_owners - backup_owners)
    return {
        "area_owners": area_owners,
        "backup_owners": sorted(all_matched_owners & backup_owners),
        "by_pattern": [{"pattern": k, "owners": v} for k, v in sorted(matched_by_pattern.items())],
    }


def codeowners_match(norm_slash_path: str, pattern: str) -> bool:
    if pattern == "*":
        return True
    if pattern.endswith("/"):
        prefix = pattern if pattern.startswith("/") else "/" + pattern
        return norm_slash_path.startswith(prefix) or ("/" + pattern.lstrip("/")) in norm_slash_path
    if pattern.startswith("/"):
        return fnmatch.fnmatch(norm_slash_path, pattern) or norm_slash_path.startswith(pattern + "/")
    return fnmatch.fnmatch(posixpath.basename(norm_slash_path), pattern) or fnmatch.fnmatch(norm_slash_path.lstrip("/"), pattern)


# ── Test Inventory Detection ─────────────────────────────────────────────────


TEST_CASE_PATTERNS = (
    re.compile(r"^\s*(?:it|test|[A-Za-z0-9_]+Test)(?:\.(?:serial|concurrent))?\(\s*[\"'\`]([^\"'\`\n]{1,140})[\"'\`]", re.M),
    re.compile(r"^\s*(?:async\s+)?def\s+(test_[A-Za-z0-9_]+)\s*\(", re.M),
    re.compile(r"^\s*func\s+(Test[A-Za-z0-9_]+)\s*\(", re.M),
)

SKIP_LINE_RE = re.compile(
    r"\b(?:test|it|describe)\.(?:skip|skipIf|fixme|todo)\s*\(|"
    r"@pytest\.mark\.(?:skip|skipif|xfail)|"
    r"@unittest\.skip|\bt\.Skip\(|\#\[ignore\b"
)


def extract_tests_inventory(
    repo: Path,
    base_commit: str,
    head_commit: str,
    files: list[ChangedFile],
    repo_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    added: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    newly_skipped: list[dict[str, Any]] = []
    extra_case_patterns = tuple(
        re.compile(raw, re.M)
        for raw in ((repo_config or {}).get("test_case_patterns") or ())
        if isinstance(raw, str)
    )

    for cf in files:
        if not is_test_path(cf.path, repo_config) or cf.is_binary or cf.is_generated:
            continue
        base_path = cf.old_path or cf.path
        b_text = "" if cf.status == "A" else (git_show_text(repo, base_commit, base_path) or "")
        h_text = "" if cf.status == "D" else (git_show_text(repo, head_commit, cf.path) or "")

        b_names = extract_test_names(b_text, extra_case_patterns)
        h_names = extract_test_names(h_text, extra_case_patterns)

        new_names = [n for n in h_names if n not in b_names]
        gone_names = [n for n in b_names if n not in h_names]

        if new_names or (cf.status == "A" and not h_names):
            added.append({
                "file": cf.path,
                "count": len(new_names) if new_names else 1,
                "names": new_names[:6],
                "new_file": cf.status == "A",
            })
        if gone_names or (cf.status == "D" and not b_names):
            removed.append({
                "file": cf.path,
                "count": len(gone_names) if gone_names else 1,
                "names": gone_names[:6],
                "deleted_file": cf.status == "D",
            })

        # Newly skipped lines
        b_skips = {line.strip() for line in b_text.splitlines() if SKIP_LINE_RE.search(line)}
        for idx, line in enumerate(h_text.splitlines(), 1):
            if SKIP_LINE_RE.search(line) and line.strip() not in b_skips:
                newly_skipped.append({
                    "file": cf.path,
                    "line": idx,
                    "snippet": line.strip()[:120],
                })

    total_added = sum(item["count"] for item in added)
    total_removed = sum(item["count"] for item in removed)
    return {
        "added": added,
        "removed": removed,
        "newly_skipped": newly_skipped,
        "added_count": total_added,
        "removed_count": total_removed,
        "newly_skipped_count": len(newly_skipped),
    }


def extract_test_names(
    text: str,
    extra_patterns: tuple[re.Pattern[str], ...] = (),
) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for pat in TEST_CASE_PATTERNS + extra_patterns:
        for m in pat.finditer(text):
            name = m.group(1).strip()
            if name not in seen:
                seen.add(name)
                found.append(name)
    return found


# ── Related Docs Detection ───────────────────────────────────────────────────


def detect_related_docs(repo: Path, head_commit: str, files: list[ChangedFile]) -> list[dict[str, str]]:
    slug = github_repo_slug(repo)
    docs: list[dict[str, str]] = []
    for cf in files:
        if cf.status == "D":
            continue
        norm = cf.path.lstrip("/")
        if not match_any(norm, DOC_LINK_PATTERNS):
            continue
        category = "Spec"
        if norm.endswith(".audit.md") or "/audits/" in norm or "audit" in posixpath.basename(norm).lower():
            category = "Audit"
        elif "/plans/" in norm or "/exec-plans/" in norm or "plan" in posixpath.basename(norm).lower():
            category = "Plan"
        elif norm.startswith("architecture/") or "architecture" in norm:
            category = "Architecture"
        else:
            category = "Doc"
        url = build_blob_url(slug, head_commit, norm)
        docs.append({"path": norm, "category": category, "url": url, "status": cf.status})
    return docs


# ── 2-Axis Magnitude x Importance -> Review Tier Classifier ──────────────────


def classify_magnitude_and_tier(
    files: list[ChangedFile],
    arch: dict[str, Any],
    tests_inv: dict[str, Any],
    obs: dict[str, Any],
    commit_subjects: list[str],
    escalate_to: int | None = None,
    escalate_reason: str | None = None,
    repo_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    hand_files = [f for f in files if not f.is_generated]
    gen_files = [f for f in files if f.is_generated]

    prod_files = [f for f in hand_files if f.area not in ("Tests / Fixtures", "Docs / Skills")]
    hand_added = sum(f.added for f in hand_files)
    hand_deleted = sum(f.deleted for f in hand_files)
    total_hand_churn = hand_added + hand_deleted

    prod_added = sum(f.added for f in prod_files)
    prod_deleted = sum(f.deleted for f in prod_files)
    prod_churn = prod_added + prod_deleted

    gen_added = sum(f.added for f in gen_files)
    gen_deleted = sum(f.deleted for f in gen_files)

    # 1. Magnitude (XS, S, M, L, XL) on non-generated diff
    if len(prod_files) == 0:
        if total_hand_churn <= 50 and len(hand_files) <= 2:
            magnitude = "XS"
        elif total_hand_churn <= 200 and len(hand_files) <= 6:
            magnitude = "S"
        elif total_hand_churn <= 500 and len(hand_files) <= 15:
            magnitude = "M"
        elif total_hand_churn <= 1200 and len(hand_files) <= 30:
            magnitude = "L"
        else:
            magnitude = "XL"
    else:
        if prod_churn <= 40 and len(prod_files) <= 2 and total_hand_churn <= 250:
            magnitude = "XS"
        elif prod_churn <= 150 and len(prod_files) <= 5 and total_hand_churn <= 500:
            magnitude = "S"
        elif prod_churn <= 400 and len(prod_files) <= 12 and total_hand_churn <= 1200:
            magnitude = "M"
        elif prod_churn <= 1000 and len(prod_files) <= 25 and total_hand_churn <= 3000:
            magnitude = "L"
        else:
            magnitude = "XL"

    # 2. Bundled-concern heuristic
    distinct_prod_areas = {f.area for f in prod_files}
    bundled_reasons: list[str] = []
    if len(distinct_prod_areas) >= 4:
        bundled_reasons.append(f"spans {len(distinct_prod_areas)} distinct non-test areas ({', '.join(sorted(distinct_prod_areas))})")
    commit_prefixes = {
        m.group(1).lower()
        for subj in commit_subjects
        for m in [re.match(r"^(feat|fix|refactor|chore|perf)\b", subj.strip(), re.I)]
        if m
    }
    if "feat" in commit_prefixes and "refactor" in commit_prefixes and len(prod_files) > 8:
        bundled_reasons.append("mixes `feat` and `refactor` commits across >8 production files")

    # 3. Structural Importance (Low, Medium, High, Critical)
    critical_reasons: list[str] = []
    high_reasons: list[str] = []
    medium_reasons: list[str] = []

    changed_paths = list(dict.fromkeys(p for f in files for p in (f.path, f.old_path) if p))

    # Critical checks
    sql_migration_files = [p for p in changed_paths if (p.startswith(("drizzle/", "migrations/", "alembic/")) and p.endswith(".sql"))]
    if sql_migration_files:
        critical_reasons.append(f"SQL migration file(s) touched: {', '.join(sql_migration_files[:3])}")
    destructive_sql = [op for op in arch["sql_ops_added"] if op["destructive_or_locking"]]
    if destructive_sql:
        summary = ", ".join(f"{op['op']} {op['target']}" for op in destructive_sql[:3])
        critical_reasons.append(f"destructive or lock-taking SQL DDL/DML ({summary})")
    if arch["tables_removed"]:
        critical_reasons.append(f"schema table(s) removed: {', '.join(t['name'] for t in arch['tables_removed'])}")
    dropped_or_altered_cols = [c for c in arch["columns_changed"] if c["removed"] or c["altered"]]
    if dropped_or_altered_cols:
        critical_reasons.append(f"schema column(s) dropped/altered on {', '.join(c['table'] for c in dropped_or_altered_cols[:3])}")

    imp_cfg = (repo_config or {}).get("importance") if isinstance((repo_config or {}).get("importance"), dict) else None
    env_reads_critical = bool(imp_cfg.get("env_reads_critical", False)) if imp_cfg else False
    dev_deploy_files: list[str] = []

    if imp_cfg is not None:
        if arch["routes_guard_changed"]:
            critical_reasons.append(f"route auth/guard middleware changed on {len(arch['routes_guard_changed'])} route(s)")
        for group in imp_cfg.get("critical") or ():
            if not isinstance(group, dict):
                continue
            label = str(group.get("label") or "critical path touched")
            pats = tuple(group.get("patterns") or ())
            if not pats:
                continue
            matched = [p for p in changed_paths if not is_test_path(p, repo_config) and match_any(p, pats)]
            dev_hits = [p for p in matched if is_dev_only_config(p)]
            prod_hits = [p for p in matched if not is_dev_only_config(p)]
            dev_deploy_files.extend(dev_hits)
            if prod_hits:
                critical_reasons.append(f"{label} ({', '.join(prod_hits[:3])})")
    else:
        auth_files = [p for p in changed_paths if not is_test_path(p, repo_config) and match_any(p, CRITICAL_AUTH_PATTERNS)]
        if auth_files or arch["routes_guard_changed"]:
            if arch["routes_guard_changed"]:
                critical_reasons.append(f"route auth/guard middleware changed on {len(arch['routes_guard_changed'])} route(s)")
            if auth_files:
                critical_reasons.append(f"auth/access/session boundary touched ({', '.join(auth_files[:3])})")

        scoring_files = [p for p in changed_paths if not is_test_path(p, repo_config) and match_any(p, CRITICAL_SCORING_OR_REWARDS_PATTERNS)]
        if scoring_files:
            critical_reasons.append(f"scoring, rewards, credits, or settlement path touched ({', '.join(scoring_files[:3])})")

        gov_deploy_files = [
            p for p in changed_paths if not is_test_path(p, repo_config) and match_any(p, CRITICAL_GOVERNANCE_OR_DEPLOY_PATTERNS)
        ]
        # A dev-only deploy config (fly.dev.toml, fly.provisioner.dev.toml) cannot break production: High, not Critical.
        dev_deploy_files = [p for p in gov_deploy_files if is_dev_only_config(p)]
        gov_deploy_files = [p for p in gov_deploy_files if not is_dev_only_config(p)]
        if gov_deploy_files:
            critical_reasons.append(f"deploy, CI, ratchet, or repo governance config touched ({', '.join(gov_deploy_files[:3])})")

    prod_env_config_changes = [c for c in arch["env_config_changes"] if not is_dev_only_config(c["key"].rsplit(":", 1)[0])]
    dev_env_config_changes = [c for c in arch["env_config_changes"] if is_dev_only_config(c["key"].rsplit(":", 1)[0])]
    critical_env_reads = arch["env_added"] if env_reads_critical else []
    if arch["env_required_added"] or arch["flagged_env_added"] or prod_env_config_changes or critical_env_reads:
        parts: list[str] = []
        if arch["flagged_env_added"]:
            parts.append(f"secrets/keys: {', '.join(arch['flagged_env_added'][:4])}")
        if arch["env_required_added"]:
            parts.append(f"required env: {', '.join(arch['env_required_added'][:4])}")
        if critical_env_reads:
            non_req = [v for v in critical_env_reads if v not in arch["env_required_added"]]
            if non_req:
                parts.append(f"env reads: {', '.join(non_req[:4])}")
        if prod_env_config_changes:
            parts.append(f"env config: {', '.join(c['key'] for c in prod_env_config_changes[:3])}")
        critical_reasons.append(f"runtime environment or secret configuration changed ({'; '.join(parts)})")

    if arch["ticks_added"] or arch["unguarded_status_writes"]:
        if arch["ticks_added"]:
            api_note = " (includes HTTP API process!)" if any(t["in_api_process"] for t in arch["ticks_added"]) else ""
            critical_reasons.append(f"new periodic worker/tick/poll loop added{api_note}")
        if arch["unguarded_status_writes"]:
            critical_reasons.append(f"{len(arch['unguarded_status_writes'])} unguarded lifecycle status write(s) added")

    # High checks
    if dev_deploy_files or dev_env_config_changes:
        dev_items = dev_deploy_files or [c["key"] for c in dev_env_config_changes]
        high_reasons.append(f"dev-only deploy or env config changed ({', '.join(dev_items[:3])})")
    if imp_cfg is not None:
        for group in imp_cfg.get("high") or ():
            if not isinstance(group, dict):
                continue
            label = str(group.get("label") or "high-importance path touched")
            pats = tuple(group.get("patterns") or ())
            if not pats:
                continue
            matched = [p for p in changed_paths if not is_test_path(p, repo_config) and match_any(p, pats)]
            if matched:
                high_reasons.append(f"{label} ({', '.join(matched[:3])})")
    else:
        agent_or_monitoring_files = [p for p in changed_paths if match_any(p, HIGH_AGENT_OR_MONITORING_PATTERNS)]
        if agent_or_monitoring_files:
            high_reasons.append(
                f"root agent instructions or monitoring config touched ({', '.join(agent_or_monitoring_files[:3])})"
            )
    if arch["routes_added"] or arch["routes_removed"]:
        high_reasons.append(
            f"HTTP/RPC route surface changed (+{len(arch['routes_added'])} / -{len(arch['routes_removed'])} routes)"
        )
    schema_or_store_files = [
        p for p in changed_paths if not is_test_path(p, repo_config) and not is_generated_path(p, repo_config) and p.startswith(("src/db/", "src/store/"))
    ]
    if arch["tables_added"] or arch["columns_changed"] or arch["enums_changed"] or arch["transitions_changed"] or schema_or_store_files:
        high_reasons.append("database schema, enum, lifecycle transition, or store persistence layer modified")

    runtime_deps = [d for d in (arch["deps_added"] + arch["deps_removed"] + arch["deps_bumped"]) if d["section"] == "dependencies"]
    if runtime_deps or arch["external_hosts_added"]:
        high_reasons.append("runtime package dependencies or outbound external host boundaries changed")

    if imp_cfg is None:
        shared_pkg_files = [p for p in changed_paths if not is_test_path(p, repo_config) and match_any(p, SHARED_CROSS_SURFACE_PATTERNS)]
        if shared_pkg_files:
            high_reasons.append(f"cross-app shared package modified ({', '.join(shared_pkg_files[:3])})")
    if len(obs["deployables"]) >= 2:
        high_reasons.append(f"touches multiple deployable surfaces ({', '.join(obs['deployables'][:4])})")
    if tests_inv["removed_count"] > 0 or tests_inv["newly_skipped_count"] > 0:
        high_reasons.append(
            f"test coverage reduced or skipped (removed: {tests_inv['removed_count']}, newly skipped: {tests_inv['newly_skipped_count']})"
        )
    if arch["env_added"] and not env_reads_critical:
        high_reasons.append(f"new runtime environment variable read(s): {', '.join(arch['env_added'][:4])}")

    # Medium checks
    skill_files = [p for p in changed_paths if not is_test_path(p, repo_config) and p.startswith((".agents/", ".claude/"))]
    if skill_files:
        medium_reasons.append(f"agent skill or workflow instructions modified ({', '.join(skill_files[:2])})")
    backend_or_cli_files = [
        f.path for f in prod_files if f.area in ("Backend / API & Workers", "CLI / SDK", "Scripts / Tooling")
    ]
    if backend_or_cli_files:
        medium_reasons.append(f"backend, CLI, or tooling code modified ({len(backend_or_cli_files)} file(s))")
    arch_files = [
        f.path
        for f in hand_files
        if f.area == "Architecture / Spec" and not f.path.startswith("architecture/semantic/")
    ]
    if arch_files:
        medium_reasons.append("architecture map declarations, compiler, or normative specs modified")
    shared_ui_shell = [
        p for p in changed_paths
        if not is_test_path(p, repo_config)
        and (
            "/shared/" in p
            or p.endswith(("/layout.tsx", "/providers.tsx", "/proxy.ts", "next.config.ts"))
            or p.startswith("observatory/")
        )
    ]
    if shared_ui_shell or arch["pages_added"] or arch["pages_removed"] or arch["resident_added"]:
        medium_reasons.append("app route tree, shared UI shell/hooks, or in-memory process state modified")

    if critical_reasons:
        importance = "Critical"
        importance_reasons = critical_reasons
    elif high_reasons:
        importance = "High"
        importance_reasons = high_reasons
    elif medium_reasons:
        importance = "Medium"
        importance_reasons = medium_reasons
    else:
        importance = "Low"
        importance_reasons = [
            "leaf UI/board copy/styling, documentation, or additive tests with zero architectural boundary changes"
        ]

    # 4. Architectural boundary delta count (must be 0 for Tier 1 auto-merge eligibility)
    arch_boundary_count = (
        len(arch["routes_added"])
        + len(arch["routes_removed"])
        + len(arch["routes_guard_changed"])
        + len(arch["tables_added"])
        + len(arch["tables_removed"])
        + len(arch["columns_changed"])
        + len(arch["enums_changed"])
        + len(arch["sql_ops_added"])
        + len(arch["transitions_changed"])
        + len(arch["unguarded_status_writes"])
        + len(arch["ticks_added"])
        + len(arch["ticks_removed"])
        + len(runtime_deps)
        + len(arch["env_added"])
        + len(arch["env_required_added"])
        + len(arch["env_config_changes"])
        + len(arch["flagged_env_added"])
        + len(arch["external_hosts_added"])
    )

    # 5. Deterministic Script Floor Tier (1, 2, or 3)
    pure_docs_or_tests = len(prod_files) == 0 and not skill_files
    if importance == "Critical":
        floor_tier = 3
    elif importance == "High":
        floor_tier = 3 if magnitude in ("L", "XL") else 2
    elif importance == "Medium":
        # Size alone sends production code to Tier 3; a large docs/skills-only change stays Tier 2.
        if magnitude == "XL" and prod_files:
            floor_tier = 3
        elif (
            magnitude == "XS"
            and not skill_files
            and not arch_files
            and arch_boundary_count == 0
            and tests_inv["added_count"] > 0
            and tests_inv["removed_count"] == 0
            and tests_inv["newly_skipped_count"] == 0
            and not bundled_reasons
        ):
            floor_tier = 1
        else:
            floor_tier = 2
    else:  # Low importance
        if (
            arch_boundary_count == 0
            and tests_inv["removed_count"] == 0
            and tests_inv["newly_skipped_count"] == 0
            and not bundled_reasons
            and (
                magnitude == "XS"
                # Production code of size S needs at least one added test to auto-merge.
                or (magnitude == "S" and (not prod_files or tests_inv["added_count"] > 0))
                or (pure_docs_or_tests and magnitude == "M")
            )
        ):
            floor_tier = 1
        else:
            floor_tier = 2

    final_tier = floor_tier
    if escalate_to is not None:
        if escalate_to < floor_tier:
            raise PrIntelError(
                f"Cannot downgrade Review Tier from script floor Tier {floor_tier} to Tier {escalate_to}. "
                "Overrides are upward-only."
            )
        if escalate_to > floor_tier and not (escalate_reason and escalate_reason.strip()):
            raise PrIntelError(
                f"Escalating from Tier {floor_tier} to Tier {escalate_to} requires --escalate-reason."
            )
        final_tier = escalate_to

    tier_labels = {
        1: "Tier 1 — Routine (auto-review / auto-merge candidate once CI + audit gates pass)",
        2: "Tier 2 — Standard (peer / area-owner review required)",
        3: "Tier 3 — High-Impact (mandatory domain-owner review + explicit deploy/rollback plan)",
    }

    return {
        "magnitude": magnitude,
        "importance": importance,
        "importance_reasons": importance_reasons,
        "script_floor_tier": floor_tier,
        "final_tier": final_tier,
        "tier_label": tier_labels[final_tier],
        "auto_merge_candidate": final_tier == 1,
        "escalation_reason": escalate_reason.strip() if (escalate_to and escalate_to > floor_tier and escalate_reason) else None,
        "bundled_suspect": bool(bundled_reasons),
        "bundled_reasons": bundled_reasons,
        "arch_boundary_count": arch_boundary_count,
        "counts": {
            "total_files": len(files),
            "hand_files": len(hand_files),
            "prod_files": len(prod_files),
            "generated_files": len(gen_files),
            "hand_added": hand_added,
            "hand_deleted": hand_deleted,
            "prod_added": prod_added,
            "prod_deleted": prod_deleted,
            "gen_added": gen_added,
            "gen_deleted": gen_deleted,
        },
    }



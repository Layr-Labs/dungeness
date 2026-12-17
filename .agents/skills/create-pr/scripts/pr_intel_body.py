"""PR Markdown rendering, tier-override calibration, and body verification gate for pr_intel."""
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
    AREA_ORDER,
    ChangedFile,
    META_MARKER_PREFIX,
    META_MARKER_SUFFIX,
    SCHEMA_VERSION,
    is_ui_surface_path,
)

# ── Markdown Rendering ───────────────────────────────────────────────────────


def build_area_table_markdown(files: list[ChangedFile], arch: dict[str, Any]) -> str:
    by_area: dict[str, list[ChangedFile]] = defaultdict(list)
    for cf in files:
        by_area[cf.area].append(cf)

    env_active = bool(
        by_area.get("Env / Secrets")
        or arch["env_added"]
        or arch["env_required_added"]
        or arch["env_config_changes"]
        or arch["flagged_env_added"]
    )
    db_active = bool(
        by_area.get("Database / Schema & Migrations")
        or arch.get("tables_added")
        or arch.get("tables_removed")
        or arch.get("columns_changed")
        or arch.get("sql_ops_added")
    )

    lines = [
        "| Area | Changed? | Files | Hand +/- | Generated +/- |",
        "| --- | :---: | ---: | ---: | ---: |",
    ]
    for area in AREA_ORDER:
        items = by_area.get(area, [])
        if area == "Env / Secrets" and env_active and not items:
            var_count = len(set(arch["env_added"]) | set(arch["env_required_added"]) | set(arch["flagged_env_added"])) + len(arch["env_config_changes"])
            lines.append(f"| 🔐 {area} | ✅ | {var_count} var(s) | (in code/config) | — |")
            continue
        if area == "Database / Schema & Migrations" and db_active and not items:
            tbl_count = len(arch.get("tables_added", [])) + len(arch.get("tables_removed", []))
            label = f"{tbl_count} table(s)" if tbl_count else f"{len(arch.get('sql_ops_added', [])) or len(arch.get('columns_changed', []))} op(s)"
            lines.append(f"| 🗄️ {area} | ✅ | {label} | (in code) | — |")
            continue
        icon = area_icon(area)
        if not items:
            lines.append(f"| {icon} {area} | ❌ | — | — | — |")
            continue
        h_add = sum(f.added for f in items if not f.is_generated)
        h_del = sum(f.deleted for f in items if not f.is_generated)
        g_add = sum(f.added for f in items if f.is_generated)
        g_del = sum(f.deleted for f in items if f.is_generated)
        bin_cnt = sum(1 for f in items if f.is_binary)
        file_cell = f"{len(items)}" + (f" ({bin_cnt} bin)" if bin_cnt else "")
        hand_cell = f"+{h_add} / -{h_del}" if any(not f.is_generated for f in items) else "—"
        gen_cell = f"+{g_add} / -{g_del}" if any(f.is_generated for f in items) else "—"
        lines.append(f"| {icon} {area} | ✅ | {file_cell} | {hand_cell} | {gen_cell} |")
    return "\n".join(lines)


def area_icon(area: str) -> str:
    return {
        "Frontend / UI": "🖥️",
        "CLI / SDK": "⌨️",
        "Backend / API & Workers": "🔧",
        "Database / Schema & Migrations": "🗄️",
        "Architecture / Spec": "🧭",
        "Tests / Fixtures": "🧪",
        "Infra / Deploy & CI": "🔁",
        "Scripts / Tooling": "🛠️",
        "Docs / Skills": "📄",
        "Env / Secrets": "🔐",
    }.get(area, "•")


def build_arch_delta_markdown(arch: dict[str, Any], obs: dict[str, Any]) -> str:
    bullets: list[str] = []

    for r in arch["routes_added"]:
        if r["guards"]:
            guard_str = f" (guards: `{', '.join(r['guards'])}`)"
        elif r.get("file_guards"):
            guard_str = f" (no route-level guard detected; file-level auth hints: `{', '.join(r['file_guards'])}` — verify auth chain)"
        else:
            guard_str = " (no explicit route-level guard detected — verify auth chain)"
        bullets.append(f"- **Route added:** `{r['method']} {r['path']}` in `{r['file']}:{r['line']}`{guard_str}")
    for r in arch["routes_removed"]:
        bullets.append(f"- **Route removed:** `{r['method']} {r['path']}` (was in `{r['file']}:{r['line']}`)")
    for r in arch["routes_guard_changed"]:
        bullets.append(
            f"- **Route auth/guard changed:** `{r['method']} {r['path']}` in `{r['file']}:{r['line']}` "
            f"(`{r['before_guards'] or 'none'}` -> `{r['after_guards'] or 'none'}`)"
        )
    for p in arch["pages_added"]:
        bullets.append(f"- **UI page route added:** `{p['url']}` in `{p['file']}`")
    for p in arch["pages_removed"]:
        bullets.append(f"- **UI page route removed:** `{p['url']}` (was `{p['file']}`)")

    for t in arch["tables_added"]:
        bullets.append(
            f"- **DB table added:** `{t['name']}` ({len(t['columns'])} columns) in `{t['file']}:{t['line']}`"
        )
    for t in arch["tables_removed"]:
        bullets.append(f"- **DB table removed:** `{t['name']}` (was `{t['file']}:{t['line']}`)")
    for c in arch["columns_changed"]:
        parts = []
        if c["added"]:
            parts.append(f"added `{', '.join(c['added'])}`")
        if c["removed"]:
            parts.append(f"removed `{', '.join(c['removed'])}`")
        if c["altered"]:
            parts.append(f"altered `{', '.join(c['altered'])}`")
        bullets.append(f"- **DB columns modified on `{c['table']}`:** {'; '.join(parts)} (`{c['file']}:{c['line']}`)")
    for e in arch["enums_changed"]:
        bullets.append(f"- **DB enum `{e['enum']}` {e['change']}** in `{e['file']}:{e['line']}`")
    for op in arch["sql_ops_added"]:
        flag = " ⚠️ **LOCK/DESTRUCTIVE RISK**" if op["destructive_or_locking"] else ""
        note = f" — {op['note']}" if op["note"] else ""
        bullets.append(f"- **SQL migration `{op['op']}`** on `{op['target']}` (`{op['file']}:{op['line']}`){flag}{note}")

    for tr in arch["transitions_changed"]:
        bullets.append(f"- **Lifecycle transition table changed:** `{tr['name']}` (`{tr['file']}:{tr['line']}`)")
    for sw in arch["status_writes_added"]:
        guard_tag = "guarded" if sw["guarded"] else "⚠️ **UNGUARDED — verify transition invariant**"
        bullets.append(f"- **Status write added** on `{sw['table']}` in `{sw['file']}:{sw['line']}` ({guard_tag})")

    for tk in arch["ticks_added"]:
        warn = " ⚠️ **runs inside HTTP API process**" if tk["in_api_process"] else ""
        bullets.append(f"- **Background worker/tick added:** `{tk['label']}` (`{tk['kind']}`) in `{tk['file']}:{tk['line']}`{warn}")
    for tk in arch["ticks_removed"]:
        bullets.append(f"- **Background worker/tick removed:** `{tk['label']}` (`{tk['file']}:{tk['line']}`)")
    for rs in arch["resident_added"]:
        bullets.append(
            f"- **In-memory mutable `{rs['collection']}` added:** `{rs['name']}` in `{rs['file']}:{rs['line']}` (per-instance, lost on restart)"
        )
    for cmd in arch["cli_added"]:
        bullets.append(f"- **CLI command added:** `{cmd['command']}` (`{cmd['file']}:{cmd['line']}`)")
    for cmd in arch["cli_removed"]:
        bullets.append(f"- **CLI command removed:** `{cmd['command']}` (`{cmd['file']}:{cmd['line']}`)")

    for dep in arch["deps_added"]:
        bullets.append(f"- **Dependency added ({dep['section']}):** `{dep['name']}@{dep['version']}` in `{dep['file']}`")
    for dep in arch["deps_removed"]:
        bullets.append(f"- **Dependency removed ({dep['section']}):** `{dep['name']}` in `{dep['file']}`")
    for dep in arch["deps_bumped"]:
        bullets.append(
            f"- **Dependency version changed ({dep['section']}):** `{dep['name']}` `{dep['before']}` -> `{dep['after']}` in `{dep['file']}`"
        )
    for host in arch["external_hosts_added"]:
        bullets.append(f"- **New external host referenced:** `{host}`")

    if arch["env_added"] or arch["env_required_added"] or arch["flagged_env_added"] or arch["env_config_changes"]:
        if arch["env_required_added"]:
            bullets.append(f"- **New fail-loud required env var(s):** `{', '.join(arch['env_required_added'])}`")
        optional_new = sorted(set(arch["env_added"]) - set(arch["env_required_added"]))
        if optional_new:
            bullets.append(f"- **New env var read(s):** `{', '.join(optional_new)}`")
        if arch["flagged_env_added"]:
            bullets.append(f"- **Secret/credential identifier(s) touched:** `{', '.join(arch['flagged_env_added'])}`")
        for cfg in arch["env_config_changes"]:
            if cfg["change"] == "added":
                bullets.append(f"- **Env config added:** `{cfg['key']} = {cfg['value']}` (line {cfg['line']})")
            else:
                bullets.append(f"- **Env config changed:** `{cfg['key']}` `{cfg['before']}` -> `{cfg['after']}` (line {cfg['line']})")

    if obs["touched_components"]:
        bullets.append(
            f"- **Architecture map components:** {', '.join(f'`{c}`' for c in obs['touched_components'][:6])}"
            + (f" (+{len(obs['touched_components']) - 6} more)" if len(obs["touched_components"]) > 6 else "")
        )
    for warn in obs["stale_semantic_warnings"]:
        bullets.append(f"- ⚠️ **Stale architecture citation warning:** {warn} (refresh `architecture/semantic/*.json` before pushing)")

    if not bullets:
        return "N/A — no backend routes, database schemas/migrations, lifecycles, background workers, dependencies, or runtime env boundaries changed."
    return "\n".join(bullets)


def build_tldr_tier_markdown(tier_info: dict[str, Any]) -> str:
    """Concise 1-line tier + rationale summary for the top of the PR (`## TL;DR`)."""
    reasons = "; ".join(tier_info["importance_reasons"][:2])
    floor_t = tier_info["script_floor_tier"]
    final_t = tier_info["final_tier"]
    extra_parts: list[str] = []
    if final_t > floor_t and tier_info.get("escalation_reason"):
        extra_parts.append(f"escalated from `Tier {floor_t}`: {tier_info['escalation_reason']}")
    elif tier_info["auto_merge_candidate"]:
        extra_parts.append("auto-merge candidate once CI + single-pass `audit-pr` pass")
    extra_str = f" _({'; '.join(extra_parts)})_" if extra_parts else ""
    return (
        f"**Review tier:** **{tier_info['tier_label']}** — "
        f"`{tier_info['magnitude']}` hand-authored diff, `{tier_info['importance']}` importance ({reasons}){extra_str}."
    )


def build_blast_radius_markdown(
    tier_info: dict[str, Any],
    obs: dict[str, Any],
    head_commit: str,
    base_ref: str,
    base_commit: str = "",
) -> str:
    c = tier_info["counts"]
    gen_str = (
        f"+{c['gen_added']} / -{c['gen_deleted']} across {c['generated_files']} file(s)"
        if c["generated_files"]
        else "none"
    )
    deployables_str = ", ".join(f"`{d}`" for d in obs["deployables"]) if obs["deployables"] else "none (docs / tests / local tooling only)"
    area_owners = obs["codeowners"]["area_owners"]
    backup_owners = obs["codeowners"]["backup_owners"]
    owners_str = ", ".join(area_owners) if area_owners else ("backup: " + ", ".join(backup_owners) if backup_owners else "n/a")

    reasons_str = "; ".join(tier_info["importance_reasons"])
    floor_t = tier_info["script_floor_tier"]
    final_t = tier_info["final_tier"]
    override_cell = (
        f"Escalated `Tier {floor_t} -> Tier {final_t}` ({tier_info['escalation_reason']})"
        if final_t > floor_t
        else f"None (matches script floor `Tier {floor_t}`)"
    )
    auto_cell = (
        "✅ Yes — eligible once CI checks, tests, and single-pass `audit-pr` are clean"
        if tier_info["auto_merge_candidate"]
        else f"❌ No — requires `Tier {final_t}` human review"
    )

    meta_payload = {
        "schema": SCHEMA_VERSION,
        "base": base_ref,
        "base_commit": base_commit[:12],
        "head": head_commit[:12],
        "magnitude": tier_info["magnitude"],
        "hand_churn": c["hand_added"] + c["hand_deleted"],
        "prod_churn": c["prod_added"] + c["prod_deleted"],
        "generated_churn": c["gen_added"] + c["gen_deleted"],
        "importance": tier_info["importance"],
        "script_floor_tier": floor_t,
        "final_tier": final_tier_int(final_t),
        "auto_merge_candidate": tier_info["auto_merge_candidate"],
        "escalation_reason": tier_info["escalation_reason"],
    }
    meta_comment = f"{META_MARKER_PREFIX} {json.dumps(meta_payload, separators=(',', ':'))} {META_MARKER_SUFFIX}"

    lines = [
        "| Dimension | Assessment | Evidence |",
        "| --- | --- | --- |",
        f"| **Review tier** | **{tier_info['tier_label']}** | Override: {override_cell} |",
        f"| **Magnitude (hand-authored)** | **`{tier_info['magnitude']}`** | Hand: `+{c['hand_added']} / -{c['hand_deleted']}` ({c['hand_files']} file(s); prod `+{c['prod_added']} / -{c['prod_deleted']}`) · Generated: `{gen_str}` |",
        f"| **Structural importance** | **`{tier_info['importance']}`** | {reasons_str} |",
        f"| **Auto-merge candidate?** | {auto_cell} | Arch boundary changes: `{tier_info['arch_boundary_count']}` |",
        f"| **Affected deployables** | {deployables_str} | Domain owners: {owners_str} |",
        "",
        "_Disagree with this tier? Comment `tier-override: Tier <1|2|3> — <reason>` on the PR so cutoff calibration records it._",
        "",
        meta_comment,
    ]
    return "\n".join(lines)


def final_tier_int(val: int) -> int:
    return int(val)


def build_tests_markdown(tests_inv: dict[str, Any]) -> str:
    sections: list[str] = []
    if tests_inv["added"]:
        lines = ["**Added:**"]
        for item in tests_inv["added"]:
            sample = f" ({', '.join(f'`{n}`' for n in item['names'][:3])})" if item["names"] else ""
            lines.append(f"- `{item['file']}` ({item['count']} test(s)){sample} — pins <fill what behavior this pins>")
        sections.append("\n".join(lines))
    if tests_inv["removed"]:
        lines = ["**Removed:**"]
        for item in tests_inv["removed"]:
            lines.append(f"- `{item['file']}` ({item['count']} test(s)) — <state replacement or agreed removal plan>")
        sections.append("\n".join(lines))
    if tests_inv["newly_skipped"]:
        lines = ["**Newly skipped:**"]
        for item in tests_inv["newly_skipped"]:
            lines.append(f"- `{item['file']}:{item['line']}` (`{item['snippet']}`) — <state explicit reason; silent skips block Tier 1>")
        sections.append("\n".join(lines))
    return "\n\n".join(sections) if sections else "None added, removed, or newly skipped in this diff."


# ── Reviewer Tier-Override Calibration & Body Verification Gate ──────────────


TIER_OVERRIDE_RE = re.compile(
    r"(?:^|\s|`|\*)tier-override\s*:\s*(?:tier\s*)?([123])`?(?:\s*(?:—|--|-|:)\s*([^\n`]+))?",
    re.I | re.M,
)


def extract_markdown_section(body: str, heading_name: str) -> str:
    """Return the contents of `## <heading_name>` up to the next `## ` heading (or EOF)."""
    header_re = re.compile(rf"^##\s+{re.escape(heading_name)}\b[^\n]*$", re.I | re.M)
    m = header_re.search(body)
    if not m:
        return ""
    rest = body[m.end() :]
    next_h2 = re.search(r"^##\s+\S", rest, re.M)
    return rest[: next_h2.start()] if next_h2 else rest


def parse_tier_overrides(comments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extract human `tier-override: Tier <1|2|3> — <reason>` votes from PR comments/reviews."""
    overrides: list[dict[str, Any]] = []
    for item in comments:
        text = str(item.get("body") or "")
        author = ""
        if isinstance(item.get("author"), dict):
            author = str(item["author"].get("login") or "")
        elif isinstance(item.get("user"), dict):
            author = str(item["user"].get("login") or "")
        elif item.get("author"):
            author = str(item["author"])
        for m in TIER_OVERRIDE_RE.finditer(text):
            reason = (m.group(2) or "").strip()
            # Ignore instructional template prompts like `Tier <1|2|3>` (already filtered by [123], guard example text)
            if reason.startswith("<") and reason.endswith(">"):
                continue
            overrides.append({
                "author": author or "unknown",
                "reviewer_tier": int(m.group(1)),
                "reason": reason,
            })
    return overrides


def summarize_pr_tier_overrides(prs: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare `pr-review-meta` tiers against `tier-override:` comments across a list of GitHub PR JSON records."""
    disagreements: list[dict[str, Any]] = []
    checked = 0
    for pr in prs:
        body = str(pr.get("body") or "")
        meta_m = re.search(r"^\s*<!--\s*pr-review-meta:\s*(\{.*?\})\s*-->\s*$", body, re.M)
        meta: dict[str, Any] = {}
        if meta_m:
            try:
                meta = json.loads(meta_m.group(1))
            except json.JSONDecodeError:
                meta = {}
        if not meta:
            continue
        checked += 1
        comment_items = list(pr.get("comments") or []) + list(pr.get("reviews") or [])
        overrides = parse_tier_overrides(comment_items)
        for ov in overrides:
            disagreements.append({
                "number": pr.get("number"),
                "script_floor_tier": meta.get("script_floor_tier"),
                "final_tier": meta.get("final_tier"),
                "reviewer_tier": ov["reviewer_tier"],
                "author": ov["author"],
                "reason": ov["reason"],
            })
    return {
        "prs_with_meta": checked,
        "override_count": len(disagreements),
        "overrides": disagreements,
    }


def _strip_hidden_markdown(md: str) -> str:
    """Strip fenced code blocks, inline code spans, HTML comments/CDATA/PI, and `<details>` blocks.

    Masks fenced blocks and inline code spans before HTML stripping so backticked
    `<details>` or `<!--` in honest prose/snippets never swallow following sections,
    while properly tracking longer closing fences and nested `<details>` blocks.
    """
    lines = md.splitlines(keepends=True)
    unfenced: list[str] = []
    fence_char = ""
    fence_len = 0
    for line in lines:
        if not fence_char:
            m_open = re.match(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$", line.rstrip("\r\n"))
            if m_open and not (m_open.group(1)[0] == "`" and "`" in m_open.group(2)):
                fence_char = m_open.group(1)[0]
                fence_len = len(m_open.group(1))
                unfenced.append("\n")
                continue
            unfenced.append(line)
        else:
            m_close = re.match(
                rf"^[ \t]{{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*$",
                line.rstrip("\r\n"),
            )
            unfenced.append("\n")
            if m_close:
                fence_char = ""
                fence_len = 0
    text = "".join(unfenced)

    out_chars: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] == "`":
            j = i
            while j < n and text[j] == "`":
                j += 1
            tick_len = j - i
            close = text.find("`" * tick_len, j)
            while close != -1:
                before_ok = close == j or text[close - 1] != "`"
                after_ok = close + tick_len == n or text[close + tick_len] != "`"
                if before_ok and after_ok:
                    break
                close = text.find("`" * tick_len, close + 1)
            if close != -1:
                span = text[i : close + tick_len]
                out_chars.append("".join("\n" if ch == "\n" else " " for ch in span))
                i = close + tick_len
                continue
        out_chars.append(text[i])
        i += 1
    text = "".join(out_chars)

    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    text = re.sub(r"<!--.*$", "", text, flags=re.S)
    text = re.sub(r"<!\[CDATA\[.*?\]\]>", "", text, flags=re.S)
    text = re.sub(r"<!\[CDATA\[.*$", "", text, flags=re.S)
    text = re.sub(r"<\?.*?\?>", "", text, flags=re.S)
    text = re.sub(r"<\?.*$", "", text, flags=re.S)

    tag_re = re.compile(r"</?details\b[^>]*>", re.I)
    visible_parts: list[str] = []
    depth = 0
    pos = 0
    for m in tag_re.finditer(text):
        if depth == 0:
            visible_parts.append(text[pos : m.start()])
        if m.group(0).startswith("</"):
            if depth > 0:
                depth -= 1
        else:
            depth += 1
        pos = m.end()
    if depth == 0:
        visible_parts.append(text[pos:])
    return "".join(visible_parts)


def verify_pr_body(body_path: Path, report: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if not body_path.is_file():
        return [f"PR body file does not exist: {body_path}"]
    body = body_path.read_text(encoding="utf-8", errors="replace")

    # 1. Required structural headers & visible scope table directly inside `## TL;DR`
    visible_body = _strip_hidden_markdown(body)
    tldr_visible = extract_markdown_section(visible_body, "TL;DR")
    if not tldr_visible:
        errors.append("Missing visible `## TL;DR` section.")
    else:
        expected_table = (report.get("markdown") or {}).get("area_table") or ""
        if expected_table:
            norm_visible = "\n".join(line.strip() for line in tldr_visible.splitlines())
            norm_expected = "\n".join(line.strip() for line in expected_table.strip().splitlines())
            if norm_expected not in norm_visible:
                if "| Area | Changed? |" not in tldr_visible:
                    errors.append("Generated `| Area | Changed? |` scope table must be visible directly under `## TL;DR`, not hidden inside `<details>`, code fences, or HTML comments.")
                else:
                    errors.append("Scope table under `## TL;DR` does not match the full generated `pr_intel.py` area table.")
        elif "| Area | Changed? |" not in tldr_visible:
            errors.append("Generated `| Area | Changed? |` scope table must be visible directly under `## TL;DR`, not hidden inside `<details>`, code fences, or HTML comments.")
    if not extract_markdown_section(visible_body, "Blast radius & review tier"):
        errors.append("Missing visible `## Blast radius & review tier` section.")

    # 2. Related docs completeness
    for doc in report["related_docs"]:
        if doc["path"] not in body:
            errors.append(f"Unlinked spec/plan/architecture doc `{doc['path']}` — must appear in `## Related docs`.")

    # 3. Mandatory env/secrets callout
    arch = report["architecture_delta"]
    needs_env_callout = bool(
        arch["env_required_added"]
        or arch["flagged_env_added"]
        or arch["env_config_changes"]
        or (report.get("env_reads_critical") and arch["env_added"])
    )
    if needs_env_callout:
        if "[!IMPORTANT]" not in body:
            errors.append(
                "Diff changes runtime env/secrets, so `## Notes for the reviewer` MUST open with a `> [!IMPORTANT]` deployment callout."
            )

    # 4. UI screenshot before/after check (scoped to `## Screenshots`, or `## Before and after` when absent)
    ui_files = (
        list(report["ui_surface_files"])
        if "ui_surface_files" in report
        else [f["path"] for f in report["files"] if is_ui_surface_path(f["path"])]
    )
    if ui_files:
        screenshots_sec = extract_markdown_section(body, "Screenshots") or extract_markdown_section(body, "Before and after")
        img_count = len(re.findall(r"!\[[^\]]*\]\([^)]+\)", screenshots_sec))
        explicit_waiver = bool(
            re.search(r"Screenshots:\s*N/A|\bN/A\b[^\n]*no UI|screenshots omitted:", screenshots_sec, re.I)
            or (not screenshots_sec and re.search(r"^\s*Screenshots:\s*N/A|^\s*screenshots omitted:", body, re.I | re.M))
        )
        if img_count == 0 and not explicit_waiver:
            errors.append(
                f"Diff modifies UI surface file(s) ({', '.join(ui_files[:3])}) but `## Screenshots` embeds 0 screenshots and has no explicit waiver."
            )
        if img_count > 0:
            has_before = bool(
                re.search(
                    r"before-[a-z0-9._-]+\.(?:png|jpe?g|webp|gif)|\|\s*Before\s*\|\s*After\s*\||new surface|net-new|before omitted:",
                    screenshots_sec,
                    re.I,
                )
            )
            if not has_before:
                errors.append(
                    "UI screenshots in `## Screenshots` are embedded without a `before-*` companion, `| Before | After |` table, or `new surface` / `before omitted: <reason>` caption."
                )

    # 5. Machine-readable review tier metadata & current-report consistency
    m = re.search(r"^\s*<!--\s*pr-review-meta:\s*(\{.*?\})\s*-->\s*$", body, re.M)
    if not m:
        errors.append("Missing `<!-- pr-review-meta: {...} -->` metadata block in `## Blast radius & review tier`.")
    else:
        try:
            meta = json.loads(m.group(1))
            floor_tier = int(report["tier"]["script_floor_tier"])
            expected_final = int(report["tier"]["final_tier"])
            claimed_floor = int(meta.get("script_floor_tier", 0))
            claimed_final = int(meta.get("final_tier", 0))
            claimed_head = str(meta.get("head") or "")
            actual_head = str(report.get("head_commit") or "")
            if not claimed_head or len(claimed_head) < 7 or not actual_head.startswith(claimed_head):
                errors.append(
                    f"`pr-review-meta` `head` ({claimed_head or 'missing'}) does not match current HEAD ({actual_head[:12]}); re-run `pr_intel.py`."
                )
            claimed_base = str(meta.get("base") or "")
            actual_base = str(report.get("base_ref") or "")
            if actual_base and claimed_base != actual_base:
                errors.append(
                    f"`pr-review-meta` `base` ({claimed_base or 'missing'}) does not match current base ({actual_base}); re-run `pr_intel.py`."
                )
            actual_base_commit = str(report.get("base_commit") or "")
            claimed_base_commit = str(meta.get("base_commit") or "")
            if actual_base_commit and (
                not claimed_base_commit
                or len(claimed_base_commit) < 7
                or not actual_base_commit.startswith(claimed_base_commit)
            ):
                errors.append(
                    f"`pr-review-meta` `base_commit` ({claimed_base_commit or 'missing'}) does not match resolved base ({actual_base_commit[:12]}); re-run `pr_intel.py`."
                )
            if meta.get("magnitude") != report["tier"]["magnitude"]:
                errors.append(
                    f"`pr-review-meta` `magnitude` ({meta.get('magnitude')}) does not match current diff ({report['tier']['magnitude']}); re-run `pr_intel.py`."
                )
            if meta.get("importance") != report["tier"]["importance"]:
                errors.append(
                    f"`pr-review-meta` `importance` ({meta.get('importance')}) does not match current diff ({report['tier']['importance']}); re-run `pr_intel.py`."
                )
            counts = report["tier"]["counts"]
            actual_hand_churn = int(counts["hand_added"]) + int(counts["hand_deleted"])
            if int(meta.get("hand_churn", -1)) != actual_hand_churn:
                errors.append(
                    f"`pr-review-meta` `hand_churn` ({meta.get('hand_churn')}) does not match current diff ({actual_hand_churn}); re-run `pr_intel.py`."
                )
            if claimed_floor != floor_tier:
                errors.append(
                    f"`pr-review-meta` `script_floor_tier` ({claimed_floor}) does not match current diff floor ({floor_tier}); re-run `pr_intel.py`."
                )
            if claimed_final < floor_tier:
                errors.append(
                    f"Tier downgrade forbidden: body claims Tier {claimed_final}, below script floor Tier {floor_tier}."
                )
            if expected_final > floor_tier and claimed_final != expected_final:
                errors.append(
                    f"`pr-review-meta` `final_tier` ({claimed_final}) does not match escalated report tier ({expected_final})."
                )
            if claimed_final > floor_tier and not meta.get("escalation_reason"):
                errors.append(
                    f"Body escalates Tier {floor_tier} -> Tier {claimed_final} without setting `escalation_reason` in `pr-review-meta`."
                )
            if tldr_visible:
                tier_lines = [
                    line for line in tldr_visible.splitlines() if re.search(r"\*\*Review tier:\*\*", line, re.I)
                ]
                if len(tier_lines) != 1:
                    errors.append(
                        f"Visible `## TL;DR` must contain exactly one `**Review tier:**` line (found {len(tier_lines)})."
                    )
                else:
                    lead_match = re.match(
                        r"^\s*(?:[-*>]\s+)*\*\*Review tier:\*\*\s*\*{0,2}\s*Tier\s+([123])\b",
                        tier_lines[0],
                        re.I,
                    )
                    if not lead_match or int(lead_match.group(1)) != claimed_final:
                        errors.append(
                            f"Visible `**Review tier:**` line in `## TL;DR` must declare `Tier {claimed_final}` to match `pr-review-meta`."
                        )
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            errors.append(f"Invalid `pr-review-meta` JSON comment: {exc}")

    return errors



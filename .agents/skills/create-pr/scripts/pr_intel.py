#!/usr/bin/env python3
# Adapted for OpenRSI / Dungeness from Layr-Labs/yukon .agents/skills/create-pr/scripts/pr_intel.py
"""Zero-config PR architecture diff, scope inventory, and review-tier classifier.

Provides deterministic, source-backed PR intelligence without requiring LLM calls
or repository-specific setup, while automatically enriching results when an
`architecture/` observatory config or `.github/CODEOWNERS` file exists:

1. Stale-base protection: refuses local base refs that lag behind `origin/<base>`.
2. Hand-authored vs. generated diff separation: keeps lockfiles, ORM snapshots
   (`drizzle/meta/*_snapshot.json`), and test snapshots separate from hand-written
   changes so Magnitude reflects real engineering surface.
3. Derived scope & area table with exact changed line ranges (`path:Lstart-Lend`).
4. Simplified lexical architecture compiler (`BASE` vs `HEAD` structural delta):
   - HTTP / RPC routes, UI page routes, and auth/guard middleware (TS/Hono/Express/Next,
     Python/FastAPI/Flask, Go, Rust, Ruby/Rails)
   - Database schema tables/columns/enums (Drizzle, SQL) and migration DDL/lock hazards
   - State-machine lifecycles, transition tables, and unguarded status writes
   - Process entry points, periodic ticks/background loops, CLI verbs, resident state
   - External package dependency changes and outbound service boundaries
   - Environment variables and secrets (reads, Fly/CI configs, fail-loud requirements)
   - Deployable targets, CI/ratchet gates, CODEOWNERS routing, and `architecture/`
     citation staleness checks when present
5. Test inventory: added, removed, and newly-skipped tests across TS/JS, Python, Go, Rust.
6. 2-axis `Magnitude x Importance -> Review Tier` (`Tier 1` auto-merge candidate,
   `Tier 2` standard review, `Tier 3` domain-owner + deploy gate) with an upward-only
   escalation floor and `--verify-body` mechanical refuse-to-open validation.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import posixpath
import re
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0.0"
META_MARKER_PREFIX = "<!-- pr-review-meta:"
META_MARKER_SUFFIX = "-->"
DEFAULT_REPOS_CONFIG_PATH = Path(__file__).resolve().parents[1] / "references" / "openrsi" / "repos.json"

AREA_PRECEDENCE = (
    "Env / Secrets",
    "Database / Schema & Migrations",
    "Architecture / Spec",
    "Infra / Deploy & CI",
    "Docs / Skills",
    "Frontend / UI",
    "CLI / SDK",
    "Backend / API & Workers",
    "Scripts / Tooling",
)

AREA_ORDER = (
    "Frontend / UI",
    "CLI / SDK",
    "Backend / API & Workers",
    "Database / Schema & Migrations",
    "Architecture / Spec",
    "Tests / Fixtures",
    "Infra / Deploy & CI",
    "Scripts / Tooling",
    "Docs / Skills",
    "Env / Secrets",
)

GENERATED_BASENAMES = frozenset({
    "bun.lock",
    "bun.lockb",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "Cargo.lock",
    "uv.lock",
    "poetry.lock",
    "Pipfile.lock",
    "go.sum",
    "Gemfile.lock",
    "composer.lock",
})

GENERATED_GLOBS = (
    "drizzle/meta/*_snapshot.json",
    "drizzle/meta/_journal.json",
    "**/migrations/meta/*_snapshot.json",
    "**/__snapshots__/**",
    "**/*.snap",
    "**/*.min.js",
    "**/*.min.css",
    "**/*.bundle.js",
    "**/*.pb.go",
    "**/*_pb2.py",
    "**/*.generated.*",
    "**/dist/**",
    "architecture/model/**",
    "architecture/site/data.js",
    "architecture/site/history.js",
)

CRITICAL_SCORING_OR_REWARDS_PATTERNS = (
    "src/rewards/**",
    "apps/rewards-admin-ui/**",
    "src/credit/**",
    "src/credit-execution/**",
    "src/attribution/**",
    "src/accepted-results/**",
    "src/execution/**",
    "src/worker/**",
    "**/llm_verifier/**",
    "**/verifier.json",
    # Yukon score parsing, ranking and verifier execution. These compute the number a leaderboard ranks
    # and displays; a one-line change here (e.g. dropping `.finite()` in src/benchmark/score.ts) must not
    # be able to reach Tier 1.
    "src/benchmark/**",
    "src/modal/**",
    "src/gpu-runner/**",
    "src/store/pareto*",
    "src/store/scalar-*",
    "src/store/benchmark-reorg*",
    "src/store/*baseline*",
    "src/store/leaderboard-snapshots*",
    "src/store/*reward*",
    "src/store/weekly-rewards/**",
    "src/api/*reward*",
    "src/api/submission-leaderboard*",
)

CRITICAL_AUTH_PATTERNS = (
    "**/auth/**",
    "**/auth.ts",
    "**/auth-*.ts",
    "**/access.ts",
    "**/access-*.ts",
    "**/permissions*",
    "**/rbac*",
    "**/oauth*",
    # Login sessions only. A bare `**/session*` also matched unrelated "session" code (the wizard's
    # conversation store, automining sessions, trace session files) and made those PRs Critical.
    "**/auth/session*",
    "**/session-auth*",
    "**/*session-middleware*",
    "src/db/schema/sessions.ts",
    "src/api/rate-limit*",
    # Hyphenated auth modules and role/API-key code. Neither `auth-*.ts` nor `permissions*` matched these,
    # so an XS edit to src/api/supabase-auth.ts or src/api/require-role.ts plus a test could reach Tier 1.
    "**/*-auth.ts",
    "**/*-auth-*.ts",
    "**/*supabase-session*",
    "**/*supabase-identity*",
    "src/api/*role*",
    "src/store/*role*",
    "src/db/schema/*role*",
    "src/cli/account-roles*",
    "src/store/*auth*",
    "src/db/schema/*auth*",
    "src/**/api-keys*",
)

CRITICAL_GOVERNANCE_OR_DEPLOY_PATTERNS = (
    ".github/CODEOWNERS",
    "CODEOWNERS",
    ".github/workflows/**",
    "ratchets/**",
    "fly.toml",
    "fly.*.toml",
    "infra/**/fly.*.toml",
    "Dockerfile",
    "Dockerfile.*",
    "docker/**",
    "infra/**",
    "ops/**",
    "terraform/**",
    "scripts/db-migrate*",
    "scripts/check-fly-secrets*",
)

# Agent instructions and monitoring config: reviewed by a peer (High importance, so Tier 2 up to size M),
# not Tier 3 by file name alone. In the Nov 8 - Dec 4 2026 backtest these alone sent 9 PRs to Tier 3,
# e.g. a 42-line Datadog monitor addition (#1789).
HIGH_AGENT_OR_MONITORING_PATTERNS = (
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
    "observability/**",
)

SHARED_CROSS_SURFACE_PATTERNS = (
    "packages/api-client/**",
    "packages/shared-ui/**",
    "packages/challenge-setup/**",
    "packages/challenge-page-config/**",
)

DOC_LINK_PATTERNS = (
    "docs/**/*.md",
    "architecture/spec/**/*.md",
    "architecture/specifications/**/*.md",
    "**/ADR-*.md",
    "**/adr/**/*.md",
)


class PrIntelError(RuntimeError):
    """Raised when git state or verification checks fail."""


@dataclass
class ChangedFile:
    path: str
    old_path: str | None
    status: str  # A, M, D, R
    added: int
    deleted: int
    is_binary: bool
    is_generated: bool
    area: str
    line_ranges: list[tuple[int, int]] = field(default_factory=list)

    def format_ranges(self, max_ranges: int = 4) -> str:
        if self.status == "D":
            return "deleted"
        if not self.line_ranges:
            return ""
        parts = [
            f"L{start}" if start == end else f"L{start}-L{end}"
            for start, end in self.line_ranges[:max_ranges]
        ]
        if len(self.line_ranges) > max_ranges:
            parts.append(f"+{len(self.line_ranges) - max_ranges} more")
        return ", ".join(parts)


# ── Git helpers ──────────────────────────────────────────────────────────────


def run_git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if check and result.returncode != 0:
        raise PrIntelError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result


def ref_exists(repo: Path, ref: str) -> bool:
    return run_git(repo, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}", check=False).returncode == 0


def detect_default_base(repo: Path) -> str:
    for candidate in ("origin/master", "origin/main", "master", "main"):
        if ref_exists(repo, candidate):
            return candidate
    raise PrIntelError("Could not detect default base branch (tried origin/master, origin/main, master, main).")


def check_stale_base(repo: Path, base_ref: str) -> None:
    if base_ref.startswith("origin/") or not ref_exists(repo, base_ref):
        return
    remote_ref = f"origin/{base_ref}"
    if not ref_exists(repo, remote_ref):
        return
    anc = run_git(repo, "merge-base", "--is-ancestor", remote_ref, base_ref, check=False)
    if anc.returncode != 0:
        behind_out = run_git(repo, "rev-list", "--count", f"{base_ref}..{remote_ref}", check=False)
        behind = behind_out.stdout.strip() if behind_out.returncode == 0 else "?"
        raise PrIntelError(
            f"Local base ref '{base_ref}' is {behind} commit(s) behind '{remote_ref}'. "
            f"Use '{remote_ref}' (or run 'git fetch origin') so the PR table and blast radius are accurate."
        )


def git_show_text(repo: Path, rev: str, path: str) -> str | None:
    res = subprocess.run(
        ["git", "-C", str(repo), "show", f"{rev}:{path}"],
        capture_output=True,
        check=False,
    )
    if res.returncode != 0:
        return None
    if b"\x00" in res.stdout[:8192]:
        return None
    return res.stdout.decode("utf-8", errors="replace")


def github_repo_slug(repo: Path) -> str | None:
    res = run_git(repo, "remote", "get-url", "origin", check=False)
    if res.returncode != 0:
        return None
    url = res.stdout.strip()
    match = re.search(r"github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?$", url)
    return match.group(1) if match else None


def build_blob_url(
    slug: str | None,
    commit: str,
    path: str,
    first_range: tuple[int, int] | None = None,
) -> str:
    norm = path.lstrip("/")
    anchor = ""
    if first_range is not None:
        start, end = first_range
        anchor = f"#L{start}" if start == end else f"#L{start}-L{end}"
    if slug:
        return f"https://github.com/{slug}/blob/{commit}/{norm}{anchor}"
    return f"{norm}{anchor}"


def resolve_github_pr(repo: Path, pr_arg: str) -> dict[str, str]:
    """Resolve an existing GitHub PR's exact base and head commits via `gh pr view`, fetching missing objects."""
    res = subprocess.run(
        [
            "gh",
            "pr",
            "view",
            str(pr_arg),
            "--json",
            "number,baseRefName,baseRefOid,headRefName,headRefOid",
        ],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if res.returncode != 0:
        raise PrIntelError(f"gh pr view {pr_arg} failed: {res.stderr.strip()}")
    try:
        data = json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        raise PrIntelError(f"Invalid JSON from gh pr view {pr_arg}: {exc}") from exc

    number = str(data.get("number") or pr_arg)
    base_ref_name = str(data.get("baseRefName") or "master")
    base_oid = str(data.get("baseRefOid") or "")
    head_ref_name = str(data.get("headRefName") or f"pr-{number}")
    head_oid = str(data.get("headRefOid") or "")
    if not base_oid or not head_oid:
        raise PrIntelError(f"gh pr view {pr_arg} did not return baseRefOid/headRefOid.")

    if not ref_exists(repo, base_oid):
        run_git(repo, "fetch", "origin", base_ref_name, check=False)
        if not ref_exists(repo, base_oid):
            run_git(repo, "fetch", "origin", base_oid)
    if not ref_exists(repo, head_oid):
        run_git(repo, "fetch", "origin", f"refs/pull/{number}/head", check=False)
        if not ref_exists(repo, head_oid):
            run_git(repo, "fetch", "origin", head_oid)

    return {
        "number": number,
        "base_ref": f"origin/{base_ref_name}",
        "base_oid": base_oid,
        "head_ref": head_ref_name,
        "head_oid": head_oid,
    }


# ── Path classification ──────────────────────────────────────────────────────


def match_any(path: str, patterns: tuple[str, ...]) -> bool:
    norm = path.lstrip("/")
    for pat in patterns:
        if fnmatch.fnmatch(norm, pat):
            return True
        if "**/" in pat and fnmatch.fnmatch(norm, pat.replace("**/", "")):
            return True
        if pat.endswith("/**") and (norm == pat[:-3] or norm.startswith(pat[:-2])):
            return True
    return False


def load_repo_config(slug: str | None, config_path: Path | None = None, repo: Path | None = None) -> dict[str, Any] | None:
    """Load per-repository rules: explicit --repos-config, then <repo>/.agents/pr-intel.json, then default repos.json."""
    if config_path is None and repo is not None:
        local_cfg = repo / ".agents" / "pr-intel.json"
        if local_cfg.is_file():
            try:
                data = json.loads(local_cfg.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    if isinstance(data.get("repos"), dict) and slug:
                        target = slug.strip().lower()
                        for key, value in data["repos"].items():
                            if isinstance(key, str) and key.strip().lower() == target and isinstance(value, dict):
                                return value
                    elif any(k in data for k in ("area_paths", "test_paths", "importance", "deployables")):
                        return data
            except (OSError, json.JSONDecodeError):
                pass
    if not slug:
        return None
    path = config_path or DEFAULT_REPOS_CONFIG_PATH
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    repos = data.get("repos")
    if not isinstance(repos, dict):
        return None
    target = slug.strip().lower()
    for key, value in repos.items():
        if isinstance(key, str) and key.strip().lower() == target and isinstance(value, dict):
            return value
    return None


def is_generated_path(path: str, repo_config: dict[str, Any] | None = None) -> bool:
    name = posixpath.basename(path)
    if name in GENERATED_BASENAMES:
        return True
    if repo_config:
        extra_names = repo_config.get("generated_basenames") or ()
        if name in extra_names:
            return True
        extra_globs = tuple(repo_config.get("generated_globs") or ())
        if extra_globs and match_any(path, extra_globs):
            return True
    return match_any(path, GENERATED_GLOBS)


def is_dev_only_config(path: str) -> bool:
    """True for deploy config that only targets a dev environment (e.g. `fly.dev.toml`)."""
    name = posixpath.basename(path.lstrip("/"))
    return bool(re.fullmatch(r"fly(\.[\w-]+)*\.dev\.toml", name))


def is_test_path(path: str, repo_config: dict[str, Any] | None = None) -> bool:
    norm = path.lstrip("/")
    if norm.startswith(("architecture/spec/", "docs/spec/", "docs/specs/")):
        return False
    if repo_config:
        extra_test_paths = tuple(repo_config.get("test_paths") or ())
        if extra_test_paths and match_any(norm, extra_test_paths):
            return True
    name = posixpath.basename(norm)
    if norm.startswith(("tests/", "test/", "spec/")) or "/tests/" in norm or "/__tests__/" in norm or "/spec/" in norm:
        return True
    if re.search(r"\.(test|spec)\.[A-Za-z0-9]+$", name):
        return True
    if name.startswith("test_") and name.endswith(".py"):
        return True
    if name.endswith(("_test.py", "_test.go", "_test.rs")):
        return True
    if "test-fixtures" in name or "__snapshots__" in norm:
        return True
    return False


def is_ui_surface_path(path: str, repo_config: dict[str, Any] | None = None) -> bool:
    if is_test_path(path, repo_config) or is_generated_path(path, repo_config):
        return False
    norm = path.lstrip("/")
    if repo_config:
        ui_paths = tuple(repo_config.get("ui_paths") or ())
        if ui_paths and match_any(norm, ui_paths):
            return True
    if norm.startswith(("apps/cli/", "src/cli/", "architecture/")):
        return False
    if norm.endswith((".tsx", ".jsx", ".css", ".scss", ".vue", ".svelte", ".gjs")):
        return True
    if norm.startswith(("apps/", "frontend/", "web/", "observatory/", "packages/shared-ui/")):
        if "/api/" not in norm and norm.endswith((".ts", ".js", ".mjs")):
            return False
    return False


def classify_area(path: str, repo_config: dict[str, Any] | None = None) -> str:
    norm = path.lstrip("/")
    name = posixpath.basename(norm)

    if re.search(r"(^|/)\.env(\.|$)", norm) or "check-fly-secrets" in norm:
        return "Env / Secrets"
    if is_test_path(norm, repo_config):
        return "Tests / Fixtures"
    if repo_config and isinstance(repo_config.get("area_paths"), dict):
        area_paths = repo_config["area_paths"]
        for area in AREA_PRECEDENCE:
            patterns = tuple(area_paths.get(area) or ())
            if patterns and match_any(norm, patterns):
                return area
    if norm.startswith(("drizzle/", "src/db/", "migrations/", "alembic/", "db/migrate/")) or (
        norm.endswith(".sql") and ("migration" in norm or "schema" in norm)
    ):
        return "Database / Schema & Migrations"
    if norm.startswith("architecture/") or match_any(norm, ("docs/specs/**", "docs/adr/**", "docs/*architecture*.md")):
        return "Architecture / Spec"
    if match_any(
        norm,
        (
            ".github/**",
            "fly.toml",
            "fly.*.toml",
            "infra/**",
            "Dockerfile",
            "Dockerfile.*",
            "docker/**",
            "observability/**",
            "ops/**",
            "terraform/**",
            "k8s/**",
            "vercel.json",
            "ratchets/**",
            "Makefile",
        ),
    ):
        return "Infra / Deploy & CI"
    if norm.startswith((".agents/", ".claude/", "docs/")) or norm in ("AGENTS.md", "CLAUDE.md", "GEMINI.md", "README.md") or norm.endswith(".md"):
        return "Docs / Skills"
    if norm.startswith(("apps/cli/", "src/cli/", "packages/api-client/", "packages/challenge-setup/", "sdk/", "cmd/")):
        return "CLI / SDK"
    if norm.startswith(("apps/", "frontend/", "web/", "observatory/", "packages/shared-ui/", "packages/challenge-page-config/")) or norm.endswith(
        (".tsx", ".jsx", ".css", ".scss", ".gjs", ".vue", ".svelte")
    ):
        if "/app/api/" in norm:
            return "Backend / API & Workers"
        return "Frontend / UI"
    if norm.startswith(("scripts/", "tools/")) or name in (
        "package.json",
        "bun.lock",
        "bun.lockb",
        "package-lock.json",
        "pnpm-lock.yaml",
        "tsconfig.json",
        "biome.json",
        "knip.json",
        "lefthook.yml",
        "pyproject.toml",
        "uv.lock",
        "Cargo.toml",
        "Cargo.lock",
        "go.mod",
        "go.sum",
    ):
        return "Scripts / Tooling"
    return "Backend / API & Workers"


# ── Diff parsing ─────────────────────────────────────────────────────────────


def collect_changed_files(
    repo: Path,
    base_commit: str,
    head_commit: str,
    repo_config: dict[str, Any] | None = None,
) -> list[ChangedFile]:
    status_res = run_git(repo, "diff", "--name-status", "-M", base_commit, head_commit)
    status_map: dict[str, tuple[str, str | None]] = {}
    for line in status_res.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        code = parts[0][0]
        if code == "R" and len(parts) >= 3:
            old_p, new_p = parts[1], parts[2]
            status_map[new_p] = ("R", old_p)
        elif len(parts) >= 2:
            status_map[parts[1]] = (code, None)

    numstat_res = run_git(repo, "diff", "--numstat", "-M", base_commit, head_commit)
    hunks_by_path = collect_hunk_ranges(repo, base_commit, head_commit)

    files: list[ChangedFile] = []
    for line in numstat_res.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        raw_add, raw_del, raw_path = parts[0], parts[1], parts[2]
        # Handle git rename formatting in numstat: "dir/{old => new}/file" or "old => new"
        path = resolve_numstat_path(raw_path)
        is_bin = raw_add == "-" or raw_del == "-"
        added = 0 if is_bin else int(raw_add)
        deleted = 0 if is_bin else int(raw_del)
        code, old_path = status_map.get(path, ("M", None))
        files.append(
            ChangedFile(
                path=path,
                old_path=old_path,
                status=code,
                added=added,
                deleted=deleted,
                is_binary=is_bin,
                is_generated=is_generated_path(path, repo_config),
                area=classify_area(path, repo_config),
                line_ranges=hunks_by_path.get(path, []),
            )
        )
    return files


def resolve_numstat_path(raw_path: str) -> str:
    if " => " not in raw_path:
        return raw_path
    brace_match = re.search(r"\{([^{}]*?) => ([^{}]*?)\}", raw_path)
    if brace_match:
        replaced = raw_path[: brace_match.start()] + brace_match.group(2) + raw_path[brace_match.end() :]
        return posixpath.normpath(replaced)
    return raw_path.split(" => ", 1)[1]


def collect_hunk_ranges(repo: Path, base_commit: str, head_commit: str) -> dict[str, list[tuple[int, int]]]:
    diff_res = run_git(repo, "diff", "-U0", "-M", base_commit, head_commit)
    ranges: dict[str, list[tuple[int, int]]] = defaultdict(list)
    current_path: str | None = None
    hunk_re = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
    for line in diff_res.stdout.splitlines():
        if line.startswith("+++ b/"):
            current_path = line[6:]
        elif line.startswith("+++ /dev/null"):
            current_path = None
        elif current_path and line.startswith("@@ "):
            m = hunk_re.match(line)
            if m:
                start = int(m.group(1))
                count = int(m.group(2)) if m.group(2) is not None else 1
                if count == 0:
                    if start > 0:
                        ranges[current_path].append((start, start))
                else:
                    ranges[current_path].append((start, start + count - 1))
    return dict(ranges)


# ── Simplified Architecture Compiler (zero-config BASE vs HEAD extractor) ────
# NOTE: Even in repos with `architecture/compiler/build.py` (such as Yukon), the
# compiled graph (`architecture/model/`) is untracked build output and full local
# compilation takes minutes (so local gates defer full compilation to CI). Diffing
# only changed files lexically here runs in <1s against any two git SHAs and stays
# portable across repositories without a dedicated architecture compiler.


STRING_CONST_RE = re.compile(r"\b(?:export\s+)?const\s+([A-Z][A-Z0-9_]*)\s*=\s*[\"']([^\"'\n]+)[\"']")

TS_ROUTE_RE = re.compile(
    r"\b(?:app|router|api|v1|sub)\.(get|post|put|patch|delete|all)\(\s*"
    r"(?:[\"']([^\"'\n]+)[\"']|`([^`\n]+)`|([A-Z][A-Z0-9_]*))"
    r"([^;\n]{0,240})"
)
TS_ROUTE_ON_RE = re.compile(
    r"\b(?:app|router)\.on\(\s*(?:[\"']([A-Z]+)[\"']|\[([^\]]+)\])\s*,\s*[\"']([^\"'\n]+)[\"']([^;\n]{0,200})"
)
PY_ROUTE_RE = re.compile(
    r"@([A-Za-z_]\w*)\.(get|post|put|patch|delete|route|websocket)\(\s*[\"']([^\"'\n]+)[\"']([^)\n]{0,240})"
)
STARLETTE_ROUTE_RE = re.compile(
    r"\bRoute\(\s*[\"']([^\"'\n]+)[\"']\s*,\s*([A-Za-z_][\w.]*)(?:\s*,\s*methods\s*=\s*\[([^\]]+)\])?"
)
GO_ROUTE_RE = re.compile(
    r"\b(?:HandleFunc|Get|Post|Put|Patch|Delete)\(\s*[\"']([^\"'\n]+)[\"']"
)
RUST_ROUTE_RE = re.compile(
    r"\.route\(\s*[\"']([^\"'\n]+)[\"']\s*,\s*(get|post|put|patch|delete)\b|#\[(get|post|put|patch|delete)\(\s*[\"']([^\"'\n]+)[\"']\)\]"
)
RUBY_ROUTE_RE = re.compile(
    r"^\s*(get|post|put|patch|delete)\s+[\"']([^\"'\n]+)[\"']\s*=>\s*[\"']([^\"'\n]+)[\"']",
    re.M,
)
NEXT_HANDLER_RE = re.compile(r"\bexport\s+(?:async\s+)?function\s+(GET|POST|PUT|PATCH|DELETE|HEAD)\s*\(")

AUTH_HINT_RE = re.compile(
    r"\b(admin\w*|require\w*Auth\w*|requireRole\w*|requireAdmin\w*|authMiddleware\w*|accountAuth\w*|"
    r"apiKey\w*|internalAuth\w*|oidc\w*|bearer\w*|trustedProxy\w*|ensure_admin\w*|ensure_staff\w*|"
    r"requires_login|Depends\([^)]+\))",
    re.I,
)

DRIZZLE_TABLE_RE = re.compile(
    r"\bexport\s+const\s+([A-Za-z_$][\w$]*)\s*=\s*"
    r"(?:([A-Za-z_$][\w$]*)\.table|pgTable)\(\s*[\"']([^\"'\n]+)[\"']\s*,\s*\{"
)
DRIZZLE_ENUM_RE = re.compile(
    r"\bexport\s+const\s+([A-Za-z_$][\w$]*)\s*=\s*pgEnum\(\s*[\"']([^\"'\n]+)[\"']\s*,\s*\[([^\]]*)\]"
)
DRIZZLE_COL_RE = re.compile(
    r"^\s*([A-Za-z_$][\w$]*)\s*:\s*([A-Za-z_$][\w$]*)\(",
    re.M,
)

TRANSITION_TABLE_RE = re.compile(
    r"\b(?:export\s+)?const\s+([A-Z0-9_]*TRANSITIONS[A-Z0-9_]*|[A-Za-z0-9_]+Transitions)\b[^=]*=\s*\{([^}]{1,2000})\}",
    re.S,
)
LIFECYCLE_WRITE_RE = re.compile(
    r"\.update\(\s*([A-Za-z_$][\w$]*)\s*\)\s*\.set\(\s*\{([^}]{1,400})\}",
    re.S,
)
LIFECYCLE_GUARD_CALL_RE = re.compile(r"\b(assert\w*Transition\w*|canTransition\w*|guard\w*Transition\w*)\s*\(")

TICK_RE = re.compile(
    r"\b(setInterval|every)\s*\(\s*(?:[\"']([^\"'\n]+)[\"']\s*,)?|"
    r"\bboss\.work\(\s*([A-Za-z0-9_.\"']+)|"
    r"::Jobs::Scheduled|\btime\.NewTicker\("
)
POLL_LOOP_RE = re.compile(
    r"\bwhile\s*\([^)]+\)\s*\{[^{}]{0,600}?\bawait\s+(?:sleep|delay|setTimeout|timers\.setTimeout)\s*\(",
    re.S,
)
RESIDENT_STATE_RE = re.compile(
    r"^(?:export\s+)?(?:const|let)\s+([A-Za-z_$][\w$]*)\s*(?::[^=\n]+)?=\s*new\s+(Map|Set|WeakMap)\b",
    re.M,
)
CLI_CMD_RE = re.compile(r"(?:\.command|\.add_parser)\(\s*[\"']([^\"'\n]+)[\"']")

ENV_READ_PATTERNS = (
    re.compile(r"\bprocess\.env\.([A-Z][A-Z0-9_]{1,})\b"),
    re.compile(r"\bprocess\.env\[\s*[\"']([A-Z][A-Z0-9_]{1,})[\"']\s*\]"),
    re.compile(r"\b(?:positiveIntegerEnv|requireEnv|optionalEnv|booleanEnv|stringEnv|numberEnv|intEnv|getEnv|_require_env)\(\s*[\"']([A-Z][A-Z0-9_]{1,})[\"']"),
    re.compile(r"\bos\.environ(?:\.get)?\(\s*[\"']([A-Z][A-Z0-9_]{1,})[\"']"),
    re.compile(r"\bos\.environ\[\s*[\"']([A-Z][A-Z0-9_]{1,})[\"']\s*\]"),
    re.compile(r"\bos\.getenv\(\s*[\"']([A-Z][A-Z0-9_]{1,})[\"']"),
    re.compile(r"\bos\.Getenv\(\s*[\"']([A-Z][A-Z0-9_]{1,})[\"']\s*\)"),
    re.compile(r"\bENV\[\s*[\"']([A-Z][A-Z0-9_]{1,})[\"']\s*\]"),
    re.compile(r"\bsecrets\.([A-Z][A-Z0-9_]{1,})\b"),
)

REQUIRED_ENV_RE = re.compile(
    r"\b(?:requireEnv|_require_env)\(\s*[\"']([A-Z][A-Z0-9_]{1,})[\"']|"
    r"\bos\.environ\[\s*[\"']([A-Z][A-Z0-9_]{1,})[\"']\s*\]|"
    r"process\.env\.([A-Z][A-Z0-9_]{1,})\s*\?\?\s*\(\(\)\s*=>\s*\{\s*throw"
)

EXTERNAL_URL_RE = re.compile(r"https://([a-z0-9.-]+\.[a-z]{2,})(?:/|\b)")
IGNORED_DOC_HOSTS = frozenset({
    "github.com",
    "localhost",
    "127.0.0.1",
    "example.com",
    "claude.com",
    "schemas.openapi.org",
    "www.w3.org",
})


def line_of_offset(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def balanced_brace_body(text: str, open_brace_idx: int) -> str:
    depth = 0
    i = open_brace_idx
    while i < len(text):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[open_brace_idx + 1 : i]
        i += 1
    return text[open_brace_idx + 1 :]


def next_app_route_path(file_path: str) -> tuple[str, str] | None:
    """Return (app_name, url_path) for Next.js app router page.tsx or route.ts."""
    m = re.match(r"^(?:apps/([^/]+)/|frontend/|web/|observatory/(?:src/)?)app/(.*)/(page|route)\.(tsx|ts|jsx|js)$", file_path)
    if not m:
        m_root = re.match(r"^(?:apps/([^/]+)/|frontend/|web/|observatory/(?:src/)?)app/(page|route)\.(tsx|ts|jsx|js)$", file_path)
        if not m_root:
            return None
        app_name = m_root.group(1) or file_path.split("/", 1)[0]
        kind = m_root.group(2)
        return (app_name, "/" if kind == "page" else "/")
    app_name = m.group(1) or file_path.split("/", 1)[0]
    raw_segments = [seg for seg in m.group(2).split("/") if seg and not (seg.startswith("(") and seg.endswith(")"))]
    url_path = "/" + "/".join(raw_segments) if raw_segments else "/"
    return (app_name, url_path)


def extract_file_arch(
    path: str,
    text: str,
    repo_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Extract architectural constructs from a single source/config/SQL file."""
    out: dict[str, Any] = {
        "routes": {},
        "pages": {},
        "tables": {},
        "enums": {},
        "sql_ops": [],
        "transitions": {},
        "status_writes": {},
        "ticks": {},
        "resident_state": {},
        "cli_commands": {},
        "env_reads": set(),
        "env_required": set(),
        "env_configs": {},
        "flagged_env_refs": set(),
        "deps": {},
        "external_hosts": set(),
    }
    norm = path.lstrip("/")
    name = posixpath.basename(norm)

    # 1. Dependency manifests
    if name == "package.json":
        try:
            pkg = json.loads(text)
            if isinstance(pkg, dict):
                for section in ("dependencies", "devDependencies"):
                    deps = pkg.get(section)
                    if isinstance(deps, dict):
                        for dep_name, ver in deps.items():
                            out["deps"][f"{section}:{dep_name}"] = str(ver)
        except json.JSONDecodeError:
            pass
        return out

    if name == "pyproject.toml":
        try:
            import tomllib
            doc = tomllib.loads(text)
            proj = doc.get("project") if isinstance(doc.get("project"), dict) else {}
            for req in proj.get("dependencies") or []:
                if isinstance(req, str):
                    pkg_name = re.split(r"[<>=!~;\[\s]", req, maxsplit=1)[0].strip()
                    if pkg_name:
                        out["deps"][f"pyproject:{pkg_name}"] = req.strip()
            for grp, items in (doc.get("dependency-groups") or {}).items():
                if isinstance(items, list):
                    for req in items:
                        if isinstance(req, str):
                            pkg_name = re.split(r"[<>=!~;\[\s]", req, maxsplit=1)[0].strip()
                            if pkg_name:
                                out["deps"][f"group:{grp}:{pkg_name}"] = req.strip()
        except Exception:
            pass
        return out

    if re.fullmatch(r"requirements(?:[-_.].+)?\.txt", name):
        for raw_line in text.splitlines():
            line = raw_line.split("#", 1)[0].strip()
            if not line or line.startswith("-"):
                continue
            pkg_name = re.split(r"[<>=!~;\[\s]", line, maxsplit=1)[0].strip()
            if pkg_name:
                out["deps"][f"{norm}:{pkg_name}"] = line
        return out

    if name == "Dockerfile" or name.startswith("Dockerfile.") or name.endswith(".Dockerfile"):
        for idx, raw_line in enumerate(text.splitlines(), 1):
            m = re.match(r"^\s*FROM\s+(?:--platform=\S+\s+)?([^\s]+)", raw_line, re.I)
            if m:
                image = m.group(1)
                if image.lower() != "scratch":
                    out["deps"][f"docker:{norm}:L{idx}"] = image
        return out

    if name == "fly.toml" or fnmatch.fnmatch(name, "fly.*.toml"):
        in_env = False
        for idx, raw_line in enumerate(text.splitlines(), 1):
            stripped = raw_line.strip()
            if stripped.startswith("["):
                in_env = stripped == "[env]"
                continue
            if in_env and "=" in stripped and not stripped.startswith("#"):
                k, v = stripped.split("=", 1)
                out["env_configs"][f"{norm}:{k.strip()}"] = (v.strip().strip('"'), idx)
        return out

    if norm.startswith(".github/workflows/") and norm.endswith((".yml", ".yaml")):
        for m in re.finditer(r"\bsecrets\.([A-Z][A-Z0-9_]+)\b", text):
            out["flagged_env_refs"].add(m.group(1))
        return out

    if name.startswith(".env"):
        for idx, raw_line in enumerate(text.splitlines(), 1):
            stripped = raw_line.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                k, v = stripped.split("=", 1)
                var_name = k.strip()
                if re.match(r"^[A-Z][A-Z0-9_]+$", var_name):
                    digest = hashlib.sha256(v.strip().encode("utf-8")).hexdigest()[:12]
                    out["env_configs"][f"{norm}:{var_name}"] = (f"sha256:{digest}", idx)
        return out

    # 2. SQL migrations
    if norm.endswith(".sql"):
        out["sql_ops"] = extract_sql_ops(norm, text)
        return out

    # Skip test, markdown, generated, or agent-skill/static-analyzer tooling files for runtime server extraction
    if (
        is_test_path(norm, repo_config)
        or norm.endswith(".md")
        or is_generated_path(norm, repo_config)
        or norm.startswith((".agents/", ".claude/", "architecture/compiler/", "ratchets/"))
    ):
        return out

    # 3. Env reads & required env vars across source files
    for pat in ENV_READ_PATTERNS:
        for m in pat.finditer(text):
            var = m.group(1)
            if var not in ("NODE_ENV", "CI", "PATH", "HOME", "PWD", "PORT", "TZ"):
                out["env_reads"].add(var)
                if any(tok in var for tok in ("SECRET", "TOKEN", "KEY", "PASSWORD", "PRIVATE", "DSN", "DATABASE_URL")):
                    out["flagged_env_refs"].add(var)
    for m in REQUIRED_ENV_RE.finditer(text):
        var = next((g for g in m.groups() if g), None)
        if var:
            out["env_required"].add(var)

    # 4. Next.js pages & route handlers
    next_info = next_app_route_path(norm)
    if next_info:
        app_name, url_path = next_info
        if norm.endswith(("page.tsx", "page.jsx", "page.ts", "page.js")):
            out["pages"][f"{app_name}:{url_path}"] = {"app": app_name, "url": url_path, "file": norm, "line": 1}
        else:
            for m in NEXT_HANDLER_RE.finditer(text):
                verb = m.group(1)
                ln = line_of_offset(text, m.start())
                key = f"{verb} {app_name}:{url_path}"
                out["routes"][key] = {"method": verb, "path": f"({app_name}) {url_path}", "guards": [], "file": norm, "line": ln}

    # 5. HTTP / RPC routes (TS/JS, Python, Go, Rust, Ruby)
    consts = {m.group(1): m.group(2) for m in STRING_CONST_RE.finditer(text)}
    # File-level auth hints (imports and middleware near the top of the file) are reported for context
    # only. They are NOT merged into each route's guards: an import line added or moved at the top of a
    # router shifts this 4000-char window and used to flag every route in the file as "auth changed".
    file_guards = sorted({m.group(1) for m in AUTH_HINT_RE.finditer(text[:4000])})

    if norm.endswith((".ts", ".tsx", ".js", ".mjs")):
        for m in TS_ROUTE_RE.finditer(text):
            verb = m.group(1).upper()
            route_path = m.group(2) or m.group(3) or consts.get(m.group(4) or "", m.group(4) or "")
            tail = m.group(5) or ""
            guards = sorted({g.group(1) for g in AUTH_HINT_RE.finditer(tail)})
            ln = line_of_offset(text, m.start())
            out["routes"][f"{verb} {route_path}@{norm}"] = {
                "method": verb,
                "path": route_path,
                "guards": guards,
                "file_guards": file_guards[:3],
                "file": norm,
                "line": ln,
            }
        for m in TS_ROUTE_ON_RE.finditer(text):
            verbs = [m.group(1)] if m.group(1) else re.findall(r"[A-Z]+", m.group(2) or "")
            route_path = m.group(3)
            guards = sorted({g.group(1) for g in AUTH_HINT_RE.finditer(m.group(4) or "")})
            ln = line_of_offset(text, m.start())
            for verb in verbs:
                out["routes"][f"{verb} {route_path}@{norm}"] = {
                    "method": verb,
                    "path": route_path,
                    "guards": guards,
                    "file_guards": file_guards[:3],
                    "file": norm,
                    "line": ln,
                }

    elif norm.endswith(".py"):
        for m in PY_ROUTE_RE.finditer(text):
            verb = m.group(2).upper()
            route_path = m.group(3)
            guards = sorted({g.group(1) for g in AUTH_HINT_RE.finditer(m.group(4) or "")})
            ln = line_of_offset(text, m.start())
            out["routes"][f"{verb} {route_path}@{norm}"] = {
                "method": verb,
                "path": route_path,
                "guards": guards,
                "file": norm,
                "line": ln,
            }

    elif norm.endswith(".go"):
        for m in GO_ROUTE_RE.finditer(text):
            route_path = m.group(1)
            ln = line_of_offset(text, m.start())
            out["routes"][f"ROUTE {route_path}@{norm}"] = {
                "method": "HTTP",
                "path": route_path,
                "guards": [],
                "file": norm,
                "line": ln,
            }

    elif norm.endswith(".rs"):
        for m in RUST_ROUTE_RE.finditer(text):
            route_path = m.group(1) or m.group(4)
            verb = (m.group(2) or m.group(3) or "HTTP").upper()
            ln = line_of_offset(text, m.start())
            out["routes"][f"{verb} {route_path}@{norm}"] = {
                "method": verb,
                "path": route_path,
                "guards": [],
                "file": norm,
                "line": ln,
            }

    elif norm.endswith(".rb"):
        for m in RUBY_ROUTE_RE.finditer(text):
            verb = m.group(1).upper()
            route_path = m.group(2)
            ln = line_of_offset(text, m.start())
            out["routes"][f"{verb} {route_path}@{norm}"] = {
                "method": verb,
                "path": route_path,
                "guards": [],
                "file_guards": file_guards[:4],
                "file": norm,
                "line": ln,
            }

    # 6. Drizzle DB schema tables & enums
    if norm.endswith(".ts"):
        for m in DRIZZLE_TABLE_RE.finditer(text):
            var_name, schema_var, table_name = m.group(1), m.group(2), m.group(3)
            brace_idx = text.find("{", m.end() - 1)
            body = balanced_brace_body(text, brace_idx) if brace_idx >= 0 else ""
            cols = {cm.group(1): cm.group(2) for cm in DRIZZLE_COL_RE.finditer(body)}
            qualified = f"{schema_var}.{table_name}" if schema_var else table_name
            out["tables"][qualified] = {
                "name": qualified,
                "export": var_name,
                "columns": cols,
                "file": norm,
                "line": line_of_offset(text, m.start()),
            }
        for m in DRIZZLE_ENUM_RE.finditer(text):
            enum_name = m.group(2)
            vals = re.findall(r"[\"']([^\"']+)[\"']", m.group(3))
            out["enums"][enum_name] = {
                "name": enum_name,
                "values": vals,
                "file": norm,
                "line": line_of_offset(text, m.start()),
            }

    # 6b. Embedded SQLite DDL & Starlette routes in Python modules (including shebang scripts)
    first_line = text.splitlines()[0] if text else ""
    is_python_src = norm.endswith(".py") or (
        not posixpath.splitext(name)[1] and first_line.startswith("#!") and ("python" in first_line or "uv run" in first_line)
    )
    if is_python_src and not is_test_path(norm, repo_config):
        for m in STARLETTE_ROUTE_RE.finditer(text):
            route_path, handler_name, methods_raw = m.group(1), m.group(2), m.group(3)
            verbs = re.findall(r"[\"']([A-Z]+)[\"']", methods_raw or "") or ["GET"]
            ln = line_of_offset(text, m.start())
            for verb in verbs:
                key = f"{verb} {route_path}"
                out["routes"][key] = {
                    "method": verb,
                    "path": route_path,
                    "guards": [handler_name],
                    "file_guards": [],
                    "file": norm,
                    "line": ln,
                }
        for m in re.finditer(r"\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*\(([^;]{1,2000})\)", text, re.I | re.S):
            tname, body_sql = m.group(1), m.group(2)
            ln = line_of_offset(text, m.start())
            cols: dict[str, str] = {}
            for col_line in body_sql.split(","):
                cm = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s+(TEXT|INTEGER|REAL|BLOB|NUMERIC|BOOLEAN|INT)\b", col_line, re.I)
                if cm and cm.group(1).upper() not in ("PRIMARY", "FOREIGN", "UNIQUE", "CHECK", "CONSTRAINT"):
                    cols[cm.group(1)] = cm.group(2).upper()
            out["tables"].setdefault(tname, {
                "name": tname,
                "export": tname,
                "columns": cols,
                "file": norm,
                "line": ln,
            })
        for op in extract_sql_ops(norm, text):
            if op["op"] in ("CREATE TABLE", "DROP TABLE", "ALTER TABLE ADD COLUMN", "ALTER TABLE DROP COLUMN", "ALTER TABLE ALTER COLUMN", "ALTER TABLE RENAME COLUMN"):
                out["sql_ops"].append(op)

    # 7. State lifecycles & status writes
    for m in TRANSITION_TABLE_RE.finditer(text):
        tname = m.group(1)
        tbody = re.sub(r"\s+", " ", m.group(2)).strip()
        out["transitions"][tname] = {
            "name": tname,
            "digest": hashlib.sha256(tbody.encode("utf-8")).hexdigest()[:10],
            "file": norm,
            "line": line_of_offset(text, m.start()),
        }
    for m in LIFECYCLE_WRITE_RE.finditer(text):
        tbl = m.group(1)
        set_body = m.group(2)
        if not re.search(r"\b(?:status|state|lifecycle|phase)\s*:", set_body):
            continue
        ln = line_of_offset(text, m.start())
        window_start = max(0, m.start() - 1200)
        window_end = min(len(text), m.end() + 400)
        enclosing = text[window_start:window_end]
        guarded = bool(LIFECYCLE_GUARD_CALL_RE.search(enclosing)) or bool(
            re.search(rf"\bwhere\([^{{}}]*\b{re.escape(tbl)}\.(?:status|state)\b", enclosing)
        )
        # Normalize outside the f-string: a backslash inside an f-string expression is a SyntaxError
        # before Python 3.12, and r'\\s+' there matched a literal backslash instead of whitespace.
        normalized_body = re.sub(r"\s+", " ", set_body.strip())[:80]
        key = f"{norm}:{tbl}:{normalized_body}"
        out["status_writes"][key] = {
            "table": tbl,
            "guarded": guarded,
            "file": norm,
            "line": ln,
        }

    # 8. Background ticks, poll loops, resident state, CLI commands
    for m in TICK_RE.finditer(text):
        kind = m.group(1) or ("pg-boss" if m.group(3) else "scheduled-job")
        label = m.group(2) or m.group(3) or kind
        ln = line_of_offset(text, m.start())
        window = text[m.start() : min(len(text), m.end() + 500)]
        if kind == "setInterval" and "clearInterval" in window and "finally" in window:
            continue
        is_api = norm.startswith("src/api/") or norm == "src/cli/yukond.ts"
        out["ticks"][f"{norm}:{kind}:{label}:{ln}"] = {
            "kind": kind,
            "label": label,
            "in_api_process": is_api,
            "file": norm,
            "line": ln,
        }
    for m in POLL_LOOP_RE.finditer(text):
        ln = line_of_offset(text, m.start())
        is_api = norm.startswith("src/api/") or norm == "src/cli/yukond.ts"
        out["ticks"][f"{norm}:poll-loop:{ln}"] = {
            "kind": "poll-loop",
            "label": "while-await-timer",
            "in_api_process": is_api,
            "file": norm,
            "line": ln,
        }
    for m in RESIDENT_STATE_RE.finditer(text):
        var_name, coll_kind = m.group(1), m.group(2)
        if re.search(rf"\b{re.escape(var_name)}\.(?:set|add|delete|clear)\s*\(", text):
            ln = line_of_offset(text, m.start())
            out["resident_state"][f"{norm}:{var_name}"] = {
                "name": var_name,
                "collection": coll_kind,
                "file": norm,
                "line": ln,
            }
    for m in CLI_CMD_RE.finditer(text):
        cmd_name = m.group(1)
        ln = line_of_offset(text, m.start())
        out["cli_commands"][f"{norm}:{cmd_name}"] = {
            "command": cmd_name,
            "file": norm,
            "line": ln,
        }

    # 9. Outbound external hosts
    for m in EXTERNAL_URL_RE.finditer(text):
        host = m.group(1).lower()
        if host not in IGNORED_DOC_HOSTS and not host.endswith((".yukon.org", ".vercel.app", ".fly.dev")):
            out["external_hosts"].add(host)

    return out


SQL_STATEMENT_PATTERNS: tuple[tuple[str, re.Pattern[str], bool], ...] = (
    ("DROP TABLE", re.compile(r"\bDROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?([\"`\w.]+)", re.I), True),
    ("DROP VIEW", re.compile(r"\bDROP\s+(?:MATERIALIZED\s+)?VIEW\s+(?:IF\s+EXISTS\s+)?([\"`\w.]+)", re.I), True),
    ("TRUNCATE", re.compile(r"\bTRUNCATE\s+(?:TABLE\s+)?([\"`\w.]+)", re.I), True),
    ("DELETE FROM", re.compile(r"\bDELETE\s+FROM\s+([\"`\w.]+)", re.I), True),
    ("CREATE TABLE", re.compile(r"\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([\"`\w.]+)", re.I), False),
    ("ALTER TABLE DROP COLUMN", re.compile(r"\bALTER\s+TABLE\s+([\"`\w.]+)\s+DROP\s+COLUMN\b", re.I), True),
    ("ALTER TABLE ALTER COLUMN", re.compile(r"\bALTER\s+TABLE\s+([\"`\w.]+)\s+ALTER\s+COLUMN\b", re.I), True),
    ("ALTER TABLE ADD COLUMN", re.compile(r"\bALTER\s+TABLE\s+([\"`\w.]+)\s+ADD\s+COLUMN\b", re.I), False),
    ("ALTER TABLE RENAME COLUMN", re.compile(r"\bALTER\s+TABLE\s+([\"`\w.]+)\s+RENAME\s+COLUMN\b", re.I), True),
    ("CREATE INDEX", re.compile(r"\bCREATE\s+(?:UNIQUE\s+)?INDEX\s+(?!CONCURRENTLY\b)(?:IF\s+NOT\s+EXISTS\s+)?([\"`\w.]+)\s+ON\s+([\"`\w.]+)", re.I), False),
    ("CREATE INDEX CONCURRENTLY", re.compile(r"\bCREATE\s+(?:UNIQUE\s+)?INDEX\s+CONCURRENTLY\s+(?:IF\s+NOT\s+EXISTS\s+)?([\"`\w.]+)\s+ON\s+([\"`\w.]+)", re.I), False),
)


def extract_sql_ops(path: str, text: str) -> list[dict[str, Any]]:
    ops: list[dict[str, Any]] = []
    created_tables: set[str] = set()
    for m in re.finditer(r"\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([\"`\w.]+)", text, re.I):
        created_tables.add(m.group(1).strip('"`'))

    for label, pat, destructive in SQL_STATEMENT_PATTERNS:
        for m in pat.finditer(text):
            target = m.group(1).strip('"`')
            on_table = m.group(2).strip('"`') if m.lastindex and m.lastindex >= 2 else target
            is_hazard = destructive
            hazard_note = "destructive/irreversible or lock-taking DDL/DML" if destructive else ""
            if label == "CREATE INDEX" and on_table not in created_tables:
                is_hazard = True
                hazard_note = f"non-concurrent index on existing table `{on_table}` (takes SHARE lock)"
            ops.append({
                "op": label,
                "target": target,
                "table": on_table,
                "destructive_or_locking": is_hazard,
                "note": hazard_note,
                "file": path,
                "line": line_of_offset(text, m.start()),
            })
    return ops


def diff_architecture(
    repo: Path,
    base_commit: str,
    head_commit: str,
    files: list[ChangedFile],
    repo_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compare extracted architectural constructs at BASE vs HEAD across all changed files."""
    routes_added: list[dict[str, Any]] = []
    routes_removed: list[dict[str, Any]] = []
    routes_guard_changed: list[dict[str, Any]] = []
    pages_added: list[dict[str, Any]] = []
    pages_removed: list[dict[str, Any]] = []
    tables_added: list[dict[str, Any]] = []
    tables_removed: list[dict[str, Any]] = []
    columns_changed: list[dict[str, Any]] = []
    enums_changed: list[dict[str, Any]] = []
    sql_ops_added: list[dict[str, Any]] = []
    transitions_changed: list[dict[str, Any]] = []
    unguarded_status_writes: list[dict[str, Any]] = []
    status_writes_added: list[dict[str, Any]] = []
    ticks_added: list[dict[str, Any]] = []
    ticks_removed: list[dict[str, Any]] = []
    resident_added: list[dict[str, Any]] = []
    cli_added: list[dict[str, Any]] = []
    cli_removed: list[dict[str, Any]] = []
    deps_added: list[dict[str, str]] = []
    deps_removed: list[dict[str, str]] = []
    deps_bumped: list[dict[str, str]] = []
    env_added: set[str] = set()
    env_required_added: set[str] = set()
    env_config_changes: list[dict[str, Any]] = []
    flagged_env_added: set[str] = set()
    external_hosts_added: set[str] = set()

    for cf in files:
        if cf.is_binary:
            continue
        base_path = cf.old_path or cf.path
        base_text = "" if cf.status == "A" else (git_show_text(repo, base_commit, base_path) or "")
        head_text = "" if cf.status == "D" else (git_show_text(repo, head_commit, cf.path) or "")

        b_arch = extract_file_arch(base_path, base_text, repo_config) if base_text else extract_file_arch(base_path, "", repo_config)
        h_arch = extract_file_arch(cf.path, head_text, repo_config) if head_text else extract_file_arch(cf.path, "", repo_config)

        # Routes (keyed within file by method + path)
        b_routes = {(v["method"], v["path"]): v for v in b_arch["routes"].values()}
        h_routes = {(v["method"], v["path"]): v for v in h_arch["routes"].values()}
        for rk, rv in sorted(h_routes.items()):
            if rk not in b_routes:
                routes_added.append(rv)
            elif b_routes[rk]["guards"] != rv["guards"]:
                routes_guard_changed.append({
                    **rv,
                    "before_guards": b_routes[rk]["guards"],
                    "after_guards": rv["guards"],
                })
        for rk, rv in sorted(b_routes.items()):
            if rk not in h_routes:
                routes_removed.append(rv)

        # UI pages
        for pk, pv in sorted(h_arch["pages"].items()):
            if pk not in b_arch["pages"]:
                pages_added.append(pv)
        for pk, pv in sorted(b_arch["pages"].items()):
            if pk not in h_arch["pages"]:
                pages_removed.append(pv)

        # DB tables & columns
        for tk, tv in sorted(h_arch["tables"].items()):
            if tk not in b_arch["tables"]:
                tables_added.append(tv)
            else:
                b_cols = b_arch["tables"][tk]["columns"]
                h_cols = tv["columns"]
                added_c = sorted(c for c in h_cols if c not in b_cols)
                removed_c = sorted(c for c in b_cols if c not in h_cols)
                altered_c = sorted(c for c in h_cols if c in b_cols and h_cols[c] != b_cols[c])
                if added_c or removed_c or altered_c:
                    columns_changed.append({
                        "table": tk,
                        "added": added_c,
                        "removed": removed_c,
                        "altered": altered_c,
                        "file": tv["file"],
                        "line": tv["line"],
                    })
        for tk, tv in sorted(b_arch["tables"].items()):
            if tk not in h_arch["tables"]:
                tables_removed.append(tv)

        # Enums
        for ek, ev in sorted(h_arch["enums"].items()):
            if ek not in b_arch["enums"]:
                enums_changed.append({"enum": ek, "change": "added", "values": ev["values"], "file": ev["file"], "line": ev["line"]})
            elif b_arch["enums"][ek]["values"] != ev["values"]:
                enums_changed.append({
                    "enum": ek,
                    "change": "modified",
                    "before": b_arch["enums"][ek]["values"],
                    "after": ev["values"],
                    "file": ev["file"],
                    "line": ev["line"],
                })

        # SQL migrations (new or edited SQL files, plus embedded Python SQLite DDL)
        if cf.status in ("A", "M") and cf.path.endswith((".sql", ".py")):
            b_ops_sig = {(op["op"], op["target"]) for op in b_arch["sql_ops"]}
            for op in h_arch["sql_ops"]:
                if cf.status == "A" or (op["op"], op["target"]) not in b_ops_sig:
                    sql_ops_added.append(op)

        # Transitions & status writes
        for trk, trv in sorted(h_arch["transitions"].items()):
            if trk not in b_arch["transitions"] or b_arch["transitions"][trk]["digest"] != trv["digest"]:
                transitions_changed.append(trv)
        for swk, swv in sorted(h_arch["status_writes"].items()):
            if swk not in b_arch["status_writes"]:
                status_writes_added.append(swv)
                if not swv["guarded"]:
                    unguarded_status_writes.append(swv)

        # Ticks / background loops / resident state / CLI
        b_ticks_by_sig = {(t["kind"], t["label"]): t for t in b_arch["ticks"].values()}
        h_ticks_by_sig = {(t["kind"], t["label"]): t for t in h_arch["ticks"].values()}
        for tk, tv in sorted(h_ticks_by_sig.items()):
            if tk not in b_ticks_by_sig:
                ticks_added.append(tv)
        for tk, tv in sorted(b_ticks_by_sig.items()):
            if tk not in h_ticks_by_sig:
                ticks_removed.append(tv)

        for rk, rv in sorted(h_arch["resident_state"].items()):
            if rk not in b_arch["resident_state"]:
                resident_added.append(rv)

        for ck, cv in sorted(h_arch["cli_commands"].items()):
            if ck not in b_arch["cli_commands"]:
                cli_added.append(cv)
        for ck, cv in sorted(b_arch["cli_commands"].items()):
            if ck not in h_arch["cli_commands"]:
                cli_removed.append(cv)

        # Package dependencies
        for dk, dv in sorted(h_arch["deps"].items()):
            section, pkg_name = dk.split(":", 1)
            if dk not in b_arch["deps"]:
                deps_added.append({"section": section, "name": pkg_name, "version": dv, "file": cf.path})
            elif b_arch["deps"][dk] != dv:
                deps_bumped.append({"section": section, "name": pkg_name, "before": b_arch["deps"][dk], "after": dv, "file": cf.path})
        for dk, dv in sorted(b_arch["deps"].items()):
            section, pkg_name = dk.split(":", 1)
            if dk not in h_arch["deps"]:
                deps_removed.append({"section": section, "name": pkg_name, "version": dv, "file": cf.path})

        # Env & secrets
        env_added |= (h_arch["env_reads"] - b_arch["env_reads"])
        env_required_added |= (h_arch["env_required"] - b_arch["env_required"])
        flagged_env_added |= (h_arch["flagged_env_refs"] - b_arch["flagged_env_refs"])
        for ek, (ev, eline) in sorted(h_arch["env_configs"].items()):
            is_dotenv = ek.rsplit(":", 1)[0].rsplit("/", 1)[-1].startswith(".env")
            if ek not in b_arch["env_configs"]:
                env_config_changes.append({
                    "key": ek,
                    "change": "added",
                    "value": "<redacted>" if is_dotenv else ev,
                    "line": eline,
                })
            elif b_arch["env_configs"][ek][0] != ev:
                env_config_changes.append({
                    "key": ek,
                    "change": "modified",
                    "before": "<redacted>" if is_dotenv else b_arch["env_configs"][ek][0],
                    "after": "<redacted>" if is_dotenv else ev,
                    "line": eline,
                })
        external_hosts_added |= (h_arch["external_hosts"] - b_arch["external_hosts"])

    return {
        "routes_added": routes_added,
        "routes_removed": routes_removed,
        "routes_guard_changed": routes_guard_changed,
        "pages_added": pages_added,
        "pages_removed": pages_removed,
        "tables_added": tables_added,
        "tables_removed": tables_removed,
        "columns_changed": columns_changed,
        "enums_changed": enums_changed,
        "sql_ops_added": sql_ops_added,
        "transitions_changed": transitions_changed,
        "status_writes_added": status_writes_added,
        "unguarded_status_writes": unguarded_status_writes,
        "ticks_added": ticks_added,
        "ticks_removed": ticks_removed,
        "resident_added": resident_added,
        "cli_added": cli_added,
        "cli_removed": cli_removed,
        "deps_added": deps_added,
        "deps_removed": deps_removed,
        "deps_bumped": deps_bumped,
        "env_added": sorted(env_added),
        "env_required_added": sorted(env_required_added),
        "env_config_changes": env_config_changes,
        "flagged_env_added": sorted(flagged_env_added),
        "external_hosts_added": sorted(external_hosts_added),
    }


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


def verify_pr_body(body_path: Path, report: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if not body_path.is_file():
        return [f"PR body file does not exist: {body_path}"]
    body = body_path.read_text(encoding="utf-8", errors="replace")

    # 1. Required structural headers & visible scope table directly inside `## TL;DR`
    def _strip_hidden(md: str) -> str:
        out = re.sub(r"<!--.*?-->", "", md, flags=re.S)
        out = re.sub(r"<!--.*$", "", out, flags=re.S)
        out = re.sub(r"(?m)^[ \t]*(`{3,}|~{3,})[^\n]*\n.*?(?:^[ \t]*\1[ \t]*$|\Z)", "", out, flags=re.S)
        out = re.sub(r"<details\b[^>]*>.*?</details>", "", out, flags=re.I | re.S)
        out = re.sub(r"<details\b[^>]*>.*$", "", out, flags=re.I | re.S)
        return out

    visible_body = _strip_hidden(body)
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
                        r"^\s*\*\*Review tier:\*\*\s*\*{0,2}\s*Tier\s+([123])\b",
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

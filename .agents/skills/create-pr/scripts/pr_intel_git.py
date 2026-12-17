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

import fnmatch
import json
import posixpath
import re
import subprocess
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
    status_res = run_git(repo, "diff", "--name-status", "-z", "-M", base_commit, head_commit)
    status_map: dict[str, tuple[str, str | None]] = {}
    tokens = status_res.stdout.split("\0")
    idx = 0
    while idx < len(tokens):
        raw_status = tokens[idx]
        if not raw_status:
            idx += 1
            continue
        code = raw_status[0]
        if code in ("R", "C") and idx + 2 < len(tokens):
            old_p, new_p = tokens[idx + 1], tokens[idx + 2]
            status_map[new_p] = (code, old_p)
            idx += 3
        elif idx + 1 < len(tokens):
            status_map[tokens[idx + 1]] = (code, None)
            idx += 2
        else:
            break

    numstat_res = run_git(repo, "diff", "--numstat", "-z", "-M", base_commit, head_commit)
    hunks_by_path = collect_hunk_ranges(repo, base_commit, head_commit)

    files: list[ChangedFile] = []
    ntoks = numstat_res.stdout.split("\0")
    i = 0
    while i < len(ntoks):
        entry = ntoks[i]
        if not entry:
            i += 1
            continue
        parts = entry.split("\t", 2)
        if len(parts) < 3:
            i += 1
            continue
        raw_add, raw_del, raw_path = parts[0], parts[1], parts[2]
        if raw_path == "" and i + 2 < len(ntoks):
            # Rename/copy in `-z` format: "<add>\t<del>\t\0<old>\0<new>\0"
            path = ntoks[i + 2]
            i += 3
        else:
            path = raw_path
            i += 1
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


def _unescape_git_cquote(quoted: str) -> str:
    """Decode a Git C-quoted path (without surrounding double quotes)."""
    raw = bytearray()
    i = 0
    n = len(quoted)
    escapes = {"a": 7, "b": 8, "f": 12, "n": 10, "r": 13, "t": 9, "v": 11, "\\": 92, '"': 34}
    while i < n:
        ch = quoted[i]
        if ch == "\\" and i + 1 < n:
            nxt = quoted[i + 1]
            if nxt in escapes:
                raw.append(escapes[nxt])
                i += 2
                continue
            if i + 3 < n and all(c in "01234567" for c in quoted[i + 1 : i + 4]):
                raw.append(int(quoted[i + 1 : i + 4], 8))
                i += 4
                continue
        raw.extend(ch.encode("utf-8"))
        i += 1
    return raw.decode("utf-8", errors="replace")


def collect_hunk_ranges(repo: Path, base_commit: str, head_commit: str) -> dict[str, list[tuple[int, int]]]:
    diff_res = run_git(repo, "-c", "core.quotepath=off", "diff", "-U0", "-M", base_commit, head_commit)
    ranges: dict[str, list[tuple[int, int]]] = defaultdict(list)
    current_path: str | None = None
    hunk_re = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
    for line in diff_res.stdout.splitlines():
        if line.startswith("diff --git "):
            current_path = None
        elif line.startswith("+++ b/"):
            current_path = line[6:].rstrip("\t")
        elif line.startswith('+++ "') and line.endswith('"'):
            decoded = _unescape_git_cquote(line[5:-1])
            current_path = decoded[2:] if decoded.startswith("b/") else None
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

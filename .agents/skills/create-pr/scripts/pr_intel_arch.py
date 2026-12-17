"""Zero-config BASE vs HEAD architecture extractor for pr_intel."""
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
    ChangedFile,
    git_show_text,
    is_generated_path,
    is_test_path,
)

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



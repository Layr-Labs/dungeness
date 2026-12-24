"""Unified openrsi-problem-v1 package runner for Dungeness.

Spec in, fixed output files out. Loads openrsi-problems tools and problem source
by pinned SHA-256, enforces caller-resolved limits against Docker host capacity
without clamping, isolates the harness on --internal agent_internal, and runs
independent final grading on a frozen candidate snapshot.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import hashlib
import importlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import sys
import tempfile
import time
from typing import Any
import uuid

from dungeness.credential_access import credential_requirements, prepare_credentials
from dungeness.package.candidates import (
    MAX_TOTAL_BYTES,
    candidate_files,
    canonical_json,
    capture_candidate,
    digest_files,
    materialize_retained_candidate,
    read_regular_bytes,
    safe_relative,
)
from dungeness.records import utc_now

REPO_ROOT = Path(__file__).resolve().parents[3]
RUN_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
IMAGE_ID_RE = re.compile(r"sha256:[0-9a-f]{64}")
ENV_NAME_RE = re.compile(r"[A-Z_][A-Z0-9_]*")
LOG_NUMBER_RE = re.compile(r"^(\d+)-.*\.log$")
MAX_INTERACTIVE_SOURCE_BYTES = 32 * 1024 * 1024
GATEWAY_SETTLE_TIMEOUT_SECONDS = 660
VALID_PHASES = ("all", "harness", "final-score")
MAX_SELECTION_BYTES = 16 * 1024
MAX_RETAINED_JSON_BYTES = 64 * 1024 * 1024
RESERVED_SCORER_ENV = frozenset({
    "HOME", "PATH", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "LD_PRELOAD", "LD_LIBRARY_PATH", "PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME",
})
RESERVED_SCORER_PREFIXES = ("OPENRSI_", "DUNGENESS_", "TESTBED_")


def _mapping(val: Any, label: str, allowed: set[str]) -> dict[str, Any]:
    if not isinstance(val, dict):
        raise ValueError(f"{label} must be a JSON object.")
    if unknown := sorted(set(val) - allowed):
        raise ValueError(f"Unknown {label} fields: {', '.join(unknown)}")
    return val


def _int(val: Any, label: str, low: int, high: int | None = None) -> int:
    if type(val) is not int or val < low or (high is not None and val > high):
        raise ValueError(f"{label} must be an integer ({f'{low}..{high}' if high is not None else f'>= {low}'}).")
    return val


def _num(val: Any, label: str, low: float = 0.0) -> float:
    if type(val) not in (int, float) or not math.isfinite(val) or val < low:
        raise ValueError(f"{label} must be a finite number >= {low}.")
    return float(val)


def _abs_path(val: Any, label: str, *, optional: bool = False) -> str | None:
    if val is None and optional:
        return None
    if not isinstance(val, str) or not val or not Path(val).is_absolute() or any(c in val for c in "\0\n\r,"):
        raise ValueError(f"{label} must be a valid absolute path.")
    return val


def _match(val: Any, pat: re.Pattern[str], label: str) -> str:
    if not isinstance(val, str) or not pat.fullmatch(val):
        raise ValueError(f"Invalid {label}.")
    return val


def _validate_final_scorer_env(raw: Any) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("final_scorer_env must be a JSON object mapping env names to strings.")
    result: dict[str, str] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not ENV_NAME_RE.fullmatch(k):
            raise ValueError(f"Invalid final_scorer_env variable name: {k!r}")
        if k in RESERVED_SCORER_ENV or k.startswith(RESERVED_SCORER_PREFIXES):
            raise ValueError(f"Reserved environment variable not allowed in final_scorer_env: {k}")
        if not isinstance(v, str) or "\0" in v:
            raise ValueError(f"Invalid final_scorer_env value for {k}.")
        result[k] = v
    return result


def validate_package_spec(raw: Any) -> dict[str, Any]:
    """Validate and normalize a run-package spec without clamping or rewriting limits."""
    spec = _mapping(raw, "package spec", {
        "schema_version", "run_id", "package", "harness", "resources", "limits",
        "interactive_evaluation", "model_access", "final_scorer_env", "output",
    })
    if type(spec.get("schema_version")) is not int or spec["schema_version"] != 1:
        raise ValueError("package spec schema_version must be 1.")
    run_id = _match(spec.get("run_id"), RUN_ID_RE, "run_id")
    output = _abs_path(spec.get("output"), "output")

    pkg = _mapping(spec.get("package"), "package", {
        "source", "tools", "source_sha256", "tools_sha256", "evaluator_image", "gateway_image", "architecture",
    })
    if pkg.get("architecture") not in {"arm64", "amd64"}:
        raise ValueError("package.architecture must be 'arm64' or 'amd64'.")
    package = {
        "source": _abs_path(pkg.get("source"), "package.source"),
        "tools": _abs_path(pkg.get("tools"), "package.tools"),
        "source_sha256": _match(pkg.get("source_sha256"), SHA256_RE, "package.source_sha256"),
        "tools_sha256": _match(pkg.get("tools_sha256"), SHA256_RE, "package.tools_sha256"),
        "evaluator_image": _match(pkg.get("evaluator_image"), IMAGE_ID_RE, "package.evaluator_image"),
        "gateway_image": None if pkg.get("gateway_image") is None else _match(pkg["gateway_image"], IMAGE_ID_RE, "package.gateway_image"),
        "architecture": pkg["architecture"],
    }

    h = _mapping(spec.get("harness"), "harness", {"source_dir", "image", "entrypoint"})
    h_src, h_entry = _abs_path(h.get("source_dir"), "harness.source_dir", optional=True), h.get("entrypoint")
    if h_entry is not None and (not isinstance(h_entry, list) or not 1 <= len(h_entry) <= 64
                                or any(not isinstance(a, str) or not a or "\0" in a or len(a) > 4096 for a in h_entry)):
        raise ValueError("harness.entrypoint must be a nonempty list of bounded strings.")
    if h_src is None and h_entry is None:
        raise ValueError("harness must provide source_dir and/or entrypoint.")
    harness = {"source_dir": h_src, "image": _match(h.get("image"), IMAGE_ID_RE, "harness.image"),
               "entrypoint": list(h_entry) if h_entry is not None else None}

    res = _mapping(spec.get("resources"), "resources", {"workspace", "evaluator_slot", "system_overhead_mib"})
    ws_raw = _mapping(res.get("workspace"), "resources.workspace", {"cpus", "memory_mib", "storage_mib", "pids", "tmp_mib"})
    ws = {"cpus": _int(ws_raw.get("cpus"), "resources.workspace.cpus", 1),
          "memory_mib": _int(ws_raw.get("memory_mib"), "resources.workspace.memory_mib", 64),
          **{k: _int(ws_raw[k], f"resources.workspace.{k}", lo) for k, lo in (("storage_mib", 256), ("pids", 16), ("tmp_mib", 16)) if ws_raw.get(k) is not None}}
    sl = _mapping(res.get("evaluator_slot"), "resources.evaluator_slot", {"cpus", "memory_mib"})
    resources = {
        "workspace": ws,
        "evaluator_slot": {"cpus": _int(sl.get("cpus"), "resources.evaluator_slot.cpus", 1),
                           "memory_mib": _int(sl.get("memory_mib"), "resources.evaluator_slot.memory_mib", 64)},
        "system_overhead_mib": _int(res.get("system_overhead_mib"), "resources.system_overhead_mib", 0),
    }

    lim = _mapping(spec.get("limits"), "limits", {"max_seconds", "max_model_credits", "max_model_tokens", "final_evaluation_timeout_seconds"})
    final_timeout = _int(lim.get("final_evaluation_timeout_seconds"), "limits.final_evaluation_timeout_seconds", 1)
    limits = {
        "max_seconds": _int(lim.get("max_seconds"), "limits.max_seconds", 1),
        "max_model_credits": _num(lim.get("max_model_credits", 0), "limits.max_model_credits", 0.0),
        "max_model_tokens": None if lim.get("max_model_tokens") is None else _int(lim["max_model_tokens"], "limits.max_model_tokens", 1),
        "final_evaluation_timeout_seconds": final_timeout,
    }
    final_scorer_env = _validate_final_scorer_env(spec.get("final_scorer_env"))

    raw_ie = spec.get("interactive_evaluation")
    ie = _mapping({} if raw_ie is None else raw_ie, "interactive_evaluation", {
        "enabled", "mode", "max_parallel", "max_waiters", "submissions_limit",
        "timeout_seconds", "max_source_bytes", "require_explicit_selection",
    })
    if (
        type(ie.get("enabled", False)) is not bool
        or ie.get("mode", "score") not in {"score", "dev", "research"}
        or type(ie.get("require_explicit_selection", False)) is not bool
    ):
        raise ValueError("Invalid interactive_evaluation.enabled, mode, or require_explicit_selection.")
    interactive = {
        "enabled": ie.get("enabled", False), "mode": ie.get("mode", "score"),
        "max_parallel": _int(ie.get("max_parallel", 1), "interactive_evaluation.max_parallel", 1, 16),
        "max_waiters": _int(ie.get("max_waiters", 16), "interactive_evaluation.max_waiters", 0, 32),
        "submissions_limit": _int(ie.get("submissions_limit", 200), "interactive_evaluation.submissions_limit", 0),
        "timeout_seconds": final_timeout if ie.get("timeout_seconds") is None else _int(ie["timeout_seconds"], "interactive_evaluation.timeout_seconds", 1),
        "max_source_bytes": _int(ie.get("max_source_bytes", MAX_INTERACTIVE_SOURCE_BYTES),
                                 "interactive_evaluation.max_source_bytes", 1, MAX_INTERACTIVE_SOURCE_BYTES),
        "require_explicit_selection": ie.get("require_explicit_selection", False),
    }
    # Rule 6 (code-enforced): refuse interactive runs carrying held-out grading
    # secrets unless split dev/final evaluation is explicitly declared (mode == "dev").
    if interactive["enabled"] and final_scorer_env and interactive["mode"] != "dev":
        raise ValueError("Refusing interactive evaluation when final_scorer_env carries held-out grading secrets.")

    raw_ma = spec.get("model_access")
    ma = _mapping({"mode": "offline"} if raw_ma is None else raw_ma, "model_access", {
        "mode", "primary_model", "allowed_models", "max_parallel_requests", "model_request_timeout_seconds",
        "provider_env", "credentials_file", "codex_auth_file", "access_selection", "pricing_file",
        "openrouter_inference_only", "model_https_proxy",
    })
    mode = ma.get("mode", "offline")
    if mode not in {"offline", "live"} or type(ma.get("openrouter_inference_only", False)) is not bool:
        raise ValueError("Invalid model_access mode or flags.")
    if ma.get("access_selection") is not None and not isinstance(ma["access_selection"], dict):
        raise ValueError("model_access.access_selection must be a JSON object.")
    proxy = ma.get("model_https_proxy")
    if proxy is not None and (not isinstance(proxy, str) or not proxy):
        raise ValueError("model_access.model_https_proxy must be a non-empty string.")
    primary, raw_allowed, allowed = ma.get("primary_model"), ma.get("allowed_models"), []
    if mode == "live":
        if not isinstance(primary, dict) or any(not isinstance(primary.get(k), str) or not primary.get(k) for k in ("provider", "name")):
            raise ValueError("model_access.primary_model requires non-empty provider and name in live mode.")
        effort = primary.get("reasoning_effort", "none")
        if not isinstance(effort, str) or not effort:
            raise ValueError("model_access.primary_model.reasoning_effort must be a non-empty string.")
        primary = {"provider": primary["provider"], "name": primary["name"], "reasoning_effort": effort}
        if not isinstance(raw_allowed, list) or not raw_allowed or any(
            not isinstance(p, list) or len(p) != 2 or not all(isinstance(x, str) and x for x in p) for p in raw_allowed
        ):
            raise ValueError("model_access.allowed_models must be a non-empty list of [provider, model] pairs.")
        allowed = [[p[0], p[1]] for p in raw_allowed]
        if [primary["provider"], primary["name"]] not in allowed or limits["max_model_credits"] <= 0:
            raise ValueError("Live mode requires primary_model in allowed_models and max_model_credits > 0.")
    else:
        if primary is not None and (not isinstance(primary, dict) or primary.get("provider") not in {None, "none"}):
            raise ValueError("model_access.primary_model must be null or provider='none' in offline mode.")
        primary = None
        if raw_allowed not in (None, []):
            raise ValueError("model_access.allowed_models must be empty in offline mode.")
    if (mode == "live" or interactive["enabled"]) and package["gateway_image"] is None:
        raise ValueError("package.gateway_image is required when mode is 'live' or interactive_evaluation is enabled.")

    req_t = ma.get("model_request_timeout_seconds")
    model_access = {
        "mode": mode, "primary_model": primary, "allowed_models": allowed,
        "max_parallel_requests": _int(ma.get("max_parallel_requests", 2), "model_access.max_parallel_requests", 1, 64),
        "model_request_timeout_seconds": None if req_t is None else _num(req_t, "model_access.model_request_timeout_seconds", 1.0),
        **{k: _abs_path(ma.get(k), f"model_access.{k}", optional=True)
           for k in ("provider_env", "credentials_file", "codex_auth_file", "pricing_file")},
        "access_selection": ma.get("access_selection"),
        "openrouter_inference_only": ma.get("openrouter_inference_only", False),
        "model_https_proxy": proxy,
    }
    return {
        "schema_version": 1, "run_id": run_id, "package": package, "harness": harness,
        "resources": resources, "limits": limits, "interactive_evaluation": interactive,
        "model_access": model_access, "final_scorer_env": final_scorer_env,
        "output": output,
    }


def tools_digest(tools_root: Path | str) -> str:
    """Hash executable openrsi-problems tools before importing any module."""
    root = Path(tools_root)
    scripts = sorted((root / "script").glob("*.py"))
    if not scripts:
        raise ValueError(f"Problem runtime tools script/ directory is missing or empty: {root}")
    upstream = root / "tools/problem-publisher"
    hashes: dict[str, str] = {}
    for path in [*scripts, *sorted((upstream / "shared").glob("*.py")), upstream / "publisher/publish.py"]:
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Problem runtime tools must be regular pinned files: {path}")
        hashes[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashlib.sha256(canonical_json(hashes)).hexdigest()


def load_verified_tools(tools_root: Path | str, expected_sha256: str):
    """Verify tools_sha256 BEFORE importing problem, problem_check, and check_contract."""
    actual = tools_digest(tools_root)
    if actual != expected_sha256:
        raise ValueError(f"Prepared problem tools digest mismatch (expected {expected_sha256}, got {actual}).")
    scripts_dir = str((Path(tools_root) / "script").resolve())
    if scripts_dir in sys.path:
        sys.path.remove(scripts_dir)
    sys.path.insert(0, scripts_dir)
    for mod in ("problem", "problem_check", "check_contract", "problem_delivery", "local_execution", "protected_stages"):
        existing = sys.modules.get(mod)
        existing_file = getattr(existing, "__file__", None) if existing is not None else None
        if existing_file and not str(Path(existing_file).resolve()).startswith(scripts_dir + os.sep):
            del sys.modules[mod]
    return (importlib.import_module("problem"), importlib.import_module("problem_check"),
            importlib.import_module("check_contract"))


def load_verified_source(author, source_path: Path | str, snapshot_dir: Path, expected_sha256: str) -> dict[str, Any]:
    """Verify source_sha256, freeze snapshot_dir, and validate problem definition."""
    files = author.source_files(Path(source_path))
    if (identity := author.digest(files)) != expected_sha256:
        raise ValueError(f"Problem source digest mismatch (expected {expected_sha256}, got {identity}).")
    author.copy_files(files, snapshot_dir)
    if (snapshot_dir / "checks.json").exists():
        definition, _, captured = author.validate(snapshot_dir)
        if author.digest(captured) != expected_sha256:
            raise ValueError("Captured source snapshot does not match source_sha256.")
        return definition
    captured = author.source_files(snapshot_dir)
    if author.digest(captured) != expected_sha256:
        raise ValueError("Captured source snapshot does not match source_sha256.")
    author.validate_constraints(snapshot_dir)
    author.validate_presentation(snapshot_dir)
    defn = author.json_read(snapshot_dir / "definition.json")
    if (not isinstance(defn, dict) or set(defn) != {"id", "release", "title", "description", "evaluator"}
            or any(not isinstance(defn[k], str) or not author.IDENTIFIER.fullmatch(defn[k]) for k in ("id", "release"))
            or any(not isinstance(defn[k], str) or not 0 < len(defn[k].encode()) <= m for k, m in (("title", 512), ("description", 16384)))):
        raise ValueError("Invalid definition.json metadata.")
    ev = defn["evaluator"]
    if not isinstance(ev, dict) or not {"candidate_path", "build", "score"} <= set(ev) or set(ev) - {"candidate_path", "build", "score", "dev_score", "research"}:
        raise ValueError("Unsupported evaluator definition.")
    author.relative(ev["candidate_path"])
    for key in ("build", "score", *(("dev_score",) if "dev_score" in ev else ()), *(("research",) if "research" in ev else ())):
        author.command_args(ev[key])
    if "content/problem/description.md" not in captured or any(
        n.startswith("content/") and not n.startswith(("content/problem/", "content/workspace/")) for n in captured
    ):
        raise ValueError("Invalid or missing problem content paths.")
    return defn


def validate_interactive_policy(definition: dict[str, Any], spec: dict[str, Any]) -> None:
    """Enforce Rules 5 and 6 for opt-in interactive evaluation (strict, no override)."""
    ie = spec["interactive_evaluation"]
    if not ie["enabled"]:
        return
    if spec.get("final_scorer_env") and ie["mode"] != "dev":
        raise ValueError("Refusing interactive evaluation when final_scorer_env carries held-out grading secrets.")
    if definition.get("evaluator", {}).get("research"):
        raise ValueError("Interactive evaluation refused: problem declares evaluator.research; never substitute final score.py.")
    if ie["mode"] not in {"score", "dev"}:
        raise ValueError(f"Unsupported interactive_evaluation.mode: {ie['mode']!r}.")


def validate_host_capacity(
    spec: dict[str, Any], env: dict[str, Any], actual: dict[str, Any], contract, *, phase: str = "all"
) -> dict[str, int]:
    """Validate resolved numeric limits against Docker host capacity without clamping."""
    stages = env["limits"]["candidate"]["timeout_seconds"] + env["limits"]["scorer"]["timeout_seconds"]
    if spec["limits"]["final_evaluation_timeout_seconds"] < stages:
        raise ValueError(f"final_evaluation_timeout_seconds ({spec['limits']['final_evaluation_timeout_seconds']}s) is shorter than declared stages ({stages}s).")
    ie = spec["interactive_evaluation"]
    if phase in {"all", "harness"} and ie["enabled"] and ie["timeout_seconds"] < stages:
        raise ValueError(f"interactive_evaluation.timeout_seconds ({ie['timeout_seconds']}s) is shorter than declared stages ({stages}s).")
    if issues := contract.compatibility(env, actual):
        raise ValueError("; ".join(issues))

    ws, slot = spec["resources"]["workspace"], spec["resources"]["evaluator_slot"]
    declared = contract.per_slot_evaluator(env["limits"], env.get("protected_stages") or {})
    if slot["cpus"] < declared["cpus"] or slot["memory_mib"] < declared["memory_mib"]:
        raise ValueError(
            f"resources.evaluator_slot ({slot['cpus']} CPUs, {slot['memory_mib']} MiB) is smaller than "
            f"the problem's declared per-slot requirement ({declared['cpus']} CPUs, {declared['memory_mib']} MiB)."
        )
    overhead = spec["resources"]["system_overhead_mib"]
    if phase == "final-score":
        req_cpus = slot["cpus"]
        req_mem = slot["memory_mib"] + overhead
    elif ie["enabled"]:
        req_cpus = ws["cpus"] + ie["max_parallel"] * slot["cpus"]
        req_mem = ws["memory_mib"] + ie["max_parallel"] * slot["memory_mib"] + overhead
    else:
        req_cpus = max(ws["cpus"], slot["cpus"])
        req_mem = max(ws["memory_mib"], slot["memory_mib"]) + overhead
    hc, hm = actual.get("cpus"), actual.get("memory_mib")
    if type(hc) is not int or type(hm) is not int or hc < req_cpus or hm < req_mem:
        raise ValueError(f"Insufficient Docker host capacity: requires {req_cpus} CPUs and {req_mem} MiB; host has {hc} CPUs and {hm} MiB.")
    return {"cpus": req_cpus, "memory_mib": req_mem}


def inspect_image(author, image: str, architecture: str) -> None:
    val = json.loads(author.docker("image", "inspect", image))[0]
    if val.get("Id") != image or val.get("Os") != "linux" or val.get("Architecture") != architecture or val.get("Config", {}).get("Volumes"):
        raise ValueError(f"Prepared runtime image {image} is missing, wrong architecture, or declares VOLUME.")


def resolve_harness_entrypoint(author, harness_spec: dict[str, Any]) -> list[str]:
    entry = harness_spec.get("entrypoint")
    if entry is None:
        manifest = author.json_read(Path(harness_spec["source_dir"]) / "harness.json")
        execution = manifest.get("execution") if isinstance(manifest, dict) else None
        if not isinstance(execution, dict) or "entrypoint" not in execution:
            raise ValueError("Harness manifest missing execution.entrypoint.")
        entry = execution["entrypoint"]
    author.command_args(entry)
    return list(entry)


def _load_gateway_model_access():
    gateway_dir = str(REPO_ROOT / "services/gateway")
    if gateway_dir not in sys.path:
        sys.path.insert(0, gateway_dir)
    return importlib.import_module("model_access")


def _collect_supplied_credentials(ma: dict[str, Any]) -> dict[str, str]:
    supplied: dict[str, str] = {}

    def _add(items) -> None:
        for k, v in items:
            if isinstance(k, str) and isinstance(v, str):
                supplied[k] = v
                if not k.startswith(("TESTBED_", "DUNGENESS_")):
                    supplied.setdefault(f"TESTBED_{k}", v)

    if ma.get("provider_env"):
        from dotenv import dotenv_values
        p = Path(ma["provider_env"])
        if p.is_symlink() or not p.is_file():
            raise ValueError("model_access.provider_env must be an existing regular file.")
        _add(dotenv_values(p).items())
    if ma.get("credentials_file"):
        p = Path(ma["credentials_file"])
        raw = read_regular_bytes(p, 128 * 1024)
        try:
            doc = json.loads(raw) if raw is not None else None
        except (ValueError, UnicodeError):
            doc = None
        if not isinstance(doc, dict):
            raise ValueError(f"Credential file is unavailable or invalid: {p.name}")
        _add(doc.items())
    if ma.get("codex_auth_file"):
        supplied["DUNGENESS_CODEX_AUTH_FILE"] = ma["codex_auth_file"]
    return supplied


def is_strict_retention(interactive: dict[str, Any]) -> bool:
    """Return True when passing interactive candidates must fit in retained storage."""
    return interactive.get("mode") == "dev" or bool(interactive.get("require_explicit_selection", False))


def build_gateway_environment(spec: dict[str, Any], *, env: dict[str, Any], evaluator_port: int | None = None) -> dict[str, str]:
    """Build non-secret environment variables for the Dungeness gateway container."""
    ma, limits = spec["model_access"], spec["limits"]
    result = {
        "HOME": "/tmp", "TESTBED_RUN_ID": spec["run_id"], "TESTBED_USAGE_DIR": "/usage",
        "MAX_SEARCHES": "0", "MAX_FETCHES": "0", "TESTBED_CAPTURE_PROMPTS": "",
    }
    if ma["mode"] == "live":
        providers = {p[0] for p in ma["allowed_models"]}
        # Match dungeness run (compiler.py): actual-spend admission keeps bounded requests off
        # by default; never inject max_output_tokens for openai-chatgpt (Codex rejects it).
        bounded = "1" if limits["max_model_tokens"] is not None and "openai-chatgpt" not in providers else "0"
        result.update({
            "MAX_MODEL_USD": str(limits["max_model_credits"]),
            "MAX_MODEL_TOKENS": str(limits["max_model_tokens"] or ""),
            "MAX_MODEL_REQUESTS": "1000000",
            "DUNGENESS_ALLOWED_MODELS": json.dumps(ma["allowed_models"]),
            "DUNGENESS_REQUIRE_MODEL_ALLOWLIST": "1",
            "DUNGENESS_BOUNDED_REQUESTS": bounded,
            "DUNGENESS_MAX_PARALLEL_REQUESTS": str(ma["max_parallel_requests"]),
            "DUNGENESS_REQUEST_RESERVATION_USD": "0.1",
            "DUNGENESS_MODEL_REQUEST_TIMEOUT_SECONDS": str(ma["model_request_timeout_seconds"] or min(3600, limits["max_seconds"])),
            "DUNGENESS_CREDENTIALS_FILE": "/run/dungeness/credentials.json",
            **({"DUNGENESS_ACCESS_SELECTION": json.dumps(ma["access_selection"])} if ma.get("access_selection") else {}),
            **({"MODEL_PRICING_PATH": "/run/dungeness/pricing.yaml"} if ma.get("pricing_file") else {}),
            **({"DUNGENESS_OPENROUTER_INFERENCE_ONLY": "1"} if ma.get("openrouter_inference_only") else {}),
            **({"DUNGENESS_MODEL_HTTPS_PROXY": ma["model_https_proxy"]} if ma.get("model_https_proxy") else {}),
        })
    else:
        result.update({
            "MAX_MODEL_USD": "0", "MAX_MODEL_TOKENS": "", "MAX_MODEL_REQUESTS": "0",
            "DUNGENESS_REQUIRE_MODEL_ALLOWLIST": "0", "DUNGENESS_MAX_PARALLEL_REQUESTS": "1",
            "DUNGENESS_MODEL_REQUEST_TIMEOUT_SECONDS": "60",
        })
    if evaluator_port is not None:
        ie = spec["interactive_evaluation"]
        strict_retention = is_strict_retention(ie)
        result.update({
            "DUNGENESS_EVALUATOR_PORT": str(evaluator_port),
            "DUNGENESS_MAX_SUBMISSIONS": str(ie["submissions_limit"]),
            "DUNGENESS_MAX_PARALLEL_EVALUATIONS": str(ie["max_parallel"]),
            "DUNGENESS_EVALUATOR_MAX_WAITERS": str(ie["max_waiters"]),
            "DUNGENESS_EVALUATOR_DIRECTION": str(env.get("score", {}).get("direction", "minimize")),
            "DUNGENESS_EVALUATOR_TIMEOUT_SECONDS": str(ie["timeout_seconds"]),
            "DUNGENESS_EVALUATOR_MAX_SOURCE_BYTES": str(ie["max_source_bytes"]),
            "DUNGENESS_EVALUATOR_ALLOW_NULL_RETAINED": "0" if strict_retention else "1",
        })
    return result


def gateway_model_url(ma: dict[str, Any]) -> str | None:
    if ma["mode"] != "live":
        return None
    provider = ma["primary_model"]["provider"]
    ma_mod = _load_gateway_model_access()
    routes = ma_mod.MODEL_ACCESS
    if ma.get("access_selection"):
        from access_selection import resolve_routes
        routes = resolve_routes(ma_mod.DEFAULT_MODEL_ACCESS, ma["access_selection"])
    if provider not in routes:
        raise ValueError(f"Unknown model access provider: {provider!r}")
    cfg = routes[provider]
    return f"http://gateway:8080/model/{cfg.get('gateway_route', provider)}/{'v1beta' if cfg.get('transport') == 'google-generate-content' else 'v1'}"


def make_final_score_engine(checks_module, author, env: dict[str, Any], output: Path, *,
                            final_scorer_env: dict[str, str], deadline_seconds: int):
    """DockerChecks subclass injecting final_scorer_env strictly on /output final grading."""
    class FinalScoreEngine(checks_module.DockerChecks):
        def __init__(self) -> None:
            output_path = Path(output)
            logs_dir = output_path / "logs"
            if logs_dir.is_symlink():
                raise ValueError("Output logs path cannot be a symlink.")
            if logs_dir.exists():
                if not logs_dir.is_dir():
                    raise ValueError("Output logs path must be a directory.")
                # DockerChecks.__init__ calls self.logs.mkdir() without exist_ok=True.
                # Initialize against a fresh scratch dir so every base attribute is set
                # cleanly, then rebind output/logs and advance log_count past Phase 1 logs.
                with tempfile.TemporaryDirectory(prefix="dungeness-logs-init-") as init_dir:
                    super().__init__(author, env, Path(init_dir))
                self.output = output_path
                self.logs = logs_dir
                highest = int(getattr(self, "log_count", 0) or 0)
                for entry in logs_dir.iterdir():
                    match = LOG_NUMBER_RE.match(entry.name)
                    if match is not None:
                        highest = max(highest, int(match.group(1)))
                self.log_count = highest
            else:
                super().__init__(author, env, output_path)
            self._final_scorer_env, self._final_grading_active, self._deadline = dict(final_scorer_env), False, None

        def begin_final_grading(self) -> None:
            self._final_grading_active, self._deadline = True, time.monotonic() + float(deadline_seconds)

        def end_final_grading(self) -> None:
            self._final_grading_active, self._deadline = False, None

        def command(self, label, args, timeout):
            if self._deadline is not None:
                rem = self._deadline - time.monotonic()
                if rem <= 0:
                    raise self.author.CheckError(f"Timed out after {deadline_seconds}s: final evaluation deadline reached")
                timeout = min(float(timeout), max(1.0, rem))
            return super().command(label, args, timeout)

        def run(self, image, argv, mounts, workdir, env=None, user="10000:10000"):
            if self._final_grading_active and workdir == "/output" and self._final_scorer_env:
                base_env = dict(env or {})
                if overlap := sorted(set(base_env) & set(self._final_scorer_env)):
                    raise ValueError("final_scorer_env collides with trusted scorer runtime environment: " + ", ".join(overlap))
                return super().run(image, argv, mounts, workdir, {**self._final_scorer_env, **base_env}, user)
            return super().run(image, argv, mounts, workdir, env, user)

    return FinalScoreEngine()


def wait_container_healthy(author, container: str, probe: str, label: str, *, timeout_seconds: float = 30.0) -> None:
    deadline = time.monotonic() + timeout_seconds
    while True:
        if author.run_command(["docker", "exec", container, "python", "-c", probe], timeout=5)[0] == 0:
            return
        try:
            state = json.loads(author.docker("inspect", "--format", "{{json .State}}", container))
        except Exception:
            state = None
        if isinstance(state, dict) and not state.get("Running"):
            raise RuntimeError(f"{label} exited unexpectedly before becoming healthy (exit {state.get('ExitCode')}).")
        if time.monotonic() >= deadline:
            raise RuntimeError(f"{label} failed its startup health check.")
        time.sleep(0.25)


def hardened_container_args(name: str, arch: str, network: str, *, alias: str | None = None,
                            memory: str, cpus: str, tmp_size: str, workdir: str,
                            mounts: list[tuple[str, str, bool]], env_vars: dict[str, str]) -> list[str]:
    args = [
        "create", "--name", name, "--platform", "linux/" + arch, "--network", network,
        *(["--network-alias", alias] if alias else []),
        "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--sysctl", "net.ipv4.ip_forward=0", "--sysctl", "net.ipv6.conf.all.forwarding=0",
        "--pids-limit", "128", "--memory", memory, "--memory-swap", memory, "--cpus", cpus,
        "--user", f"{os.getuid()}:{os.getgid()}", "--log-driver", "none", "--no-healthcheck",
        "--ulimit", "core=0", "--tmpfs", f"/tmp:rw,noexec,nosuid,nodev,size={tmp_size}", "--workdir", workdir,
    ]
    for src, dst, writable in mounts:
        if "," in src:
            raise ValueError("Container mount paths must not contain commas.")
        args += ["--mount", f"type=bind,src={src},dst={dst}" + ("" if writable else ",readonly")]
    # Match the Compose runner: Docker's client config may inject build proxies.
    # Runtime clients must reach loopback and internal services directly; only
    # the gateway's explicit DUNGENESS_MODEL_HTTPS_PROXY controls model egress.
    runtime_env = dict(env_vars)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        runtime_env[name] = ""
    runtime_env.update({"NO_PROXY": "*", "no_proxy": "*"})
    for k, v in runtime_env.items():
        args += ["--env", f"{k}={v}"]
    return args


def _wait_gateway_settled(author, usage_dir: Path) -> dict[str, Any]:
    deadline = time.monotonic() + GATEWAY_SETTLE_TIMEOUT_SECONDS
    while True:
        summary = author.json_read(usage_dir / "summary.json")
        state = summary.get("usage", {}).get("model_accounting_state")
        if state == "settled":
            return summary
        if state != "pending" or time.monotonic() >= deadline:
            raise RuntimeError("Model accounting is incomplete; no graded result will be issued.")
        time.sleep(0.25)


def _create_interactive_session(*, spec, author, checks, env, definition, stage, architecture, problem_network):
    from dungeness.package.engine import InteractiveEvalSession

    return InteractiveEvalSession(
        spec=spec, author=author, checks=checks, env=env, definition=definition,
        stage=stage, architecture=architecture, problem_network=problem_network,
    )


def _cleanup_docker(author, *, session=None, containers=(), networks=()) -> None:
    errors: list[str] = []
    for action in (
        *([session.shutdown] if session is not None else []),
        *[lambda c=c: author.docker("rm", "-f", c) for c in containers if c],
        *[lambda n=n: author.docker("network", "rm", n) for n in networks if n],
    ):
        try:
            action()
        except Exception as err:
            errors.append(str(err))
    if errors:
        raise RuntimeError("Package runtime cleanup failed: " + "; ".join(errors))


def _run_harness_phase(*, author, checks, engine, spec: dict[str, Any], source: Path,
                       definition: dict[str, Any], env: dict[str, Any], stage: Path,
                       output: Path) -> tuple[Path, dict[str, Any], dict[str, Any]]:
    package, ma, limits, ie = spec["package"], spec["model_access"], spec["limits"], spec["interactive_evaluation"]
    live = ma["mode"] == "live"
    need_gateway = live or ie["enabled"]
    relative = safe_relative(definition["evaluator"]["candidate_path"])
    entrypoint = resolve_harness_entrypoint(author, spec["harness"])

    workspace = author.writable(stage / "workspace")
    if (source / "content/workspace").exists():
        author.copy_files(author.source_files(source / "content/workspace"), workspace)
        for path in workspace.rglob("*"):
            path.chmod(0o777 if path.is_dir() else 0o666)

    gateway_url = gateway_model_url(ma) if live else None
    eval_url = "http://gateway:8080/evaluator" if ie["enabled"] else None
    primary = ma.get("primary_model") or {"provider": "none", "name": "none", "reasoning_effort": "none"}
    task_path = stage / "task.json"
    author.write_json(task_path, {
        "problem": {"id": definition["id"], "release": definition["release"], "files": "/problem"},
        "workspace": "/workspace/repo", "candidate_paths": [relative],
        "gateway": gateway_url, "model": primary["name"] if live else "none",
        "reasoning_effort": primary["reasoning_effort"] if live else "none",
        "evaluation": (
            {"interactive": True, "mode": ie["mode"], "command": "/run/openrsi/evaluate", "url": eval_url,
             "endpoints": {"status": f"{eval_url}/status", "score": f"{eval_url}/score",
                           "select_final": f"{eval_url}/select-final"},
             "require_explicit_selection": ie.get("require_explicit_selection", False),
             "max_parallel_evaluations": ie["max_parallel"], "submissions_limit": ie["submissions_limit"],
             "timeout_seconds": ie["timeout_seconds"]}
            if ie["enabled"] else {"interactive": False, "command": None}
        ),
        "budget": {
            "max_tokens": limits["max_model_tokens"],
            "max_cost_microusd": round(limits["max_model_credits"] * 1_000_000) if live else 0,
            "max_elapsed_ms": limits["max_seconds"] * 1000,
        },
    })

    usage_dir = output / "usage"
    usage_dir.mkdir(mode=0o700, exist_ok=True)
    agent_net = problem_net = gw_name = harness_name = session = None

    with ExitStack() as stack:
        try:
            if need_gateway:
                agent_net = "dungeness-pkg-agent-" + uuid.uuid4().hex
                author.docker("network", "create", "--internal", agent_net)
            if ie["enabled"]:
                problem_net = "dungeness-pkg-problem-" + uuid.uuid4().hex
                author.docker("network", "create", "--internal", problem_net)
                session = _create_interactive_session(
                    spec=spec, author=author, checks=checks, env=env, definition=definition,
                    stage=stage, architecture=package["architecture"], problem_network=problem_net,
                )
                session.start()
            if need_gateway:
                gw_name = "dungeness-pkg-gateway-" + uuid.uuid4().hex
                gw_env = build_gateway_environment(spec, env=env, evaluator_port=session.port if session else None)
                gw_mounts: list[tuple[str, str, bool]] = [(str(usage_dir), "/usage", True)]
                if live:
                    reqs = credential_requirements(sorted({p[0] for p in ma["allowed_models"]}), ma.get("access_selection"))
                    paths, _ = stack.enter_context(prepare_credentials(reqs, _collect_supplied_credentials(ma)))
                    gw_mounts.append((paths["DUNGENESS_CREDENTIALS_FILE"], "/run/dungeness/credentials.json", False))
                    for name, fspec in reqs["files"].items():
                        gw_mounts.append((paths[name], fspec["mount_path"], False))
                        gw_env[fspec["gateway_env"]] = fspec["mount_path"]
                    if ma.get("pricing_file"):
                        gw_mounts.append((ma["pricing_file"], "/run/dungeness/pricing.yaml", False))
                gw_args = hardened_container_args(
                    gw_name, package["architecture"], "bridge" if live else agent_net,
                    alias=None if live else "gateway", memory="1g", cpus="2", tmp_size="128m",
                    workdir="/app", mounts=gw_mounts, env_vars=gw_env,
                )
                author.docker(*gw_args, "--entrypoint", "python", package["gateway_image"], "/app/gateway.py")
                if live:
                    author.docker("network", "connect", "--alias", "gateway", agent_net, gw_name)
                if problem_net is not None:
                    author.docker("network", "connect", problem_net, gw_name)
                author.docker("start", gw_name)
                wait_container_healthy(
                    author, gw_name,
                    "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=1)",
                    "Dungeness gateway",
                )

            ws_limits = {**env["limits"]["harness"], **spec["resources"]["workspace"], "timeout_seconds": limits["max_seconds"]}
            harness_env = {
                "OPENRSI_TASK": "/run/task.json", "OPENRSI_WORKSPACE": "/workspace/repo",
                "CANDIDATE_PATH": "/workspace/repo/" + relative,
                "DUNGENESS_AGENT_TIMEOUT_SEC": str(limits["max_seconds"]),
                "DUNGENESS_AGENT_DEADLINE_EPOCH": str(time.time() + limits["max_seconds"]),
                **({"TESTBED_GATEWAY_URL": "http://gateway:8080"} if need_gateway else {}),
                **({"OPENAI_BASE_URL": gateway_url, "OPENAI_API_KEY": "testbed",
                    "ANTHROPIC_BASE_URL": gateway_url.removesuffix("/v1"), "ANTHROPIC_API_KEY": "testbed",
                    **({"ANTHROPIC_AUTH_TOKEN": "testbed"} if primary["provider"] == "claude-subscription" else {})}
                   if live and gateway_url else {}),
                **({"DEV_SCORER_URL": eval_url, "OPENRSI_EVALUATE_URL": eval_url,
                    "OPENRSI_EVALUATE_TIMEOUT_SECONDS": str(max(limits["max_seconds"], ie["timeout_seconds"], 1) + 600)}
                   if session is not None else {}),
            }
            mounts: list[tuple[Path, str, bool]] = [
                (workspace, "/workspace/repo", True), (task_path, "/run/task.json", False),
                (source / "content/problem", "/problem", False),
                *([(session.cli_dir, "/run/openrsi", False)] if session is not None else []),
            ]
            harness_name = engine.create(
                spec["harness"]["image"], entrypoint, mounts, "/workspace/repo",
                ws_limits, harness_env, network=agent_net or "none",
            )
            started_at, started_mono, timed_out = utc_now(), time.monotonic(), False
            try:
                engine.command("harness", ["docker", "start", "-a", harness_name], limits["max_seconds"])
            except author.CheckError as error:
                if not str(error).startswith("Timed out"):
                    raise
                timed_out = True
            finished_at = utc_now()
            author.docker("stop", "--time", "1", harness_name)
            if session is not None:
                session.shutdown()
                session = None
            state = json.loads(author.docker("inspect", "--format", "{{json .State}}", harness_name))
            if state.get("Running") or state.get("Error"):
                raise RuntimeError("Harness did not stop cleanly; candidate capture refused.")
            harness_meta = {
                "run_id": spec["run_id"],
                "exit_code": state["ExitCode"], "timed_out": timed_out, "started_at": started_at,
                "finished_at": finished_at, "elapsed_ms": max(0, round((time.monotonic() - started_mono) * 1000)),
            }
            author.write_json(output / "harness.json", harness_meta)

            if need_gateway:
                summary = _wait_gateway_settled(author, usage_dir)
            else:
                summary = {
                    "run_id": spec["run_id"],
                    "usage": {"searches": 0, "fetches": 0, "model_requests": 0, "model_tokens": 0,
                              "model_usd": 0.0, "normalized_usd": 0.0, "budget_usd": 0.0, "billed_usd": 0.0,
                              "accounting_method": "gateway", "model_accounting_state": "settled"},
                    "evaluation": {"submissions_used": 0, "submissions_limit": None, "best_score": None},
                }
                author.write_json(usage_dir / "summary.json", summary)
            (usage_dir / "events.jsonl").touch(exist_ok=True)
            recovery_src = workspace / ".openrsi"
            if recovery_src.is_dir() and not recovery_src.is_symlink():
                try:
                    author.copy_files(author.source_files(recovery_src), output / "harness-recovery")
                except Exception:
                    pass
            return workspace.resolve() / relative, harness_meta, summary
        finally:
            _cleanup_docker(author, session=session, containers=(harness_name, gw_name), networks=(problem_net, agent_net))


def _read_frozen_selection(usage_dir: Path, expected_run_id: str) -> dict[str, Any] | None:
    """Read and validate frozen usage/final-submission/selection.json without following symlinks."""
    if usage_dir.is_symlink():
        raise ValueError("Usage directory cannot be a symlink.")
    selection_dir = usage_dir / "final-submission"
    if selection_dir.is_symlink():
        raise ValueError("Frozen final selection directory cannot be a symlink.")
    selection_path = selection_dir / "selection.json"
    if not selection_path.exists() and not selection_path.is_symlink():
        return None
    raw = read_regular_bytes(selection_path, MAX_SELECTION_BYTES)
    if raw is None:
        raise ValueError("Frozen final selection file is invalid, oversized, or a symlink.")
    try:
        doc = json.loads(raw)
    except (ValueError, UnicodeError):
        raise ValueError("Frozen final selection file is not valid JSON.") from None
    if (
        not isinstance(doc, dict)
        or type(doc.get("schema_version")) is not int
        or doc["schema_version"] != 1
        or not isinstance(doc.get("candidate_sha256"), str)
        or not SHA256_RE.fullmatch(doc["candidate_sha256"])
    ):
        raise ValueError("Frozen final selection file has an invalid schema or candidate_sha256.")
    if not isinstance(doc.get("run_id"), str) or doc["run_id"] != expected_run_id:
        raise ValueError("Frozen final selection run_id does not match package spec run_id.")
    if "finalize" in doc and type(doc["finalize"]) is not bool:
        raise ValueError("Frozen final selection finalize flag must be a boolean.")
    return doc


def _load_retained_candidate(usage_dir: Path, candidate_sha256: str) -> dict[str, Any]:
    if not isinstance(candidate_sha256, str) or not SHA256_RE.fullmatch(candidate_sha256):
        raise ValueError("Invalid retained candidate digest.")
    if usage_dir.is_symlink():
        raise ValueError("Usage directory cannot be a symlink.")
    passing_dir = usage_dir / "passing-candidates"
    if passing_dir.is_symlink():
        raise ValueError("Retained passing candidates directory cannot be a symlink.")
    retained_path = passing_dir / f"{candidate_sha256}.json"
    raw = read_regular_bytes(retained_path, MAX_RETAINED_JSON_BYTES)
    if raw is None:
        raise ValueError(f"Retained passing candidate missing or inaccessible: {candidate_sha256}")
    try:
        doc = json.loads(raw)
    except (ValueError, UnicodeError):
        raise ValueError(f"Retained passing candidate is not valid JSON: {candidate_sha256}") from None
    if not isinstance(doc, dict):
        raise ValueError(f"Retained passing candidate must be a JSON object: {candidate_sha256}")
    return doc


def _remove_candidate_snapshot(dst_dir: Path) -> None:
    """Remove an existing non-symlink output/candidate directory cleanly."""
    if dst_dir.is_symlink():
        raise ValueError("Output candidate directory cannot be a symlink.")
    if not dst_dir.exists():
        return
    if not dst_dir.is_dir():
        raise ValueError("Output candidate path must be a directory.")
    dst_dir.chmod(0o700)
    # Captured candidate files are chmod 0o444; ensure owner write before removal,
    # refusing symlinks before chmod so links outside output/candidate are never touched.
    for root_dir, dirnames, filenames in os.walk(dst_dir, followlinks=False):
        root_path = Path(root_dir)
        for name in dirnames:
            path = root_path / name
            if path.is_symlink():
                raise ValueError("Output candidate directory cannot contain symlinks.")
            path.chmod(0o700)
        for name in filenames:
            path = root_path / name
            if path.is_symlink():
                raise ValueError("Output candidate directory cannot contain symlinks.")
            path.chmod(0o600)
    shutil.rmtree(dst_dir)


def _replace_candidate_snapshot(src_dir: Path, dst_dir: Path) -> None:
    """Replace output/candidate cleanly with the verified selected candidate snapshot."""
    _remove_candidate_snapshot(dst_dir)
    shutil.copytree(src_dir, dst_dir, symlinks=False)
    for path in dst_dir.rglob("*"):
        if path.is_symlink():
            raise ValueError("Output candidate directory cannot contain symlinks.")
        if path.is_file():
            path.chmod(0o444)


def _read_harness_phase_metadata(effective_output: Path, expected_run_id: str) -> dict[str, Any]:
    """Read and validate regular non-symlink harness-phase.json matching expected_run_id."""
    hp_raw = read_regular_bytes(effective_output / "harness-phase.json", 64 * 1024)
    if hp_raw is None:
        raise ValueError("harness-phase.json is missing, oversized, or not a regular file.")
    try:
        hp = json.loads(hp_raw)
    except (ValueError, UnicodeError):
        raise ValueError("harness-phase.json is not valid JSON.") from None
    if (
        not isinstance(hp, dict)
        or type(hp.get("schema_version")) is not int
        or hp["schema_version"] != 1
        or hp.get("phase") != "harness"
    ):
        raise ValueError("harness-phase.json has an invalid schema or phase.")
    if not isinstance(hp.get("run_id"), str) or hp["run_id"] != expected_run_id:
        raise ValueError("harness-phase.json run_id does not match package spec run_id.")
    if not isinstance(hp.get("started_at"), str) or not hp["started_at"]:
        raise ValueError("harness-phase.json is missing a valid started_at timestamp.")
    ws_digest = hp.get("workspace_candidate_digest")
    if ws_digest is not None and (not isinstance(ws_digest, str) or not SHA256_RE.fullmatch(ws_digest)):
        raise ValueError("harness-phase.json has an invalid workspace_candidate_digest.")
    if "workspace_candidate_is_file" in hp and type(hp["workspace_candidate_is_file"]) is not bool:
        raise ValueError("harness-phase.json workspace_candidate_is_file must be a boolean.")
    return hp


def _prepare_final_candidate(
    *,
    effective_output: Path,
    root: Path,
    definition: dict[str, Any],
    spec: dict[str, Any],
    workspace_candidate_path: Path | None = None,
) -> tuple[Path | None, str | None, str, dict[str, Any] | None]:
    """Resolve and verify the candidate directory to be graded by final scoring."""
    candidate_rel = definition["evaluator"]["candidate_path"]
    usage_dir = effective_output / "usage"
    cand_dir = effective_output / "candidate"
    selection = _read_frozen_selection(usage_dir, spec["run_id"])
    if selection is not None:
        selected_sha = selection["candidate_sha256"]
        retained_doc = _load_retained_candidate(usage_dir, selected_sha)
        staged_dir = root / "selected-candidate"
        materialize_retained_candidate(retained_doc, staged_dir, candidate_rel, selected_sha)
        _replace_candidate_snapshot(staged_dir, cand_dir)
        return staged_dir, selected_sha, "explicit_selection", None

    if spec["interactive_evaluation"].get("require_explicit_selection", False):
        _remove_candidate_snapshot(cand_dir)
        return (
            None,
            None,
            "missing_required_selection",
            {"status": "invalid", "reason": "explicit_final_selection_missing"},
        )

    if workspace_candidate_path is not None:
        try:
            _, candidate_digest = capture_candidate(
                workspace_candidate_path,
                cand_dir,
                candidate_rel,
                max_bytes=MAX_TOTAL_BYTES,
            )
        except ValueError:
            _remove_candidate_snapshot(cand_dir)
            return (
                None,
                None,
                "workspace_fallback",
                {"status": "invalid", "reason": "candidate_missing_or_file_policy"},
            )
        return cand_dir, candidate_digest, "workspace_fallback", None

    # --phase final-score workspace fallback: verify captured effective_output/candidate
    # against trusted Phase 1 harness-phase.json metadata.
    harness_phase_meta = _read_harness_phase_metadata(effective_output, spec["run_id"])
    expected_ws_digest = harness_phase_meta.get("workspace_candidate_digest")
    if cand_dir.is_symlink():
        raise ValueError("Output candidate directory cannot be a symlink.")
    if expected_ws_digest is None:
        if cand_dir.exists():
            raise ValueError(
                "Unexpected output/candidate directory present when harness-phase.json "
                "recorded workspace_candidate_digest=None."
            )
        return (
            None,
            None,
            "workspace_fallback",
            {"status": "invalid", "reason": "candidate_missing_or_file_policy"},
        )

    if not cand_dir.exists() or not cand_dir.is_dir():
        raise ValueError(
            "Captured workspace candidate directory is missing before final scoring "
            f"(expected {expected_ws_digest})."
        )
    ws_is_file = bool(harness_phase_meta.get("workspace_candidate_is_file", False))
    try:
        if ws_is_file:
            single_target = cand_dir / safe_relative(Path(candidate_rel).name)
            files = candidate_files(single_target, candidate_rel, max_bytes=MAX_TOTAL_BYTES)
        else:
            files = candidate_files(cand_dir, candidate_rel, max_bytes=MAX_TOTAL_BYTES)
        recomputed = digest_files(files)
    except ValueError as err:
        raise ValueError(
            f"Captured workspace candidate failed integrity check before final scoring: {err}"
        ) from None
    if recomputed != expected_ws_digest:
        raise ValueError(
            f"Captured workspace candidate digest mismatch before final scoring "
            f"(expected {expected_ws_digest}, got {recomputed})."
        )
    return cand_dir, recomputed, "workspace_fallback", None


def _write_final_artifacts(
    *,
    author,
    effective_output: Path,
    spec: dict[str, Any],
    definition: dict[str, Any],
    env: dict[str, Any],
    actual: dict[str, Any],
    started_at: str,
    harness_meta: dict[str, Any],
    summary: dict[str, Any],
    evaluation: dict[str, Any],
    candidate_digest: str | None,
    selection_source: str,
) -> dict[str, Any]:
    package = spec["package"]
    candidate_rel = definition["evaluator"]["candidate_path"]
    finished_at = utc_now()
    result_doc = {
        "schema_version": 1, "run_id": spec["run_id"],
        "problem": {"id": definition["id"], "release": definition["release"], "candidate_path": candidate_rel},
        "evaluation": evaluation, "candidate_digest": candidate_digest,
        "selection_source": selection_source,
        "runtime": actual, "verification_gaps": env["verification_gaps"],
    }
    author.write_json(effective_output / "result.json", result_doc)

    eval_summary = summary.get("evaluation") if isinstance(summary.get("evaluation"), dict) else {}
    author.write_json(effective_output / "record.json", {
        "schema_version": 1, "type": "package-run", "id": spec["run_id"], "created_at": started_at,
        "data": {
            "run_id": spec["run_id"], "status": "completed", "started_at": started_at, "finished_at": finished_at,
            "problem": {"id": definition["id"], "release": definition["release"],
                        "source_sha256": package["source_sha256"], "tools_sha256": package["tools_sha256"]},
            "harness": {"exit_code": harness_meta["exit_code"], "timed_out": harness_meta["timed_out"]},
            "metric": env["score"],
            "evaluation": {
                "status": evaluation.get("status"), "score": evaluation.get("score"),
                "candidate_digest": candidate_digest,
                "selection_source": selection_source,
                "interactive_enabled": spec["interactive_evaluation"]["enabled"],
                "interactive_submissions_used": eval_summary.get("submissions_used", 0),
                "interactive_best_score": eval_summary.get("best_score"),
            },
            "usage": summary.get("usage", {}),
        },
    })
    return result_doc


def _read_prior_harness_state(effective_output: Path, spec: dict[str, Any]) -> tuple[str, dict[str, Any], dict[str, Any]]:
    expected_run_id = spec["run_id"]
    hp = _read_harness_phase_metadata(effective_output, expected_run_id)

    hm_raw = read_regular_bytes(effective_output / "harness.json", 64 * 1024)
    if hm_raw is None:
        raise ValueError("harness.json is missing, oversized, or not a regular file.")
    try:
        harness_meta = json.loads(hm_raw)
    except (ValueError, UnicodeError):
        raise ValueError("harness.json is not valid JSON.") from None
    if not isinstance(harness_meta, dict):
        raise ValueError("harness.json must be a JSON object.")
    if not isinstance(harness_meta.get("run_id"), str) or harness_meta["run_id"] != expected_run_id:
        raise ValueError("harness.json run_id does not match package spec run_id.")
    exit_code = harness_meta.get("exit_code")
    if exit_code is not None and type(exit_code) is not int:
        raise ValueError("harness.json exit_code must be an integer or null.")
    if type(harness_meta.get("timed_out")) is not bool:
        raise ValueError("harness.json timed_out must be a boolean.")
    started_at = harness_meta.get("started_at")
    if not isinstance(started_at, str) or not started_at:
        started_at = hp["started_at"]

    usage_dir = effective_output / "usage"
    if usage_dir.is_symlink():
        raise ValueError("usage directory cannot be a symlink.")
    summary_raw = read_regular_bytes(usage_dir / "summary.json", 1024 * 1024)
    if summary_raw is None:
        raise ValueError("usage/summary.json is missing, oversized, or not a regular file.")
    try:
        summary = json.loads(summary_raw)
    except (ValueError, UnicodeError):
        raise ValueError("usage/summary.json is not valid JSON.") from None
    if not isinstance(summary, dict):
        raise ValueError("usage/summary.json must be a JSON object.")
    if not isinstance(summary.get("run_id"), str) or summary["run_id"] != expected_run_id:
        raise ValueError("usage/summary.json run_id does not match package spec run_id.")
    usage = summary.get("usage")
    if not isinstance(usage, dict):
        raise ValueError("usage/summary.json must contain a usage JSON object.")
    if usage.get("model_accounting_state") != "settled":
        raise RuntimeError("Model accounting is incomplete; no graded result will be issued.")
    return started_at, harness_meta, summary


def run_package(
    spec_or_path: dict[str, Any] | Path | str,
    *,
    validate_only: bool = False,
    skip_image_check: bool = False,
    phase: str = "all",
) -> dict[str, Any]:
    """Validate and execute one openrsi-problem-v1 package run (or one split phase)."""
    if phase not in VALID_PHASES:
        raise ValueError(f"Unsupported run-package phase {phase!r}; expected one of {', '.join(VALID_PHASES)}.")
    if skip_image_check and not validate_only:
        raise ValueError("skip_image_check is only permitted with validate_only=True.")
    raw = json.loads(Path(spec_or_path).read_text(encoding="utf-8")) if isinstance(spec_or_path, (Path, str)) else spec_or_path
    spec = validate_package_spec(raw)
    package = spec["package"]
    author, checks, contract = load_verified_tools(package["tools"], package["tools_sha256"])

    output = Path(spec["output"])
    if not validate_only:
        if phase in {"all", "harness"}:
            if output.exists() and (not output.is_dir() or any(output.iterdir())):
                raise ValueError(f"Output directory already exists and is not empty: {output}")
            output.mkdir(parents=True, mode=0o755, exist_ok=True)
        else:
            if output.is_symlink() or not output.is_dir():
                raise ValueError(f"Output directory must already exist for --phase {phase}: {output}")

    engine_ref: list[Any] = [None]

    def _execute(root: Path, effective_output: Path) -> dict[str, Any]:
        source_dir = root / "source"
        definition = load_verified_source(author, Path(package["source"]), source_dir, package["source_sha256"])
        validate_interactive_policy(definition, spec)
        if phase in {"all", "harness"}:
            resolve_harness_entrypoint(author, spec["harness"])

        env = contract.environment(source_dir, author)
        declared = env["requirements"]["architecture"]
        if package["architecture"] not in (declared if isinstance(declared, list) else [declared]):
            raise ValueError(f"Runtime architecture {package['architecture']!r} is unsupported by problem.")
        env["requirements"]["architecture"] = package["architecture"]
        actual = checks.docker_runtime(author, env, effective_output)
        required_capacity = validate_host_capacity(spec, env, actual, contract, phase=phase)

        if not skip_image_check:
            if phase == "final-score":
                images = [package["evaluator_image"]]
            elif phase == "harness":
                need_gw = spec["model_access"]["mode"] == "live" or spec["interactive_evaluation"]["enabled"]
                images = [
                    spec["harness"]["image"],
                    *([package["evaluator_image"]] if spec["interactive_evaluation"]["enabled"] else []),
                    *([package["gateway_image"]] if need_gw and package["gateway_image"] else []),
                ]
            else:
                images = [spec["harness"]["image"], package["evaluator_image"],
                          *([package["gateway_image"]] if package["gateway_image"] else [])]
            for image in dict.fromkeys(images):
                inspect_image(author, image, package["architecture"])

        if validate_only:
            return {
                "valid": True, "run_id": spec["run_id"], "phase": phase,
                "problem": {"id": definition["id"], "release": definition["release"],
                            "candidate_path": definition["evaluator"]["candidate_path"]},
                "required_capacity": required_capacity, "runtime": actual,
                "interactive_evaluation": spec["interactive_evaluation"],
                "limits": spec["limits"], "resources": spec["resources"],
                "images_checked": not skip_image_check,
            }

        if phase == "final-score":
            started_at, harness_meta, summary = _read_prior_harness_state(effective_output, spec)
            engine = make_final_score_engine(
                checks, author, env, effective_output,
                final_scorer_env=spec["final_scorer_env"],
                deadline_seconds=spec["limits"]["final_evaluation_timeout_seconds"],
            )
            engine_ref[0] = engine
            try:
                grade_dir, candidate_digest, selection_source, invalid_eval = _prepare_final_candidate(
                    effective_output=effective_output, root=root, definition=definition, spec=spec,
                )
                if invalid_eval is not None or grade_dir is None:
                    evaluation = invalid_eval or {"status": "invalid", "reason": "candidate_missing_or_file_policy"}
                else:
                    engine.begin_final_grading()
                    try:
                        evaluation = checks.score(
                            author, engine, package["evaluator_image"], definition["evaluator"],
                            grade_dir, root / "score", env,
                        )
                    finally:
                        engine.end_final_grading()
                return _write_final_artifacts(
                    author=author, effective_output=effective_output, spec=spec,
                    definition=definition, env=env, actual=actual, started_at=started_at,
                    harness_meta=harness_meta, summary=summary, evaluation=evaluation,
                    candidate_digest=candidate_digest, selection_source=selection_source,
                )
            finally:
                engine.close()

        started_at = utc_now()
        # Defense in depth: --phase harness never receives final_scorer_env.
        engine = make_final_score_engine(
            checks, author, env, effective_output,
            final_scorer_env={} if phase == "harness" else spec["final_scorer_env"],
            deadline_seconds=spec["limits"]["final_evaluation_timeout_seconds"],
        )
        engine_ref[0] = engine
        try:
            candidate_path, harness_meta, summary = _run_harness_phase(
                author=author, checks=checks, engine=engine, spec=spec, source=source_dir,
                definition=definition, env=env, stage=root / "harness", output=effective_output,
            )
            if phase == "harness":
                candidate_rel = definition["evaluator"]["candidate_path"]
                ws_digest: str | None = None
                ws_error: str | None = None
                ws_is_file = False
                if not spec["interactive_evaluation"].get("require_explicit_selection", False):
                    try:
                        ws_is_file = candidate_path.is_file() and not candidate_path.is_symlink()
                        _, ws_digest = capture_candidate(
                            candidate_path, effective_output / "candidate", candidate_rel, max_bytes=MAX_TOTAL_BYTES,
                        )
                    except ValueError:
                        ws_is_file = False
                        ws_error = "candidate_missing_or_file_policy"
                        _remove_candidate_snapshot(effective_output / "candidate")
                selection_present = (effective_output / "usage" / "final-submission" / "selection.json").is_file()
                phase_doc = {
                    "schema_version": 1,
                    "phase": "harness",
                    "run_id": spec["run_id"],
                    "started_at": started_at,
                    "finished_at": utc_now(),
                    "problem": {"id": definition["id"], "release": definition["release"], "candidate_path": candidate_rel},
                    "harness": harness_meta,
                    "workspace_candidate_digest": ws_digest,
                    "workspace_candidate_is_file": ws_is_file,
                    "workspace_candidate_error": ws_error,
                    "selection_present": selection_present,
                    "runtime": actual,
                }
                author.write_json(effective_output / "harness-phase.json", phase_doc)
                return phase_doc

            grade_dir, candidate_digest, selection_source, invalid_eval = _prepare_final_candidate(
                effective_output=effective_output, root=root, definition=definition, spec=spec,
                workspace_candidate_path=candidate_path,
            )
            if invalid_eval is not None or grade_dir is None:
                evaluation = invalid_eval or {"status": "invalid", "reason": "candidate_missing_or_file_policy"}
            else:
                engine.begin_final_grading()
                try:
                    evaluation = checks.score(
                        author, engine, package["evaluator_image"], definition["evaluator"],
                        grade_dir, root / "score", env,
                    )
                finally:
                    engine.end_final_grading()

            return _write_final_artifacts(
                author=author, effective_output=effective_output, spec=spec,
                definition=definition, env=env, actual=actual, started_at=started_at,
                harness_meta=harness_meta, summary=summary, evaluation=evaluation,
                candidate_digest=candidate_digest, selection_source=selection_source,
            )
        finally:
            engine.close()

    if validate_only:
        with tempfile.TemporaryDirectory(prefix="dungeness-pkg-validate-") as tmp:
            return _execute(Path(tmp), Path(tmp))
    with checks.docker_scratch("dungeness-package-", lambda: engine_ref[0], dir=output) as root:
        return _execute(root, output)


def main(argv: list[str] | None = None) -> int:
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    os.umask(0o022)
    parser = argparse.ArgumentParser(
        prog="dungeness run-package",
        usage="dungeness run-package <spec.json> [--validate-only] [--skip-image-check] [--phase {all,harness,final-score}]",
    )
    parser.add_argument("spec", help="path to a run-package JSON spec file")
    parser.add_argument("--validate-only", action="store_true")
    parser.add_argument("--skip-image-check", action="store_true")
    parser.add_argument("--phase", choices=VALID_PHASES, default="all")
    try:
        parsed = parser.parse_args(sys.argv[1:] if argv is None else argv)
    except SystemExit as err:
        return int(err.code) if isinstance(err.code, int) else 2
    try:
        result = run_package(
            Path(parsed.spec),
            validate_only=parsed.validate_only,
            skip_image_check=parsed.skip_image_check,
            phase=parsed.phase,
        )
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    if parsed.validate_only:
        print(json.dumps(result, indent=2, sort_keys=True))
    return 0

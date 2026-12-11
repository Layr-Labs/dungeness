"""Unified openrsi-problem-v1 package runner for Dungeness.

Implements the OpenRSI Control/Execution Plane boundary:
- Spec in, fixed output files out (no policy or tier tables in Dungeness).
- Loads openrsi-problems tools and problem source strictly by pinned SHA-256.
- Validates caller-resolved numeric limits against actual Docker daemon capacity
  without clamping or rewriting declared/approved values.
- Isolates harness on --internal agent_internal (no Docker socket or secrets).
- Runs independent final grading on a frozen snapshot of the candidate after
  stopping the harness, passing optional final_scorer_env strictly to the
  trusted final scorer container.
"""
from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import importlib
import json
import math
import os
from pathlib import Path
import re
import signal
import stat
import sys
import tempfile
import time
from typing import Any
import uuid

from dungeness.credential_access import credential_requirements, prepare_credentials
from dungeness.package.candidates import (
    MAX_TOTAL_BYTES,
    canonical_json,
    capture_candidate,
    safe_relative,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
RUN_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
IMAGE_ID_RE = re.compile(r"sha256:[0-9a-f]{64}")
ENV_NAME_RE = re.compile(r"[A-Z_][A-Z0-9_]*")
ALLOWED_ARCHITECTURES = frozenset({"arm64", "amd64"})
ALLOWED_INTERACTIVE_MODES = frozenset({"score", "research"})
MAX_INTERACTIVE_SOURCE_BYTES = 32 * 1024 * 1024
MAX_INTERACTIVE_PARALLEL = 16
MAX_INTERACTIVE_WAITERS = 32
GATEWAY_SETTLE_TIMEOUT_SECONDS = 660
RESERVED_SCORER_ENV_NAMES = frozenset({
    "HOME",
    "PATH",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
    "PYTHONPATH",
    "PYTHONSTARTUP",
    "PYTHONHOME",
})
RESERVED_SCORER_ENV_PREFIXES = ("OPENRSI_", "DUNGENESS_", "TESTBED_")

SPEC_TOP_LEVEL_KEYS = frozenset({
    "schema_version",
    "run_id",
    "package",
    "harness",
    "resources",
    "limits",
    "interactive_evaluation",
    "model_access",
    "final_scorer_env",
    "output",
})
PACKAGE_KEYS = frozenset({
    "source",
    "tools",
    "source_sha256",
    "tools_sha256",
    "evaluator_image",
    "gateway_image",
    "architecture",
})
HARNESS_KEYS = frozenset({"source_dir", "image", "entrypoint"})
RESOURCES_KEYS = frozenset({"workspace", "evaluator_slot", "system_overhead_mib"})
WORKSPACE_KEYS = frozenset({"cpus", "memory_mib", "storage_mib", "pids", "tmp_mib"})
SLOT_KEYS = frozenset({"cpus", "memory_mib"})
LIMITS_KEYS = frozenset({
    "max_seconds",
    "max_model_credits",
    "max_model_tokens",
    "final_evaluation_timeout_seconds",
})
INTERACTIVE_KEYS = frozenset({
    "enabled",
    "mode",
    "max_parallel",
    "max_waiters",
    "submissions_limit",
    "timeout_seconds",
    "max_source_bytes",
})
MODEL_ACCESS_KEYS = frozenset({
    "mode",
    "primary_model",
    "allowed_models",
    "max_parallel_requests",
    "model_request_timeout_seconds",
    "provider_env",
    "credentials_file",
    "codex_auth_file",
    "access_selection",
    "pricing_file",
    "openrouter_inference_only",
    "model_https_proxy",
})


def utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _require_mapping(value: Any, label: str, allowed: frozenset[str]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object.")
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ValueError(f"Unknown {label} fields: {', '.join(unknown)}")
    return value


def _require_int(value: Any, label: str, *, low: int, high: int | None = None) -> int:
    if type(value) is not int or value < low or (high is not None and value > high):
        bound = f"{low}..{high}" if high is not None else f">= {low}"
        raise ValueError(f"{label} must be an integer ({bound}).")
    return value


def _require_finite_number(value: Any, label: str, *, low: float = 0.0) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value < low:
        raise ValueError(f"{label} must be a finite number >= {low}.")
    return float(value)


def _require_abs_path(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value or not Path(value).is_absolute():
        raise ValueError(f"{label} must be an absolute path string.")
    if any(ch in value for ch in ("\0", "\n", "\r", ",")):
        raise ValueError(f"{label} contains unsupported path characters.")
    return value


def _require_sha256(value: Any, label: str) -> str:
    if not isinstance(value, str) or not SHA256_RE.fullmatch(value):
        raise ValueError(f"{label} must be a 64-character lowercase hex SHA-256.")
    return value


def _require_image_id(value: Any, label: str) -> str:
    if not isinstance(value, str) or not IMAGE_ID_RE.fullmatch(value):
        raise ValueError(f"{label} must be an immutable Docker image ID (sha256:<64-hex>).")
    return value


def _validate_final_scorer_env(raw: Any) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("final_scorer_env must be a JSON object mapping env names to strings.")
    result: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not ENV_NAME_RE.fullmatch(key):
            raise ValueError(f"Invalid final_scorer_env variable name: {key!r}")
        if key in RESERVED_SCORER_ENV_NAMES or key.startswith(RESERVED_SCORER_ENV_PREFIXES):
            raise ValueError(f"Reserved environment variable not allowed in final_scorer_env: {key}")
        if not isinstance(value, str) or "\0" in value:
            raise ValueError(f"Invalid final_scorer_env value for {key}.")
        result[key] = value
    return result


def validate_package_spec(raw: Any) -> dict[str, Any]:
    """Validate and normalize a run-package spec without clamping or rewriting limits."""
    spec = _require_mapping(raw, "package spec", SPEC_TOP_LEVEL_KEYS)
    if type(spec.get("schema_version")) is not int or spec["schema_version"] != 1:
        raise ValueError("package spec schema_version must be 1.")
    run_id = spec.get("run_id")
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        raise ValueError("run_id must match [A-Za-z0-9][A-Za-z0-9._-]{0,127}.")
    output = _require_abs_path(spec.get("output"), "output")

    pkg_raw = _require_mapping(spec.get("package"), "package", PACKAGE_KEYS)
    architecture = pkg_raw.get("architecture")
    if architecture not in ALLOWED_ARCHITECTURES:
        raise ValueError("package.architecture must be 'arm64' or 'amd64'.")
    gateway_image = pkg_raw.get("gateway_image")
    if gateway_image is not None:
        gateway_image = _require_image_id(gateway_image, "package.gateway_image")
    package = {
        "source": _require_abs_path(pkg_raw.get("source"), "package.source"),
        "tools": _require_abs_path(pkg_raw.get("tools"), "package.tools"),
        "source_sha256": _require_sha256(pkg_raw.get("source_sha256"), "package.source_sha256"),
        "tools_sha256": _require_sha256(pkg_raw.get("tools_sha256"), "package.tools_sha256"),
        "evaluator_image": _require_image_id(pkg_raw.get("evaluator_image"), "package.evaluator_image"),
        "gateway_image": gateway_image,
        "architecture": architecture,
    }

    harness_raw = _require_mapping(spec.get("harness"), "harness", HARNESS_KEYS)
    source_dir = harness_raw.get("source_dir")
    if source_dir is not None:
        source_dir = _require_abs_path(source_dir, "harness.source_dir")
    entrypoint = harness_raw.get("entrypoint")
    if entrypoint is not None:
        if (
            not isinstance(entrypoint, list)
            or not 1 <= len(entrypoint) <= 64
            or any(not isinstance(arg, str) or not arg or "\0" in arg or len(arg) > 4096 for arg in entrypoint)
        ):
            raise ValueError("harness.entrypoint must be a nonempty list of bounded strings.")
    if source_dir is None and entrypoint is None:
        raise ValueError("harness must provide source_dir and/or entrypoint.")
    harness = {
        "source_dir": source_dir,
        "image": _require_image_id(harness_raw.get("image"), "harness.image"),
        "entrypoint": list(entrypoint) if entrypoint is not None else None,
    }

    res_raw = _require_mapping(spec.get("resources"), "resources", RESOURCES_KEYS)
    ws_raw = _require_mapping(res_raw.get("workspace"), "resources.workspace", WORKSPACE_KEYS)
    workspace: dict[str, Any] = {
        "cpus": _require_int(ws_raw.get("cpus"), "resources.workspace.cpus", low=1),
        "memory_mib": _require_int(ws_raw.get("memory_mib"), "resources.workspace.memory_mib", low=64),
    }
    if ws_raw.get("storage_mib") is not None:
        workspace["storage_mib"] = _require_int(
            ws_raw["storage_mib"], "resources.workspace.storage_mib", low=256
        )
    if ws_raw.get("pids") is not None:
        workspace["pids"] = _require_int(ws_raw["pids"], "resources.workspace.pids", low=16)
    if ws_raw.get("tmp_mib") is not None:
        workspace["tmp_mib"] = _require_int(ws_raw["tmp_mib"], "resources.workspace.tmp_mib", low=16)
    slot_raw = _require_mapping(res_raw.get("evaluator_slot"), "resources.evaluator_slot", SLOT_KEYS)
    evaluator_slot = {
        "cpus": _require_int(slot_raw.get("cpus"), "resources.evaluator_slot.cpus", low=1),
        "memory_mib": _require_int(slot_raw.get("memory_mib"), "resources.evaluator_slot.memory_mib", low=64),
    }
    system_overhead_mib = _require_int(
        res_raw.get("system_overhead_mib"), "resources.system_overhead_mib", low=0
    )
    resources = {
        "workspace": workspace,
        "evaluator_slot": evaluator_slot,
        "system_overhead_mib": system_overhead_mib,
    }

    lim_raw = _require_mapping(spec.get("limits"), "limits", LIMITS_KEYS)
    max_seconds = _require_int(lim_raw.get("max_seconds"), "limits.max_seconds", low=1)
    max_model_credits = _require_finite_number(
        lim_raw.get("max_model_credits", 0), "limits.max_model_credits", low=0.0
    )
    max_model_tokens = lim_raw.get("max_model_tokens")
    if max_model_tokens is not None:
        max_model_tokens = _require_int(max_model_tokens, "limits.max_model_tokens", low=1)
    final_eval_timeout = _require_int(
        lim_raw.get("final_evaluation_timeout_seconds"),
        "limits.final_evaluation_timeout_seconds",
        low=1,
    )
    limits = {
        "max_seconds": max_seconds,
        "max_model_credits": max_model_credits,
        "max_model_tokens": max_model_tokens,
        "final_evaluation_timeout_seconds": final_eval_timeout,
    }

    final_scorer_env = _validate_final_scorer_env(spec.get("final_scorer_env"))

    ie_raw = spec.get("interactive_evaluation")
    if ie_raw is None:
        ie_raw = {}
    ie_map = _require_mapping(ie_raw, "interactive_evaluation", INTERACTIVE_KEYS)
    ie_enabled = ie_map.get("enabled", False)
    if type(ie_enabled) is not bool:
        raise ValueError("interactive_evaluation.enabled must be a boolean.")
    ie_mode = ie_map.get("mode", "score")
    if ie_mode not in ALLOWED_INTERACTIVE_MODES:
        raise ValueError("interactive_evaluation.mode must be 'score' or 'research'.")
    ie_max_parallel = _require_int(
        ie_map.get("max_parallel", 1),
        "interactive_evaluation.max_parallel",
        low=1,
        high=MAX_INTERACTIVE_PARALLEL,
    )
    ie_max_waiters = _require_int(
        ie_map.get("max_waiters", 16),
        "interactive_evaluation.max_waiters",
        low=0,
        high=MAX_INTERACTIVE_WAITERS,
    )
    ie_submissions_limit = _require_int(
        ie_map.get("submissions_limit", 200),
        "interactive_evaluation.submissions_limit",
        low=0,
    )
    ie_timeout = ie_map.get("timeout_seconds")
    if ie_timeout is None:
        ie_timeout = final_eval_timeout
    else:
        ie_timeout = _require_int(ie_timeout, "interactive_evaluation.timeout_seconds", low=1)
    ie_max_source_bytes = _require_int(
        ie_map.get("max_source_bytes", MAX_INTERACTIVE_SOURCE_BYTES),
        "interactive_evaluation.max_source_bytes",
        low=1,
        high=MAX_INTERACTIVE_SOURCE_BYTES,
    )
    interactive = {
        "enabled": ie_enabled,
        "mode": ie_mode,
        "max_parallel": ie_max_parallel,
        "max_waiters": ie_max_waiters,
        "submissions_limit": ie_submissions_limit,
        "timeout_seconds": ie_timeout,
        "max_source_bytes": ie_max_source_bytes,
    }

    # Rule 6 (code-enforced): refuse ANY interactive run carrying held-out grading secrets.
    if interactive["enabled"] and final_scorer_env:
        raise ValueError(
            "Refusing interactive evaluation when final_scorer_env carries held-out grading "
            "secrets; disable interactive_evaluation or remove final_scorer_env."
        )

    ma_raw = spec.get("model_access")
    if ma_raw is None:
        ma_raw = {"mode": "offline"}
    ma_map = _require_mapping(ma_raw, "model_access", MODEL_ACCESS_KEYS)
    ma_mode = ma_map.get("mode", "offline")
    if ma_mode not in {"offline", "live"}:
        raise ValueError("model_access.mode must be 'offline' or 'live'.")
    max_parallel_requests = _require_int(
        ma_map.get("max_parallel_requests", 2),
        "model_access.max_parallel_requests",
        low=1,
        high=64,
    )
    model_req_timeout = ma_map.get("model_request_timeout_seconds")
    if model_req_timeout is not None:
        model_req_timeout = _require_finite_number(
            model_req_timeout, "model_access.model_request_timeout_seconds", low=1.0
        )
    provider_env = ma_map.get("provider_env")
    if provider_env is not None:
        provider_env = _require_abs_path(provider_env, "model_access.provider_env")
    credentials_file = ma_map.get("credentials_file")
    if credentials_file is not None:
        credentials_file = _require_abs_path(credentials_file, "model_access.credentials_file")
    codex_auth_file = ma_map.get("codex_auth_file")
    if codex_auth_file is not None:
        codex_auth_file = _require_abs_path(codex_auth_file, "model_access.codex_auth_file")
    pricing_file = ma_map.get("pricing_file")
    if pricing_file is not None:
        pricing_file = _require_abs_path(pricing_file, "model_access.pricing_file")
    access_selection = ma_map.get("access_selection")
    if access_selection is not None and not isinstance(access_selection, dict):
        raise ValueError("model_access.access_selection must be a JSON object.")
    openrouter_inference_only = ma_map.get("openrouter_inference_only", False)
    if type(openrouter_inference_only) is not bool:
        raise ValueError("model_access.openrouter_inference_only must be a boolean.")
    model_https_proxy = ma_map.get("model_https_proxy")
    if model_https_proxy is not None and (not isinstance(model_https_proxy, str) or not model_https_proxy):
        raise ValueError("model_access.model_https_proxy must be a non-empty string.")

    primary_model = ma_map.get("primary_model")
    allowed_models_raw = ma_map.get("allowed_models")
    allowed_models: list[list[str]] = []
    if ma_mode == "live":
        if not isinstance(primary_model, dict):
            raise ValueError("model_access.primary_model is required when model_access.mode is 'live'.")
        pm_provider = primary_model.get("provider")
        pm_name = primary_model.get("name")
        pm_effort = primary_model.get("reasoning_effort", "none")
        if (
            not isinstance(pm_provider, str)
            or not pm_provider
            or not isinstance(pm_name, str)
            or not pm_name
            or not isinstance(pm_effort, str)
            or not pm_effort
        ):
            raise ValueError("model_access.primary_model requires non-empty provider, name, and reasoning_effort.")
        primary_model = {
            "provider": pm_provider,
            "name": pm_name,
            "reasoning_effort": pm_effort,
        }
        if not isinstance(allowed_models_raw, list) or not allowed_models_raw:
            raise ValueError("model_access.allowed_models must be a non-empty list when mode is 'live'.")
        for pair in allowed_models_raw:
            if (
                not isinstance(pair, list)
                or len(pair) != 2
                or not all(isinstance(part, str) and part for part in pair)
            ):
                raise ValueError("model_access.allowed_models entries must be [provider, model] pairs.")
            allowed_models.append([pair[0], pair[1]])
        if [pm_provider, pm_name] not in allowed_models:
            raise ValueError("model_access.allowed_models must include primary_model.")
        if limits["max_model_credits"] <= 0:
            raise ValueError("limits.max_model_credits must be > 0 when model_access.mode is 'live'.")
    else:
        if primary_model is not None:
            if not isinstance(primary_model, dict) or primary_model.get("provider") not in {None, "none"}:
                raise ValueError("model_access.primary_model must be null or provider='none' in offline mode.")
            primary_model = None
        if allowed_models_raw not in (None, []):
            raise ValueError("model_access.allowed_models must be empty in offline mode.")

    if (ma_mode == "live" or interactive["enabled"]) and package["gateway_image"] is None:
        raise ValueError(
            "package.gateway_image is required when model_access.mode is 'live' "
            "or interactive_evaluation.enabled is true."
        )

    model_access = {
        "mode": ma_mode,
        "primary_model": primary_model,
        "allowed_models": allowed_models,
        "max_parallel_requests": max_parallel_requests,
        "model_request_timeout_seconds": model_req_timeout,
        "provider_env": provider_env,
        "credentials_file": credentials_file,
        "codex_auth_file": codex_auth_file,
        "access_selection": access_selection,
        "pricing_file": pricing_file,
        "openrouter_inference_only": openrouter_inference_only,
        "model_https_proxy": model_https_proxy,
    }

    return {
        "schema_version": 1,
        "run_id": run_id,
        "package": package,
        "harness": harness,
        "resources": resources,
        "limits": limits,
        "interactive_evaluation": interactive,
        "model_access": model_access,
        "final_scorer_env": final_scorer_env,
        "output": output,
    }


def tools_digest(tools_root: Path | str) -> str:
    """Hash executable openrsi-problems tools before importing any module."""
    root = Path(tools_root)
    script_files = sorted((root / "script").glob("*.py"))
    if not script_files:
        raise ValueError(f"Problem runtime tools script/ directory is missing or empty: {root}")
    upstream = root / "tools/problem-publisher"
    paths = [
        *script_files,
        *sorted((upstream / "shared").glob("*.py")),
        upstream / "publisher/publish.py",
    ]
    hashes: dict[str, str] = {}
    for path in paths:
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Problem runtime tools must be regular pinned files: {path}")
        hashes[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashlib.sha256(canonical_json(hashes)).hexdigest()


def load_verified_tools(tools_root: Path | str, expected_sha256: str):
    """Verify tools_sha256 BEFORE importing problem, problem_check, and check_contract."""
    actual_sha256 = tools_digest(tools_root)
    if actual_sha256 != expected_sha256:
        raise ValueError(
            "Prepared problem tools digest mismatch; refusing to load unverified tools "
            f"(expected {expected_sha256}, got {actual_sha256})."
        )
    scripts_dir = str((Path(tools_root) / "script").resolve())
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    else:
        sys.path.remove(scripts_dir)
        sys.path.insert(0, scripts_dir)
    # If any tool module was previously loaded from a different directory, clear it first.
    for mod_name in (
        "problem",
        "problem_check",
        "check_contract",
        "problem_delivery",
        "local_execution",
        "protected_stages",
    ):
        existing = sys.modules.get(mod_name)
        existing_file = getattr(existing, "__file__", None) if existing is not None else None
        if existing_file and not str(Path(existing_file).resolve()).startswith(scripts_dir + os.sep):
            del sys.modules[mod_name]
    author = importlib.import_module("problem")
    checks = importlib.import_module("problem_check")
    contract = importlib.import_module("check_contract")
    return author, checks, contract


def _validate_package_definition_only(author, snapshot: Path, files: dict[str, tuple[bytes, bool]]) -> dict[str, Any]:
    """Validate a downloaded signed package bundle that omits authoring checks.json."""
    author.validate_constraints(snapshot)
    author.validate_presentation(snapshot)
    definition = author.json_read(snapshot / "definition.json")
    if not isinstance(definition, dict) or set(definition) != {
        "id",
        "release",
        "title",
        "description",
        "evaluator",
    }:
        raise ValueError("definition.json must contain id, release, title, description and evaluator.")
    for key in ("id", "release"):
        if not isinstance(definition[key], str) or not author.IDENTIFIER.fullmatch(definition[key]):
            raise ValueError(f"Invalid definition {key}.")
    for key, maximum in (("title", 512), ("description", 16384)):
        if not isinstance(definition[key], str) or not 0 < len(definition[key].encode()) <= maximum:
            raise ValueError(f"Invalid definition {key}.")
    evaluator = definition["evaluator"]
    if (
        not isinstance(evaluator, dict)
        or not {"candidate_path", "build", "score"} <= set(evaluator)
        or set(evaluator) - {"candidate_path", "build", "score", "research"}
    ):
        raise ValueError("Unsupported evaluator definition.")
    author.relative(evaluator["candidate_path"])
    for key in ("build", "score", *(("research",) if "research" in evaluator else ())):
        author.command_args(evaluator[key])
    if "content/problem/description.md" not in files:
        raise ValueError("Missing content/problem/description.md.")
    for name in files:
        if name.startswith("content/") and not name.startswith(("content/problem/", "content/workspace/")):
            raise ValueError(f"Unsupported published content path: {name}")
    return definition


def load_verified_source(
    author,
    source_path: Path | str,
    snapshot_dir: Path,
    expected_sha256: str,
) -> dict[str, Any]:
    """Verify source_sha256, freeze snapshot_dir, and validate problem definition."""
    files = author.source_files(Path(source_path))
    identity = author.digest(files)
    if identity != expected_sha256:
        raise ValueError(
            "Problem source digest mismatch; refusing to execute unverified source "
            f"(expected {expected_sha256}, got {identity})."
        )
    author.copy_files(files, snapshot_dir)
    if (snapshot_dir / "checks.json").exists():
        definition, _, captured = author.validate(snapshot_dir)
        if author.digest(captured) != expected_sha256:
            raise ValueError("Captured source snapshot does not match source_sha256.")
        return definition
    captured = author.source_files(snapshot_dir)
    if author.digest(captured) != expected_sha256:
        raise ValueError("Captured source snapshot does not match source_sha256.")
    return _validate_package_definition_only(author, snapshot_dir, captured)


def validate_interactive_policy(definition: dict[str, Any], spec: dict[str, Any]) -> None:
    """Enforce Rules 5 and 6 for opt-in interactive evaluation (strict, no override)."""
    interactive = spec["interactive_evaluation"]
    if not interactive["enabled"]:
        return
    # Rule 6: double-check even if called directly without validate_package_spec.
    if spec.get("final_scorer_env"):
        raise ValueError(
            "Refusing interactive evaluation when final_scorer_env carries held-out grading "
            "secrets; disable interactive_evaluation or remove final_scorer_env."
        )
    # Rule 5 (strict, NO override): fail closed if evaluator.research is declared.
    if definition.get("evaluator", {}).get("research"):
        raise ValueError(
            "Interactive evaluation refused: problem declares evaluator.research, which is "
            "not yet supported; Dungeness will never substitute final score.py."
        )
    if interactive["mode"] != "score":
        raise ValueError(
            f"Unsupported interactive_evaluation.mode: {interactive['mode']!r} "
            "(only 'score' is currently implemented)."
        )


def validate_host_capacity(
    spec: dict[str, Any],
    env: dict[str, Any],
    actual: dict[str, Any],
    contract,
) -> dict[str, int]:
    """Validate resolved numeric limits against Docker host capacity without clamping."""
    declared_stages = (
        env["limits"]["candidate"]["timeout_seconds"]
        + env["limits"]["scorer"]["timeout_seconds"]
    )
    if spec["limits"]["final_evaluation_timeout_seconds"] < declared_stages:
        raise ValueError(
            f"limits.final_evaluation_timeout_seconds ({spec['limits']['final_evaluation_timeout_seconds']}s) "
            f"is shorter than the problem's declared candidate+scorer stages ({declared_stages}s)."
        )
    interactive = spec["interactive_evaluation"]
    if interactive["enabled"] and interactive["timeout_seconds"] < declared_stages:
        raise ValueError(
            f"interactive_evaluation.timeout_seconds ({interactive['timeout_seconds']}s) "
            f"is shorter than the problem's declared candidate+scorer stages ({declared_stages}s)."
        )

    issues = contract.compatibility(env, actual)
    if issues:
        raise ValueError("; ".join(issues))

    ws = spec["resources"]["workspace"]
    slot = spec["resources"]["evaluator_slot"]
    declared_slot = contract.per_slot_evaluator(
        env["limits"], env.get("protected_stages") or {}
    )
    if (
        slot["cpus"] < declared_slot["cpus"]
        or slot["memory_mib"] < declared_slot["memory_mib"]
    ):
        raise ValueError(
            f"resources.evaluator_slot ({slot['cpus']} CPUs, {slot['memory_mib']} MiB) "
            f"is smaller than the problem's declared per-slot requirement "
            f"({declared_slot['cpus']} CPUs, {declared_slot['memory_mib']} MiB)."
        )
    overhead = spec["resources"]["system_overhead_mib"]
    if interactive["enabled"]:
        slots = interactive["max_parallel"]
        required_cpus = ws["cpus"] + slots * slot["cpus"]
        required_memory_mib = ws["memory_mib"] + slots * slot["memory_mib"] + overhead
    else:
        required_cpus = max(ws["cpus"], slot["cpus"])
        required_memory_mib = max(ws["memory_mib"], slot["memory_mib"]) + overhead

    host_cpus = actual.get("cpus")
    host_mem = actual.get("memory_mib")
    if (
        type(host_cpus) is not int
        or type(host_mem) is not int
        or host_cpus < required_cpus
        or host_mem < required_memory_mib
    ):
        mode = (
            f"interactive evaluation ({interactive['max_parallel']} slot(s))"
            if interactive["enabled"]
            else "package run"
        )
        raise ValueError(
            f"Insufficient Docker host capacity for {mode}: requires {required_cpus} CPUs "
            f"and {required_memory_mib} MiB memory, but Docker daemon has "
            f"{host_cpus} CPUs and {host_mem} MiB."
        )
    return {"cpus": required_cpus, "memory_mib": required_memory_mib}


def inspect_image(author, image: str, architecture: str) -> None:
    """Verify an immutable image exists locally, matches architecture, and declares no VOLUME."""
    value = json.loads(author.docker("image", "inspect", image))[0]
    if (
        value.get("Id") != image
        or value.get("Os") != "linux"
        or value.get("Architecture") != architecture
        or value.get("Config", {}).get("Volumes")
    ):
        raise ValueError(
            f"Prepared runtime image {image} is missing, has another architecture "
            f"(expected linux/{architecture}), or declares VOLUME."
        )


def resolve_harness_entrypoint(author, harness_spec: dict[str, Any]) -> list[str]:
    if harness_spec.get("entrypoint") is not None:
        author.command_args(harness_spec["entrypoint"])
        return list(harness_spec["entrypoint"])
    source_dir = Path(harness_spec["source_dir"])
    manifest = author.json_read(source_dir / "harness.json")
    execution = manifest.get("execution") if isinstance(manifest, dict) else None
    if not isinstance(execution, dict) or "entrypoint" not in execution:
        raise ValueError(f"Harness manifest missing execution.entrypoint: {source_dir / 'harness.json'}")
    author.command_args(execution["entrypoint"])
    return list(execution["entrypoint"])


def _load_gateway_model_access():
    gateway_dir = str(REPO_ROOT / "services/gateway")
    if gateway_dir not in sys.path:
        sys.path.insert(0, gateway_dir)
    return importlib.import_module("model_access")


def _read_private_json_mapping(path: Path) -> dict[str, Any]:
    """Read a bounded regular non-symlink JSON object for local credentials."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError
            raw = stream.read(128 * 1024 + 1)
        if len(raw) > 128 * 1024:
            raise ValueError
        doc = json.loads(raw)
        if not isinstance(doc, dict):
            raise ValueError
        return doc
    except (OSError, ValueError, UnicodeError, RecursionError):
        raise ValueError(f"Credential file is unavailable or invalid: {path.name}") from None


def _collect_supplied_credentials(model_access_spec: dict[str, Any]) -> dict[str, str]:
    """Collect explicit credential selectors from spec files (never ambient os.environ)."""
    supplied: dict[str, str] = {}
    if model_access_spec.get("provider_env"):
        from dotenv import dotenv_values

        env_path = Path(model_access_spec["provider_env"])
        if env_path.is_symlink() or not env_path.is_file():
            raise ValueError("model_access.provider_env must be an existing regular file.")
        for key, value in dotenv_values(env_path).items():
            if not isinstance(key, str) or not isinstance(value, str):
                continue
            supplied[key] = value
            if not key.startswith(("TESTBED_", "DUNGENESS_")):
                supplied.setdefault(f"TESTBED_{key}", value)
    if model_access_spec.get("credentials_file"):
        doc = _read_private_json_mapping(Path(model_access_spec["credentials_file"]))
        for key, value in doc.items():
            if not isinstance(key, str) or not isinstance(value, str):
                continue
            supplied[key] = value
            if not key.startswith(("TESTBED_", "DUNGENESS_")):
                supplied.setdefault(f"TESTBED_{key}", value)
    if model_access_spec.get("codex_auth_file"):
        supplied["DUNGENESS_CODEX_AUTH_FILE"] = model_access_spec["codex_auth_file"]
    return supplied


def build_gateway_environment(
    spec: dict[str, Any],
    *,
    env: dict[str, Any],
    evaluator_port: int | None = None,
) -> dict[str, str]:
    """Build non-secret environment variables for the Dungeness gateway container."""
    model_access = spec["model_access"]
    limits = spec["limits"]
    live = model_access["mode"] == "live"
    result: dict[str, str] = {
        "HOME": "/tmp",
        "TESTBED_RUN_ID": spec["run_id"],
        "TESTBED_USAGE_DIR": "/usage",
        "MAX_SEARCHES": "0",
        "MAX_FETCHES": "0",
        "TESTBED_CAPTURE_PROMPTS": "",
    }
    if live:
        req_timeout = model_access["model_request_timeout_seconds"]
        if req_timeout is None:
            req_timeout = min(3600, limits["max_seconds"])
        providers = {pair[0] for pair in model_access["allowed_models"]}
        # Match dungeness run (compiler.py): actual-spend admission keeps
        # DUNGENESS_BOUNDED_REQUESTS=0 by default. Only enable legacy bounded
        # token reservations when max_model_tokens is explicitly set AND the
        # route is not openai-chatgpt (chatgpt.com/backend-api/codex/responses
        # rejects gateway-injected max_output_tokens with HTTP 400).
        bounded_requests = (
            "1"
            if limits["max_model_tokens"] is not None and "openai-chatgpt" not in providers
            else "0"
        )
        result.update({
            "MAX_MODEL_USD": str(limits["max_model_credits"]),
            "MAX_MODEL_TOKENS": str(limits["max_model_tokens"] or ""),
            "MAX_MODEL_REQUESTS": "1000000",
            "DUNGENESS_ALLOWED_MODELS": json.dumps(model_access["allowed_models"]),
            "DUNGENESS_REQUIRE_MODEL_ALLOWLIST": "1",
            "DUNGENESS_BOUNDED_REQUESTS": bounded_requests,
            "DUNGENESS_MAX_PARALLEL_REQUESTS": str(model_access["max_parallel_requests"]),
            "DUNGENESS_REQUEST_RESERVATION_USD": "0.1",
            "DUNGENESS_MODEL_REQUEST_TIMEOUT_SECONDS": str(req_timeout),
            "DUNGENESS_CREDENTIALS_FILE": "/run/dungeness/credentials.json",
        })
        if model_access.get("access_selection"):
            result["DUNGENESS_ACCESS_SELECTION"] = json.dumps(model_access["access_selection"])
        if model_access.get("pricing_file"):
            result["MODEL_PRICING_PATH"] = "/run/dungeness/pricing.yaml"
        if model_access.get("openrouter_inference_only"):
            result["DUNGENESS_OPENROUTER_INFERENCE_ONLY"] = "1"
        if model_access.get("model_https_proxy"):
            result["DUNGENESS_MODEL_HTTPS_PROXY"] = model_access["model_https_proxy"]
    else:
        # Offline mode (used when interactive_evaluation runs without live model access).
        result.update({
            "MAX_MODEL_USD": "0",
            "MAX_MODEL_TOKENS": "",
            "MAX_MODEL_REQUESTS": "0",
            "DUNGENESS_REQUIRE_MODEL_ALLOWLIST": "0",
            "DUNGENESS_MAX_PARALLEL_REQUESTS": "1",
            "DUNGENESS_MODEL_REQUEST_TIMEOUT_SECONDS": "60",
        })

    if evaluator_port is not None:
        interactive = spec["interactive_evaluation"]
        direction = str(env.get("score", {}).get("direction", "minimize"))
        result.update({
            "DUNGENESS_EVALUATOR_PORT": str(evaluator_port),
            "DUNGENESS_MAX_SUBMISSIONS": str(interactive["submissions_limit"]),
            "DUNGENESS_MAX_PARALLEL_EVALUATIONS": str(interactive["max_parallel"]),
            "DUNGENESS_EVALUATOR_MAX_WAITERS": str(interactive["max_waiters"]),
            "DUNGENESS_EVALUATOR_DIRECTION": direction,
            "DUNGENESS_EVALUATOR_TIMEOUT_SECONDS": str(interactive["timeout_seconds"]),
            "DUNGENESS_EVALUATOR_MAX_SOURCE_BYTES": str(interactive["max_source_bytes"]),
            "DUNGENESS_EVALUATOR_ALLOW_NULL_RETAINED": "1",
        })
    return result


def gateway_model_url(model_access_spec: dict[str, Any]) -> str | None:
    if model_access_spec["mode"] != "live":
        return None
    primary = model_access_spec["primary_model"]
    provider = primary["provider"]
    ma_mod = _load_gateway_model_access()
    routes = ma_mod.MODEL_ACCESS
    if model_access_spec.get("access_selection"):
        from access_selection import resolve_routes

        routes = resolve_routes(ma_mod.DEFAULT_MODEL_ACCESS, model_access_spec["access_selection"])
    if provider not in routes:
        raise ValueError(f"Unknown model access provider: {provider!r}")
    config = routes[provider]
    alias = config.get("gateway_route", provider)
    if config.get("transport") == "google-generate-content":
        return f"http://gateway:8080/model/{alias}/v1beta"
    return f"http://gateway:8080/model/{alias}/v1"


def make_final_score_engine(
    checks_module,
    author,
    env: dict[str, Any],
    output: Path,
    *,
    final_scorer_env: dict[str, str],
    deadline_seconds: int,
):
    """Build a DockerChecks subclass that injects final_scorer_env strictly on /output scorer stage."""
    base_cls = checks_module.DockerChecks

    class FinalScoreEngine(base_cls):
        def __init__(self) -> None:
            super().__init__(author, env, output)
            self._final_scorer_env = dict(final_scorer_env)
            self._final_grading_active = False
            self._deadline: float | None = None

        def begin_final_grading(self) -> None:
            self._final_grading_active = True
            self._deadline = time.monotonic() + float(deadline_seconds)

        def end_final_grading(self) -> None:
            self._final_grading_active = False
            self._deadline = None

        def command(self, label, args, timeout):
            if self._deadline is not None:
                remaining = self._deadline - time.monotonic()
                if remaining <= 0:
                    raise self.author.CheckError(
                        f"Timed out after {deadline_seconds}s: final evaluation deadline reached"
                    )
                timeout = min(float(timeout), max(1.0, remaining))
            return super().command(label, args, timeout)

        def run(self, image, argv, mounts, workdir, env=None, user="10000:10000"):
            if self._final_grading_active and workdir == "/output" and self._final_scorer_env:
                base_env = dict(env or {})
                overlap = sorted(set(base_env) & set(self._final_scorer_env))
                if overlap:
                    raise ValueError(
                        "final_scorer_env collides with trusted scorer runtime environment: "
                        + ", ".join(overlap)
                    )
                merged = {**self._final_scorer_env, **base_env}
                return super().run(image, argv, mounts, workdir, merged, user)
            return super().run(image, argv, mounts, workdir, env, user)

    return FinalScoreEngine()


def _wait_gateway_healthy(author, container: str, *, timeout_seconds: float = 30.0) -> None:
    deadline = time.monotonic() + timeout_seconds
    cmd = [
        "docker",
        "exec",
        container,
        "python",
        "-c",
        "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=1)",
    ]
    while True:
        code, _ = author.run_command(cmd, timeout=5)
        if code == 0:
            return
        try:
            state = json.loads(author.docker("inspect", "--format", "{{json .State}}", container))
        except Exception:
            state = None
        if isinstance(state, dict) and not state.get("Running"):
            raise RuntimeError(
                f"Dungeness gateway exited unexpectedly before becoming healthy "
                f"(exit {state.get('ExitCode')})."
            )
        if time.monotonic() >= deadline:
            raise RuntimeError("Dungeness gateway failed its startup health check.")
        time.sleep(0.25)


def _wait_gateway_settled(author, usage_dir: Path) -> dict[str, Any]:
    deadline = time.monotonic() + GATEWAY_SETTLE_TIMEOUT_SECONDS
    summary_path = usage_dir / "summary.json"
    while True:
        summary = author.json_read(summary_path)
        state = summary.get("usage", {}).get("model_accounting_state")
        if state == "settled":
            return summary
        if state != "pending" or time.monotonic() >= deadline:
            raise RuntimeError("Model accounting is incomplete; no graded result will be issued.")
        time.sleep(0.25)


def _default_offline_summary(run_id: str) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "usage": {
            "searches": 0,
            "fetches": 0,
            "model_requests": 0,
            "model_tokens": 0,
            "model_usd": 0.0,
            "normalized_usd": 0.0,
            "budget_usd": 0.0,
            "billed_usd": 0.0,
            "accounting_method": "gateway",
            "model_accounting_state": "settled",
        },
        "evaluation": {
            "submissions_used": 0,
            "submissions_limit": None,
            "best_score": None,
        },
    }


def _create_interactive_session(
    *,
    spec: dict[str, Any],
    author,
    checks,
    env: dict[str, Any],
    definition: dict[str, Any],
    stage: Path,
    architecture: str,
    problem_network: str,
):
    from dungeness.package.engine import InteractiveEvalSession

    return InteractiveEvalSession(
        spec=spec,
        author=author,
        checks=checks,
        env=env,
        definition=definition,
        stage=stage,
        architecture=architecture,
        problem_network=problem_network,
    )


def _run_harness_phase(
    *,
    author,
    checks,
    engine,
    spec: dict[str, Any],
    source: Path,
    definition: dict[str, Any],
    env: dict[str, Any],
    stage: Path,
    output: Path,
) -> tuple[Path, dict[str, Any], dict[str, Any]]:
    """Launch gateway (+ optional interactive bridge) and harness, then tear down cleanly."""
    package = spec["package"]
    model_access = spec["model_access"]
    limits = spec["limits"]
    interactive = spec["interactive_evaluation"]
    live = model_access["mode"] == "live"
    need_gateway = live or interactive["enabled"]
    relative = definition["evaluator"]["candidate_path"]
    safe_relative(relative)
    entrypoint = resolve_harness_entrypoint(author, spec["harness"])

    workspace = author.writable(stage / "workspace")
    if (source / "content/workspace").exists():
        author.copy_files(author.source_files(source / "content/workspace"), workspace)
        for path in workspace.rglob("*"):
            path.chmod(0o777 if path.is_dir() else 0o666)

    gateway_url = gateway_model_url(model_access) if live else None
    eval_url = "http://gateway:8080/evaluator" if interactive["enabled"] else None
    primary = model_access.get("primary_model") or {
        "provider": "none",
        "name": "none",
        "reasoning_effort": "none",
    }

    evaluation_contract = (
        {
            "interactive": True,
            "command": "/run/openrsi/evaluate",
            "url": eval_url,
            "endpoints": {
                "status": f"{eval_url}/status",
                "score": f"{eval_url}/score",
            },
            "max_parallel_evaluations": interactive["max_parallel"],
            "submissions_limit": interactive["submissions_limit"],
            "timeout_seconds": interactive["timeout_seconds"],
        }
        if interactive["enabled"]
        else {"interactive": False, "command": None}
    )

    task_path = stage / "task.json"
    author.write_json(
        task_path,
        {
            "problem": {
                "id": definition["id"],
                "release": definition["release"],
                "files": "/problem",
            },
            "workspace": "/workspace/repo",
            "candidate_paths": [relative],
            "gateway": gateway_url,
            "model": primary["name"] if live else "none",
            "reasoning_effort": primary["reasoning_effort"] if live else "none",
            "evaluation": evaluation_contract,
            "budget": {
                "max_tokens": limits["max_model_tokens"],
                "max_cost_microusd": round(limits["max_model_credits"] * 1_000_000) if live else 0,
                "max_elapsed_ms": limits["max_seconds"] * 1000,
            },
        },
    )

    usage_dir = output / "usage"
    usage_dir.mkdir(mode=0o700, exist_ok=True)
    agent_network: str | None = None
    problem_network: str | None = None
    gateway_container: str | None = None
    harness_container: str | None = None
    interactive_session = None

    with ExitStack() as stack:
        try:
            if need_gateway:
                agent_network = "dungeness-pkg-agent-" + uuid.uuid4().hex
                author.docker("network", "create", "--internal", agent_network)
            if interactive["enabled"]:
                problem_network = "dungeness-pkg-problem-" + uuid.uuid4().hex
                author.docker("network", "create", "--internal", problem_network)
                interactive_session = _create_interactive_session(
                    spec=spec,
                    author=author,
                    checks=checks,
                    env=env,
                    definition=definition,
                    stage=stage,
                    architecture=package["architecture"],
                    problem_network=problem_network,
                )
                interactive_session.start()

            if need_gateway:
                gateway_container = "dungeness-pkg-gateway-" + uuid.uuid4().hex
                gw_env = build_gateway_environment(
                    spec,
                    env=env,
                    evaluator_port=interactive_session.port if interactive_session is not None else None,
                )
                gw_mounts: list[tuple[str, str, bool]] = [(str(usage_dir), "/usage", True)]
                if live:
                    providers = sorted({pair[0] for pair in model_access["allowed_models"]})
                    requirements = credential_requirements(
                        providers, model_access.get("access_selection")
                    )
                    supplied = _collect_supplied_credentials(model_access)
                    paths, _ = stack.enter_context(prepare_credentials(requirements, supplied))
                    gw_mounts.append(
                        (paths["DUNGENESS_CREDENTIALS_FILE"], "/run/dungeness/credentials.json", False)
                    )
                    for name, file_spec in requirements["files"].items():
                        gw_mounts.append((paths[name], file_spec["mount_path"], False))
                        gw_env[file_spec["gateway_env"]] = file_spec["mount_path"]
                    if model_access.get("pricing_file"):
                        gw_mounts.append((model_access["pricing_file"], "/run/dungeness/pricing.yaml", False))

                gw_args = [
                    "create",
                    "--name",
                    gateway_container,
                    "--platform",
                    "linux/" + package["architecture"],
                    "--network",
                    "bridge" if live else agent_network,
                    *([] if live else ["--network-alias", "gateway"]),
                    "--read-only",
                    "--cap-drop",
                    "ALL",
                    "--security-opt",
                    "no-new-privileges",
                    "--sysctl",
                    "net.ipv4.ip_forward=0",
                    "--sysctl",
                    "net.ipv6.conf.all.forwarding=0",
                    "--pids-limit",
                    "128",
                    "--memory",
                    "1g",
                    "--memory-swap",
                    "1g",
                    "--cpus",
                    "2",
                    "--user",
                    f"{os.getuid()}:{os.getgid()}",
                    "--log-driver",
                    "none",
                    "--no-healthcheck",
                    "--ulimit",
                    "core=0",
                    "--tmpfs",
                    "/tmp:rw,noexec,nosuid,nodev,size=128m",
                    "--workdir",
                    "/app",
                ]
                for src, dst, writable in gw_mounts:
                    if "," in src:
                        raise ValueError("Gateway mount paths must not contain commas.")
                    gw_args += [
                        "--mount",
                        f"type=bind,src={src},dst={dst}" + ("" if writable else ",readonly"),
                    ]
                for key, value in gw_env.items():
                    gw_args += ["--env", f"{key}={value}"]
                author.docker(
                    *gw_args,
                    "--entrypoint",
                    "python",
                    package["gateway_image"],
                    "/app/gateway.py",
                )
                if live:
                    author.docker("network", "connect", "--alias", "gateway", agent_network, gateway_container)
                if problem_network is not None:
                    author.docker("network", "connect", problem_network, gateway_container)
                author.docker("start", gateway_container)
                _wait_gateway_healthy(author, gateway_container)

            # Use caller-resolved workspace limits verbatim (Rule 3: never clamp/rewrite).
            ws_limits = {
                **env["limits"]["harness"],
                **spec["resources"]["workspace"],
                "timeout_seconds": limits["max_seconds"],
            }
            harness_env: dict[str, str] = {
                "OPENRSI_TASK": "/run/task.json",
                "OPENRSI_WORKSPACE": "/workspace/repo",
                "CANDIDATE_PATH": "/workspace/repo/" + relative,
                "DUNGENESS_AGENT_TIMEOUT_SEC": str(limits["max_seconds"]),
                "DUNGENESS_AGENT_DEADLINE_EPOCH": str(time.time() + limits["max_seconds"]),
            }
            if live and gateway_url is not None:
                harness_env.update({
                    "OPENAI_BASE_URL": gateway_url,
                    "OPENAI_API_KEY": "testbed",
                    "ANTHROPIC_BASE_URL": gateway_url.removesuffix("/v1"),
                    "ANTHROPIC_API_KEY": "testbed",
                    "TESTBED_GATEWAY_URL": "http://gateway:8080",
                })
                if primary["provider"] == "claude-subscription":
                    harness_env["ANTHROPIC_AUTH_TOKEN"] = "testbed"
            elif need_gateway:
                harness_env["TESTBED_GATEWAY_URL"] = "http://gateway:8080"

            mounts: list[tuple[Path, str, bool]] = [
                (workspace, "/workspace/repo", True),
                (task_path, "/run/task.json", False),
                (source / "content/problem", "/problem", False),
            ]
            if interactive_session is not None:
                eval_client_timeout = max(limits["max_seconds"], interactive["timeout_seconds"], 1) + 600
                harness_env.update({
                    "DEV_SCORER_URL": eval_url,
                    "OPENRSI_EVALUATE_URL": eval_url,
                    "OPENRSI_EVALUATE_TIMEOUT_SECONDS": str(eval_client_timeout),
                })
                mounts.append((interactive_session.cli_dir, "/run/openrsi", False))

            harness_container = engine.create(
                spec["harness"]["image"],
                entrypoint,
                mounts,
                "/workspace/repo",
                ws_limits,
                harness_env,
                network=agent_network or "none",
            )
            started_at = utc_now()
            started_mono = time.monotonic()
            timed_out = False
            try:
                engine.command("harness", ["docker", "start", "-a", harness_container], limits["max_seconds"])
            except author.CheckError as error:
                if not str(error).startswith("Timed out"):
                    raise
                timed_out = True
            finished_at = utc_now()
            elapsed_ms = max(0, round((time.monotonic() - started_mono) * 1000))

            # Stop submitted processes before shutting down interactive eval or capturing candidate.
            author.docker("stop", "--time", "1", harness_container)
            if interactive_session is not None:
                interactive_session.shutdown()
                interactive_session = None
            state = json.loads(author.docker("inspect", "--format", "{{json .State}}", harness_container))
            if state.get("Running") or state.get("Error"):
                raise RuntimeError("Harness did not stop cleanly; candidate capture refused.")
            harness_meta = {
                "exit_code": state["ExitCode"],
                "timed_out": timed_out,
                "started_at": started_at,
                "finished_at": finished_at,
                "elapsed_ms": elapsed_ms,
            }
            author.write_json(output / "harness.json", harness_meta)

            if need_gateway:
                summary = _wait_gateway_settled(author, usage_dir)
                (usage_dir / "events.jsonl").touch(exist_ok=True)
            else:
                summary = _default_offline_summary(spec["run_id"])
                author.write_json(usage_dir / "summary.json", summary)
                (usage_dir / "events.jsonl").touch(exist_ok=True)

            # Optional harness recovery directory (.openrsi) preserved with no-follow bounds.
            recovery_src = workspace / ".openrsi"
            if recovery_src.is_dir() and not recovery_src.is_symlink():
                try:
                    author.copy_files(author.source_files(recovery_src), output / "harness-recovery")
                except Exception:
                    pass

            return workspace.resolve() / relative, harness_meta, summary
        finally:
            cleanup_errors: list[str] = []
            if interactive_session is not None:
                try:
                    interactive_session.shutdown()
                except Exception as error:
                    cleanup_errors.append(str(error))
            for container in (harness_container, gateway_container):
                if container:
                    try:
                        author.docker("rm", "-f", container)
                    except Exception as error:
                        cleanup_errors.append(str(error))
            for net in (problem_network, agent_network):
                if net:
                    try:
                        author.docker("network", "rm", net)
                    except Exception as error:
                        cleanup_errors.append(str(error))
            if cleanup_errors:
                raise RuntimeError(
                    "Package runtime cleanup failed: " + "; ".join(cleanup_errors)
                )


def run_package(
    spec_or_path: dict[str, Any] | Path | str,
    *,
    validate_only: bool = False,
    skip_image_check: bool = False,
) -> dict[str, Any]:
    """Validate and execute one openrsi-problem-v1 package run."""
    if skip_image_check and not validate_only:
        raise ValueError("skip_image_check is only permitted with validate_only=True.")
    if isinstance(spec_or_path, (Path, str)):
        raw_spec = json.loads(Path(spec_or_path).read_text(encoding="utf-8"))
    else:
        raw_spec = spec_or_path
    spec = validate_package_spec(raw_spec)
    package = spec["package"]
    author, checks, contract = load_verified_tools(package["tools"], package["tools_sha256"])

    output = Path(spec["output"])
    if not validate_only:
        if output.exists():
            if not output.is_dir() or any(output.iterdir()):
                raise ValueError(f"Output directory already exists and is not empty: {output}")
        else:
            output.mkdir(parents=True, mode=0o755)

    engine_ref: list[Any] = [None]

    def _run_within_scratch(root: Path, effective_output: Path) -> dict[str, Any]:
        source_dir = root / "source"
        definition = load_verified_source(
            author, Path(package["source"]), source_dir, package["source_sha256"]
        )
        validate_interactive_policy(definition, spec)
        resolve_harness_entrypoint(author, spec["harness"])

        env = contract.environment(source_dir, author)
        declared_arch = env["requirements"]["architecture"]
        allowed_archs = declared_arch if isinstance(declared_arch, list) else [declared_arch]
        if package["architecture"] not in allowed_archs:
            raise ValueError(
                f"Runtime architecture {package['architecture']!r} is unsupported by problem "
                f"(declared: {allowed_archs})."
            )
        env["requirements"]["architecture"] = package["architecture"]
        actual = checks.docker_runtime(author, env, effective_output)
        required_capacity = validate_host_capacity(spec, env, actual, contract)

        if not skip_image_check:
            images = [spec["harness"]["image"], package["evaluator_image"]]
            if package["gateway_image"] is not None:
                images.append(package["gateway_image"])
            for image in dict.fromkeys(images):
                inspect_image(author, image, package["architecture"])

        if validate_only:
            return {
                "valid": True,
                "run_id": spec["run_id"],
                "problem": {
                    "id": definition["id"],
                    "release": definition["release"],
                    "candidate_path": definition["evaluator"]["candidate_path"],
                },
                "required_capacity": required_capacity,
                "runtime": actual,
                "interactive_evaluation": spec["interactive_evaluation"],
                "limits": spec["limits"],
                "resources": spec["resources"],
                "images_checked": not skip_image_check,
            }

        started_at = utc_now()
        engine = make_final_score_engine(
            checks,
            author,
            env,
            effective_output,
            final_scorer_env=spec["final_scorer_env"],
            deadline_seconds=spec["limits"]["final_evaluation_timeout_seconds"],
        )
        engine_ref[0] = engine
        try:
            candidate_path, harness_meta, summary = _run_harness_phase(
                author=author,
                checks=checks,
                engine=engine,
                spec=spec,
                source=source_dir,
                definition=definition,
                env=env,
                stage=root / "harness",
                output=effective_output,
            )

            # Independent final grading on a frozen snapshot (Rule 5: interactive results never set final score).
            candidate_rel = definition["evaluator"]["candidate_path"]
            candidate_digest: str | None = None
            try:
                _, candidate_digest = capture_candidate(
                    candidate_path,
                    effective_output / "candidate",
                    candidate_rel,
                    max_bytes=MAX_TOTAL_BYTES,
                )
            except ValueError:
                evaluation = {"status": "invalid", "reason": "candidate_missing_or_file_policy"}
            else:
                engine.begin_final_grading()
                try:
                    evaluation = checks.score(
                        author,
                        engine,
                        package["evaluator_image"],
                        definition["evaluator"],
                        effective_output / "candidate",
                        root / "score",
                        env,
                    )
                finally:
                    engine.end_final_grading()

            finished_at = utc_now()
            result_doc = {
                "schema_version": 1,
                "run_id": spec["run_id"],
                "problem": {
                    "id": definition["id"],
                    "release": definition["release"],
                    "candidate_path": candidate_rel,
                },
                "evaluation": evaluation,
                "candidate_digest": candidate_digest,
                "runtime": actual,
                "verification_gaps": env["verification_gaps"],
            }
            author.write_json(effective_output / "result.json", result_doc)

            eval_summary = summary.get("evaluation") if isinstance(summary.get("evaluation"), dict) else {}
            record_doc = {
                "schema_version": 1,
                "type": "package-run",
                "id": spec["run_id"],
                "created_at": started_at,
                "data": {
                    "run_id": spec["run_id"],
                    "status": "completed",
                    "started_at": started_at,
                    "finished_at": finished_at,
                    "problem": {
                        "id": definition["id"],
                        "release": definition["release"],
                        "source_sha256": package["source_sha256"],
                        "tools_sha256": package["tools_sha256"],
                    },
                    "harness": {
                        "exit_code": harness_meta["exit_code"],
                        "timed_out": harness_meta["timed_out"],
                    },
                    "metric": env["score"],
                    "evaluation": {
                        "status": evaluation.get("status"),
                        "score": evaluation.get("score"),
                        "candidate_digest": candidate_digest,
                        "interactive_enabled": spec["interactive_evaluation"]["enabled"],
                        "interactive_submissions_used": eval_summary.get("submissions_used", 0),
                        "interactive_best_score": eval_summary.get("best_score"),
                    },
                    "usage": summary.get("usage", {}),
                },
            }
            author.write_json(effective_output / "record.json", record_doc)
            return result_doc
        finally:
            engine.close()

    if validate_only:
        with tempfile.TemporaryDirectory(prefix="dungeness-pkg-validate-") as tmp:
            root = Path(tmp)
            return _run_within_scratch(root, root)

    with checks.docker_scratch("dungeness-package-", lambda: engine_ref[0], dir=output) as root:
        return _run_within_scratch(root, output)


def main(argv: list[str] | None = None) -> int:
    def _interrupted(*_):
        raise KeyboardInterrupt()

    signal.signal(signal.SIGTERM, _interrupted)
    os.umask(0o022)
    args = sys.argv[1:] if argv is None else argv
    validate_only = False
    skip_image_check = False
    positional: list[str] = []
    for arg in args:
        if arg == "--validate-only":
            validate_only = True
        elif arg == "--skip-image-check":
            skip_image_check = True
        elif arg.startswith("-"):
            print(f"unknown option: {arg}", file=sys.stderr)
            return 2
        else:
            positional.append(arg)
    if len(positional) != 1:
        print(
            "usage: dungeness run-package <spec.json> [--validate-only] [--skip-image-check]",
            file=sys.stderr,
        )
        return 2
    try:
        result = run_package(
            Path(positional[0]),
            validate_only=validate_only,
            skip_image_check=skip_image_check,
        )
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    if validate_only:
        print(json.dumps(result, indent=2, sort_keys=True))
    return 0

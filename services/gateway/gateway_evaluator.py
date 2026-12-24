"""Gateway-mediated access to a stateless per-run evaluator sidecar.

The submitted harness reaches `/evaluator/status` and `/evaluator/score` on the
gateway over `agent_internal`. The evaluator sidecar lives exclusively on
`problem_internal` without the `usage/` mount, `.event-token`, or external
egress. Candidate payloads are forwarded as bounded opaque bytes so the gateway
never unpacks untrusted archives in the credential-bearing process.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
from collections import deque
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import time
from typing import Any

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from gateway_usage import (
    METRICS,
    finite_number,
    log_event,
    private_directory,
    private_file,
    private_read,
    utc_now,
)

SHA256_RE = re.compile(r"[0-9a-f]{64}")
STATUS_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
ALLOWED_CONTENT_TYPES = frozenset({"application/octet-stream", "application/x-tar"})
PACKAGE_DIGEST_FORMAT = "openrsi-package-files-sha256-v1"
MAX_SELECT_FINAL_BYTES = 16 * 1024
DEFAULT_MAX_SOURCE_BYTES = 16 * 1024 * 1024
MAX_SOURCE_BYTES_CEILING = 32 * 1024 * 1024
# JSON escaping can expand up to 8 MiB of valid UTF-8 source up to 6x (~48 MiB).
MAX_EVALUATOR_RESPONSE_BYTES = 64 * 1024 * 1024
MAX_RETAINED_CANDIDATE_BYTES = 8 * 1024 * 1024
MAX_RETAINED_CANDIDATE_FILES = 2000
MAX_DETAIL_CHARS = 65536
MAX_NOTE_CHARS = 4096
MAX_REASON_CHARS = 256
MAX_ERROR_CHARS = 400
MAX_FILENAME_CHARS = 512
DEFAULT_MAX_EVALUATOR_WAITERS = 16
MAX_EVALUATOR_WAITERS_CEILING = 32


def parse_evaluator_settings(environ: os._Environ[str] | dict[str, str]) -> dict[str, Any]:
    """Validate fixed evaluator settings before opening gateway resources."""
    raw_port = environ.get("DUNGENESS_EVALUATOR_PORT", "").strip()
    if not raw_port:
        return {
            "enabled": False,
            "port": None,
            "submissions_limit": None,
            "max_parallel": 1,
            "max_waiters": DEFAULT_MAX_EVALUATOR_WAITERS,
            "direction": "minimize",
            "timeout_seconds": 1800.0,
            "max_source_bytes": DEFAULT_MAX_SOURCE_BYTES,
            "allow_null_retained_candidate": False,
        }
    try:
        port = int(raw_port)
    except ValueError:
        raise ValueError("DUNGENESS_EVALUATOR_PORT must be an integer in 1..65535.") from None
    if not 1 <= port <= 65535:
        raise ValueError("DUNGENESS_EVALUATOR_PORT must be an integer in 1..65535.")

    raw_submissions = environ.get("DUNGENESS_MAX_SUBMISSIONS", "200").strip()
    try:
        submissions_limit = int(raw_submissions)
    except ValueError:
        raise ValueError("DUNGENESS_MAX_SUBMISSIONS must be a non-negative integer.") from None
    if submissions_limit < 0:
        raise ValueError("DUNGENESS_MAX_SUBMISSIONS must be a non-negative integer.")

    raw_parallel = environ.get("DUNGENESS_MAX_PARALLEL_EVALUATIONS", "1").strip()
    try:
        max_parallel = int(raw_parallel)
    except ValueError:
        raise ValueError("DUNGENESS_MAX_PARALLEL_EVALUATIONS must be 1..16.") from None
    if not 1 <= max_parallel <= 16:
        raise ValueError("DUNGENESS_MAX_PARALLEL_EVALUATIONS must be 1..16.")

    direction = environ.get("DUNGENESS_EVALUATOR_DIRECTION", "minimize").strip()
    if direction not in {"minimize", "maximize"}:
        raise ValueError("DUNGENESS_EVALUATOR_DIRECTION must be minimize or maximize.")

    raw_timeout = environ.get("DUNGENESS_EVALUATOR_TIMEOUT_SECONDS", "1800").strip()
    try:
        timeout_seconds = float(raw_timeout)
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError
    except ValueError:
        raise ValueError("DUNGENESS_EVALUATOR_TIMEOUT_SECONDS must be finite and positive.") from None

    raw_max_bytes = environ.get(
        "DUNGENESS_EVALUATOR_MAX_SOURCE_BYTES", str(DEFAULT_MAX_SOURCE_BYTES)
    ).strip()
    try:
        max_source_bytes = int(raw_max_bytes)
    except ValueError:
        raise ValueError("DUNGENESS_EVALUATOR_MAX_SOURCE_BYTES must be an integer.") from None
    if not 1 <= max_source_bytes <= MAX_SOURCE_BYTES_CEILING:
        raise ValueError(
            f"DUNGENESS_EVALUATOR_MAX_SOURCE_BYTES must be in 1..{MAX_SOURCE_BYTES_CEILING}."
        )

    raw_waiters = environ.get(
        "DUNGENESS_EVALUATOR_MAX_WAITERS", str(DEFAULT_MAX_EVALUATOR_WAITERS)
    ).strip()
    try:
        max_waiters = int(raw_waiters)
    except ValueError:
        raise ValueError(
            f"DUNGENESS_EVALUATOR_MAX_WAITERS must be in 0..{MAX_EVALUATOR_WAITERS_CEILING}."
        ) from None
    if not 0 <= max_waiters <= MAX_EVALUATOR_WAITERS_CEILING:
        raise ValueError(
            f"DUNGENESS_EVALUATOR_MAX_WAITERS must be in 0..{MAX_EVALUATOR_WAITERS_CEILING}."
        )

    raw_allow_null = environ.get("DUNGENESS_EVALUATOR_ALLOW_NULL_RETAINED", "").strip()
    if raw_allow_null not in {"", "0", "1"}:
        raise ValueError("DUNGENESS_EVALUATOR_ALLOW_NULL_RETAINED must be 0 or 1.")
    allow_null_retained_candidate = raw_allow_null == "1"

    return {
        "enabled": True,
        "port": port,
        "submissions_limit": submissions_limit,
        "max_parallel": max_parallel,
        "max_waiters": max_waiters,
        "direction": direction,
        "timeout_seconds": timeout_seconds,
        "max_source_bytes": max_source_bytes,
        "allow_null_retained_candidate": allow_null_retained_candidate,
    }


def _safe_relative_posix(path: str) -> str:
    if not isinstance(path, str) or not path or len(path) > 512:
        raise ValueError("Invalid retained candidate file path.")
    if any(ch in path for ch in ("\\", "\0", "\n", "\r")):
        raise ValueError("Invalid retained candidate file path.")
    parts = PurePosixPath(path).parts
    if not parts or path != "/".join(parts) or parts[0] == "/" or any(
        part in {"", ".", ".."} for part in parts
    ):
        raise ValueError("Retained candidate file path must be safe and relative.")
    return path


def verify_retained_candidate(
    retained: Any, expected_digest: str | None
) -> dict[str, Any]:
    """Verify a retained candidate envelope against its declared digest without unpacking archives.

    Supports both the legacy v1 null-delimited UTF-8 digest format (when
    ``digest_format`` is omitted) and the canonical package runner format
    (``openrsi-package-files-sha256-v1``).
    """
    if not isinstance(expected_digest, str) or not SHA256_RE.fullmatch(expected_digest):
        raise ValueError("Retained candidate requires a 64-hex candidate_sha256.")
    if (
        not isinstance(retained, dict)
        or type(retained.get("schema_version")) is not int
        or retained["schema_version"] != 1
        or retained.get("candidate_sha256") != expected_digest
    ):
        raise ValueError("Malformed retained_candidate envelope.")

    digest_format = retained.get("digest_format")
    if digest_format is None:
        if set(retained) != {"schema_version", "candidate_sha256", "files"}:
            raise ValueError("Malformed retained_candidate envelope.")
        files = retained["files"]
        if not isinstance(files, dict) or not 0 < len(files) <= MAX_RETAINED_CANDIDATE_FILES:
            raise ValueError("Retained candidate file count is out of bounds.")

        normalized_files: dict[str, str] = {}
        checksum = hashlib.sha256()
        total_bytes = 0
        for name, text in sorted(files.items()):
            safe_name = _safe_relative_posix(name)
            if not isinstance(text, str):
                raise ValueError("Retained candidate content must be UTF-8 text.")
            encoded = text.encode("utf-8")
            total_bytes += len(encoded)
            if total_bytes > MAX_RETAINED_CANDIDATE_BYTES:
                raise ValueError("Retained candidate exceeds 8 MiB.")
            checksum.update(safe_name.encode("utf-8") + b"\0" + encoded + b"\0")
            normalized_files[safe_name] = text

        if checksum.hexdigest() != expected_digest:
            raise ValueError("Retained candidate digest does not match its files.")

        return {
            "schema_version": 1,
            "candidate_sha256": expected_digest,
            "files": normalized_files,
        }

    if digest_format != PACKAGE_DIGEST_FORMAT:
        raise ValueError("Unsupported retained_candidate digest_format.")
    allowed_keys = {
        "schema_version",
        "digest_format",
        "candidate_sha256",
        "files",
        "files_base64",
    }
    if not {"schema_version", "digest_format", "candidate_sha256", "files"} <= set(retained) or (
        set(retained) - allowed_keys
    ):
        raise ValueError("Malformed retained_candidate envelope.")
    files = retained["files"]
    files_b64 = retained.get("files_base64", {})
    if not isinstance(files, dict) or not isinstance(files_b64, dict):
        raise ValueError("Retained candidate files must be JSON objects.")
    total_files = len(files) + len(files_b64)
    if not 0 < total_files <= MAX_RETAINED_CANDIDATE_FILES:
        raise ValueError("Retained candidate file count is out of bounds.")

    normalized_files = {}
    normalized_b64: dict[str, str] = {}
    seen_lower: set[str] = set()
    file_digests: dict[str, str] = {}
    total_bytes = 0

    for name, text in sorted(files.items()):
        safe_name = _safe_relative_posix(name)
        lower = safe_name.lower()
        if lower in seen_lower:
            raise ValueError("Retained candidate contains duplicate or case-colliding paths.")
        if not isinstance(text, str):
            raise ValueError("Retained candidate content must be UTF-8 text.")
        encoded = text.encode("utf-8")
        total_bytes += len(encoded)
        if total_bytes > MAX_RETAINED_CANDIDATE_BYTES:
            raise ValueError("Retained candidate exceeds 8 MiB.")
        seen_lower.add(lower)
        normalized_files[safe_name] = text
        file_digests[safe_name] = hashlib.sha256(encoded).hexdigest()

    for name, b64_text in sorted(files_b64.items()):
        safe_name = _safe_relative_posix(name)
        lower = safe_name.lower()
        if lower in seen_lower:
            raise ValueError("Retained candidate contains duplicate or case-colliding paths.")
        if not isinstance(b64_text, str):
            raise ValueError("Retained candidate binary content must be base64 text.")
        try:
            decoded = base64.b64decode(b64_text, validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("Retained candidate binary content is not valid base64.") from None
        total_bytes += len(decoded)
        if total_bytes > MAX_RETAINED_CANDIDATE_BYTES:
            raise ValueError("Retained candidate exceeds 8 MiB.")
        seen_lower.add(lower)
        normalized_b64[safe_name] = base64.b64encode(decoded).decode("ascii")
        file_digests[safe_name] = hashlib.sha256(decoded).hexdigest()

    canonical = json.dumps(
        file_digests,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    if hashlib.sha256(canonical).hexdigest() != expected_digest:
        raise ValueError("Retained candidate digest does not match its files.")

    document: dict[str, Any] = {
        "schema_version": 1,
        "digest_format": PACKAGE_DIGEST_FORMAT,
        "candidate_sha256": expected_digest,
        "files": normalized_files,
    }
    if normalized_b64:
        document["files_base64"] = normalized_b64
    return document


def validate_and_retain_candidate(
    usage_dir: Path, retained: Any, expected_digest: str | None
) -> None:
    """Verify canonical candidate files against their digest and persist atomically."""
    document = verify_retained_candidate(retained, expected_digest)
    assert isinstance(expected_digest, str)

    root = usage_dir / "passing-candidates"
    private_directory(root)
    target = root / f"{expected_digest}.json"
    if target.is_symlink():
        raise ValueError("Retained candidate target cannot be a symlink.")
    if target.exists():
        if not target.is_file():
            raise ValueError("Retained candidate target must be a regular file.")
        return
    temporary = root / f".candidate-{expected_digest}-{os.getpid()}-{time.time_ns()}.tmp"
    try:
        with private_file(temporary) as output:
            json.dump(document, output, ensure_ascii=False, separators=(",", ":"))
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def extract_metrics(payload: dict[str, Any]) -> dict[str, float | int]:
    """Normalize finite supplemental metrics without challenge-specific assumptions."""
    metrics: dict[str, float | int] = {}
    raw_metrics = payload.get("metrics")
    if isinstance(raw_metrics, dict):
        for key, value in raw_metrics.items():
            if (
                isinstance(key, str)
                and 1 <= len(key) <= 64
                and finite_number(value) is not None
            ):
                metrics[key] = value
        return metrics
    for key in ("avg_toffoli", "peak_qubits"):
        if finite_number(payload.get(key)) is not None:
            metrics[key] = payload[key]
    return metrics


def sanitize_findings(value: Any) -> list[dict[str, Any]] | None:
    if not isinstance(value, list):
        return None
    cleaned: list[dict[str, Any]] = []
    for item in value[:20]:
        if not isinstance(item, dict):
            continue
        entry: dict[str, Any] = {}
        if isinstance(item.get("path"), str):
            entry["path"] = item["path"][:256]
        if isinstance(item.get("rule"), str):
            entry["rule"] = item["rule"][:128]
        if type(item.get("line")) is int and item["line"] >= 1:
            entry["line"] = item["line"]
        if entry:
            cleaned.append(entry)
    return cleaned


class EvaluatorProxy:
    """Forward opaque candidate payloads to `dev-scorer` and commit run events."""

    def __init__(self, gateway: Any, settings: dict[str, Any]) -> None:
        self.gateway = gateway
        self.enabled: bool = settings["enabled"]
        self.port: int | None = settings["port"]
        self.max_parallel: int = settings["max_parallel"]
        self.max_waiters: int = settings["max_waiters"]
        self.direction: str = settings["direction"]
        self.timeout_seconds: float = settings["timeout_seconds"]
        self.max_source_bytes: int = settings["max_source_bytes"]
        self.allow_null_retained_candidate: bool = bool(
            settings.get("allow_null_retained_candidate", False)
        )
        self._active = 0
        self._waiters: deque[asyncio.Event] = deque()
        self._select_lock = asyncio.Lock()
        self.client: httpx.AsyncClient | None = (
            httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout_seconds, connect=10.0),
                trust_env=False,
                follow_redirects=False,
            )
            if self.enabled
            else None
        )

    async def aclose(self) -> None:
        if self.client is not None:
            await self.client.aclose()

    def status_response(self, request: Request) -> Response:
        if not self.enabled:
            return JSONResponse({"error": "No evaluator sidecar assigned."}, status_code=404)
        if request.url.query:
            return JSONResponse(
                {"error": "Evaluator status does not accept query parameters."},
                status_code=400,
            )
        return JSONResponse(
            {
                **self.gateway.ledger.evaluation_status(),
                "max_parallel_evaluations": self.max_parallel,
            }
        )

    def _wake_next_waiter(self) -> None:
        if self._active < self.max_parallel and self._waiters:
            self._waiters[0].set()

    async def _acquire_slot(self, request: Request) -> str:
        """Acquire a parallel evaluation slot or enforce bounded FIFO waiting."""
        if self.gateway.stopping:
            return "stopping"
        disconnected = getattr(request.state, "gateway_disconnected", None)
        if disconnected is not None and disconnected.is_set():
            return "disconnected"
        if self._active < self.max_parallel and not self._waiters:
            self._active += 1
            return "acquired"
        if len(self._waiters) >= self.max_waiters:
            return "queue_full"
        ticket = asyncio.Event()
        self._waiters.append(ticket)
        try:
            while True:
                if self.gateway.stopping:
                    return "stopping"
                if disconnected is not None and disconnected.is_set():
                    return "disconnected"
                if self._waiters[0] is ticket and self._active < self.max_parallel:
                    self._active += 1
                    return "acquired"
                ticket.clear()
                try:
                    await asyncio.wait_for(ticket.wait(), timeout=0.1)
                except TimeoutError:
                    continue
        finally:
            self._waiters.remove(ticket)
            self._wake_next_waiter()

    async def score_response(self, request: Request) -> Response:
        if not self.enabled or self.client is None or self.port is None:
            return JSONResponse({"error": "No evaluator sidecar assigned."}, status_code=404)
        if request.url.query:
            return JSONResponse(
                {"error": "Evaluator requests do not accept query parameters."},
                status_code=400,
            )
        content_type = (
            request.headers.get("content-type", "application/octet-stream")
            .partition(";")[0]
            .strip()
            .lower()
        )
        if not content_type:
            content_type = "application/octet-stream"
        if content_type not in ALLOWED_CONTENT_TYPES:
            return JSONResponse(
                {"error": "Unsupported candidate content-type."}, status_code=400
            )
        body = await request.body()
        if not 0 < len(body) <= self.max_source_bytes:
            return JSONResponse(
                {"error": "missing or oversized candidate"}, status_code=400
            )
        source_sha256 = hashlib.sha256(body).hexdigest()
        request_id = getattr(request.state, "request_id", None)

        queued_at = time.monotonic()
        slot_state = await self._acquire_slot(request)
        if slot_state != "acquired":
            if slot_state == "queue_full":
                return JSONResponse(
                    {"error": "evaluation queue is full; retry after active evaluations finish"},
                    status_code=429,
                    headers={"retry-after": "5"},
                )
            if slot_state == "stopping":
                return JSONResponse(
                    {"error": "Gateway is stopping; no new evaluations can start."},
                    status_code=503,
                )
            return JSONResponse(
                {"error": "Evaluation request cancelled before dispatch."},
                status_code=499,
            )

        queue_wait_ms = max(0, round((time.monotonic() - queued_at) * 1000))
        try:
            event_id = self.gateway.ledger.admit_evaluation(
                source_sha256=source_sha256,
                request_id=request_id,
                queue_wait_ms=queue_wait_ms,
            )
            if event_id is None:
                METRICS.increment(
                    "testbed_gateway_budget_rejections_total",
                    labels={"operation": "evaluator.score"},
                )
                return JSONResponse(
                    {"error": "submission budget exhausted"}, status_code=429
                )

            started = time.monotonic()
            target_url = f"http://dev-scorer:{self.port}/score"
            forward_headers = {
                "content-type": content_type,
                "accept": "application/json",
                "accept-encoding": "identity",
                "user-agent": "dungeness-gateway/1",
            }
            raw_filename = request.headers.get("x-candidate-filename")
            if raw_filename is not None:
                candidate_filename = raw_filename.strip()
                if candidate_filename:
                    try:
                        forward_headers["x-candidate-filename"] = _safe_relative_posix(
                            candidate_filename
                        )
                    except ValueError:
                        self.gateway.ledger.refund_evaluation(
                            event_id=event_id, request_id=request_id
                        )
                        return JSONResponse(
                            {"error": "invalid candidate filename header"}, status_code=400
                        )
            try:
                async with self.client.stream(
                    "POST",
                    target_url,
                    content=body,
                    headers=forward_headers,
                ) as upstream:
                    upstream_status = upstream.status_code
                    raw = bytearray()
                    async for chunk in upstream.aiter_bytes():
                        raw.extend(chunk)
                        if len(raw) > MAX_EVALUATOR_RESPONSE_BYTES:
                            raise ValueError("Evaluator response exceeded size limit.")
            except asyncio.CancelledError:
                duration_ms = round((time.monotonic() - started) * 1000)
                self.gateway.ledger.complete_evaluation(
                    event_id=event_id,
                    request_id=request_id,
                    data={
                        "operation": "score",
                        "status": "cancelled",
                        "duration_ms": duration_ms,
                        "queue_wait_ms": queue_wait_ms,
                        "source_sha256": source_sha256,
                    },
                    direction=self.direction,
                )
                raise
            except httpx.TimeoutException:
                duration_ms = round((time.monotonic() - started) * 1000)
                self.gateway.ledger.complete_evaluation(
                    event_id=event_id,
                    request_id=request_id,
                    data={
                        "operation": "score",
                        "status": "timeout",
                        "duration_ms": duration_ms,
                        "queue_wait_ms": queue_wait_ms,
                        "source_sha256": source_sha256,
                    },
                    direction=self.direction,
                )
                return JSONResponse(
                    {"error": "candidate evaluation timed out"}, status_code=504
                )
            except (httpx.HTTPError, ValueError):
                duration_ms = round((time.monotonic() - started) * 1000)
                self.gateway.ledger.complete_evaluation(
                    event_id=event_id,
                    request_id=request_id,
                    data={
                        "operation": "score",
                        "status": "error",
                        "duration_ms": duration_ms,
                        "queue_wait_ms": queue_wait_ms,
                        "source_sha256": source_sha256,
                    },
                    direction=self.direction,
                )
                return JSONResponse({"error": "scoring failed"}, status_code=502)

            duration_ms = round((time.monotonic() - started) * 1000)

            if upstream_status == 400:
                self.gateway.ledger.refund_evaluation(
                    event_id=event_id, request_id=request_id
                )
                message = "invalid candidate archive"
                try:
                    parsed_err = json.loads(raw)
                    if isinstance(parsed_err, dict) and isinstance(
                        parsed_err.get("error"), str
                    ):
                        text = parsed_err["error"].strip()
                        if text:
                            message = text[:MAX_ERROR_CHARS]
                except (ValueError, UnicodeError):
                    pass
                return JSONResponse({"error": message}, status_code=400)

            if upstream_status != 200:
                # The package bridge explicitly cancels outstanding scores on
                # harness exit. A generic 503 or transport failure is still an error.
                cancelled = upstream_status == 499
                self.gateway.ledger.complete_evaluation(
                    event_id=event_id,
                    request_id=request_id,
                    data={
                        "operation": "score",
                        "status": "cancelled" if cancelled else "error",
                        "duration_ms": duration_ms,
                        "queue_wait_ms": queue_wait_ms,
                        "source_sha256": source_sha256,
                    },
                    direction=self.direction,
                )
                if cancelled:
                    return JSONResponse({"error": "Evaluation cancelled."}, status_code=499)
                return JSONResponse({"error": "scoring failed"}, status_code=502)

            try:
                scorer_payload = json.loads(raw)
                if not isinstance(scorer_payload, dict):
                    raise ValueError("Evaluator response must be a JSON object.")
                status = scorer_payload.get("status")
                if not isinstance(status, str) or not STATUS_RE.fullmatch(status):
                    raise ValueError("Invalid evaluator status.")
                has_retained_key = "retained_candidate" in scorer_payload
                retained = scorer_payload.pop("retained_candidate", None)
                candidate_sha256 = scorer_payload.get("candidate_sha256")
                if candidate_sha256 is not None and (
                    not isinstance(candidate_sha256, str)
                    or not SHA256_RE.fullmatch(candidate_sha256)
                ):
                    raise ValueError("Invalid candidate_sha256.")
                if status in {"ok", "valid"}:
                    if finite_number(scorer_payload.get("score")) is None:
                        raise ValueError("Passing evaluation requires a finite numeric score.")
                    if retained is None:
                        if not (self.allow_null_retained_candidate and has_retained_key):
                            raise ValueError(
                                "Passing evaluation requires retained_candidate from a stateless-evaluator-v1 sidecar."
                            )
                    else:
                        validate_and_retain_candidate(
                            self.gateway.ledger.directory, retained, candidate_sha256
                        )
            except (ValueError, TypeError, OSError, RecursionError) as error:
                log_event(
                    "evaluator_invalid_response",
                    run_id=self.gateway.run_id,
                    request_id=request_id,
                    error_type=type(error).__name__,
                    level="error",
                )
                self.gateway.ledger.complete_evaluation(
                    event_id=event_id,
                    request_id=request_id,
                    data={
                        "operation": "score",
                        "status": "error",
                        "duration_ms": duration_ms,
                        "queue_wait_ms": queue_wait_ms,
                        "source_sha256": source_sha256,
                    },
                    direction=self.direction,
                )
                return JSONResponse({"error": "scoring failed"}, status_code=502)

            raw_score = scorer_payload.get("score")
            score = raw_score if finite_number(raw_score) is not None else None
            metrics = extract_metrics(scorer_payload)
            findings = sanitize_findings(scorer_payload.get("screening_findings"))
            truncated = bool(scorer_payload.get("screening_findings_truncated", False))

            event_data: dict[str, Any] = {
                "operation": "score",
                "status": status,
                "score": score,
                "metrics": metrics,
                "duration_ms": duration_ms,
                "queue_wait_ms": queue_wait_ms,
                "source_sha256": source_sha256,
                "candidate_sha256": candidate_sha256,
            }
            for key in ("avg_toffoli", "peak_qubits"):
                if key in scorer_payload and (
                    scorer_payload[key] is None
                    or finite_number(scorer_payload[key]) is not None
                ):
                    event_data[key] = scorer_payload[key]
            if findings:
                event_data["screening_findings"] = findings
                event_data["screening_findings_truncated"] = truncated

            committed = self.gateway.ledger.complete_evaluation(
                event_id=event_id,
                request_id=request_id,
                data=event_data,
                direction=self.direction,
            )

            response_payload: dict[str, Any] = {
                "status": status,
                "source_sha256": source_sha256,
                "evaluation_id": event_id,
                "run_id": self.gateway.run_id,
                "score": score,
                "submissions_remaining": committed["submissions_remaining"],
                "candidate_sha256": candidate_sha256,
            }
            if metrics:
                response_payload["metrics"] = metrics
            for key in ("avg_toffoli", "peak_qubits"):
                if key in event_data:
                    response_payload[key] = event_data[key]
            if isinstance(scorer_payload.get("note"), str):
                response_payload["note"] = scorer_payload["note"][:MAX_NOTE_CHARS]
            if findings:
                response_payload["screening_findings"] = findings
                response_payload["screening_findings_truncated"] = truncated
            if status not in {"ok", "valid"} and isinstance(scorer_payload.get("reason"), str):
                reason = scorer_payload["reason"].strip()[:MAX_REASON_CHARS]
                if reason:
                    response_payload["reason"] = reason
            if status not in {"ok", "valid"} and isinstance(scorer_payload.get("detail"), str):
                detail = scorer_payload["detail"][:MAX_DETAIL_CHARS]
                if detail:
                    response_payload["detail"] = detail
            return JSONResponse(response_payload, status_code=200)
        finally:
            self._active -= 1
            self._wake_next_waiter()

    async def select_final_response(self, request: Request) -> Response:
        """Select a run-local retained valid candidate as the explicit final submission."""
        if not self.enabled:
            return JSONResponse({"error": "No evaluator sidecar assigned."}, status_code=404)
        if request.url.query:
            return JSONResponse(
                {"error": "Evaluator requests do not accept query parameters."},
                status_code=400,
            )
        if self.gateway.stopping:
            return JSONResponse(
                {"error": "Gateway is stopping; final selection cannot be recorded."},
                status_code=503,
            )
        raw_ctype = request.headers.get("content-type", "")
        if raw_ctype:
            media_type = raw_ctype.partition(";")[0].strip().lower()
            if media_type != "application/json":
                return JSONResponse(
                    {"error": "select-final requires application/json."}, status_code=400
                )
        body = await request.body()
        if not 0 < len(body) <= MAX_SELECT_FINAL_BYTES:
            return JSONResponse(
                {"error": "missing or oversized selection payload"}, status_code=400
            )
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeError, RecursionError):
            return JSONResponse(
                {"error": "Selection payload must be valid JSON."}, status_code=400
            )
        if not isinstance(payload, dict):
            return JSONResponse(
                {"error": "Selection payload must be a JSON object."}, status_code=400
            )
        if unknown := sorted(set(payload) - {"candidate_sha256", "finalize"}):
            return JSONResponse(
                {"error": f"Unknown selection fields: {', '.join(unknown)}."},
                status_code=400,
            )
        candidate_sha256 = payload.get("candidate_sha256")
        if not isinstance(candidate_sha256, str) or not SHA256_RE.fullmatch(candidate_sha256):
            return JSONResponse(
                {"error": "candidate_sha256 must be a 64-character lowercase hex digest."},
                status_code=400,
            )
        raw_finalize = payload.get("finalize", False)
        if type(raw_finalize) is not bool:
            return JSONResponse(
                {"error": "finalize must be a boolean."}, status_code=400
            )
        finalize = raw_finalize
        request_id = getattr(request.state, "request_id", None)

        async with self._select_lock:
            if self.gateway.stopping:
                return JSONResponse(
                    {"error": "Gateway is stopping; final selection cannot be recorded."},
                    status_code=503,
                )

            usage_dir = self.gateway.ledger.directory
            selection_dir = usage_dir / "final-submission"
            if selection_dir.is_symlink():
                return JSONResponse(
                    {"error": "Final selection storage failed safety verification."},
                    status_code=409,
                )
            selection_path = selection_dir / "selection.json"
            try:
                existing_handle = private_read(selection_path)
            except (ValueError, OSError):
                return JSONResponse(
                    {"error": "Final selection storage failed safety verification."},
                    status_code=409,
                )
            if existing_handle is not None:
                with existing_handle:
                    existing_raw = existing_handle.read(MAX_SELECT_FINAL_BYTES + 1)
                if len(existing_raw) > MAX_SELECT_FINAL_BYTES:
                    return JSONResponse(
                        {"error": "Existing final selection exceeds size limit."},
                        status_code=409,
                    )
                try:
                    existing = json.loads(existing_raw)
                except (ValueError, UnicodeError, RecursionError):
                    return JSONResponse(
                        {"error": "Existing final selection storage is corrupted."},
                        status_code=409,
                    )
                if (
                    not isinstance(existing, dict)
                    or type(existing.get("schema_version")) is not int
                    or existing["schema_version"] != 1
                    or existing.get("run_id") != self.gateway.run_id
                    or not isinstance(existing.get("candidate_sha256"), str)
                    or not SHA256_RE.fullmatch(existing["candidate_sha256"])
                    or type(existing.get("finalize")) is not bool
                ):
                    return JSONResponse(
                        {"error": "Existing final selection storage is corrupted."},
                        status_code=409,
                    )
                existing_sha = existing["candidate_sha256"]
                existing_finalized = existing["finalize"]
                if existing_finalized:
                    if existing_sha == candidate_sha256 and finalize:
                        return JSONResponse(
                            {
                                "status": "ok",
                                "run_id": self.gateway.run_id,
                                "candidate_sha256": candidate_sha256,
                                "finalize": True,
                                "selected_at": existing.get("selected_at"),
                                "digest_format": existing.get("digest_format"),
                            },
                            status_code=200,
                        )
                    return JSONResponse(
                        {"error": "Final submission is already finalized and locked."},
                        status_code=409,
                    )
                if existing_sha == candidate_sha256 and not finalize:
                    return JSONResponse(
                        {
                            "status": "ok",
                            "run_id": self.gateway.run_id,
                            "candidate_sha256": candidate_sha256,
                            "finalize": False,
                            "selected_at": existing.get("selected_at"),
                            "digest_format": existing.get("digest_format"),
                        },
                        status_code=200,
                    )

            passing_dir = usage_dir / "passing-candidates"
            if passing_dir.is_symlink():
                return JSONResponse(
                    {"error": "Retained candidate storage failed safety verification."},
                    status_code=409,
                )
            retained_path = passing_dir / f"{candidate_sha256}.json"
            try:
                saved = private_read(retained_path)
            except (ValueError, OSError):
                return JSONResponse(
                    {"error": "Retained candidate storage failed safety verification."},
                    status_code=409,
                )
            if saved is None:
                return JSONResponse(
                    {
                        "error": (
                            "Unknown or unvalidated candidate_sha256; "
                            "only retained passing candidates may be selected."
                        )
                    },
                    status_code=404,
                )
            with saved:
                raw_retained = saved.read(MAX_EVALUATOR_RESPONSE_BYTES + 1)
            if len(raw_retained) > MAX_EVALUATOR_RESPONSE_BYTES:
                return JSONResponse(
                    {"error": "Retained candidate exceeds size limit."}, status_code=409
                )
            try:
                retained_doc = json.loads(raw_retained)
                verified = verify_retained_candidate(retained_doc, candidate_sha256)
            except (ValueError, TypeError, UnicodeError, RecursionError):
                return JSONResponse(
                    {"error": "Retained candidate failed digest verification."},
                    status_code=409,
                )

            selected_at = utc_now()
            selection_doc = {
                "schema_version": 1,
                "run_id": self.gateway.run_id,
                "candidate_sha256": candidate_sha256,
                "finalize": finalize,
                "selected_at": selected_at,
                "digest_format": verified.get("digest_format", "legacy-null-delimited-v1"),
                "retained_path": f"passing-candidates/{candidate_sha256}.json",
            }
            try:
                private_directory(selection_dir)
                if selection_path.is_symlink():
                    raise ValueError("Final selection path cannot be a symlink.")
                temporary = (
                    selection_dir
                    / f".selection-{os.getpid()}-{time.time_ns()}.tmp"
                )
                try:
                    with private_file(temporary) as output:
                        json.dump(
                            selection_doc,
                            output,
                            sort_keys=True,
                            separators=(",", ":"),
                            ensure_ascii=False,
                        )
                        output.write("\n")
                        output.flush()
                        os.fsync(output.fileno())
                    temporary.replace(selection_path)
                finally:
                    temporary.unlink(missing_ok=True)
            except (OSError, ValueError):
                return JSONResponse(
                    {"error": "Failed to persist final selection."}, status_code=500
                )

            self.gateway.ledger.emit(
                source="evaluator",
                kind="evaluation.final_selected",
                request_id=request_id,
                data={
                    "operation": "select_final",
                    "candidate_sha256": candidate_sha256,
                    "finalize": finalize,
                },
            )
            return JSONResponse(
                {
                    "status": "ok",
                    "run_id": self.gateway.run_id,
                    "candidate_sha256": candidate_sha256,
                    "finalize": finalize,
                    "selected_at": selected_at,
                    "digest_format": selection_doc["digest_format"],
                },
                status_code=200,
            )

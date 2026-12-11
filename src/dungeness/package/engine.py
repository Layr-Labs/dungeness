"""Host-side cancellable evaluation engine and file-RPC dispatcher.

Reuses `gateway_evaluator.py` + `gateway_usage.py` for submission caps, FIFO
queueing, timeouts, cancellation accounting, and the single ordered ledger.
This module owns ONLY:
- Safe tar/single-file candidate upload validation (O_NOFOLLOW, no traversal,
  no symlinks, no case-only collisions, bounded size).
- Pluggable `EvalBackend` (`score` implemented now; `research` slot ready).
- `CancellableEvalEngine` wrapping `problem_check.DockerChecks` to force-remove
  active evaluation containers on disconnect/timeout/shutdown.
- `HostEvalDispatcher` + `InteractiveEvalSession` servicing the thin
  `eval-bridge` container on `--internal` `problem_internal`.
"""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import selectors
import stat
import subprocess
import tarfile
import threading
import time
from typing import Any, Protocol
import uuid

from dungeness.package.bridge import BRIDGE_PORT, BRIDGE_SCRIPT, EVALUATE_CLI
from dungeness.package.candidates import (
    MAX_DEPTH,
    MAX_ENTRIES,
    MAX_FILE_BYTES,
    MAX_FILES,
    digest_files,
    safe_relative,
)

MAX_SOURCE_BYTES_CEILING = 32 * 1024 * 1024
MAX_DETAIL_CHARS = 65536
MAX_NOTE_CHARS = 4096
MAX_REASON_CHARS = 256
REQ_ID_RE = re.compile(r"[0-9a-f]{32}")


class EvalCancelled(RuntimeError):
    """Raised when an in-flight interactive evaluation is cancelled or shut down."""


def _unlink_regular(path: Path) -> None:
    try:
        info = path.lstat()
        if stat.S_ISREG(info.st_mode):
            path.unlink(missing_ok=True)
    except OSError:
        pass


def atomic_write_json(path: Path, value: dict[str, Any], *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (
        json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        + "\n"
    ).encode("utf-8")
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(fd, mode)
            stream.write(raw)
            stream.flush()
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def read_regular_bytes(path: Path, limit: int, *, tail: bool = False) -> bytes | None:
    """Read a regular non-symlink file with bounded size via O_NOFOLLOW."""
    fd = None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        if not tail and info.st_size > limit:
            return None
        offset = max(0, info.st_size - limit) if tail else 0
        if offset:
            os.lseek(fd, offset, os.SEEK_SET)
        with os.fdopen(fd, "rb") as stream:
            fd = None
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            return None
        return raw
    except OSError:
        return None
    finally:
        if fd is not None:
            os.close(fd)


def _write_new_regular(path: Path, data: bytes, *, mode: int = 0o644) -> None:
    """Create a brand-new regular file without following symlinks."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(fd, mode)
            stream.write(data)
    except BaseException:
        _unlink_regular(path)
        raise


def metric_note(env: dict[str, Any]) -> str:
    score = env.get("score") if isinstance(env, dict) else {}
    name = str(score.get("name") or "score").strip()
    unit = str(score.get("unit") or "").strip()
    direction = str(score.get("direction") or "minimize").strip()
    suffix = f"{unit}, {direction}" if unit else direction
    return f"{name} ({suffix})"[:MAX_NOTE_CHARS]


def _normalize_tar_member(raw_name: str, *, is_dir: bool) -> str | None:
    """Validate and normalize one archive member path without following traversal."""
    if not isinstance(raw_name, str) or any(ch in raw_name for ch in ("\\", "\0", "\n", "\r")):
        raise ValueError("Invalid candidate archive path.")
    if raw_name.startswith("/"):
        raise ValueError("Candidate archive paths must be relative.")
    name = raw_name
    while name.startswith("./"):
        name = name[2:]
    if is_dir:
        name = name.rstrip("/")
    if name in ("", "."):
        if is_dir:
            return None
        raise ValueError("Candidate archive file path is empty.")
    parts = PurePosixPath(name).parts
    if (
        not parts
        or len(parts) >= MAX_DEPTH
        or parts[0] == "/"
        or any(part in ("", ".", "..") for part in parts)
    ):
        raise ValueError("Candidate archive path contains invalid traversal or depth.")
    normalized = "/".join(parts)
    safe_relative(normalized)
    return normalized


def unpack_candidate_upload(
    body: bytes,
    content_type: str,
    relative: str,
    target_dir: Path,
    *,
    filename: str | None = None,
    max_bytes: int = MAX_SOURCE_BYTES_CEILING,
    max_files: int = MAX_FILES,
    max_file_bytes: int = MAX_FILE_BYTES,
) -> tuple[dict[str, bytes], str]:
    """Validate an uploaded candidate payload BEFORE writing any bytes to disk."""
    safe_relative(relative)
    if not 0 < len(body) <= max_bytes:
        raise ValueError("missing or oversized candidate")

    if content_type == "application/octet-stream":
        if len(body) > min(max_file_bytes, max_bytes):
            raise ValueError("Candidate exceeds its 8 MiB file limit.")
        if filename is not None:
            normalized = _normalize_tar_member(filename, is_dir=False)
            if normalized is None:
                raise ValueError("Invalid candidate filename header.")
        elif Path(relative).suffix:
            normalized = Path(relative).name
            safe_relative(normalized)
        else:
            raise ValueError(
                "Directory candidates require a tar archive (application/x-tar) "
                "or an X-Candidate-Filename header."
            )
        target_dir.mkdir(parents=True, exist_ok=True)
        _write_new_regular(target_dir / normalized, body, mode=0o644)
        files = {f"{relative}/{normalized}": body}
        return files, digest_files(files)

    if content_type != "application/x-tar":
        raise ValueError("Unsupported candidate content-type.")

    try:
        # Uncompressed tar ("r:") matches evaluate CLI and prevents decompression bombs.
        archive = tarfile.open(fileobj=io.BytesIO(body), mode="r:")
    except (tarfile.TarError, OSError, EOFError):
        raise ValueError("Invalid candidate tar archive.") from None

    with archive:
        members = archive.getmembers()
        if len(members) > MAX_ENTRIES:
            raise ValueError("Candidate archive contains too many entries.")
        seen_files: set[str] = set()
        seen_dirs: set[str] = set()
        seen_files_lower: set[str] = set()
        seen_dirs_lower: set[str] = set()
        staged: list[tuple[str, tarfile.TarInfo]] = []
        total_bytes = 0
        for member in members:
            if member.issym() or member.islnk():
                raise ValueError("Candidate archive symlinks and hardlinks are forbidden.")
            if not (member.isfile() or member.isdir()):
                raise ValueError("Candidate archive contains a non-regular file.")
            normalized = _normalize_tar_member(member.name, is_dir=member.isdir())
            if normalized is None:
                continue
            lower = normalized.lower()
            for parent in PurePosixPath(normalized).parents:
                p = parent.as_posix()
                if p != ".":
                    p_lower = p.lower()
                    if p in seen_files or p_lower in seen_files_lower:
                        raise ValueError("Candidate archive path collides with a regular file.")
                    seen_dirs.add(p)
                    seen_dirs_lower.add(p_lower)
            if member.isdir():
                if normalized in seen_files or lower in seen_files_lower:
                    raise ValueError("Candidate archive directory collides with a regular file.")
                seen_dirs.add(normalized)
                seen_dirs_lower.add(lower)
                continue
            if (
                normalized in seen_files
                or normalized in seen_dirs
                or lower in seen_files_lower
                or lower in seen_dirs_lower
            ):
                raise ValueError("Candidate archive contains duplicate or case-colliding paths.")
            if member.size < 0 or member.size > max_file_bytes:
                raise ValueError("Candidate file exceeds its 8 MiB limit.")
            if len(staged) >= max_files:
                raise ValueError("Candidate archive contains too many files.")
            total_bytes += member.size
            if total_bytes > max_bytes:
                raise ValueError("Candidate archive exceeds total byte limit.")
            seen_files.add(normalized)
            seen_files_lower.add(lower)
            staged.append((normalized, member))

        if not staged:
            raise ValueError("Candidate archive has no files.")

        extracted: list[tuple[str, bytes]] = []
        actual_total = 0
        for normalized, member in staged:
            stream = archive.extractfile(member)
            if stream is None:
                raise ValueError("Candidate archive member could not be read.")
            data = stream.read(max_file_bytes + 1)
            if len(data) > max_file_bytes or len(data) != member.size:
                raise ValueError("Candidate archive member size mismatch or limit exceeded.")
            actual_total += len(data)
            if actual_total > max_bytes:
                raise ValueError("Candidate archive exceeds total byte limit.")
            extracted.append((normalized, data))

    target_dir.mkdir(parents=True, exist_ok=True)
    files: dict[str, bytes] = {}
    for normalized, data in extracted:
        _write_new_regular(target_dir / normalized, data, mode=0o644)
        files[f"{relative}/{normalized}"] = data
    return files, digest_files(files)


def extract_stage_detail(logs_dir: Path, result: dict[str, Any]) -> str | None:
    """Return bounded <=64 KiB diagnostics for rejected candidates without reading scorer logs."""
    if not isinstance(result, dict) or result.get("status") == "evaluated":
        return None
    if not logs_dir.is_dir() or logs_dir.is_symlink():
        return None
    reason = str(result.get("reason") or "")
    candidate_reasons = {"candidate_build_failed", "candidate_timeout", "candidate_memory_limit"}
    pattern = "*-candidate.log" if reason in candidate_reasons else "*-protected-stage.log"
    for path in reversed(sorted(logs_dir.glob(pattern))):
        raw = read_regular_bytes(path, MAX_DETAIL_CHARS, tail=True)
        if raw:
            cleaned = raw.replace(b"\x00", b"").decode("utf-8", errors="replace").strip()
            if cleaned:
                return cleaned[-MAX_DETAIL_CHARS:]
    return None


def make_eval_engine(
    checks_module,
    author,
    env: dict[str, Any],
    output: Path,
    *,
    cancel_event: threading.Event,
    container_registry: set[str],
    registry_lock: threading.Lock,
):
    """Build an isolated, cancellable DockerChecks subclass for one interactive eval."""
    base_cls = checks_module.DockerChecks

    class CancellableEvalEngine(base_cls):
        def __init__(self) -> None:
            super().__init__(author, env, output)
            self._cancel_event = cancel_event
            self._registry = container_registry
            self._registry_lock = registry_lock
            self._own_containers: set[str] = set()
            self._log_lock = threading.Lock()

        def log(self, label, text, *, fallback=False):
            with self._log_lock:
                self.log_count += 1
                path = self.logs / f"{self.log_count:03d}-{label}.log"
            try:
                path.write_text(text)
            except OSError:
                if not fallback:
                    raise

        def command(self, label, args, timeout):
            with self._log_lock:
                self.log_count += 1
                log_path = self.logs / f"{self.log_count:03d}-{label}.log"
            if self._cancel_event.is_set():
                raise EvalCancelled("Interactive evaluation cancelled.")
            process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            buf = bytearray()
            deadline = time.monotonic() + float(timeout)
            last_flush = 0.0
            try:
                os.set_blocking(process.stdout.fileno(), False)
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    while selector.get_map():
                        if self._cancel_event.is_set():
                            self.force_cleanup_containers()
                            raise EvalCancelled("Interactive evaluation cancelled.")
                        if time.monotonic() >= deadline:
                            self.force_cleanup_containers()
                            raise self.author.CheckError(
                                f"Timed out after {timeout}s: {' '.join(args[:2])}"
                            )
                        for key, _ in selector.select(0.1):
                            chunk = os.read(key.fd, 65536)
                            if not chunk:
                                selector.unregister(key.fileobj)
                            else:
                                buf.extend(chunk)
                                del buf[:-65536]
                                now = time.monotonic()
                                if now - last_flush >= 0.25:
                                    log_path.write_bytes(buf)
                                    last_flush = now
                remaining = max(0.1, deadline - time.monotonic())
                try:
                    code = process.wait(timeout=remaining)
                except subprocess.TimeoutExpired as error:
                    self.force_cleanup_containers()
                    raise self.author.CheckError(
                        f"Timed out after {timeout}s: {' '.join(args[:2])}"
                    ) from error
                if self._cancel_event.is_set():
                    self.force_cleanup_containers()
                    raise EvalCancelled("Interactive evaluation cancelled.")
                return code, buf.decode(errors="replace")
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
                process.stdout.close()
                try:
                    log_path.write_bytes(buf)
                except OSError:
                    pass

        def create(
            self,
            image,
            argv,
            mounts,
            workdir,
            limit,
            env_vars=None,
            user="10000:10000",
            interactive=False,
            network="none",
        ):
            if self._cancel_event.is_set():
                raise EvalCancelled("Interactive evaluation cancelled.")
            name = super().create(
                image,
                argv,
                mounts,
                workdir,
                limit,
                env_vars,
                user=user,
                interactive=interactive,
                network=network,
            )
            with self._registry_lock:
                self._own_containers.add(name)
                self._registry.add(name)
            if self._cancel_event.is_set():
                self.force_cleanup_containers()
                raise EvalCancelled("Interactive evaluation cancelled.")
            return name

        def _remove_container(self, *args, failed=False, **kwargs):
            name = args[-1] if args else None
            try:
                super()._remove_container(*args, failed=failed, **kwargs)
            finally:
                if isinstance(name, str):
                    with self._registry_lock:
                        self._own_containers.discard(name)
                        self._registry.discard(name)

        def force_cleanup_containers(self) -> None:
            with self._registry_lock:
                names = [name for name in self._own_containers if name in self._registry]
                for name in names:
                    self._registry.discard(name)
                self._own_containers.clear()
            for name in names:
                try:
                    self.author.run_command(["docker", "rm", "-f", name], timeout=15)
                except Exception:
                    pass

    return CancellableEvalEngine()


class EvalBackend(Protocol):
    """Pluggable evaluation backend interface (`score` now; `research` slot ready)."""

    mode: str

    def evaluate(
        self,
        candidate_dir: Path,
        eval_root: Path,
        candidate_sha256: str,
        cancel_event: threading.Event,
        *,
        on_engine=None,
    ) -> dict[str, Any]: ...


class ScoreEvalBackend:
    """Score-backed interactive evaluator invoking problem_check.score (zero secrets)."""

    mode = "score"

    def __init__(
        self,
        *,
        author,
        checks,
        evaluator_image: str,
        evaluator_policy: dict[str, Any],
        env: dict[str, Any],
        container_registry: set[str],
        registry_lock: threading.Lock,
    ) -> None:
        self.author = author
        self.checks = checks
        self.evaluator_image = evaluator_image
        self.evaluator_policy = evaluator_policy
        self.env = env
        self.container_registry = container_registry
        self.registry_lock = registry_lock
        self.note = metric_note(env)

    def evaluate(
        self,
        candidate_dir: Path,
        eval_root: Path,
        candidate_sha256: str,
        cancel_event: threading.Event,
        *,
        on_engine=None,
    ) -> dict[str, Any]:
        eval_output = eval_root / "output"
        eval_output.mkdir(exist_ok=True)
        eval_engine = make_eval_engine(
            self.checks,
            self.author,
            self.env,
            eval_output,
            cancel_event=cancel_event,
            container_registry=self.container_registry,
            registry_lock=self.registry_lock,
        )
        if on_engine is not None:
            on_engine(eval_engine)
        try:
            scored = self.checks.score(
                self.author,
                eval_engine,
                self.evaluator_image,
                self.evaluator_policy,
                candidate_dir,
                eval_root / "stage",
                self.env,
            )
        finally:
            eval_engine.force_cleanup_containers()

        if cancel_event.is_set():
            raise EvalCancelled("Interactive evaluation cancelled.")

        valid = isinstance(scored, dict) and scored.get("status") == "evaluated"
        status = "ok" if valid else "invalid"
        score = scored.get("score") if valid else None
        reason = None if valid else str(scored.get("reason") or "candidate_rejected")[:MAX_REASON_CHARS]
        metrics = scored.get("metrics") if isinstance(scored.get("metrics"), dict) else None
        detail = None if valid else extract_stage_detail(eval_engine.logs, scored)

        payload: dict[str, Any] = {
            "status": status,
            "valid": valid,
            "score": score,
            "candidate_sha256": candidate_sha256,
            # Explicit null opt-out for multi-file/binary openrsi-problem-v1 packages;
            # independent final grading freezes and grades the final candidate.
            "retained_candidate": None,
            "note": self.note,
        }
        if metrics:
            payload["metrics"] = metrics
        if reason:
            payload["reason"] = reason
        if detail:
            payload["detail"] = detail
        return payload


class ResearchEvalBackend:
    """Placeholder backend slot for future evaluator.research interactive mode."""

    mode = "research"

    def evaluate(
        self,
        candidate_dir: Path,
        eval_root: Path,
        candidate_sha256: str,
        cancel_event: threading.Event,
        *,
        on_engine=None,
    ) -> dict[str, Any]:
        raise ValueError(
            "evaluator.research interactive backend is not yet supported."
        )


def make_eval_backend(
    mode: str,
    *,
    author,
    checks,
    evaluator_image: str,
    evaluator_policy: dict[str, Any],
    env: dict[str, Any],
    container_registry: set[str],
    registry_lock: threading.Lock,
) -> EvalBackend:
    if mode == "score":
        return ScoreEvalBackend(
            author=author,
            checks=checks,
            evaluator_image=evaluator_image,
            evaluator_policy=evaluator_policy,
            env=env,
            container_registry=container_registry,
            registry_lock=registry_lock,
        )
    if mode == "research":
        return ResearchEvalBackend()
    raise ValueError(f"Unsupported interactive evaluation backend mode: {mode!r}")


class HostEvalDispatcher:
    """Stateless host-side file-RPC worker serving the eval-bridge container.

    Does NOT duplicate submission caps, FIFO queueing, or event accounting;
    those live exclusively in `gateway_evaluator.py` + `gateway_usage.py`.
    """

    def __init__(
        self,
        *,
        author,
        checks,
        backend: EvalBackend,
        relative: str,
        channel_dir: Path,
        scratch_root: Path,
        max_parallel: int,
        max_source_bytes: int,
        container_registry: set[str],
        registry_lock: threading.Lock,
    ) -> None:
        self.author = author
        self.checks = checks
        self.backend = backend
        self.relative = safe_relative(relative)
        self.channel_dir = channel_dir
        self.requests_dir = channel_dir / "requests"
        self.responses_dir = channel_dir / "responses"
        self.cancel_dir = channel_dir / "cancel"
        self.shutdown_marker = channel_dir / "shutdown"
        self.scratch_root = scratch_root
        self.max_parallel = max(1, int(max_parallel))
        self.max_source_bytes = max(1, min(MAX_SOURCE_BYTES_CEILING, int(max_source_bytes)))
        self._registry = container_registry
        self._registry_lock = registry_lock

        self._shutdown = threading.Event()
        self._seen_ids: set[str] = set()
        self._pool: ThreadPoolExecutor | None = None
        self._watcher: threading.Thread | None = None
        self._futures: set[Future[None]] = set()
        self._futures_lock = threading.Lock()

    def start(self) -> None:
        for directory in (
            self.channel_dir,
            self.requests_dir,
            self.responses_dir,
            self.cancel_dir,
            self.scratch_root,
        ):
            directory.mkdir(parents=True, exist_ok=True)
            directory.chmod(0o700)
        self._pool = ThreadPoolExecutor(
            max_workers=self.max_parallel,
            thread_name_prefix="dungeness-eval",
        )
        self._watcher = threading.Thread(
            target=self._watch_loop,
            name="dungeness-eval-watcher",
            daemon=True,
        )
        self._watcher.start()

    def _is_cancelled(self, req_id: str) -> bool:
        return (self.cancel_dir / req_id).exists()

    def _safe_write_response(self, req_id: str, status_code: int, body: dict[str, Any]) -> None:
        try:
            atomic_write_json(
                self.responses_dir / f"{req_id}.json",
                {"status_code": status_code, "body": body},
            )
        except OSError:
            pass

    def _watch_loop(self) -> None:
        while not self._shutdown.is_set():
            try:
                entries = sorted(self.requests_dir.iterdir())
            except OSError:
                self._shutdown.wait(0.05)
                continue
            for entry in entries:
                try:
                    name = entry.name
                    if name.startswith(".") or not name.endswith(".json"):
                        continue
                    req_id = name[:-5]
                    if not REQ_ID_RE.fullmatch(req_id) or req_id in self._seen_ids:
                        continue
                    self._seen_ids.add(req_id)
                    raw_meta = read_regular_bytes(entry, 16384)
                    _unlink_regular(entry)
                    body_path = self.requests_dir / f"{req_id}.body"
                    if raw_meta is None:
                        _unlink_regular(body_path)
                        self._safe_write_response(req_id, 400, {"error": "Invalid request metadata."})
                        continue
                    try:
                        meta = json.loads(raw_meta)
                        if not isinstance(meta, dict) or meta.get("req_id") != req_id:
                            raise ValueError
                        content_type = str(meta.get("content_type") or "")
                        filename = meta.get("filename")
                        if filename is not None and not isinstance(filename, str):
                            raise ValueError
                    except (ValueError, TypeError):
                        _unlink_regular(body_path)
                        self._safe_write_response(req_id, 400, {"error": "Malformed request metadata."})
                        continue
                    if self._pool is None or self._shutdown.is_set():
                        _unlink_regular(body_path)
                        self._safe_write_response(req_id, 503, {"error": "Evaluator is shutting down."})
                        continue
                    fut = self._pool.submit(
                        self._handle_request_safe, req_id, content_type, filename, body_path
                    )
                    with self._futures_lock:
                        self._futures.add(fut)
                    fut.add_done_callback(self._discard_future)
                except Exception:
                    # Watcher must never die on a transient OSError or corrupt file.
                    continue
            self._shutdown.wait(0.025)

    def _discard_future(self, fut: Future[None]) -> None:
        with self._futures_lock:
            self._futures.discard(fut)

    def _handle_request_safe(
        self,
        req_id: str,
        content_type: str,
        filename: str | None,
        body_path: Path,
    ) -> None:
        try:
            self._handle_request(req_id, content_type, filename, body_path)
        except Exception:
            self._safe_write_response(req_id, 502, {"error": "scoring failed"})
        finally:
            _unlink_regular(body_path)
            _unlink_regular(self.cancel_dir / req_id)

    def _handle_request(
        self,
        req_id: str,
        content_type: str,
        filename: str | None,
        body_path: Path,
    ) -> None:
        if self._shutdown.is_set():
            self._safe_write_response(req_id, 503, {"error": "Evaluator is shutting down."})
            return
        if self._is_cancelled(req_id):
            self._safe_write_response(req_id, 499, {"error": "Evaluation cancelled."})
            return

        raw_body = read_regular_bytes(body_path, self.max_source_bytes)
        _unlink_regular(body_path)
        if raw_body is None or not raw_body:
            self._safe_write_response(req_id, 400, {"error": "missing or oversized candidate"})
            return

        eval_cancel = threading.Event()
        stop_cancel_watch = threading.Event()

        def _watch_cancel() -> None:
            while not stop_cancel_watch.wait(0.05):
                if self._shutdown.is_set() or self._is_cancelled(req_id):
                    eval_cancel.set()
                    return

        cancel_thread = threading.Thread(target=_watch_cancel, daemon=True)
        cancel_thread.start()
        eval_engine_ref: list[Any] = [None]
        try:
            with self.checks.docker_scratch(
                "dungeness-eval-", lambda: eval_engine_ref[0], dir=self.scratch_root
            ) as eval_root:
                candidate_dir = eval_root / "candidate"
                try:
                    _, candidate_sha256 = unpack_candidate_upload(
                        raw_body,
                        content_type,
                        self.relative,
                        candidate_dir,
                        filename=filename,
                        max_bytes=self.max_source_bytes,
                    )
                except ValueError as error:
                    self._safe_write_response(req_id, 400, {"error": str(error)[:400]})
                    return

                payload = self.backend.evaluate(
                    candidate_dir,
                    eval_root,
                    candidate_sha256,
                    eval_cancel,
                    on_engine=lambda eng: eval_engine_ref.__setitem__(0, eng),
                )
                self._safe_write_response(req_id, 200, payload)
        except EvalCancelled:
            status = 503 if self._shutdown.is_set() else 499
            self._safe_write_response(req_id, status, {"error": "Evaluation cancelled."})
        finally:
            stop_cancel_watch.set()
            cancel_thread.join(timeout=1.0)

    def shutdown(self) -> None:
        self._shutdown.set()
        try:
            self.shutdown_marker.write_text("shutdown\n", encoding="utf-8")
        except OSError:
            pass
        if self._watcher is not None:
            self._watcher.join(timeout=2.0)
        # Force-remove any active evaluation containers so worker threads unblock promptly.
        with self._registry_lock:
            containers = list(self._registry)
            self._registry.clear()
        for name in containers:
            try:
                self.author.run_command(["docker", "rm", "-f", name], timeout=15)
            except Exception:
                pass
        if self._pool is not None:
            self._pool.shutdown(wait=True, cancel_futures=True)
            self._pool = None


class InteractiveEvalSession:
    """Manages the eval-bridge container on problem_internal + HostEvalDispatcher."""

    def __init__(
        self,
        *,
        spec: dict[str, Any],
        author,
        checks,
        env: dict[str, Any],
        definition: dict[str, Any],
        stage: Path,
        architecture: str,
        problem_network: str,
    ) -> None:
        self.spec = spec
        self.author = author
        self.checks = checks
        self.env = env
        self.definition = definition
        self.stage = stage
        self.architecture = architecture
        self.problem_network = problem_network
        self.port = BRIDGE_PORT

        self.bridge_bin_dir = stage / "eval-bridge-bin"
        self.cli_dir = stage / "eval-cli"
        self.channel_dir = stage / "eval-channel"
        self.scratch_root = stage / "eval-scratch"
        self.bridge_container: str | None = None

        self._registry: set[str] = set()
        self._registry_lock = threading.Lock()
        interactive = spec["interactive_evaluation"]
        self.backend = make_eval_backend(
            interactive["mode"],
            author=author,
            checks=checks,
            evaluator_image=spec["package"]["evaluator_image"],
            evaluator_policy=definition["evaluator"],
            env=env,
            container_registry=self._registry,
            registry_lock=self._registry_lock,
        )
        self.dispatcher = HostEvalDispatcher(
            author=author,
            checks=checks,
            backend=self.backend,
            relative=definition["evaluator"]["candidate_path"],
            channel_dir=self.channel_dir,
            scratch_root=self.scratch_root,
            max_parallel=interactive["max_parallel"],
            max_source_bytes=interactive["max_source_bytes"],
            container_registry=self._registry,
            registry_lock=self._registry_lock,
        )

    def start(self) -> None:
        self.bridge_bin_dir.mkdir(parents=True, mode=0o755, exist_ok=True)
        bridge_file = self.bridge_bin_dir / "bridge.py"
        bridge_file.write_text(BRIDGE_SCRIPT, encoding="utf-8")
        bridge_file.chmod(0o555)

        self.cli_dir.mkdir(parents=True, mode=0o755, exist_ok=True)
        cli_file = self.cli_dir / "evaluate"
        cli_file.write_text(EVALUATE_CLI, encoding="utf-8")
        cli_file.chmod(0o555)

        for path in (self.bridge_bin_dir, self.cli_dir, self.channel_dir):
            if "," in str(path):
                raise ValueError("Evaluator mount paths must not contain commas.")

        self.dispatcher.start()

        bridge_image = self.spec["package"]["gateway_image"]
        if not bridge_image:
            raise ValueError("package.gateway_image is required to run eval-bridge.")
        self.bridge_container = "dungeness-pkg-eval-bridge-" + uuid.uuid4().hex
        max_bytes = self.spec["interactive_evaluation"]["max_source_bytes"]

        # Hardened stateless-evaluator-v1 bridge: --internal problem_internal ONLY
        # (NO bridge network, NO /usage mount, NO credentials, NO Docker socket).
        args = [
            "create",
            "--name",
            self.bridge_container,
            "--platform",
            "linux/" + self.architecture,
            "--network",
            self.problem_network,
            "--network-alias",
            "dev-scorer",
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
            "256m",
            "--memory-swap",
            "256m",
            "--cpus",
            "1",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--log-driver",
            "none",
            "--no-healthcheck",
            "--ulimit",
            "core=0",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,nodev,size=64m",
            "--workdir",
            "/tmp",
            "--mount",
            f"type=bind,src={self.bridge_bin_dir},dst=/run/openrsi-eval,readonly",
            "--mount",
            f"type=bind,src={self.channel_dir},dst=/run/openrsi-eval-channel",
            "--env",
            f"OPENRSI_EVAL_PORT={self.port}",
            "--env",
            "OPENRSI_EVAL_CHANNEL=/run/openrsi-eval-channel",
            "--env",
            f"OPENRSI_EVAL_MAX_BYTES={max_bytes}",
            "--env",
            "PYTHONDONTWRITEBYTECODE=1",
        ]
        self.author.docker(
            *args,
            "--entrypoint",
            "python",
            bridge_image,
            "/run/openrsi-eval/bridge.py",
        )
        self.author.docker("start", self.bridge_container)
        self._wait_healthy()

    def _wait_healthy(self, *, timeout_seconds: float = 30.0) -> None:
        assert self.bridge_container is not None
        deadline = time.monotonic() + timeout_seconds
        cmd = [
            "docker",
            "exec",
            self.bridge_container,
            "python",
            "-c",
            (
                "import json, urllib.request; "
                f"d = json.loads(urllib.request.urlopen('http://127.0.0.1:{self.port}/healthz', timeout=1).read()); "
                "assert d.get('status') == 'ok' and d.get('contract') == 'stateless-evaluator-v1'"
            ),
        ]
        while True:
            code, _ = self.author.run_command(cmd, timeout=5)
            if code == 0:
                return
            try:
                state = json.loads(
                    self.author.docker("inspect", "--format", "{{json .State}}", self.bridge_container)
                )
            except Exception:
                state = None
            if isinstance(state, dict) and not state.get("Running"):
                raise RuntimeError(
                    f"Interactive eval-bridge exited unexpectedly (exit {state.get('ExitCode')})."
                )
            if time.monotonic() >= deadline:
                raise RuntimeError("Interactive eval-bridge failed its health check.")
            time.sleep(0.25)

    def shutdown(self) -> None:
        errors: list[str] = []
        try:
            self.dispatcher.shutdown()
        except Exception as error:
            errors.append(str(error))
        if self.bridge_container:
            name = self.bridge_container
            self.bridge_container = None
            try:
                self.author.docker("rm", "-f", name)
            except Exception as error:
                errors.append(str(error))
        if errors:
            raise RuntimeError("Interactive evaluator shutdown failed: " + "; ".join(errors))

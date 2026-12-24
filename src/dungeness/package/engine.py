"""Host-side cancellable evaluation engine and stateless file-RPC dispatcher.

Submission caps, FIFO queueing, timeouts, and the single ordered ledger live in
gateway_evaluator.py + gateway_usage.py. This module provides safe tar/file
unpacking, CancellableEvalEngine, pluggable EvalBackend (score now; research
slot ready), HostEvalDispatcher, and InteractiveEvalSession.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import io, json, os, re, selectors, stat, subprocess, tarfile, threading, time, uuid
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from dungeness.package.bridge import BRIDGE_PORT, BRIDGE_SCRIPT, EVALUATE_CLI
from dungeness.package.candidates import (
    MAX_DEPTH, MAX_ENTRIES, MAX_FILE_BYTES, MAX_FILES, MAX_RETAINED_CANDIDATE_BYTES,
    RetainedCandidateTooLarge,
    atomic_write_json, build_retained_candidate, digest_files,
    read_regular_bytes, safe_relative,
)
from dungeness.package.runner import hardened_container_args, is_strict_retention, wait_container_healthy

MAX_SOURCE_BYTES_CEILING = 32 * 1024 * 1024
MAX_DETAIL_CHARS = 65536
MAX_NOTE_CHARS = 4096
MAX_REASON_CHARS = 256
REQ_ID_RE = re.compile(r"[0-9a-f]{32}")


class EvalCancelled(RuntimeError):
    """Raised when an in-flight interactive evaluation is cancelled or shut down."""


def _unlink_regular(path: Path) -> None:
    try:
        if stat.S_ISREG(path.lstat().st_mode):
            path.unlink(missing_ok=True)
    except OSError:
        pass


def _write_new_regular(path: Path, data: bytes, *, mode: int = 0o644) -> None:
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
    name, unit = str(score.get("name") or "score").strip(), str(score.get("unit") or "").strip()
    direction = str(score.get("direction") or "minimize").strip()
    return f"{name} ({f'{unit}, {direction}' if unit else direction})"[:MAX_NOTE_CHARS]


def _normalize_tar_member(raw_name: str, *, is_dir: bool) -> str | None:
    if not isinstance(raw_name, str) or any(c in raw_name for c in "\\\0\n\r") or raw_name.startswith("/"):
        raise ValueError("Invalid candidate archive path.")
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
    if not parts or len(parts) >= MAX_DEPTH or parts[0] == "/" or any(p in ("", ".", "..") for p in parts):
        raise ValueError("Candidate archive path contains invalid traversal or depth.")
    return safe_relative("/".join(parts))


def unpack_candidate_upload(
    body: bytes, content_type: str, relative: str, target_dir: Path, *,
    filename: str | None = None, max_bytes: int = MAX_SOURCE_BYTES_CEILING,
    max_extracted_bytes: int | None = None,
    max_files: int = MAX_FILES, max_file_bytes: int = MAX_FILE_BYTES,
) -> tuple[dict[str, bytes], str]:
    """Validate an uploaded candidate payload BEFORE writing any bytes to disk."""
    safe_relative(relative)
    if not 0 < len(body) <= max_bytes:
        raise ValueError("missing or oversized candidate")
    extracted_limit = max_bytes if max_extracted_bytes is None else min(max_bytes, max_extracted_bytes)
    if content_type == "application/octet-stream":
        if len(body) > min(max_file_bytes, extracted_limit):
            raise ValueError("Candidate exceeds its 8 MiB file limit.")
        if filename is not None:
            normalized = _normalize_tar_member(filename, is_dir=False)
            if normalized is None:
                raise ValueError("Invalid candidate filename header.")
        elif Path(relative).suffix:
            normalized = safe_relative(Path(relative).name)
        else:
            raise ValueError("Directory candidates require a tar archive (application/x-tar) or an X-Candidate-Filename header.")
        target_dir.mkdir(parents=True, exist_ok=True)
        _write_new_regular(target_dir / normalized, body, mode=0o644)
        files = {f"{relative}/{normalized}": body}
        return files, digest_files(files)

    if content_type != "application/x-tar":
        raise ValueError("Unsupported candidate content-type.")
    try:
        archive = tarfile.open(fileobj=io.BytesIO(body), mode="r:")
    except (tarfile.TarError, OSError, EOFError):
        raise ValueError("Invalid candidate tar archive.") from None

    with archive:
        members = archive.getmembers()
        if len(members) > MAX_ENTRIES:
            raise ValueError("Candidate archive contains too many entries.")
        seen_files_lower, seen_dirs_lower = set(), set()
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
                p = parent.as_posix().lower()
                if p != ".":
                    if p in seen_files_lower:
                        raise ValueError("Candidate archive path collides with a regular file.")
                    seen_dirs_lower.add(p)
            if member.isdir():
                if lower in seen_files_lower:
                    raise ValueError("Candidate archive directory collides with a regular file.")
                seen_dirs_lower.add(lower)
                continue
            if lower in seen_files_lower or lower in seen_dirs_lower:
                raise ValueError("Candidate archive contains duplicate or case-colliding paths.")
            if member.size < 0 or member.size > max_file_bytes:
                raise ValueError("Candidate file exceeds its 8 MiB limit.")
            if len(staged) >= max_files:
                raise ValueError("Candidate archive contains too many files.")
            total_bytes += member.size
            if total_bytes > extracted_limit:
                raise ValueError("Candidate archive exceeds total byte limit.")
            seen_files_lower.add(lower)
            staged.append((normalized, member))
        if not staged:
            raise ValueError("Candidate archive has no files.")

        extracted: list[tuple[str, bytes]] = []
        actual_total = 0
        for normalized, member in staged:
            stream = archive.extractfile(member)
            data = stream.read(max_file_bytes + 1) if stream is not None else None
            if data is None or len(data) > max_file_bytes or len(data) != member.size:
                raise ValueError("Candidate archive member size mismatch or limit exceeded.")
            actual_total += len(data)
            if actual_total > extracted_limit:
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
    if not isinstance(result, dict) or result.get("status") == "evaluated" or not logs_dir.is_dir() or logs_dir.is_symlink():
        return None
    reason = str(result.get("reason") or "")
    pattern = "*-candidate.log" if reason in {"candidate_build_failed", "candidate_timeout", "candidate_memory_limit"} else "*-protected-stage.log"
    for path in reversed(sorted(logs_dir.glob(pattern))):
        raw = read_regular_bytes(path, MAX_DETAIL_CHARS, tail=True)
        if raw and (cleaned := raw.replace(b"\x00", b"").decode("utf-8", errors="replace").strip()):
            return cleaned[-MAX_DETAIL_CHARS:]
    return None


def make_eval_engine(checks_module, author, env: dict[str, Any], output: Path, *,
                     cancel_event: threading.Event, container_registry: set[str],
                     registry_lock: threading.Lock):
    """Isolated, cancellable DockerChecks subclass for one interactive eval."""
    class CancellableEvalEngine(checks_module.DockerChecks):
        def __init__(self) -> None:
            super().__init__(author, env, output)
            self._cancel_event, self._registry, self._registry_lock = cancel_event, container_registry, registry_lock
            self._own_containers: set[str] = set()
            self._log_lock = threading.Lock()

        def log(self, label, text, *, fallback=False):
            with self._log_lock:
                self.log_count += 1
                path = self.logs / f"{self.log_count:03d}-{label}.log"
            try: path.write_text(text)
            except OSError:
                if not fallback: raise

        def command(self, label, args, timeout):
            with self._log_lock:
                self.log_count += 1
                log_path = self.logs / f"{self.log_count:03d}-{label}.log"
            if self._cancel_event.is_set():
                raise EvalCancelled("Interactive evaluation cancelled.")
            process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            buf, deadline, last_flush = bytearray(), time.monotonic() + float(timeout), 0.0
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
                            raise self.author.CheckError(f"Timed out after {timeout}s: {' '.join(args[:2])}")
                        for key, _ in selector.select(0.1):
                            chunk = os.read(key.fd, 65536)
                            if not chunk:
                                selector.unregister(key.fileobj)
                            else:
                                buf.extend(chunk)
                                del buf[:-65536]
                                if (now := time.monotonic()) - last_flush >= 0.25:
                                    log_path.write_bytes(buf)
                                    last_flush = now
                try:
                    code = process.wait(timeout=max(0.1, deadline - time.monotonic()))
                except subprocess.TimeoutExpired as error:
                    self.force_cleanup_containers()
                    raise self.author.CheckError(f"Timed out after {timeout}s: {' '.join(args[:2])}") from error
                if self._cancel_event.is_set():
                    self.force_cleanup_containers()
                    raise EvalCancelled("Interactive evaluation cancelled.")
                return code, buf.decode(errors="replace")
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
                process.stdout.close()
                try: log_path.write_bytes(buf)
                except OSError: pass

        def create(self, image, argv, mounts, workdir, limit, env=None,
                   user="10000:10000", interactive=False, network="none"):
            if self._cancel_event.is_set():
                raise EvalCancelled("Interactive evaluation cancelled.")
            name = super().create(image, argv, mounts, workdir, limit, env,
                                  user=user, interactive=interactive, network=network)
            with self._registry_lock:
                self._own_containers.add(name)
                self._registry.add(name)
            if self._cancel_event.is_set():
                self.force_cleanup_containers()
                raise EvalCancelled("Interactive evaluation cancelled.")
            return name

        def _remove_container(self, *args, failed=False, **kwargs):
            name = args[-1] if args else None
            try: super()._remove_container(*args, failed=failed, **kwargs)
            finally:
                if isinstance(name, str):
                    with self._registry_lock:
                        self._own_containers.discard(name)
                        self._registry.discard(name)

        def force_cleanup_containers(self) -> None:
            with self._registry_lock:
                names = [n for n in self._own_containers if n in self._registry]
                self._registry.difference_update(names)
                self._own_containers.clear()
            for name in names:
                try: self.author.run_command(["docker", "rm", "-f", name], timeout=15)
                except Exception: pass

    return CancellableEvalEngine()


class EvalBackend(Protocol):
    mode: str
    def evaluate(self, candidate_dir: Path, eval_root: Path, candidate_sha256: str,
                 cancel_event: threading.Event, *, on_engine=None) -> dict[str, Any]: ...


class ScoreEvalBackend:
    """Score-backed interactive evaluator invoking problem_check.score (zero secrets)."""

    def __init__(self, *, author, checks, evaluator_image: str, evaluator_policy: dict[str, Any],
                 env: dict[str, Any], container_registry: set[str], registry_lock: threading.Lock,
                 mode: str = "score", strict_retention: bool | None = None) -> None:
        if mode not in {"score", "dev"}:
            raise ValueError(f"Unsupported ScoreEvalBackend mode: {mode!r}")
        self.mode = mode
        self.strict_retention = (mode == "dev") if strict_retention is None else bool(strict_retention)
        self.author, self.checks, self.evaluator_image = author, checks, evaluator_image
        self.evaluator_policy, self.env = evaluator_policy, env
        self.container_registry, self.registry_lock, self.note = container_registry, registry_lock, metric_note(env)

    def _effective_policy(self) -> dict[str, Any]:
        if self.mode == "dev" and "dev_score" in self.evaluator_policy:
            return {**self.evaluator_policy, "score": self.evaluator_policy["dev_score"]}
        return self.evaluator_policy

    def evaluate(self, candidate_dir: Path, eval_root: Path, candidate_sha256: str,
                 cancel_event: threading.Event, *, on_engine=None) -> dict[str, Any]:
        eval_output = eval_root / "output"
        eval_output.mkdir(exist_ok=True)
        eval_engine = make_eval_engine(
            self.checks, self.author, self.env, eval_output, cancel_event=cancel_event,
            container_registry=self.container_registry, registry_lock=self.registry_lock,
        )
        if on_engine is not None:
            on_engine(eval_engine)
        try:
            scored = self.checks.score(
                self.author, eval_engine, self.evaluator_image, self._effective_policy(),
                candidate_dir, eval_root / "stage", self.env,
            )
        finally:
            eval_engine.force_cleanup_containers()
        if cancel_event.is_set():
            raise EvalCancelled("Interactive evaluation cancelled.")
        valid = isinstance(scored, dict) and scored.get("status") == "evaluated"
        retained_candidate: dict[str, Any] | None = None
        if valid:
            relative = str(self.evaluator_policy.get("candidate_path") or "candidate")
            try:
                retained_candidate = build_retained_candidate(
                    candidate_dir, relative, expected_sha256=candidate_sha256,
                )
            except RetainedCandidateTooLarge:
                if self.strict_retention:
                    raise
                retained_candidate = None
        payload: dict[str, Any] = {
            "status": "ok" if valid else "invalid", "valid": valid,
            "score": scored.get("score") if valid else None,
            "candidate_sha256": candidate_sha256,
            "retained_candidate": retained_candidate,
            "note": self.note,
        }
        if isinstance(scored.get("metrics"), dict) and scored["metrics"]:
            payload["metrics"] = scored["metrics"]
        if not valid:
            payload["reason"] = str(scored.get("reason") or "candidate_rejected")[:MAX_REASON_CHARS]
            if detail := extract_stage_detail(eval_engine.logs, scored):
                payload["detail"] = detail
        return payload


class ResearchEvalBackend:
    """Placeholder backend slot for future evaluator.research interactive mode."""
    mode = "research"

    def evaluate(self, candidate_dir: Path, eval_root: Path, candidate_sha256: str,
                 cancel_event: threading.Event, *, on_engine=None) -> dict[str, Any]:
        raise ValueError("evaluator.research interactive backend is not yet supported.")


def make_eval_backend(mode: str, **kwargs) -> EvalBackend:
    if mode in {"score", "dev"}:
        return ScoreEvalBackend(mode=mode, **kwargs)
    if mode == "research":
        return ResearchEvalBackend()
    raise ValueError(f"Unsupported interactive evaluation backend mode: {mode!r}")


class HostEvalDispatcher:
    """Stateless host-side file-RPC worker serving the eval-bridge container."""

    def __init__(self, *, author, checks, backend: EvalBackend, relative: str,
                 channel_dir: Path, scratch_root: Path, max_parallel: int,
                 max_source_bytes: int, container_registry: set[str],
                 registry_lock: threading.Lock, strict_retention: bool | None = None) -> None:
        self.author, self.checks, self.backend = author, checks, backend
        self.relative, self.channel_dir, self.scratch_root = safe_relative(relative), channel_dir, scratch_root
        self.requests_dir, self.responses_dir = channel_dir / "requests", channel_dir / "responses"
        self.cancel_dir, self.shutdown_marker = channel_dir / "cancel", channel_dir / "shutdown"
        self.max_parallel = max(1, int(max_parallel))
        self.max_source_bytes = max(1, min(MAX_SOURCE_BYTES_CEILING, int(max_source_bytes)))
        if strict_retention is None:
            self.strict_retention = bool(
                getattr(backend, "strict_retention", getattr(backend, "mode", None) == "dev")
            )
        else:
            self.strict_retention = bool(strict_retention)
        self._registry, self._registry_lock = container_registry, registry_lock
        self._shutdown, self._seen_ids = threading.Event(), set()
        self._pool: ThreadPoolExecutor | None = None
        self._watcher: threading.Thread | None = None

    def start(self) -> None:
        for d in (self.channel_dir, self.requests_dir, self.responses_dir, self.cancel_dir, self.scratch_root):
            d.mkdir(parents=True, exist_ok=True)
            d.chmod(0o700)
        self._pool = ThreadPoolExecutor(max_workers=self.max_parallel, thread_name_prefix="dungeness-eval")
        self._watcher = threading.Thread(target=self._watch_loop, name="dungeness-eval-watcher", daemon=True)
        self._watcher.start()

    def _safe_write_response(self, req_id: str, code: int, body: dict[str, Any]) -> None:
        try: atomic_write_json(self.responses_dir / f"{req_id}.json", {"status_code": code, "body": body})
        except OSError: pass

    def _watch_loop(self) -> None:
        while not self._shutdown.is_set():
            try: entries = sorted(self.requests_dir.iterdir())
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
                    try:
                        meta = json.loads(raw_meta) if raw_meta is not None else None
                        if not isinstance(meta, dict) or meta.get("req_id") != req_id:
                            raise ValueError
                        ctype, fname = str(meta.get("content_type") or ""), meta.get("filename")
                        if fname is not None and not isinstance(fname, str):
                            raise ValueError
                    except (ValueError, TypeError):
                        _unlink_regular(body_path)
                        self._safe_write_response(req_id, 400, {"error": "Malformed request metadata."})
                        continue
                    if self._pool is None or self._shutdown.is_set():
                        _unlink_regular(body_path)
                        self._safe_write_response(req_id, 499, {"error": "Evaluation cancelled."})
                        continue
                    self._pool.submit(self._handle_request, req_id, ctype, fname, body_path)
                except Exception:
                    continue
            self._shutdown.wait(0.025)

    def _handle_request(self, req_id: str, content_type: str, filename: str | None, body_path: Path) -> None:
        eval_cancel, stop_watch = threading.Event(), threading.Event()
        cancel_thread: threading.Thread | None = None
        try:
            if self._shutdown.is_set() or (self.cancel_dir / req_id).exists():
                return self._safe_write_response(req_id, 499, {"error": "Evaluation cancelled."})
            raw_body = read_regular_bytes(body_path, self.max_source_bytes)
            _unlink_regular(body_path)
            if not raw_body:
                return self._safe_write_response(req_id, 400, {"error": "missing or oversized candidate"})

            def _watch_cancel() -> None:
                while not stop_watch.wait(0.05):
                    if self._shutdown.is_set() or (self.cancel_dir / req_id).exists():
                        eval_cancel.set()
                        return
            cancel_thread = threading.Thread(target=_watch_cancel, daemon=True)
            cancel_thread.start()
            eval_engine_ref: list[Any] = [None]
            with self.checks.docker_scratch("dungeness-eval-", lambda: eval_engine_ref[0], dir=self.scratch_root) as eval_root:
                candidate_dir = eval_root / "candidate"
                try:
                    _, candidate_sha256 = unpack_candidate_upload(
                        raw_body, content_type, self.relative, candidate_dir,
                        filename=filename, max_bytes=self.max_source_bytes,
                        max_extracted_bytes=(
                            MAX_RETAINED_CANDIDATE_BYTES if self.strict_retention else None
                        ),
                    )
                except ValueError as err:
                    return self._safe_write_response(req_id, 400, {"error": str(err)[:400]})
                payload = self.backend.evaluate(
                    candidate_dir, eval_root, candidate_sha256, eval_cancel,
                    on_engine=lambda eng: eval_engine_ref.__setitem__(0, eng),
                )
                self._safe_write_response(req_id, 200, payload)
        except EvalCancelled:
            self._safe_write_response(req_id, 499, {"error": "Evaluation cancelled."})
        except Exception:
            self._safe_write_response(req_id, 502, {"error": "scoring failed"})
        finally:
            stop_watch.set()
            if cancel_thread is not None:
                cancel_thread.join(timeout=1.0)
            _unlink_regular(body_path)
            _unlink_regular(self.cancel_dir / req_id)

    def shutdown(self) -> None:
        self._shutdown.set()
        try: self.shutdown_marker.write_text("shutdown\n", encoding="utf-8")
        except OSError: pass
        if self._watcher is not None:
            self._watcher.join(timeout=2.0)
        with self._registry_lock:
            containers = list(self._registry)
            self._registry.clear()
        for name in containers:
            try: self.author.run_command(["docker", "rm", "-f", name], timeout=15)
            except Exception: pass
        if self._pool is not None:
            self._pool.shutdown(wait=True, cancel_futures=True)
            self._pool = None


class InteractiveEvalSession:
    """Manages the hardened eval-bridge container on problem_internal + HostEvalDispatcher."""

    def __init__(self, *, spec: dict[str, Any], author, checks, env: dict[str, Any],
                 definition: dict[str, Any], stage: Path, architecture: str, problem_network: str) -> None:
        self.spec, self.author, self.architecture = spec, author, architecture
        self.problem_network, self.port = problem_network, BRIDGE_PORT
        self.bridge_bin_dir, self.cli_dir = stage / "eval-bridge-bin", stage / "eval-cli"
        self.channel_dir, self.scratch_root = stage / "eval-channel", stage / "eval-scratch"
        self.bridge_container: str | None = None
        registry, lock = set(), threading.Lock()
        ie = spec["interactive_evaluation"]
        strict_retention = is_strict_retention(ie)
        backend = make_eval_backend(
            ie["mode"], author=author, checks=checks, evaluator_image=spec["package"]["evaluator_image"],
            evaluator_policy=definition["evaluator"], env=env, container_registry=registry, registry_lock=lock,
            strict_retention=strict_retention,
        )
        self.dispatcher = HostEvalDispatcher(
            author=author, checks=checks, backend=backend, relative=definition["evaluator"]["candidate_path"],
            channel_dir=self.channel_dir, scratch_root=self.scratch_root,
            max_parallel=ie["max_parallel"], max_source_bytes=ie["max_source_bytes"],
            container_registry=registry, registry_lock=lock,
            strict_retention=strict_retention,
        )

    def start(self) -> None:
        for d, name, content in ((self.bridge_bin_dir, "bridge.py", BRIDGE_SCRIPT), (self.cli_dir, "evaluate", EVALUATE_CLI)):
            d.mkdir(parents=True, mode=0o755, exist_ok=True)
            target = d / name
            target.write_text(content, encoding="utf-8")
            target.chmod(0o555)
        self.dispatcher.start()
        bridge_image = self.spec["package"]["gateway_image"]
        if not bridge_image:
            raise ValueError("package.gateway_image is required to run eval-bridge.")
        self.bridge_container = "dungeness-pkg-eval-bridge-" + uuid.uuid4().hex
        args = hardened_container_args(
            self.bridge_container, self.architecture, self.problem_network, alias="dev-scorer",
            memory="256m", cpus="1", tmp_size="64m", workdir="/tmp",
            mounts=[(str(self.bridge_bin_dir), "/run/openrsi-eval", False),
                    (str(self.channel_dir), "/run/openrsi-eval-channel", True)],
            env_vars={"OPENRSI_EVAL_PORT": str(self.port), "OPENRSI_EVAL_CHANNEL": "/run/openrsi-eval-channel",
                      "OPENRSI_EVAL_MAX_BYTES": str(self.spec["interactive_evaluation"]["max_source_bytes"]),
                      "PYTHONDONTWRITEBYTECODE": "1"},
        )
        self.author.docker(*args, "--entrypoint", "python", bridge_image, "/run/openrsi-eval/bridge.py")
        self.author.docker("start", self.bridge_container)
        wait_container_healthy(
            self.author, self.bridge_container,
            (f"import json, urllib.request; "
             f"d = json.loads(urllib.request.urlopen('http://127.0.0.1:{self.port}/healthz', timeout=1).read()); "
             f"assert d.get('status') == 'ok' and d.get('contract') == 'stateless-evaluator-v1'"),
            "Interactive eval-bridge",
        )

    def shutdown(self) -> None:
        errors: list[str] = []
        try: self.dispatcher.shutdown()
        except Exception as err: errors.append(str(err))
        if self.bridge_container:
            name, self.bridge_container = self.bridge_container, None
            try: self.author.docker("rm", "-f", name)
            except Exception as err: errors.append(str(err))
        if errors:
            raise RuntimeError("Interactive evaluator shutdown failed: " + "; ".join(errors))

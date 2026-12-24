"""Bounded O_NOFOLLOW candidate capture and safe file I/O for package runs."""
from __future__ import annotations

import base64
import binascii
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
from typing import Any
import uuid

MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_TOTAL_BYTES = 64 * 1024 * 1024
MAX_RETAINED_CANDIDATE_BYTES = 8 * 1024 * 1024
MAX_FILES = 2000
MAX_ENTRIES = 4000
MAX_DEPTH = 64
OPEN_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
SHA256_RE = re.compile(r"[0-9a-f]{64}")
PACKAGE_DIGEST_FORMAT = "openrsi-package-files-sha256-v1"


class CandidateByteLimitError(ValueError):
    """Raised when candidate files exceed file or total byte limits."""


class RetainedCandidateTooLarge(ValueError):
    """Raised when a candidate exceeds MAX_RETAINED_CANDIDATE_BYTES."""


def safe_relative(value: str) -> str:
    """Validate a normalized relative POSIX path without traversal, backslashes, or commas."""
    if (not isinstance(value, str) or not value or len(value) > 512
            or value.startswith("/") or any(c in value for c in "\\\0\n\r,")):
        raise ValueError(f"Expected a safe relative path: {value!r}")
    parts = PurePosixPath(value).parts
    if not parts or value != "/".join(parts) or parts[0] == "/" or any(p in {"", ".", ".."} for p in parts):
        raise ValueError(f"Expected a normalized relative path without traversal: {value!r}")
    return value


def canonical_json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def digest_files(files: dict[str, bytes]) -> str:
    """Match openrsi-package-files-sha256-v1: SHA-256 of canonical JSON {path: sha256}."""
    return hashlib.sha256(
        canonical_json({k: hashlib.sha256(v).hexdigest() for k, v in sorted(files.items())})
    ).hexdigest()


def read_regular_bytes(path: Path, limit: int, *, tail: bool = False) -> bytes | None:
    """Read a regular non-symlink file with bounded size via O_NOFOLLOW."""
    fd = None
    try:
        fd = os.open(path, OPEN_FLAGS)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or (not tail and info.st_size > limit):
            return None
        if tail and info.st_size > limit:
            os.lseek(fd, info.st_size - limit, os.SEEK_SET)
        with os.fdopen(fd, "rb") as stream:
            fd = None
            raw = stream.read(limit + 1)
        return raw if len(raw) <= limit else None
    except OSError:
        return None
    finally:
        if fd is not None:
            os.close(fd)


def atomic_write_json(path: Path, value: dict[str, Any], *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(fd, mode)
            stream.write(canonical_json(value) + b"\n")
            stream.flush()
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


@contextmanager
def open_candidate(source: Path | str):
    """Open a candidate file or directory walking directory descriptors with O_NOFOLLOW."""
    path = Path(source).absolute()
    if ".." in path.parts or path == Path(path.anchor):
        raise ValueError("Invalid candidate path.")
    parent = os.open(path.anchor, OPEN_FLAGS | os.O_DIRECTORY)
    opened: int | None = None
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, OPEN_FLAGS | os.O_DIRECTORY, dir_fd=parent)
            os.close(parent)
            parent = child
        opened = os.open(path.name, OPEN_FLAGS, dir_fd=parent)
        yield opened
    except OSError:
        raise ValueError("Candidate paths must exist; symlinks and inaccessible files are forbidden.") from None
    finally:
        if opened is not None:
            os.close(opened)
        os.close(parent)


def candidate_files(source: Path | str, relative: str, *, max_bytes: int = MAX_TOTAL_BYTES,
                    max_file_bytes: int = MAX_FILE_BYTES, max_files: int = MAX_FILES) -> dict[str, bytes]:
    """Capture bounded regular candidate files without following any symlinks."""
    safe_relative(relative)
    files: dict[str, bytes] = {}
    seen_lower: set[str] = set()
    total = entries = 0

    def visit(fd: int, name: str, depth: int) -> None:
        nonlocal total, entries
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode):
            if depth >= MAX_DEPTH:
                raise ValueError("Candidate directory nesting exceeds the limit.")
            with os.scandir(fd) as children:
                names = sorted(c.name for c in children)
            entries += len(names)
            if entries > MAX_ENTRIES:
                raise ValueError("Candidate contains too many directory entries.")
            for child in names:
                rel_child = f"{name}/{child}" if name else child
                if rel_child.lower() in seen_lower:
                    raise ValueError("Candidate contains case-colliding paths.")
                seen_lower.add(rel_child.lower())
                opened: int | None = None
                try:
                    opened = os.open(child, OPEN_FLAGS, dir_fd=fd)
                    visit(opened, rel_child, depth + 1)
                except OSError:
                    raise ValueError("Candidate symlinks and inaccessible files are forbidden.") from None
                finally:
                    if opened is not None:
                        os.close(opened)
        elif stat.S_ISREG(info.st_mode):
            if len(files) >= max_files:
                raise ValueError("Candidate contains too many files.")
            remaining = min(max_file_bytes, max_bytes - total)
            if info.st_size > remaining:
                raise CandidateByteLimitError("Candidate exceeds its file or total byte limit.")
            with os.fdopen(os.dup(fd), "rb") as stream:
                data = stream.read(remaining + 1)
            total += len(data)
            if len(data) > remaining:
                raise CandidateByteLimitError("Candidate exceeds its file or total byte limit.")
            files[f"{relative}/{name}" if name else relative] = data
        else:
            raise ValueError("Candidate contains a non-regular file.")

    with open_candidate(source) as fd:
        visit(fd, "", 0)
    if not files:
        raise ValueError("Candidate has no files.")
    return files


def capture_candidate(source: Path | str, target_dir: Path, relative: str, *,
                      max_bytes: int = MAX_TOTAL_BYTES) -> tuple[dict[str, bytes], str]:
    """Freeze a bounded snapshot into target_dir and return (files, digest)."""
    files = candidate_files(source, relative, max_bytes=max_bytes)
    prefix = relative + "/"
    target_dir.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        rel = safe_relative(name.removeprefix(prefix) if name.startswith(prefix) else Path(name).name)
        dest = target_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        dest.chmod(0o444)
    return files, digest_files(files)


def build_retained_candidate(
    source: Path | str,
    relative: str,
    expected_sha256: str | None = None,
    *,
    max_bytes: int = MAX_RETAINED_CANDIDATE_BYTES,
) -> dict[str, Any]:
    """Build a canonical openrsi-package-files-sha256-v1 retained_candidate envelope."""
    safe_relative(relative)
    try:
        files = candidate_files(source, relative, max_bytes=max_bytes)
    except CandidateByteLimitError as err:
        raise RetainedCandidateTooLarge(
            f"Candidate exceeds retained candidate byte limit ({max_bytes} bytes)."
        ) from err
    actual_sha256 = digest_files(files)
    if expected_sha256 is not None and actual_sha256 != expected_sha256:
        raise ValueError(
            f"Retained candidate digest mismatch (expected {expected_sha256}, got {actual_sha256})."
        )
    text_files: dict[str, str] = {}
    b64_files: dict[str, str] = {}
    for name, data in sorted(files.items()):
        try:
            text_files[name] = data.decode("utf-8")
        except UnicodeDecodeError:
            b64_files[name] = base64.b64encode(data).decode("ascii")
    envelope: dict[str, Any] = {
        "schema_version": 1,
        "digest_format": PACKAGE_DIGEST_FORMAT,
        "candidate_sha256": actual_sha256,
        "files": text_files,
    }
    if b64_files:
        envelope["files_base64"] = b64_files
    return envelope


def decode_retained_candidate(retained: Any, expected_sha256: str) -> dict[str, bytes]:
    """Validate a retained candidate envelope and verify its digest before extracting bytes."""
    if not isinstance(expected_sha256, str) or not SHA256_RE.fullmatch(expected_sha256):
        raise ValueError("Expected a 64-hex candidate_sha256.")
    if (
        not isinstance(retained, dict)
        or type(retained.get("schema_version")) is not int
        or retained["schema_version"] != 1
        or retained.get("candidate_sha256") != expected_sha256
    ):
        raise ValueError("Malformed retained candidate envelope.")

    digest_format = retained.get("digest_format")
    if digest_format is None:
        if set(retained) != {"schema_version", "candidate_sha256", "files"}:
            raise ValueError("Malformed legacy retained candidate envelope.")
        files = retained["files"]
        if not isinstance(files, dict) or not 0 < len(files) <= MAX_FILES:
            raise ValueError("Retained candidate file count is out of bounds.")
        raw_files: dict[str, bytes] = {}
        seen_lower: set[str] = set()
        checksum = hashlib.sha256()
        total_bytes = 0
        for name, text in sorted(files.items()):
            safe_name = safe_relative(name)
            lower = safe_name.lower()
            if lower in seen_lower:
                raise ValueError("Retained candidate contains case-colliding paths.")
            if not isinstance(text, str):
                raise ValueError("Legacy retained candidate content must be UTF-8 text.")
            encoded = text.encode("utf-8")
            total_bytes += len(encoded)
            if len(encoded) > MAX_FILE_BYTES or total_bytes > MAX_TOTAL_BYTES:
                raise ValueError("Retained candidate exceeds byte limits.")
            seen_lower.add(lower)
            checksum.update(safe_name.encode("utf-8") + b"\0" + encoded + b"\0")
            raw_files[safe_name] = encoded
        if checksum.hexdigest() != expected_sha256:
            raise ValueError("Retained candidate digest mismatch.")
        return raw_files

    if digest_format != PACKAGE_DIGEST_FORMAT:
        raise ValueError(f"Unsupported retained candidate digest_format: {digest_format!r}.")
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
        raise ValueError("Malformed package retained candidate envelope.")
    files = retained["files"]
    files_b64 = retained.get("files_base64", {})
    if not isinstance(files, dict) or not isinstance(files_b64, dict):
        raise ValueError("Retained candidate files must be JSON objects.")
    if not 0 < len(files) + len(files_b64) <= MAX_FILES:
        raise ValueError("Retained candidate file count is out of bounds.")

    raw_files = {}
    seen_lower = set()
    total_bytes = 0
    for name, text in sorted(files.items()):
        safe_name = safe_relative(name)
        lower = safe_name.lower()
        if lower in seen_lower:
            raise ValueError("Retained candidate contains case-colliding paths.")
        if not isinstance(text, str):
            raise ValueError("Retained candidate text file content must be UTF-8 text.")
        encoded = text.encode("utf-8")
        total_bytes += len(encoded)
        if len(encoded) > MAX_FILE_BYTES or total_bytes > MAX_TOTAL_BYTES:
            raise ValueError("Retained candidate exceeds byte limits.")
        seen_lower.add(lower)
        raw_files[safe_name] = encoded

    for name, b64_text in sorted(files_b64.items()):
        safe_name = safe_relative(name)
        lower = safe_name.lower()
        if lower in seen_lower:
            raise ValueError("Retained candidate contains case-colliding paths.")
        if not isinstance(b64_text, str):
            raise ValueError("Retained candidate binary file content must be base64 text.")
        try:
            decoded = base64.b64decode(b64_text, validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("Retained candidate binary file content is not valid base64.") from None
        total_bytes += len(decoded)
        if len(decoded) > MAX_FILE_BYTES or total_bytes > MAX_TOTAL_BYTES:
            raise ValueError("Retained candidate exceeds byte limits.")
        seen_lower.add(lower)
        raw_files[safe_name] = decoded

    if digest_files(raw_files) != expected_sha256:
        raise ValueError("Retained candidate digest mismatch.")
    return raw_files


def materialize_retained_candidate(
    retained: Any,
    target_dir: Path,
    relative: str,
    expected_sha256: str,
) -> tuple[dict[str, bytes], str]:
    """Verify a retained candidate envelope, materialize into target_dir, and re-verify on disk."""
    safe_relative(relative)
    raw_files = decode_retained_candidate(retained, expected_sha256)
    prefix = relative + "/"
    target_dir.mkdir(parents=True, exist_ok=True)
    written_map: dict[str, Path] = {}
    seen_dest_lower: set[str] = set()
    for name, data in sorted(raw_files.items()):
        if name.startswith(prefix):
            rel = safe_relative(name.removeprefix(prefix))
        elif name == relative:
            rel = safe_relative(Path(name).name)
        else:
            rel = safe_relative(name)
        if rel.lower() in seen_dest_lower:
            raise ValueError("Materialized candidate paths collide.")
        seen_dest_lower.add(rel.lower())
        dest = target_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o444)
        try:
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(fd, 0o444)
                stream.write(data)
                stream.flush()
        except BaseException:
            dest.unlink(missing_ok=True)
            raise
        written_map[name] = dest

    # Re-read materialized regular files with O_NOFOLLOW and confirm digest parity.
    reread: dict[str, bytes] = {}
    for name, dest in sorted(written_map.items()):
        on_disk = read_regular_bytes(dest, MAX_FILE_BYTES)
        if on_disk is None or on_disk != raw_files[name]:
            raise ValueError("Materialized candidate failed post-write integrity verification.")
        reread[name] = on_disk
    if retained.get("digest_format") == PACKAGE_DIGEST_FORMAT:
        if digest_files(reread) != expected_sha256:
            raise ValueError("Materialized candidate digest mismatch after write.")
    return raw_files, expected_sha256

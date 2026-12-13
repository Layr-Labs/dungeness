"""Bounded O_NOFOLLOW candidate capture and safe file I/O for package runs."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import stat
from typing import Any
import uuid

MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_TOTAL_BYTES = 64 * 1024 * 1024
MAX_FILES = 2000
MAX_ENTRIES = 4000
MAX_DEPTH = 64
OPEN_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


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
                raise ValueError("Candidate exceeds its file or total byte limit.")
            with os.fdopen(os.dup(fd), "rb") as stream:
                data = stream.read(remaining + 1)
            total += len(data)
            if len(data) > remaining:
                raise ValueError("Candidate exceeds its file or total byte limit.")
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

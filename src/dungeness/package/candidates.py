"""Bounded, no-follow candidate capture and archive helpers for package runs.

All filesystem traversal uses directory descriptors with O_NOFOLLOW so neither
a symlink ancestor nor a path replacement can redirect reads outside the
opened candidate tree.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import stat

MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_TOTAL_BYTES = 64 * 1024 * 1024
MAX_FILES = 2000
MAX_ENTRIES = 4000
MAX_DEPTH = 64
OPEN_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


def safe_relative(value: str) -> str:
    """Validate a safe relative POSIX path without traversal, backslashes, or commas."""
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 512
        or value.startswith("/")
        or any(ch in value for ch in ("\\", "\0", "\n", "\r", ","))
    ):
        raise ValueError(f"Expected a safe relative path: {value!r}")
    parts = PurePosixPath(value).parts
    if not parts or value != "/".join(parts) or parts[0] == "/" or any(
        part in {"", ".", ".."} for part in parts
    ):
        raise ValueError(f"Expected a normalized relative path without traversal: {value!r}")
    return value


def canonical_json(value: object) -> bytes:
    """Serialize JSON canonically without NaN/Infinity."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def digest_files(files: dict[str, bytes]) -> str:
    """Compute a deterministic SHA-256 over relative POSIX paths and raw bytes."""
    inventory = [
        {"path": name, "sha256": hashlib.sha256(data).hexdigest()}
        for name, data in sorted(files.items())
    ]
    return hashlib.sha256(canonical_json(inventory)).hexdigest()


@contextmanager
def open_candidate(source: Path | str):
    """Open a candidate file or directory by walking directory descriptors with O_NOFOLLOW."""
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
        raise ValueError(
            "Candidate paths must exist; symlinks and inaccessible files are forbidden."
        ) from None
    finally:
        if opened is not None:
            os.close(opened)
        os.close(parent)


def candidate_files(
    source: Path | str,
    relative: str,
    *,
    max_bytes: int = MAX_TOTAL_BYTES,
    max_file_bytes: int = MAX_FILE_BYTES,
    max_files: int = MAX_FILES,
) -> dict[str, bytes]:
    """Capture bounded regular candidate files without following any symlinks."""
    safe_relative(relative)
    files: dict[str, bytes] = {}
    seen_lower: set[str] = set()
    total = 0
    entries = 0

    def visit(fd: int, name: str, depth: int) -> None:
        nonlocal total, entries
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode):
            if depth >= MAX_DEPTH:
                raise ValueError("Candidate directory nesting exceeds the limit.")
            names: list[str] = []
            with os.scandir(fd) as children:
                for child in children:
                    entries += 1
                    if entries > MAX_ENTRIES:
                        raise ValueError("Candidate contains too many directory entries.")
                    names.append(child.name)
            for child in sorted(names):
                rel_child = f"{name}/{child}" if name else child
                lower = rel_child.lower()
                if lower in seen_lower:
                    raise ValueError("Candidate contains case-colliding paths.")
                seen_lower.add(lower)
                opened: int | None = None
                try:
                    opened = os.open(child, OPEN_FLAGS, dir_fd=fd)
                    visit(opened, rel_child, depth + 1)
                except OSError:
                    raise ValueError(
                        "Candidate symlinks and inaccessible files are forbidden."
                    ) from None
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
            key = f"{relative}/{name}" if name else relative
            files[key] = data
        else:
            raise ValueError("Candidate contains a non-regular file.")

    with open_candidate(source) as fd:
        visit(fd, "", 0)
    if not files:
        raise ValueError("Candidate has no files.")
    return files


def capture_candidate(
    source: Path | str,
    target_dir: Path,
    relative: str,
    *,
    max_bytes: int = MAX_TOTAL_BYTES,
) -> tuple[dict[str, bytes], str]:
    """Freeze a bounded snapshot of the candidate into target_dir and return (files, digest)."""
    files = candidate_files(source, relative, max_bytes=max_bytes)
    prefix = relative + "/"
    target_dir.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        rel = name.removeprefix(prefix) if name.startswith(prefix) else Path(name).name
        safe_relative(rel)
        dest = target_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        dest.chmod(0o444)
    return files, digest_files(files)

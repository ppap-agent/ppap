"""Bounded artifact reads and local execution endpoints."""

from __future__ import annotations

import json
import os
import socket
import stat
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

from agent.execution.budget import MAX_ORIGINAL_BYTES


@contextmanager
def listener_path(path: Path) -> Iterator[None]:
    """Serialize bind through listen. A socket bound but not yet listening also refuses connections."""
    import fcntl

    directory = os.open(path.parent, os.O_RDONLY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        try:
            occupied = stat.S_ISSOCK(path.lstat().st_mode)
        except FileNotFoundError:
            occupied = False
        if occupied:
            with socket.socket(socket.AF_UNIX) as probe:
                probe.settimeout(0.2)
                try:
                    probe.connect(str(path))
                except ConnectionRefusedError:
                    path.unlink(missing_ok=True)
        yield
    finally:
        os.close(directory)


class OriginalFiles(Mapping[str, bytes]):
    """Keep the original group addressable without retaining its aggregate bytes in RAM."""

    def __init__(self, names: Mapping[str, Path], *, staging: Path | None = None) -> None:
        self.names = names
        self.staging = staging

    def __contains__(self, key: object) -> bool:
        return key in self.names

    def __iter__(self) -> Iterator[str]:
        return iter(self.names)

    def __len__(self) -> int:
        return len(self.names)

    def __getitem__(self, key: str) -> bytes:
        path = self.names[key]
        return read_regular(path.parent, (path.name,), MAX_ORIGINAL_BYTES)


def read_regular(root: Path, parts: tuple[str, ...], limit: int) -> bytes:
    if not parts or any(part in {"", ".", ".."} or "/" in part or "\\" in part for part in parts):
        raise ValueError("Invalid artifact components")
    with ExitStack() as stack:
        parent = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, parent)
        for part in parts[:-1]:
            parent = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            stack.callback(os.close, parent)
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        stack.callback(os.close, fd)
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size > limit or before.st_nlink != 1:
            raise ValueError("Artifact must be a bounded regular file with no external hard links")
        # A regular file has a verified size. Read directly into one allocation
        # instead of retaining both the chunks and their joined copy.
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(before.st_size)
            if len(data) != before.st_size or stream.read(1):
                raise ValueError("Artifact changed during read")
        after = os.fstat(fd)
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError("Artifact changed during read")
        return data
    raise RuntimeError("Artifact read did not complete")


def read_appended(root: Path, name: str, offset: int, limit: int) -> bytes:
    """Up to `limit` bytes after `offset` of a growing run-local file; empty while it does not exist."""
    if not name or name in {".", ".."} or "/" in name or "\\" in name:
        raise ValueError("Invalid artifact components")
    parent = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        except FileNotFoundError:
            return b""
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("Artifact must be a regular file with no external hard links")
            return os.pread(fd, limit, offset)
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def reject_constant(value: str) -> None:
    raise ValueError("Non-finite JSON number")


def read_json(root: Path, parts: tuple[str, ...], limit: int) -> Any:
    return json.loads(read_regular(root, parts, limit).decode("utf-8"), object_pairs_hook=unique_object, parse_constant=reject_constant)

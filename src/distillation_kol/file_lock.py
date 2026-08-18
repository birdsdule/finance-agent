"""Portable advisory locking for stable lock files."""

from __future__ import annotations

import errno
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, Iterator

_LOCK_CONTENTION_ERRORS = {errno.EACCES, errno.EAGAIN, errno.EDEADLK}


def _ensure_lock_byte(handle: BinaryIO) -> None:
    handle.seek(0, os.SEEK_END)
    if handle.tell() == 0:
        handle.write(b"\0")
        handle.flush()
        os.fsync(handle.fileno())


def _try_lock(handle: BinaryIO) -> None:
    handle.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        return

    import fcntl

    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(handle: BinaryIO) -> None:
    handle.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        return

    import fcntl

    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def advisory_file_lock(
    path: Path,
    timeout_message: str,
    *,
    timeout_seconds: float = 10,
    retry_interval_seconds: float = 0.05,
) -> Iterator[None]:
    """Exclusively lock byte zero while retaining the stable lock pathname."""
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout_seconds
    with path.open("a+b") as handle:
        _ensure_lock_byte(handle)
        while True:
            try:
                _try_lock(handle)
                break
            except OSError as exc:
                if exc.errno not in _LOCK_CONTENTION_ERRORS:
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(timeout_message) from exc
                time.sleep(min(retry_interval_seconds, remaining))
        try:
            yield
        finally:
            _unlock(handle)

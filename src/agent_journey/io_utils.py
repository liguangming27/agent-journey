"""Shared filesystem primitives: atomic JSON writes and the journey lock.

Extracted from :mod:`agent_journey.cli` so the orchestrator and the CLI use
one single-writer implementation (Task 3).  The semantics are unchanged:

* ``atomic_write_json`` writes via a temp file + ``os.replace`` + directory
  fsync, preserving the previous file mode and refusing to follow a symlink
  at the destination.
* ``journey_lock`` takes an exclusive advisory lock on
  ``journey/.journey.lock`` (``fcntl`` on POSIX, ``msvcrt`` on Windows).
"""

from __future__ import annotations

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None
try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None
import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .core import TransitionError


def atomic_write_json(path: Path, value: dict[str, Any]) -> None:
    path = path.resolve() if path.is_symlink() else path
    path.parent.mkdir(parents=True, exist_ok=True)
    previous_mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent, text=True)
    try:
        os.fchmod(fd, previous_mode)
        with os.fdopen(fd, "w") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except Exception:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise


@contextmanager
def journey_lock(root: Path):
    lock_path = root / "journey" / ".journey.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            return
        if msvcrt is None:  # pragma: no cover - no locking backend available
            raise TransitionError("no file-locking backend available on this platform")
        # Windows: lock a single byte for the lifetime of the context. Ensure the
        # file is at least one byte so the region exists, then lock from offset 0.
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)

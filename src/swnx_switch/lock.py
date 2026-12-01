"""One CAD job at a time per application.

NX and SolidWorks both dislike two automation clients at once (one licence seat,
one COM apartment, one active document).  A CLI run, a DSH tool call and a
teammate's probe can easily overlap, so every driver job takes a per-backend
lock before it spawns anything.

Implemented with ``msvcrt.locking`` on a lock file in the work directory: an
advisory byte-range lock that the kernel drops when the owning process dies, so
a crashed driver cannot leave a stale lock behind.
"""

from __future__ import annotations

import contextlib
import errno
import os
import sys
import threading
import time
from pathlib import Path
from typing import Iterator

from .errors import BackendTimeout
from .paths import ensure_lockdir

DEFAULT_LOCK_TIMEOUT = 1800.0

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.Lock] = {}


def _thread_lock_for(path: Path) -> threading.Lock:
    """Return a process-wide mutex for a lock file path."""
    key = os.path.normcase(str(path.resolve()))
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


@contextlib.contextmanager
def backend_lock(
    name: str,
    *,
    lockdir: str | os.PathLike | None = None,
    workdir: str | os.PathLike | None = None,
    timeout: float = DEFAULT_LOCK_TIMEOUT,
) -> Iterator[Path]:
    """Serialise driver jobs per backend name.

    ``timeout`` is how long a caller waits for a *busy* backend, not how long the
    job may run — a queued job is normal when an agent and a human share the
    machine.  ``lockdir`` pins the lock to a stable directory across runs;
    ``workdir`` is kept as a fallback for direct callers that still pass it.
    """
    if lockdir is not None:
        directory = ensure_lockdir(lockdir)
    elif workdir is not None:
        directory = Path(workdir).resolve()
        directory.mkdir(parents=True, exist_ok=True)
    else:
        directory = ensure_lockdir()
    path = directory / f".lock-{name}"
    wait_s = max(0.0, float(timeout))
    deadline = time.monotonic() + wait_s
    tlock = _thread_lock_for(path)
    thread_acquired = (
        tlock.acquire(blocking=False)
        if wait_s <= 0
        else tlock.acquire(blocking=True, timeout=wait_s)
    )
    if not thread_acquired:
        raise BackendTimeout(
            f"{name} is busy: another job has held the lock for {wait_s:g}s",
            hint=f"wait for the running job, or delete {path} if you are sure nothing is running",
        )
    handle: int | None = None
    acquired = False
    try:
        handle = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o644)
        if sys.platform == "win32":  # pragma: no cover - Windows only
            import msvcrt  # noqa: PLC0415

            first_try = True
            while True:
                if not first_try and time.monotonic() >= deadline:
                    raise BackendTimeout(
                        f"{name} is busy: another job has held the lock for {wait_s:g}s",
                        hint=f"wait for the running job, or delete {path} if you are sure nothing is running",
                    )
                first_try = False
                try:
                    os.lseek(handle, 0, os.SEEK_SET)
                    msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
                    acquired = True
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK, None):
                        raise
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise BackendTimeout(
                            f"{name} is busy: another job has held the lock for {wait_s:g}s",
                            hint=f"wait for the running job, or delete {path} if you are sure nothing is running",
                        ) from None
                    time.sleep(min(0.05, remaining))
        else:  # pragma: no cover - the product only targets Windows
            acquired = True
        yield path
    finally:
        if acquired and handle is not None and sys.platform == "win32":  # pragma: no cover
            try:
                import msvcrt  # noqa: PLC0415

                os.lseek(handle, 0, os.SEEK_SET)
                msvcrt.locking(handle, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        if handle is not None:
            os.close(handle)
        tlock.release()

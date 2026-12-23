from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Optional

try:
    import fcntl  # type: ignore
except ImportError:  # pragma: no cover (Windows)
    fcntl = None

try:
    import msvcrt  # type: ignore
except ImportError:  # pragma: no cover (Unix)
    msvcrt = None


class DaemonLockError(RuntimeError):
    """Raised when another membridged instance already holds the exclusive lock."""


class ExclusiveFileLock:
    """크로스플랫폼 논블로킹/타임아웃 배타적 파일 락 (Unix flock / Windows msvcrt.locking)."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._fp: Optional[Any] = None

    def acquire(self, *, timeout: float = 0.0, poll: float = 0.05) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            fp = open(self.lock_path, "a+b")
            try:
                if fcntl is not None:
                    fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                elif msvcrt is not None:
                    fp.seek(0)
                    if os.fstat(fp.fileno()).st_size == 0:
                        fp.write(b"0")
                        fp.flush()
                    fp.seek(0)
                    msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
                self._fp = fp
                return
            except (BlockingIOError, OSError) as exc:
                fp.close()
                if time.monotonic() >= deadline:
                    raise DaemonLockError(f"Daemon lock already held: {self.lock_path}") from exc
                time.sleep(poll)

    def release(self) -> None:
        if self._fp is not None:
            try:
                if fcntl is not None:
                    fcntl.flock(self._fp.fileno(), fcntl.LOCK_UN)
                elif msvcrt is not None:
                    self._fp.seek(0)
                    msvcrt.locking(self._fp.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            finally:
                self._fp.close()
                self._fp = None

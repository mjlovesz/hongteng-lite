"""Cross-process file lock — shared infrastructure for every file-backed store.

Lives here, not in any business module: the mailbox, the handler worker, the resource
pool, the experience index and the run state all serialize their reads and writes with
it, so none of them may own it.

The lock file is separate from the data file on purpose: on Windows `os.replace` cannot
overwrite a file whose handle is still open, so a lock taken on the data file itself would
make atomic writes impossible.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

__all__ = ["FileLock"]


class FileLock:
    """Cross-process OS lock; the handle and lock are released even after a crash."""

    def __init__(self, path: str | Path, timeout: float = 10.0) -> None:
        self.path = Path(path)
        self.timeout = timeout
        self.handle: Any = None

    def __enter__(self) -> FileLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open("a+b")
        if self.path.stat().st_size == 0:
            self.handle.write(b"\0")
            self.handle.flush()
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                self.handle.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except (OSError, IOError):
                if time.monotonic() >= deadline:
                    self.handle.close()
                    self.handle = None
                    raise TimeoutError(f"could not acquire file lock: {self.path}")
                time.sleep(0.05)

    def __exit__(self, *_: object) -> None:
        if self.handle is None:
            return
        try:
            self.handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        finally:
            self.handle.close()
            self.handle = None

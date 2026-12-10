"""文件职责：提供跨进程文件锁，供邮箱、处理器、资源池等所有基于文件的存储在读写时互斥。

Cross-process file lock — shared infrastructure for every file-backed store.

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
        """记录锁文件路径、获取超时时间，并先置空句柄。"""
        self.path = Path(path)
        self.timeout = timeout
        self.handle: Any = None

    def __enter__(self) -> FileLock:
        """获取锁并返回自身，超时则抛 TimeoutError。做法：确保父目录存在并打开锁文件（空文件先写一个字节），循环尝试 Windows msvcrt 或 POSIX flock 的非阻塞加锁，失败则每 50ms 重试直到超时。
        """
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
        """释放锁并关闭文件句柄，句柄为空时直接返回。"""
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

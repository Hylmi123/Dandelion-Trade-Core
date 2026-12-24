import os
import socket
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Self

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


class InstanceAlreadyRunningError(RuntimeError):
    """Raised when a second copy of dandelion-trade-core tries to start concurrently."""


def is_localhost_port_free(port: int, *, host: str = "127.0.0.1") -> bool:
    """Return True if a local TCP port can be bound without conflict."""
    if port < 1 or port > 65535:
        raise ValueError(f"port must be in [1, 65535], got {port}.")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((host, port))
            return True
        except OSError:
            return False


class SingleInstanceLock:
    """Cross-platform OS file lock preventing duplicate trading engines on one laptop."""

    def __init__(self, lock_path: Path | str) -> None:
        self._lock_path = Path(lock_path)
        self._handle: IO[str] | None = None

    @property
    def lock_path(self) -> Path:
        return self._lock_path

    @property
    def is_acquired(self) -> bool:
        return self._handle is not None

    def acquire(self) -> None:
        if self._handle is not None:
            return
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = self._lock_path.open("a+", encoding="utf-8")
        try:
            handle.seek(0)
            if sys.platform == "win32":
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            existing_info = self._read_lock_metadata(handle)
            handle.close()
            raise InstanceAlreadyRunningError(
                f"Another dandelion-trade-core instance is already running "
                f"({self._lock_path}{existing_info})."
            ) from exc

        handle.seek(0)
        handle.truncate()
        handle.write(f"pid={os.getpid()}\nstarted_utc={datetime.now(tz=UTC).isoformat()}\n")
        handle.flush()
        self._handle = handle

    @staticmethod
    def _read_lock_metadata(handle: IO[str]) -> str:
        try:
            handle.seek(0)
            content = handle.read(128).strip().replace("\n", ", ")
            return f": {content}" if content else ""
        except OSError:
            return ""

    def release(self) -> None:
        if self._handle is None:
            return
        handle = self._handle
        self._handle = None
        try:
            handle.seek(0)
            if sys.platform == "win32":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()

    def __enter__(self) -> Self:
        self.acquire()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.release()
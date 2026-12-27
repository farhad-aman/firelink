import fcntl
import os
import secrets
import threading
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import IO


class _Holding:
    def __init__(self) -> None:
        self.within = threading.RLock()
        self.depth = 0
        self.handle: IO[str] | None = None


_holdings: dict[str, _Holding] = {}
_registry = threading.Lock()


@contextmanager
def held(target: Path) -> Generator[None]:
    """Hold an exclusive lock on target for the duration of the block.

    The dashboard, the watcher, aria2's hooks and every yt-dlp supervisor are
    separate processes writing the same few files. A read-modify-write that
    one of them interleaves with another loses the other's write. The kernel
    drops the lock if the holder dies, so a crash cannot leave it stuck.

    Re-entrant within a process: flock belongs to an open file, so a nested
    hold through a second open would wait on the first for ever.
    """
    with _registry:
        holding = _holdings.setdefault(str(target.resolve()), _Holding())
    with holding.within:
        if holding.depth == 0:
            target.parent.mkdir(parents=True, exist_ok=True)
            handle = open(target, "a")  # noqa: SIM115
            try:
                fcntl.flock(handle, fcntl.LOCK_EX)
            except BaseException:
                handle.close()
                raise
            holding.handle = handle
        holding.depth += 1
        try:
            yield
        finally:
            holding.depth -= 1
            if holding.depth == 0 and holding.handle is not None:
                fcntl.flock(holding.handle, fcntl.LOCK_UN)
                holding.handle.close()
                holding.handle = None


def atomic_write(
    path: Path, text: str, *, mode: int | None = None, suffix: str = ".tmp"
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}{suffix}")
    try:
        if mode is None:
            staging.write_text(text, encoding="utf-8")
        else:
            fd = os.open(staging, os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode)
            os.chmod(staging, mode)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
        staging.replace(path)
    except Exception:
        staging.unlink(missing_ok=True)
        raise


def beside(path: Path) -> Path:
    return path.with_name(path.name + ".lock")

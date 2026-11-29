"""Durable same-directory file replacement for ledger sidecars."""
from contextlib import contextmanager
import errno
import os
from pathlib import Path
import tempfile


class AtomicWriteUncertain(OSError):
    """The replacement reached the filesystem, but its durability is unconfirmed."""


def sync_parent_directory(directory: Path) -> None:
    """Sync a replaced filename where directory fsync is supported."""
    if os.name == 'nt':
        return
    unsupported = {errno.EINVAL, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP}
    try:
        fd = os.open(directory, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    except OSError as exc:
        if exc.errno in unsupported:
            return
        raise
    try:
        try:
            os.fsync(fd)
        except OSError as exc:
            if exc.errno not in unsupported:
                raise
    finally:
        os.close(fd)


@contextmanager
def atomic_writer(path: Path, mode: str = "w"):
    """Yield a temporary file and publish it only after a complete write."""
    path.parent.mkdir(parents=True, exist_ok=True)
    encoding = {} if "b" in mode else {"encoding": "utf-8"}
    handle = tempfile.NamedTemporaryFile(mode, dir=path.parent, delete=False,
                                         suffix=".tmp", **encoding)
    staging = Path(handle.name)
    try:
        with handle:
            yield handle
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staging, path)
        try:
            sync_parent_directory(path.parent)
        except OSError as error:
            raise AtomicWriteUncertain("file replaced but directory sync failed") from error
    finally:
        staging.unlink(missing_ok=True)

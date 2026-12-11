"""Durable same-directory file replacement for ledger sidecars."""
from __future__ import annotations

from contextlib import contextmanager
import errno
import os
from pathlib import Path
import secrets
import stat
import tempfile


class AtomicWriteUncertain(OSError):
    """The replacement reached the filesystem, but its durability is unconfirmed."""


class UnsafeOutputPath(OSError):
    """An output path, or a directory on its way, is a link or not a regular file."""


_BOUND_DIRECTORIES = (
    hasattr(os, "O_NOFOLLOW")
    and hasattr(os, "O_DIRECTORY")
    and {os.open, os.stat, os.mkdir, os.rename, os.unlink} <= os.supports_dir_fd
)


def _open_directory(name, dir_fd=None, *, follow: bool) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0)
    if not follow:
        flags |= os.O_NOFOLLOW
    try:
        return os.open(name, flags, dir_fd=dir_fd)
    except OSError as error:
        if not follow and error.errno in (errno.ELOOP, errno.ENOTDIR):
            raise UnsafeOutputPath(error.errno, "refusing to write through a link or non-directory",
                                   str(name)) from error
        raise


def _bind_parent(path: Path, root: Path | None) -> int:
    """Open the output's directory, walking below ``root`` without following links."""
    parent = Path(os.path.abspath(path.parent))
    parts = None
    if root is not None:
        base = Path(os.path.abspath(root))
        try:
            parts = parent.relative_to(base).parts
        except ValueError:
            parts = None
    if parts is None:
        return _open_directory(parent, follow=True)
    fd = _open_directory(base, follow=True)
    try:
        for part in parts:
            try:
                child = _open_directory(part, fd, follow=False)
            except FileNotFoundError:
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
                child = _open_directory(part, fd, follow=False)
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def _refuse_unless_regular(info: os.stat_result, path: Path) -> None:
    if not stat.S_ISREG(info.st_mode):
        raise UnsafeOutputPath(errno.EEXIST, "refusing to replace a link or non-regular file",
                               str(path))


def replace_regular_file(path: Path, data, *, root: Path | None = None) -> None:
    """Publish ``data`` at ``path`` by renaming a fresh file over it.

    The destination is never opened, so a link there is never followed; a link
    or other non-regular file at the destination is refused. Directories below
    ``root`` are entered without following links, and the temporary file and
    rename both act on that one bound directory.
    """
    path = Path(path)
    payload = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    if not _BOUND_DIRECTORIES:
        _replace_regular_file_unbound(path, payload)
        return
    name = path.name
    dir_fd = _bind_parent(path, root)
    try:
        try:
            current = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            current = None
        if current is not None:
            _refuse_unless_regular(current, path)
        staging = f".{name}.{secrets.token_hex(8)}.tmp"
        flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                 | getattr(os, "O_CLOEXEC", 0))
        fd = os.open(staging, flags, 0o666, dir_fd=dir_fd)
        try:
            try:
                view = memoryview(payload)
                while view:
                    view = view[os.write(fd, view):]
                if current is not None:
                    os.fchmod(fd, stat.S_IMODE(current.st_mode))
                os.fsync(fd)
            finally:
                os.close(fd)
            os.rename(staging, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except BaseException:
            try:
                os.unlink(staging, dir_fd=dir_fd)
            except FileNotFoundError:
                pass
            raise
        try:
            os.fsync(dir_fd)
        except OSError as error:
            if error.errno not in {errno.EINVAL, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP}:
                raise AtomicWriteUncertain("file replaced but directory sync failed") from error
    finally:
        os.close(dir_fd)


def _replace_regular_file_unbound(path: Path, payload: bytes) -> None:
    # Without dir_fd support the directory cannot be bound; the destination is
    # still only ever replaced by rename, never opened.
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        _refuse_unless_regular(path.lstat(), path)
    except FileNotFoundError:
        pass
    handle = tempfile.NamedTemporaryFile("wb", dir=path.parent, delete=False, suffix=".tmp")
    staging = Path(handle.name)
    try:
        with handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staging, path)
    finally:
        staging.unlink(missing_ok=True)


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
        os.fsync(fd)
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

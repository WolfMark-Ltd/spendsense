"""Same-directory publication for generated files, including external exports."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager, suppress
import os
from pathlib import Path
import secrets
import stat
import sys
from typing import Callable

_BOUND = (hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW")
          and {os.open, os.mkdir, os.stat, os.rename, os.unlink} <= os.supports_dir_fd)
_BINARY = getattr(os, "O_BINARY", 0)


def _plain(info: os.stat_result, directory: bool, path: Path) -> None:
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError(f"refusing link, reparse point or unexpected file type at {path}")


@contextmanager
def _windows_directory(path: Path):
    """Open the entry itself and deny rename/deletion until publication ends."""
    import ctypes as c
    from ctypes import wintypes as w

    class AttributeTag(c.Structure):
        _fields_ = [("attributes", w.DWORD), ("tag", w.DWORD)]

    kernel = c.WinDLL("kernel32", use_last_error=True)
    open_entry = kernel.CreateFileW
    open_entry.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE)
    open_entry.restype = w.HANDLE
    query = kernel.GetFileInformationByHandleEx
    query.argtypes = (w.HANDLE, c.c_int, w.LPVOID, w.DWORD)
    query.restype = w.BOOL
    close = kernel.CloseHandle
    close.argtypes = (w.HANDLE,)
    close.restype = w.BOOL

    # FILE_READ_ATTRIBUTES, share read/write but not DELETE, OPEN_EXISTING.
    # BACKUP_SEMANTICS opens directories; OPEN_REPARSE_POINT avoids traversal.
    handle = open_entry(str(path), 0x80, 0x03, None, 3, 0x02000000 | 0x00200000, None)
    if handle == w.HANDLE(-1).value:
        raise c.WinError(c.get_last_error())
    try:
        info = AttributeTag()
        if not query(handle, 9, c.byref(info), c.sizeof(info)):  # FileAttributeTagInfo
            raise c.WinError(c.get_last_error())
        if (not info.attributes & stat.FILE_ATTRIBUTE_DIRECTORY
                or info.attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise OSError(f"refusing non-directory or reparse point at {path}")
        yield
    finally:
        close(handle)


def _check_directory(directory: Path) -> None:
    _plain(directory.lstat(), True, directory)
    if os.name != "nt":
        # A cached lstat cannot establish what a subsequent open will reach.
        if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
            raise OSError("cannot safely open output directories on this platform")
        os.close(os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW))


def _check_tree(parent: Path) -> None:
    for directory in reversed((parent, *parent.parents)):
        _check_directory(directory)


@contextmanager
def _directory(parent: Path, create: bool):
    parent = Path(os.path.abspath(parent))
    # macOS supplies /var/folders/... as TMPDIR. Translate only system aliases,
    # never resolve a directory controlled by the checkout.
    if sys.platform == "darwin" and len(parent.parts) > 1 and parent.parts[1] in {"var", "tmp", "etc"}:
        parent = Path("/private", *parent.parts[1:])
    if not _BOUND:
        with ExitStack() as pins:
            # Protect each parent before creating or inspecting its child.
            for directory in reversed((parent, *parent.parents)):
                if create and directory != directory.parent:
                    with suppress(FileExistsError):
                        directory.mkdir()
                _check_directory(directory)
                if os.name == "nt":
                    pins.enter_context(_windows_directory(directory))
            yield parent, None
        return

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(parent.anchor, flags)
    try:
        for part in parent.parts[1:]:
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                with suppress(FileExistsError):
                    os.mkdir(part, dir_fd=fd)
                child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield parent, fd
    finally:
        os.close(fd)


def _regular(path: Path, fd: int | None):
    try:
        info = os.stat(path, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    _plain(info, False, path)
    return info


def _snapshot(info: os.stat_result | None):
    # Reads can advance atime. Explicit atime updates can also advance ctime.
    if info is None:
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            info.st_mode, info.st_uid, info.st_gid, info.st_nlink)


def _read(path: Path, fd: int | None, expected: os.stat_result) -> str:
    flags = os.O_RDONLY | _BINARY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags, dir_fd=fd), "rb") as handle:
        opened = os.fstat(handle.fileno())
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(opened, expected):
            raise OSError(f"file changed before reading {path}")
        return handle.read().decode("utf-8")


def publish(*outputs: tuple[Path, str | Callable[[str], str]], create: bool = False) -> None:
    """Preflight and stage all files before replacing any. Each rename is atomic.

    A callable transforms an existing regular file. A failure during publication
    can leave a subset replaced, since multiple renames are not transactional.
    """
    parent = outputs[0][0].parent
    if any(p.parent != parent or p.name in ("", "..") for p, _ in outputs):
        raise ValueError("expected filenames in one directory")
    if len({p.name.casefold() for p, _ in outputs}) != len(outputs):
        raise OSError("output filenames must be distinct")
    with _directory(parent, create) as (directory, fd):
        prefix = directory if fd is None else Path(".")
        files = [(prefix / path.name, data) for path, data in outputs]
        before = {path: _regular(path, fd) for path, _ in files}
        staged = {}
        try:
            for path, data in files:
                info = before[path]
                if fd is None:
                    _check_tree(directory)
                if callable(data):
                    if info is None:
                        raise FileNotFoundError(str(path))
                    data = data(_read(path, fd, info))
                    if fd is None:
                        _check_tree(directory)
                temp = prefix / f".{path.name}.{secrets.token_hex(12)}.tmp"
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _BINARY
                handle = os.open(temp, flags, 0o600 if info else 0o666, dir_fd=fd)
                staged[path] = temp
                with os.fdopen(handle, "wb") as stream:
                    stream.write(data.encode("utf-8"))
                    stream.flush()
                    if info and hasattr(os, "fchmod"):
                        os.fchmod(handle, info.st_mode & 0o777)
                    os.fsync(handle)
            if fd is None:
                _check_tree(directory)
            for path, original in before.items():
                current = _regular(path, fd)
                if _snapshot(current) != _snapshot(original):
                    raise OSError(f"output changed during generation: {path}")
            for path, temp in list(staged.items()):
                if fd is None:
                    _check_tree(directory)
                os.replace(temp, path, src_dir_fd=fd, dst_dir_fd=fd)
                del staged[path]
        finally:
            for temp in staged.values():
                if fd is None:
                    _check_tree(directory)
                with suppress(FileNotFoundError):
                    os.unlink(temp, dir_fd=fd)

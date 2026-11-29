"""Shared atomic replacement: post-replacement sync failures stay visible.

A directory fsync failure after a successful open must surface as
AtomicWriteUncertain, never as a silent durable success. Only an
unsupported directory open remains a quiet platform fallback.
"""
from __future__ import annotations

import errno
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wolfmark_ledger import atomic_file


class SyncParentDirectoryTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "directory fsync is not available on Windows")
    def test_post_open_fsync_errors_propagate_and_close_the_handle(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            for code in (errno.EINVAL, errno.ENOTSUP):
                with self.subTest(errno=code):
                    with patch.object(atomic_file.os, "open", return_value=42), \
                            patch.object(atomic_file.os, "close") as close, \
                            patch.object(atomic_file.os, "fsync",
                                         side_effect=OSError(code, "simulated")):
                        with self.assertRaises(OSError):
                            atomic_file.sync_parent_directory(target)
                        close.assert_called_once_with(42)

    def test_unsupported_directory_open_remains_a_silent_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            if os.name == "nt":
                atomic_file.sync_parent_directory(target)
                return
            for code in (errno.EINVAL, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP):
                with self.subTest(errno=code):
                    with patch.object(atomic_file.os, "open",
                                      side_effect=OSError(code, "unsupported")):
                        atomic_file.sync_parent_directory(target)

    @unittest.skipIf(os.name == "nt", "directory fsync is not available on Windows")
    def test_atomic_writer_reports_uncertain_when_directory_sync_fails(self) -> None:
        sentinel = 424242
        real_open, real_fsync, real_close = os.open, os.fsync, os.close
        o_directory = getattr(os, "O_DIRECTORY", 0)

        def selective_open(path, flags, *args, **kwargs):
            if o_directory and flags & o_directory:
                return sentinel
            return real_open(path, flags, *args, **kwargs)

        def selective_fsync(fd):
            if fd == sentinel:
                raise OSError(errno.EINVAL, "simulated directory sync failure")
            return real_fsync(fd)

        def selective_close(fd):
            if fd == sentinel:
                return None
            return real_close(fd)

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "sidecar.json"
            with patch.object(atomic_file.os, "open", side_effect=selective_open), \
                    patch.object(atomic_file.os, "fsync", side_effect=selective_fsync), \
                    patch.object(atomic_file.os, "close", side_effect=selective_close):
                with self.assertRaises(atomic_file.AtomicWriteUncertain):
                    with atomic_file.atomic_writer(target) as handle:
                        handle.write("{}")
            self.assertEqual(target.read_text(encoding="utf-8"), "{}")
            self.assertEqual(list(Path(directory).glob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main()

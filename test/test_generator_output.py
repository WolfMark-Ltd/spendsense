"""Publication must be safe for external paths and on the portable fallback."""
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from wolfmark_ledger import generator_output as writer


class GeneratorOutputTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    @unittest.skipUnless(os.name == "nt", "Windows directory sharing")
    def test_ancestor_pinned_through_transform_and_released_afterwards(self):
        parent = self.root / "parent"
        moved = self.root / "moved"
        path = parent / "child" / "plugin.js"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"before")

        def refresh(source):
            with self.assertRaises(OSError):
                parent.rename(moved)
            return source.upper()

        writer.publish((path, refresh))
        self.assertEqual(path.read_bytes(), b"BEFORE")
        parent.rename(moved)

    def test_transform_accepts_access_time_change(self):
        path = self.root / "plugin.js"
        path.write_bytes(b"before")
        os.utime(path, (1, 2))

        def refresh(source):
            # Force the effect of a relatime read even on noatime filesystems.
            os.utime(path, (3, 2))
            return source.upper()

        writer.publish((path, refresh))
        self.assertEqual(path.read_bytes(), b"BEFORE")

    def test_transform_rejects_same_size_concurrent_edit(self):
        path = self.root / "plugin.js"
        path.write_bytes(b"before")
        os.utime(path, (1, 2))

        def refresh(source):
            path.write_bytes(b"edited")
            return source.upper()

        with self.assertRaisesRegex(OSError, "output changed during generation"):
            writer.publish((path, refresh))
        self.assertEqual(path.read_bytes(), b"edited")
        self.assertEqual(list(self.root.iterdir()), [path])

    def test_external_snapshot_creates_parents(self):
        cache = self.root / "models.json"
        cache.write_text("{}")
        out = self.root / "new" / "nested" / "rates.json"
        script = Path(__file__).resolve().parents[1] / "scripts" / "gen-catalogue.py"
        subprocess.run([sys.executable, str(script), "--input", str(cache), "--output", str(out)],
                       check=True, capture_output=True)
        self.assertIn('"providers"', out.read_text())

    def test_external_intermediate_link_refused_before_mkdir_or_read(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "regular").write_text("original")
        alias = self.root / "alias"
        try:
            alias.symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(str(exc))
        for bound in {False, writer._BOUND}:
            with self.subTest(bound=bound), patch.object(writer, "_BOUND", bound):
                with self.assertRaises(OSError):
                    writer.publish((alias / "missing" / "file", "bad"), create=True)
                with self.assertRaises(OSError):
                    writer.publish((alias / "regular", lambda _: self.fail("read through alias")))
                self.assertFalse((outside / "missing").exists())

    def test_preflight_both_names_before_staging(self):
        first = self.root / "out.md"
        second = self.root / "out.json"
        first.write_text("old")
        second.mkdir()
        with patch.object(writer.os, "fsync") as sync, self.assertRaises(OSError):
            writer.publish((first, "new"), (second, "{}"))
        sync.assert_not_called()
        self.assertEqual(first.read_text(), "old")

    def test_staging_failure_preserves_both_originals_and_cleans_up(self):
        first = self.root / "out.md"
        second = self.root / "out.json"
        first.write_text("old")
        second.write_text("prior")
        for bound in {False, writer._BOUND}:
            with self.subTest(bound=bound), patch.object(writer, "_BOUND", bound):
                with patch.object(writer.os, "fsync", side_effect=[None, OSError("full")]):
                    with self.assertRaisesRegex(OSError, "full"):
                        writer.publish((first, "new"), (second, "{}"))
                self.assertEqual((first.read_text(), second.read_text()), ("old", "prior"))
                self.assertEqual(set(self.root.iterdir()), {first, second})

    def test_regular_update_preserves_permissions(self):
        for bound in {False, writer._BOUND}:
            with self.subTest(bound=bound), patch.object(writer, "_BOUND", bound):
                out = self.root / str(bound) / "plugin.js"
                writer.publish((out, "abc"), create=True)
                out.chmod(0o640)
                mode = stat.S_IMODE(out.stat().st_mode)
                writer.publish((out, str.upper))
                self.assertEqual(out.read_text(), "ABC")
                self.assertEqual(stat.S_IMODE(out.stat().st_mode), mode)

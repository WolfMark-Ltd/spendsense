"""Output writes must not follow symlinks planted at the source-check paths.

The daily command is ``scripts/source-check.py --out source-check/report.json``,
which writes the report and ``source-check/candidates/<source-id>.json``. A
symlink at either output, or at a parent directory of either output, must not
create or modify the link target.

These tests fail while those writes follow links. A fix that only checks the
path and then opens it again also fails: the lookup harness turns the path
into a symlink before a successful lookup returns, so the result is already
stale.
"""

import errno
import io
import json
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from wolfmark_ledger import source_check as C

ROOT = Path(__file__).resolve().parent.parent
CATALOGUE = ROOT / "catalogue"
KILOCODE = ROOT / "test" / "fixtures" / "catalogue" / "kilocode"
SOURCE_ID = "kilocode-pricing"
SENTINEL = b"do-not-replace\n"


class _StaleLookup:
    """Make every stat/lstat of one path succeed while a symlink sits there.

    The first lookup observes the real directory entry, then replaces that
    entry with a symlink to ``link_target`` before returning the pre-swap
    result. Later lookups keep returning that stale result. Opening the path
    afterwards follows the link unless the open itself refuses it.
    """

    def __init__(self, path: Path, link_target: Path):
        self.key = os.path.normcase(os.path.normpath(os.path.abspath(path)))
        self.link_target = os.fspath(link_target)
        self.real_stat = os.stat
        self.real_lstat = os.lstat
        self._in = False
        self._saved = None
        self._pretend_missing = False

    def __enter__(self):
        self._stat = mock.patch("os.stat", self.stat)
        self._lstat = mock.patch("os.lstat", self.lstat)
        self._stat.start()
        self._lstat.start()
        return self

    def __exit__(self, *exc):
        self._lstat.stop()
        self._stat.stop()

    def stat(self, path, *args, follow_symlinks=True, dir_fd=None, **kwargs):
        if args or dir_fd is not None or self._in or not self._matches(path):
            return self.real_stat(path, *args, follow_symlinks=follow_symlinks,
                                  dir_fd=dir_fd, **kwargs)
        return self._poison(path)

    def lstat(self, path, *args, dir_fd=None, **kwargs):
        if args or dir_fd is not None or self._in or not self._matches(path):
            return self.real_lstat(path, *args, dir_fd=dir_fd, **kwargs)
        return self._poison(path)

    def _matches(self, path) -> bool:
        try:
            text = os.fspath(path)
        except TypeError:
            return False
        if isinstance(text, bytes):
            text = os.fsdecode(text)
        return os.path.normcase(os.path.normpath(os.path.abspath(text))) == self.key

    def _poison(self, path):
        self._in = True
        try:
            if self._pretend_missing:
                raise FileNotFoundError(errno.ENOENT, "No such file or directory",
                                         self.key)
            try:
                current = self.real_lstat(self.key)
            except FileNotFoundError:
                self._plant()
                self._pretend_missing = True
                raise
            if stat.S_ISLNK(current.st_mode):
                # Hand back the target's stat so a fresh lstat still says this
                # path is an ordinary file or directory. The symlink stays.
                if self._saved is None:
                    try:
                        followed = self.real_stat(self.key)
                    except OSError:
                        followed = None
                    if followed is not None and not stat.S_ISLNK(followed.st_mode):
                        self._saved = followed
            elif self._saved is None:
                self._saved = current
            self._plant()
            if self._saved is not None:
                return self._saved
            return current
        finally:
            self._in = False

    def _plant(self):
        if self._islink(self.key):
            return
        if self._isdir(self.key):
            os.rename(self.key, self.key + ".realdir")
            os.symlink(self.link_target, self.key, target_is_directory=True)
            return
        if self._lexists(self.key):
            os.unlink(self.key)
        os.symlink(self.link_target, self.key)

    def _islink(self, path) -> bool:
        try:
            return stat.S_ISLNK(self.real_lstat(path).st_mode)
        except OSError:
            return False

    def _isdir(self, path) -> bool:
        try:
            return stat.S_ISDIR(self.real_lstat(path).st_mode)
        except OSError:
            return False

    def _lexists(self, path) -> bool:
        try:
            self.real_lstat(path)
        except OSError:
            return False
        return True


def _snapshot(root: Path) -> dict:
    """Bytes and link targets under ``root``, without following links."""
    found = {}
    if not root.exists():
        return found
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        found[str(current.relative_to(root))] = ("dir",)
        for name in list(dirnames):
            child = current / name
            if child.is_symlink():
                found[str(child.relative_to(root))] = ("symlink", os.readlink(child))
                dirnames.remove(name)
        for name in filenames:
            child = current / name
            rel = str(child.relative_to(root))
            if child.is_symlink():
                found[rel] = ("symlink", os.readlink(child))
            else:
                found[rel] = ("file", child.read_bytes())
    return found


class SymlinkWriteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        try:
            (self.root / "probe").symlink_to("missing")
        except OSError as exc:
            self.tmp.cleanup()
            self.skipTest(str(exc))
        self.outside = self.root / "outside"
        self.outside.mkdir()
        self.sentinel = self.outside / "sentinel.txt"
        self.sentinel.write_bytes(SENTINEL)
        self.repo = self.root / "repo"
        self.catalogue = self.repo / "catalogue"
        shutil.copytree(CATALOGUE, self.catalogue,
                        ignore=shutil.ignore_patterns("revisions", "history",
                                                      "__pycache__"))
        baseline = self.catalogue / "baselines" / f"{SOURCE_ID}.json"
        baseline.unlink()
        self.out_dir = self.repo / "source-check"
        self.out = self.out_dir / "report.json"
        self.candidates = self.out_dir / "candidates"
        preflight = C.check(self.catalogue, offline_dir=KILOCODE,
                            source_ids=[SOURCE_ID])
        self.assertIn(SOURCE_ID, preflight["candidates"])

    def tearDown(self):
        self.tmp.cleanup()

    def _argv(self, *, no_candidates=False):
        argv = ["--catalogue-dir", str(self.catalogue),
                "--fixtures", str(KILOCODE),
                "--sources", SOURCE_ID,
                "--out", str(self.out)]
        if no_candidates:
            argv.append("--no-candidates")
        return argv

    def _run(self, *, no_candidates=False, poison: _StaleLookup | None = None):
        stdout, stderr = io.StringIO(), io.StringIO()
        before = _snapshot(self.outside)
        contexts = [mock.patch("sys.stdout", stdout), mock.patch("sys.stderr", stderr)]
        if poison is not None:
            contexts.append(poison)
        raised = None
        code = None
        for ctx in contexts:
            ctx.__enter__()
        try:
            try:
                code = C.main(self._argv(no_candidates=no_candidates))
            except Exception as exc:  # a refusal may propagate; damage may not
                raised = exc
        finally:
            for ctx in reversed(contexts):
                ctx.__exit__(None, None, None)
        after = _snapshot(self.outside)
        detail = stderr.getvalue()
        if raised is not None:
            detail = f"{type(raised).__name__}: {raised}\n{detail}"
        self.assertEqual(after, before, detail)
        self.assertIsNone(raised, detail)
        self.assertIn(code, (0, 2), detail)
        # A successful run leaves ordinary files. Refusal leaves the link in
        # place. Either is safe; following the link is not.
        if code == 0 and self.out.is_file() and not self.out.is_symlink():
            report = json.loads(self.out.read_text(encoding="utf-8"))
            self.assertIn(SOURCE_ID, report["candidates"])
        if (code == 0 and not no_candidates and self.candidates.is_dir()
                and not self.candidates.is_symlink()):
            written = self.candidates / f"{SOURCE_ID}.json"
            self.assertTrue(written.is_file())
            self.assertFalse(written.is_symlink())
        return code

    def test_candidate_file_symlink_is_not_followed(self):
        self.candidates.mkdir(parents=True)
        secret = self.outside / f"{SOURCE_ID}.json"
        secret.write_bytes(SENTINEL)
        (self.candidates / f"{SOURCE_ID}.json").symlink_to(secret)
        self._run()

    def test_candidate_file_symlink_does_not_create_a_missing_target(self):
        self.candidates.mkdir(parents=True)
        missing = self.outside / f"{SOURCE_ID}.json"
        self.assertFalse(missing.exists())
        (self.candidates / f"{SOURCE_ID}.json").symlink_to(missing)
        self._run()
        self.assertFalse(missing.exists())

    def test_candidates_directory_symlink_is_not_followed(self):
        self.out_dir.mkdir()
        self.candidates.symlink_to(os.path.relpath(self.outside, self.out_dir), target_is_directory=True)
        self.assertTrue(self.candidates.is_symlink())
        self._run()

    def test_candidates_parent_symlink_is_not_followed(self):
        self.out_dir.symlink_to(self.outside, target_is_directory=True)
        self._run()

    def test_report_file_symlink_is_not_followed(self):
        self.out_dir.mkdir()
        secret = self.outside / "report.json"
        secret.write_bytes(SENTINEL)
        self.out.symlink_to(secret)
        self._run(no_candidates=True)

    def test_report_parent_symlink_is_not_followed(self):
        self.out_dir.symlink_to(os.path.relpath(self.outside, self.repo), target_is_directory=True)
        self._run(no_candidates=True)

    def test_candidate_file_lookup_is_not_reused_for_the_write(self):
        self.candidates.mkdir(parents=True)
        secret = self.outside / f"{SOURCE_ID}.json"
        secret.write_bytes(SENTINEL)
        planted = self.candidates / f"{SOURCE_ID}.json"
        planted.symlink_to(secret)
        self._run(poison=_StaleLookup(planted, secret))

    def test_candidates_directory_lookup_is_not_reused_for_the_write(self):
        self.candidates.mkdir(parents=True)
        self._run(poison=_StaleLookup(self.candidates, self.outside))

    def test_report_file_lookup_is_not_reused_for_the_write(self):
        self.out_dir.mkdir()
        secret = self.outside / "report.json"
        secret.write_bytes(SENTINEL)
        self.out.symlink_to(secret)
        self._run(no_candidates=True, poison=_StaleLookup(self.out, secret))

    def test_report_parent_lookup_is_not_reused_for_the_write(self):
        self.out_dir.mkdir()
        self._run(no_candidates=True, poison=_StaleLookup(self.out_dir, self.outside))

    @mock.patch("wolfmark_ledger.generator_output._BOUND", False)
    def test_portable_candidate_directory_swap(self):
        self.test_candidates_directory_lookup_is_not_reused_for_the_write()

    @mock.patch("wolfmark_ledger.generator_output._BOUND", False)
    def test_portable_report_directory_swap(self):
        self.test_report_parent_lookup_is_not_reused_for_the_write()

    def test_direct_candidate_and_report_writes_do_not_follow_file_symlinks(self):
        report = C.check(self.catalogue, offline_dir=KILOCODE, source_ids=[SOURCE_ID])
        self.candidates.mkdir(parents=True)
        secret_candidate = self.outside / f"{SOURCE_ID}.json"
        secret_report = self.outside / "report.json"
        secret_candidate.write_bytes(SENTINEL)
        secret_report.write_bytes(SENTINEL)
        before = _snapshot(self.outside)
        (self.candidates / f"{SOURCE_ID}.json").symlink_to(secret_candidate)
        self.out_dir.mkdir(exist_ok=True)
        # report path's parent is the real directory; the file is the link
        report_link = self.out_dir / "direct-report.json"
        report_link.symlink_to(secret_report)
        raised = None
        try:
            C.write_report(report, report_link)
            C.write_candidates(report, self.candidates)
        except (OSError, ValueError) as exc:
            raised = exc
        self.assertEqual(_snapshot(self.outside), before)
        if raised is None:
            self.assertFalse(report_link.is_symlink())
            self.assertFalse((self.candidates / f"{SOURCE_ID}.json").is_symlink())


if __name__ == "__main__":
    unittest.main()

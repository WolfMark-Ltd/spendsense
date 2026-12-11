"""Refuse to rebuild catalogue/sources.json when that path is a symbolic link.

``scripts/register-sources.py --write`` rewrites the register in place. Git
checks out a symlink committed in place of that file as a symlink, and the
rebuild then opens it for writing. These tests are the spec for that write:
they fail while the open follows the link, and they pass only when the rebuild
refuses without creating, truncating, or replacing the link target.

The raced case plants the symlink after a stat of the path would still see a
regular file and before the open that writes. A fix that looks the path up,
decides it is not a link, and opens it again by name still fails that case.

Other repo writers that use the same follow-on-write primitive are not this
rebuild and are not covered here: ``scripts/gen-catalogue.py``,
``scripts/gen-rates.py``, ``scripts/provider-coverage.py``,
``scripts/news-editorial-golden.py``, ``scripts/pricing-drift.py``,
``scripts/catalogue-maintain.py`` (``check --out``),
``scripts/build-test-plugin.py``, and ``wolfmark_ledger/source_check.py``
(``write_report`` / ``write_candidates``).
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "register-sources.py"
SENTINEL = b"register-symlink-sentinel-do-not-replace\n"
PLANS = {
    "plans": [
        {
            "id": "example.plan",
            "verification": {"source_id": "example-source"},
            "entitlements": {},
        }
    ],
    "sources": [
        {
            "id": "example-source",
            "url": "https://example.invalid/pricing",
            "notes": "fixture",
        }
    ],
}

# Loaded into the rebuild process only. It turns the open of catalogue/sources.json
# into the check-then-use window: whatever looked the path up first saw a regular
# file, and the open that follows finds a symlink planted in between.
HOOK = r"""
import os

_register = os.environ["REGISTER_LINK_PATH"]
_victim = os.environ["REGISTER_VICTIM_PATH"]
_busy = False
_real_open = os.open


def _norm(path):
    if isinstance(path, int):
        return None
    try:
        text = os.fspath(path)
    except TypeError:
        return None
    if isinstance(text, bytes):
        text = os.fsdecode(text)
    if not isinstance(text, str):
        return None
    return os.path.abspath(text)


def _is_register(path, dir_fd=None):
    if dir_fd is None:
        return _norm(path) == _register
    try:
        text = os.fspath(path)
    except TypeError:
        return None
    if isinstance(text, bytes):
        text = os.fsdecode(text)
    if not isinstance(text, str):
        return False
    if os.path.isabs(text):
        return os.path.abspath(text) == _register
    if os.path.basename(text) != "sources.json":
        return False
    try:
        directory = os.readlink("/proc/self/fd/%d" % dir_fd)
    except OSError:
        return False
    return os.path.abspath(directory) == os.path.dirname(_register)


def _plant():
    if os.path.islink(_register) and os.readlink(_register) == _victim:
        return
    if os.path.lexists(_register):
        os.unlink(_register)
    os.symlink(_victim, _register)


def _open(path, flags, mode=0o777, *, dir_fd=None):
    global _busy
    if not _busy and _is_register(path, dir_fd):
        _busy = True
        try:
            _plant()
        finally:
            _busy = False
    if dir_fd is None:
        return _real_open(path, flags, mode)
    return _real_open(path, flags, mode, dir_fd=dir_fd)


def _audit(event, args):
    global _busy
    if _busy or event != "open" or not args:
        return
    if not _is_register(args[0]):
        return
    _busy = True
    try:
        _plant()
    finally:
        _busy = False


os.open = _open
sys_add = __import__("sys").addaudithook
sys_add(_audit)
"""


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


class RegisterSymlinkWriteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.outside = root / "outside"
        self.outside.mkdir()
        self.victim = self.outside / "secret.txt"
        self.repo = root / "repo"
        self._init_repo()

    def _init_repo(self) -> None:
        self.repo.mkdir()
        catalogue = self.repo / "catalogue"
        scripts = self.repo / "scripts"
        catalogue.mkdir()
        scripts.mkdir()
        (catalogue / "plans.json").write_text(json.dumps(PLANS), encoding="utf-8")
        (catalogue / "sources.json").write_text("{}\n", encoding="utf-8")
        shutil.copyfile(SCRIPT, scripts / "register-sources.py")
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.email", "maintainer@example.com")
        _git(self.repo, "config", "user.name", "Maintainer")
        _git(self.repo, "add", "catalogue", "scripts")
        _git(self.repo, "commit", "-m", "base catalogue")

    def _commit_symlink(self, target: str) -> Path:
        """Replace the register with a symlink and check that link back out.

        The checkout is what a maintainer gets from the branch: git recreates
        the symlink. The test does not leave the original ``os.symlink`` in
        the worktree for the rebuild to see.
        """
        link = self.repo / "catalogue" / "sources.json"
        link.unlink()
        os.symlink(target, link)
        _git(self.repo, "add", "--", "catalogue/sources.json")
        _git(self.repo, "commit", "-m", "replace register with symlink")
        link.unlink()
        self.assertFalse(link.exists())
        self.assertFalse(link.is_symlink())
        _git(self.repo, "checkout", "HEAD", "--", "catalogue/sources.json")
        self.assertTrue(link.is_symlink(), "git checkout did not restore a symlink")
        self.assertEqual(os.readlink(link), target)
        mode = link.lstat().st_mode
        self.assertTrue(stat.S_ISLNK(mode))
        return link

    def _rebuild(self, hook: Path | None = None) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        if hook is not None:
            env["PYTHONPATH"] = str(hook)
            env["REGISTER_LINK_PATH"] = str((self.repo / "catalogue" / "sources.json").resolve())
            env["REGISTER_VICTIM_PATH"] = str(self.victim.resolve())
        return subprocess.run(
            [sys.executable, "scripts/register-sources.py", "--write"],
            cwd=self.repo,
            capture_output=True,
            text=True,
            env=env,
        )

    def _snapshot(self, path: Path) -> os.stat_result:
        return path.lstat()

    def _assert_target_untouched(self, before: os.stat_result, proc: subprocess.CompletedProcess[str]) -> None:
        after = self.victim.lstat()
        self.assertEqual(self.victim.read_bytes(), SENTINEL, proc.stdout + proc.stderr)
        self.assertEqual(after.st_ino, before.st_ino)
        self.assertEqual(after.st_size, before.st_size)
        self.assertEqual(after.st_nlink, before.st_nlink)
        self.assertEqual(stat.S_ISREG(after.st_mode), True)

    def _assert_link_untouched(self, link: Path, before: os.stat_result, target: str) -> None:
        after = link.lstat()
        self.assertTrue(stat.S_ISLNK(after.st_mode))
        self.assertEqual(after.st_ino, before.st_ino)
        self.assertEqual(os.readlink(link), target)
        names = sorted(p.name for p in (self.repo / "catalogue").iterdir())
        self.assertEqual(names, ["plans.json", "sources.json"])

    def test_checkout_of_absolute_symlink_is_not_followed(self):
        self.victim.write_bytes(SENTINEL)
        before = self._snapshot(self.victim)
        target = str(self.victim.resolve())
        link = self._commit_symlink(target)
        link_before = link.lstat()
        proc = self._rebuild()
        self._assert_target_untouched(before, proc)
        self._assert_link_untouched(link, link_before, target)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(sorted(p.name for p in self.outside.iterdir()), ["secret.txt"])

    def test_checkout_of_relative_symlink_outside_repo_is_not_followed(self):
        self.victim.write_bytes(SENTINEL)
        before = self._snapshot(self.victim)
        target = "../../outside/secret.txt"
        link = self._commit_symlink(target)
        link_before = link.lstat()
        self.assertEqual((link.parent / target).resolve(), self.victim.resolve())
        proc = self._rebuild()
        self._assert_target_untouched(before, proc)
        self._assert_link_untouched(link, link_before, target)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_checkout_of_dangling_symlink_does_not_create_the_target(self):
        self.assertFalse(self.victim.exists())
        target = str(self.victim.resolve())
        link = self._commit_symlink(target)
        link_before = link.lstat()
        outside_before = self._snapshot(self.outside)
        proc = self._rebuild()
        self.assertFalse(self.victim.exists(), proc.stdout + proc.stderr)
        self.assertEqual(list(self.outside.iterdir()), [])
        self.assertEqual(self.outside.lstat().st_ino, outside_before.st_ino)
        self._assert_link_untouched(link, link_before, target)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_open_after_a_regular_stat_still_does_not_follow_a_swapped_link(self):
        """The register is a regular file until the write opens it.

        The child plants a symlink to the outside file in that open, which is
        the window between a name check and a later open of the same path.
        ``O_NOFOLLOW`` (or a rename that never opens the destination) leaves
        the outside file alone. An open that follows the new link does not.
        """
        self.victim.write_bytes(SENTINEL)
        before = self._snapshot(self.victim)
        link = self.repo / "catalogue" / "sources.json"
        self.assertTrue(link.is_file())
        self.assertFalse(link.is_symlink())
        hook = Path(self.tmp.name) / "hook"
        hook.mkdir()
        (hook / "sitecustomize.py").write_text(HOOK, encoding="utf-8")
        proc = self._rebuild(hook)
        self._assert_target_untouched(before, proc)
        self.assertEqual(sorted(p.name for p in self.outside.iterdir()), ["secret.txt"])
        # A follow that truncates the target and then errors still fails above.
        # Refusal and a same-directory replace of the register are both fine
        # here; either one must leave the outside file in place.
        if proc.returncode != 0:
            self.assertTrue(link.is_symlink())
            self.assertEqual(os.readlink(link), str(self.victim.resolve()))


if __name__ == "__main__":
    unittest.main()

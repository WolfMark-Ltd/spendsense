"""Symlink safety for scripts/gen-rates.py.

The generator rewrites the desktop bundle in place. These tests are the
specification for that write:

- A regular file that already contains the generated rate table is updated,
  and the rest of the file is kept.
- A symbolic link is refused. The link stays a link, and the file it points
  at keeps its bytes, inode, and surrounding directory entries.
- That refusal still holds when the path is a regular file for every lookup
  and only becomes a symbolic link at the moment it is opened for writing or
  replaced. Checking the path earlier and then opening it again must not
  truncate the link target.

The symlink cases fail while the generator follows links.
"""

from __future__ import annotations

import builtins
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "gen-rates.py"

RELATIVE_LINK = "../../victim/bundle.js"
CATALOGUE = {
    "synthetic": {
        "models": {
            "model": {"cost": {"input": 1, "output": 2}},
        },
    },
}


def load_generator():
    spec = importlib.util.spec_from_file_location("gen_rates_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def bundle(*tokens: str) -> str:
    marker = tokens[0]
    tail = tokens[1] if len(tokens) > 1 else marker
    return (
        "/* bundle header */\n"
        "const FALLBACK_RATES = /* @generated */ "
        f'{{"legacy":{{"{marker}":[4,5,4,null,1]}}}}\n'
        f"/* {tail} */\n"
    )


def snapshot(path: Path) -> dict:
    info = path.lstat()
    return {
        "bytes": path.read_bytes(),
        "dev": info.st_dev,
        "ino": info.st_ino,
        "mode": info.st_mode,
        "mtime_ns": info.st_mtime_ns,
        "size": info.st_size,
        "names": sorted(entry.name for entry in path.parent.iterdir()),
    }


def git_env() -> dict[str, str]:
    env = os.environ.copy()
    env.update({
        "GIT_AUTHOR_NAME": "Rate Generator Test",
        "GIT_AUTHOR_EMAIL": "rate-generator-test@example.com",
        "GIT_COMMITTER_NAME": "Rate Generator Test",
        "GIT_COMMITTER_EMAIL": "rate-generator-test@example.com",
    })
    return env


def git(cwd: Path, *args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "core.symlinks=true", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )


@contextmanager
def plant_symlink_on_write(plugin: Path, victim: Path):
    """Turn a regular file into a symlink at the write itself.

    Lookups made before the write still see a regular file. The open, rename,
    or replace that would publish the new bundle sees the symlink, which is the
    window a second look-up leaves open.
    """
    plugin_abs = os.path.abspath(plugin)
    victim_abs = os.path.abspath(victim)
    real_open = builtins.open
    real_os_open = os.open
    real_replace = os.replace
    real_rename = os.rename

    def same(path) -> bool:
        try:
            candidate = os.fspath(path)
        except TypeError:
            return False
        if not isinstance(candidate, (str, bytes)):
            return False
        return os.path.abspath(candidate) == plugin_abs

    def plant() -> None:
        if os.path.islink(plugin_abs):
            if os.path.realpath(plugin_abs) != victim_abs:
                raise AssertionError("planted symlink does not point at the victim")
            return
        os.unlink(plugin_abs)
        os.symlink(victim_abs, plugin_abs)

    def wrapped_open(file, mode="r", *args, **kwargs):
        if any(flag in str(mode) for flag in ("w", "a", "x", "+")) and same(file):
            plant()
        return real_open(file, mode, *args, **kwargs)

    def writing(flags: int) -> bool:
        return bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_TRUNC | os.O_APPEND | os.O_CREAT))

    def wrapped_os_open(path, flags, mode=0o777, *, dir_fd=None):
        if dir_fd is None and writing(flags) and same(path):
            plant()
        return real_os_open(path, flags, mode, dir_fd=dir_fd)

    def wrapped_replace(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        if dst_dir_fd is None and same(dst):
            plant()
        return real_replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    def wrapped_rename(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        if dst_dir_fd is None and same(dst):
            plant()
        return real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    builtins.open = wrapped_open
    os.open = wrapped_os_open
    os.replace = wrapped_replace
    os.rename = wrapped_rename
    try:
        yield
    finally:
        builtins.open = real_open
        os.open = real_os_open
        os.replace = real_replace
        os.rename = real_rename


class RateGeneratorSymlinkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        probe_dir = Path(tempfile.mkdtemp())
        try:
            target = probe_dir / "target"
            link = probe_dir / "link"
            target.write_text("x", encoding="utf-8")
            link.symlink_to(target)
            cls.symlinks_work = link.is_symlink() and link.read_text(encoding="utf-8") == "x"
        except OSError:
            cls.symlinks_work = False
        finally:
            shutil.rmtree(probe_dir)
        cls.generator = load_generator()

    def setUp(self):
        if not self.symlinks_work:
            self.skipTest("this platform cannot create a working symbolic link")
        self._plugin = self.generator.PLUGIN

    def tearDown(self):
        self.generator.PLUGIN = self._plugin

    def test_checked_out_symlink_does_not_rewrite_the_other_bundle(self):
        """A branch that replaces the bundle with a symlink must not be followed.

        The link target lives outside the checkout, which is what a pull
        request can point at another copy of the desktop bundle.
        """
        env = git_env()
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary)
            self._assert_checkout_refuses(work, env, RELATIVE_LINK, absolute=False)
            self._assert_checkout_refuses(work, env, None, absolute=True)

    def test_write_does_not_follow_a_symlink_planted_between_check_and_use(self):
        """A path that looked like a regular file must still not be followed.

        The stand-in swaps in the symlink inside the write, rename, and replace
        calls, after any earlier stat or read has already succeeded.
        """
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            desktop = root / "desktop"
            desktop.mkdir()
            plugin = desktop / "plugin.js"
            plugin.write_text(bundle("preimage-9f3c", "PREIMAGE-9f3c"), encoding="utf-8")
            victim_dir = root / "victim"
            victim_dir.mkdir()
            victim = victim_dir / "bundle.js"
            victim.write_text(bundle("victim-only-9f3c", "VICTIM-ONLY-9f3c"), encoding="utf-8")
            catalogue = root / "catalogue.json"
            catalogue.write_text(json.dumps(CATALOGUE), encoding="utf-8")
            before = snapshot(victim)
            names = sorted(entry.name for entry in desktop.iterdir())

            self.generator.PLUGIN = str(plugin)
            self.assertTrue(plugin.is_file() and not plugin.is_symlink())
            with plant_symlink_on_write(plugin, victim):
                outcome = self._run_in_process(catalogue)

            self.assertTrue(plugin.is_symlink(), "bundle path was replaced instead of refused")
            self.assertEqual(os.path.realpath(plugin), str(victim.resolve()))
            self._assert_untouched(victim, before)
            self.assertEqual(sorted(entry.name for entry in desktop.iterdir()), names)
            self.assertEqual(sorted(entry.name for entry in victim_dir.iterdir()), ["bundle.js"])
            self._assert_refused(outcome)

    def test_regular_bundle_is_regenerated(self):
        """A real bundle file is still rewritten from the catalogue."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            script = self._install_script(root)
            plugin = root / "desktop" / "plugin.js"
            plugin.parent.mkdir()
            plugin.write_text(bundle("local-edit-9f3c", "LOCAL-EDIT-9f3c"), encoding="utf-8")
            catalogue = root / "catalogue.json"
            catalogue.write_text(json.dumps(CATALOGUE), encoding="utf-8")
            before_names = sorted(entry.name for entry in plugin.parent.iterdir())

            completed = self._run_script(script, catalogue)

            self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
            self.assertIn("wrote FALLBACK_RATES", completed.stdout)
            text = plugin.read_text(encoding="utf-8")
            self.assertIn('"synthetic"', text)
            self.assertIn("LOCAL-EDIT-9f3c", text)
            self.assertNotIn("local-edit-9f3c", text)
            self.assertTrue(plugin.is_file())
            self.assertFalse(plugin.is_symlink())
            self.assertEqual(sorted(entry.name for entry in plugin.parent.iterdir()), before_names)

    def _assert_checkout_refuses(self, work: Path, env: dict[str, str], link_text, *, absolute: bool):
        label = "absolute" if absolute else "relative"
        with self.subTest(link=label):
            case = work / label
            origin = case / "origin"
            victim = case / "victim" / "bundle.js"
            victim.parent.mkdir(parents=True)
            original = bundle("local-edit-9f3c", "LOCAL-EDIT-9f3c")
            victim.write_text(original, encoding="utf-8")
            desktop = origin / "desktop"
            desktop.mkdir(parents=True)
            stored = str(victim.resolve()) if absolute else link_text
            (desktop / "plugin.js").symlink_to(stored)
            self._install_script(origin)
            git(origin, "init", "-b", "main", env=env)
            git(origin, "add", "desktop/plugin.js", "scripts/gen-rates.py", env=env)
            listed = git(origin, "ls-files", "-s", "desktop/plugin.js", env=env)
            self.assertTrue(listed.stdout.startswith("120000 "), listed.stdout)
            git(origin, "commit", "-m", "replace the desktop bundle with a symlink", env=env)
            clone = case / "clone"
            git(case, "clone", str(origin), str(clone), env=env)
            checked_out = clone / "desktop" / "plugin.js"
            self.assertTrue(checked_out.is_symlink())
            self.assertEqual(os.readlink(checked_out), stored)
            self.assertEqual(checked_out.read_text(encoding="utf-8"), original)
            before = snapshot(victim)
            catalogue = case / "catalogue.json"
            catalogue.write_text(json.dumps(CATALOGUE), encoding="utf-8")
            desktop_names = sorted(entry.name for entry in checked_out.parent.iterdir())

            completed = self._run_script(clone / "scripts" / "gen-rates.py", catalogue)

            self.assertTrue(checked_out.is_symlink(), "checkout symlink was replaced")
            self.assertEqual(os.readlink(checked_out), stored)
            self._assert_untouched(victim, before)
            self.assertEqual(sorted(entry.name for entry in checked_out.parent.iterdir()), desktop_names)
            self.assertEqual(sorted(entry.name for entry in victim.parent.iterdir()), ["bundle.js"])
            self.assertNotEqual(completed.returncode, 0, completed.stdout + completed.stderr)
            self.assertNotIn("wrote FALLBACK_RATES", completed.stdout)

    def _install_script(self, root: Path) -> Path:
        destination = root / "scripts" / "gen-rates.py"
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SCRIPT, destination)
        return destination

    def _run_script(self, script: Path, catalogue: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(script), "--catalogue", str(catalogue)],
            text=True,
            capture_output=True,
            check=False,
        )

    def _run_in_process(self, catalogue: Path):
        argv = sys.argv
        sys.argv = ["gen-rates.py", "--catalogue", str(catalogue)]
        try:
            try:
                self.generator.main()
            except (SystemExit, OSError) as exc:
                return exc
            return None
        finally:
            sys.argv = argv

    def _assert_refused(self, outcome):
        self.assertIsNotNone(outcome, "generator reported success while writing through a symlink")
        if isinstance(outcome, SystemExit):
            self.assertNotIn(outcome.code, (0, None), outcome.code)
            if isinstance(outcome.code, str):
                self.assertNotIn("missing ", outcome.code)
                self.assertNotIn("could not find the FALLBACK_RATES", outcome.code)

    def _assert_untouched(self, victim: Path, before: dict):
        info = victim.lstat()
        self.assertTrue(stat.S_ISREG(info.st_mode))
        self.assertEqual(victim.read_bytes(), before["bytes"])
        self.assertEqual((info.st_dev, info.st_ino), (before["dev"], before["ino"]))
        self.assertEqual(info.st_mtime_ns, before["mtime_ns"])
        self.assertEqual(info.st_size, before["size"])
        self.assertEqual(info.st_mode, before["mode"])
        self.assertEqual(sorted(entry.name for entry in victim.parent.iterdir()), before["names"])


if __name__ == "__main__":
    unittest.main()

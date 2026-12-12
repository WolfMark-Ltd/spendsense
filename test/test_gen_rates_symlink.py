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

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from symlink_targets import link_target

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
    def test_checked_out_symlink_does_not_rewrite_the_other_bundle(self):
        """A branch that replaces the bundle with a symlink must not be followed.

        The link target lives outside the checkout, which is what a pull
        request can point at another copy of the desktop bundle.
        """
        if not self.symlinks_work:
            self.skipTest("symlinks unavailable")
        env = git_env()
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary)
            self._assert_checkout_refuses(work, env, RELATIVE_LINK, absolute=False)
            self._assert_checkout_refuses(work, env, None, absolute=True)

    def test_regular_bundle_is_regenerated(self):
        """A real bundle file is still rewritten from the catalogue."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            script = self._install_script(root)
            plugin = root / "desktop" / "plugin.js"
            plugin.parent.mkdir()
            plugin.write_bytes(bundle("local-edit-9f3c", "LOCAL-EDIT-9f3c").replace("\n", "\r\n").encode())
            original = plugin.read_bytes()
            backup = root / "hardlink"
            os.link(plugin, backup)
            catalogue = root / "catalogue.json"
            catalogue.write_text(json.dumps(CATALOGUE), encoding="utf-8")
            before_names = sorted(entry.name for entry in plugin.parent.iterdir())

            completed = self._run_script(script, catalogue)

            self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
            self.assertIn("wrote FALLBACK_RATES", completed.stdout)
            self.assertEqual(backup.read_bytes(), original)
            self.assertEqual(plugin.read_bytes().count(b"\r\n"), 3)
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
            self.assertEqual(link_target(os.readlink(checked_out)),
                             link_target(stored))
            self.assertEqual(checked_out.read_text(encoding="utf-8"), original)
            before = snapshot(victim)
            catalogue = case / "catalogue.json"
            catalogue.write_text(json.dumps(CATALOGUE), encoding="utf-8")
            desktop_names = sorted(entry.name for entry in checked_out.parent.iterdir())

            completed = self._run_script(clone / "scripts" / "gen-rates.py", catalogue)

            self.assertTrue(checked_out.is_symlink(), "checkout symlink was replaced")
            self.assertEqual(link_target(os.readlink(checked_out)),
                             link_target(stored))
            self._assert_untouched(victim, before)
            self.assertEqual(sorted(entry.name for entry in checked_out.parent.iterdir()), desktop_names)
            self.assertEqual(sorted(entry.name for entry in victim.parent.iterdir()), ["bundle.js"])
            self.assertNotIn("Traceback", completed.stderr)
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
            env=dict(os.environ, PYTHONPATH=str(ROOT)),
            text=True,
            capture_output=True,
            check=False,
        )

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

"""The editorial golden generator must not write through a symlinked output.

``scripts/news-editorial-golden.py`` writes
``test/fixtures/news/editorial-golden.json`` with ``Path.write_text``. That
open follows symbolic links, so a checkout that replaces the fixture with a
symlink lets the documented generator replace the link target.

These tests fail while that write follows the link. They pass when the
generator either refuses the symlink, or replaces the symlink itself with a
regular file, without creating, truncating, or deleting the target. A
userspace check that only looks the path up again (``is_symlink``, ``lstat``,
``readlink``, or a no-follow probe) and then opens it for writing still
fails. The same is true of deleting the link and then opening the path.

Not covered here, same follow-on-write shape, left for a separate change:

- ``test/fixtures/news/generate.py`` writing ``realistic.json`` and
  ``variants.json``
- ``test/fixtures/news/regenerate_payload.py`` writing
  ``payload-local-central.json`` and ``payload-unknown-recurrence.json``
- a symlink on a parent directory of the output, rather than on the output
  file itself
"""

from __future__ import annotations

import errno
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "news-editorial-golden.py"
SENTINEL = b"sentinel-do-not-replace\n"


OUTPUT = ROOT / "test" / "fixtures" / "news" / "editorial-golden.json"
FIXTURE = ROOT / "test" / "fixtures" / "news" / "realistic.json"


@contextmanager
def _swap_file(path: Path):
    """Replace ``path`` for one generator run, then put the original bytes back."""
    original = path.read_bytes()
    path.unlink()
    try:
        yield
    finally:
        if path.is_symlink() or path.exists():
            path.unlink()
        path.write_bytes(original)


def _run_generator() -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT)],
        cwd=ROOT, capture_output=True, text=True, check=False)


def _load_generator(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _matches(candidate, output: Path) -> bool:
    try:
        return os.path.abspath(os.fspath(candidate)) == os.path.abspath(output)
    except (TypeError, ValueError):
        return False


class EditorialGoldenSymlinkTests(unittest.TestCase):
    def setUp(self) -> None:
        if os.name == "nt" or not hasattr(os, "O_NOFOLLOW"):
            self.skipTest("symlink no-follow checks are for POSIX")

    def test_regular_output_file_is_still_written(self) -> None:
        original = OUTPUT.read_bytes()
        try:
            self.assertTrue(OUTPUT.is_file())
            self.assertFalse(OUTPUT.is_symlink())
            proc = _run_generator()
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(OUTPUT.is_file())
            self.assertFalse(OUTPUT.is_symlink())
            document = json.loads(OUTPUT.read_text(encoding="utf-8"))
            self.assertEqual(document["source"],
                             "wolfmark_ledger.news_briefing.build_briefing")
            self.assertEqual(document["fixture"], "realistic.json")
        finally:
            OUTPUT.write_bytes(original)

    def test_absolute_symlink_does_not_overwrite_outside_file(self) -> None:
        self._assert_cli_does_not_follow(relative=False, chain=False)

    def test_relative_symlink_does_not_overwrite_outside_file(self) -> None:
        self._assert_cli_does_not_follow(relative=True, chain=False)

    def test_symlink_chain_does_not_overwrite_final_target(self) -> None:
        self._assert_cli_does_not_follow(relative=False, chain=True)

    def test_dangling_symlink_does_not_create_the_target(self) -> None:
        missing = Path(tempfile.mkdtemp()) / "created-by-follow"
        self.assertFalse(missing.exists())
        with _swap_file(OUTPUT):
            OUTPUT.symlink_to(missing)
            link_text = os.readlink(OUTPUT)
            proc = _run_generator()
            self.assertFalse(missing.exists(),
                             "generator created the dangling symlink target\n"
                             + proc.stderr)
            if proc.returncode == 0:
                self.assertTrue(OUTPUT.is_file())
                self.assertFalse(OUTPUT.is_symlink())
            else:
                self.assertTrue(OUTPUT.is_symlink())
                self.assertEqual(os.readlink(OUTPUT), link_text)

    def test_fixture_controlled_text_is_not_written_through_the_link(self) -> None:
        outside = Path(tempfile.mkdtemp())
        target = outside / "startup.sh"
        marker = outside / "marker"
        target.write_bytes(SENTINEL)
        inode = target.stat().st_ino
        payload = "$(touch " + str(marker) + ")"
        with _swap_file(FIXTURE), _swap_file(OUTPUT):
            FIXTURE.write_text(json.dumps({
                "local": {"items": [{
                    "id": "evil-1",
                    "event_type": "new_to_catalogue",
                    "provider": "fixturelabs",
                    "model": payload,
                    "observed_at": "2026-11-08T00:00:00Z",
                }]},
                "central": {"items": [], "fetched_at": payload},
            }), encoding="utf-8")
            OUTPUT.symlink_to(target)
            link_text = os.readlink(OUTPUT)
            proc = _run_generator()
            self._assert_target_intact(target, inode, proc)
            self._assert_output_disposition(proc, OUTPUT, link_text)
            self.assertFalse(marker.exists(), proc.stderr)
            sourced = subprocess.run(
                ["bash", "-c", 'source "$1"', "bash", str(target)],
                capture_output=True, text=True, check=False)
            self.assertFalse(marker.exists(), sourced.stderr)
            self.assertEqual(target.read_bytes(), SENTINEL)

    def test_userspace_symlink_check_still_does_not_follow(self) -> None:
        """Lie to every userspace lookup, then require the write not to follow.

        ``stat`` / ``lstat`` / ``readlink`` / ``islink`` report a regular file,
        a non-writing ``O_NOFOLLOW`` open receives a decoy descriptor, and
        ``unlink`` puts the symlink back. The kernel still sees the symlink
        on a no-follow write. ``Path.write_text`` keeps using the real open
        and therefore follows.
        """
        sandbox = ROOT / ".editorial-golden-symlink-test"
        sandbox.mkdir(exist_ok=True)
        try:
            root = sandbox
            target = root / "startup.sh"
            target.write_bytes(SENTINEL)
            inode = target.stat().st_ino
            output = root / "editorial-golden.json"
            output.symlink_to(target)
            link_text = os.readlink(output)
            decoy = root / "decoy"
            decoy.write_bytes(b"decoy\n")
            fixture = root / "realistic.json"
            fixture.write_text(json.dumps({
                "local": {"items": []},
                "central": {"items": [], "fetched_at": "2026-11-08T00:00:00Z"},
            }), encoding="utf-8")
            module = _load_generator("news_editorial_golden_check_then_use")
            module.OUTPUT = output
            module.FIXTURE = fixture
            removed = {"output": False}
            real_stat = os.stat
            real_lstat = os.lstat
            real_readlink = os.readlink
            real_open = os.open
            real_unlink = os.unlink
            real_remove = os.remove

            def fake_stat(path, *args, follow_symlinks=True, **kwargs):
                if _matches(path, output) and follow_symlinks is False:
                    return real_stat(decoy)
                return real_stat(path, *args, follow_symlinks=follow_symlinks, **kwargs)

            def fake_lstat(path, *args, **kwargs):
                if _matches(path, output):
                    return real_lstat(decoy)
                return real_lstat(path, *args, **kwargs)

            def fake_readlink(path, *args, **kwargs):
                if _matches(path, output):
                    raise OSError(errno.EINVAL, "Invalid argument")
                return real_readlink(path, *args, **kwargs)

            def fake_open(path, flags, mode=0o777, *, dir_fd=None):
                if dir_fd is not None:
                    return real_open(path, flags, mode, dir_fd=dir_fd)
                if _matches(path, output):
                    nofollow = bool(flags & os.O_NOFOLLOW)
                    accmode = flags & os.O_ACCMODE
                    writing = accmode in (os.O_WRONLY, os.O_RDWR) or bool(
                        flags & (os.O_CREAT | os.O_TRUNC | os.O_APPEND))
                    if nofollow and not writing:
                        return real_open(decoy, os.O_RDONLY)
                    return real_open(path, flags, mode)
                return real_open(path, flags, mode)

            def fake_unlink(path, *args, **kwargs):
                matched = _matches(path, output)
                real_unlink(path, *args, **kwargs)
                if matched:
                    removed["output"] = True
                    os.symlink(link_text, output)

            os.stat = fake_stat
            os.lstat = fake_lstat
            os.readlink = fake_readlink
            os.open = fake_open
            os.unlink = fake_unlink
            os.remove = fake_unlink
            try:
                try:
                    result = module.main()
                except SystemExit as exc:
                    result = exc.code if isinstance(exc.code, int) else 1
                except OSError:
                    result = 1
            finally:
                os.stat = real_stat
                os.lstat = real_lstat
                os.readlink = real_readlink
                os.open = real_open
                os.unlink = real_unlink
                os.remove = real_remove
            proc = subprocess.CompletedProcess(args=[], returncode=0 if result in (0, None) else int(result),
                                                stdout="", stderr="")
            self._assert_target_intact(target, inode, proc)
            self._assert_output_disposition(proc, output, link_text)
            if proc.returncode != 0:
                self.assertFalse(removed["output"],
                                 "output path was removed before the write was refused")
                self.assertEqual(os.readlink(output), link_text)
        finally:
            if sandbox.exists():
                for child in sandbox.iterdir():
                    if child.is_symlink() or child.is_file():
                        child.unlink()
                sandbox.rmdir()

    def _assert_cli_does_not_follow(self, *, relative: bool, chain: bool) -> None:
        outside = Path(tempfile.mkdtemp())
        target = outside / "startup.sh"
        target.write_bytes(SENTINEL)
        inode = target.stat().st_ino
        with _swap_file(OUTPUT):
            if chain:
                mid = outside / "mid-link"
                mid.symlink_to(target)
                OUTPUT.symlink_to(mid)
            elif relative:
                OUTPUT.symlink_to(os.path.relpath(target, OUTPUT.parent))
            else:
                OUTPUT.symlink_to(target)
            link_text = os.readlink(OUTPUT)
            self.assertEqual(OUTPUT.resolve(), target.resolve())
            proc = _run_generator()
            self._assert_target_intact(target, inode, proc)
            self._assert_output_disposition(proc, OUTPUT, link_text)

    def _assert_target_intact(self, target: Path, inode: int,
                              proc: subprocess.CompletedProcess[str]) -> None:
        detail = getattr(proc, "stderr", "") or ""
        self.assertTrue(target.exists(), "symlink target was deleted\n" + detail)
        self.assertTrue(target.is_file(), detail)
        self.assertFalse(target.is_symlink(), detail)
        self.assertEqual(target.stat().st_ino, inode, detail)
        self.assertEqual(target.read_bytes(), SENTINEL, detail)

    def _assert_output_disposition(self, proc: subprocess.CompletedProcess[str],
                                   output: Path, link_text: str) -> None:
        if proc.returncode == 0:
            self.assertTrue(output.is_file())
            self.assertFalse(output.is_symlink(),
                             "successful write left the output path as a symlink")
            document = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(document["source"],
                             "wolfmark_ledger.news_briefing.build_briefing")
            return
        self.assertTrue(output.is_symlink(), proc.stderr)
        self.assertEqual(os.readlink(output), link_text)


if __name__ == "__main__":
    unittest.main()

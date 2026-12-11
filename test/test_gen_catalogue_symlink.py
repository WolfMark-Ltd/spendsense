"""The catalogue generator must not follow a symlinked snapshot path.

``scripts/gen-catalogue.py`` writes ``catalogue/rates.json`` (or ``--output``)
with ``Path.write_text``. That open follows a symbolic link, so a checkout that
replaces the snapshot with a link truncates the link's target and replaces it
with the generated catalogue. A pull request can carry that link: Git stores
mode ``120000`` and a normal checkout materializes it.

The refusal has to be on the path that is actually written. A stat that reports
a regular file, followed by a later following open of the same name, still
truncates the target. These tests swap the destination for a symlink at the
open or replace, after any earlier stat has already run.

A regular file is still written. Sibling generators that follow links on other
repo paths (``scripts/gen-rates.py``, ``scripts/provider-coverage.py``,
``scripts/register-sources.py``, ``scripts/news-editorial-golden.py``) are not
covered here.
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "gen-catalogue.py"
SENTINEL = b"catalogue-symlink-sentinel\n"


def _symlink_supported() -> bool:
    """True only when this interpreter can create a symlink.

    Windows without Developer Mode or the symlink privilege raises ``OSError``.
    The probe uses a disposable directory so the symlink tests skip instead of
    failing the module.
    """
    try:
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "target"
            target.write_bytes(b"x")
            link = Path(folder) / "link"
            link.symlink_to(target)
            return link.is_symlink()
    except (OSError, NotImplementedError):
        return False


SYMLINK_SUPPORTED = _symlink_supported()
SYMLINK_REQUIRED = unittest.skipUnless(
    SYMLINK_SUPPORTED, "symlink creation is unavailable")


def _load_generator():
    spec = importlib.util.spec_from_file_location("gen_catalogue_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


GENERATOR = _load_generator()


def _write_cache(directory: Path) -> Path:
    """A models.dev document that reaches the snapshot write with one row."""
    cache = directory / "models_dev_cache.json"
    cache.write_text(json.dumps({
        "data": {
            "openai": {
                "models": {
                    "gpt-test": {"cost": {"input": 1.5, "output": 2.5}},
                },
            },
        },
    }), encoding="utf-8")
    return cache


def _run_script(cache: Path, output: Path | None = None) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, str(SCRIPT), "--input", str(cache)]
    if output is not None:
        command.extend(["--output", str(output)])
    return subprocess.run(command, capture_output=True, text=True, check=False)


def _file_id(path: Path) -> tuple:
    info = os.lstat(path)
    return (info.st_dev, info.st_ino, info.st_size, path.read_bytes())


def _names(directory: Path) -> list[str]:
    return sorted(entry.name for entry in directory.iterdir())


class _Race:
    """Swap ``output`` for a symlink at the moment it is opened or replaced.

    The swap runs inside the destination open, after a check of the same path
    has already returned. ``O_NOFOLLOW`` and ``os.replace`` then see the link
    and do not truncate ``victim``. A following write does.
    """

    def __init__(self, output: Path, victim: Path):
        self.output = output
        self.victim = victim
        self.swapped = False
        self._saved: list[tuple] = []

    def _same(self, path, dir_fd=None) -> bool:
        try:
            text = os.fspath(path)
        except TypeError:
            return False
        if dir_fd is None:
            return os.path.normcase(os.path.abspath(text)) == os.path.normcase(
                os.path.abspath(self.output))
        try:
            parent = os.stat(dir_fd)
            want = os.stat(self.output.parent)
        except OSError:
            return False
        return ((parent.st_dev, parent.st_ino) == (want.st_dev, want.st_ino)
                and os.path.basename(text) == self.output.name)

    def _swap(self) -> None:
        if self.output.is_symlink():
            self.swapped = True
            return
        if self.output.exists():
            self.output.unlink()
        self.output.symlink_to(self.victim)
        self.swapped = True

    def __enter__(self):
        race = self

        real_write_text = Path.write_text
        real_open = os.open
        real_replace = os.replace
        real_rename = os.rename
        real_io_open = io.open
        real_builtin_open = sys.modules["builtins"].open

        def hooked_write_text(path_self, data, *args, **kwargs):
            if race._same(path_self):
                race._swap()
            return real_write_text(path_self, data, *args, **kwargs)

        def hooked_open(file, mode="r", *args, **kwargs):
            text_mode = mode if isinstance(mode, str) else "r"
            if any(flag in text_mode for flag in ("w", "a", "x", "+")) and race._same(file):
                race._swap()
            return real_io_open(file, mode, *args, **kwargs)

        def hooked_os_open(path, flags, mode=0o777, *, dir_fd=None):
            if race._same(path, dir_fd=dir_fd):
                race._swap()
            return real_open(path, flags, mode, dir_fd=dir_fd)

        def hooked_replace(src, dst, *args, **kwargs):
            if race._same(dst):
                race._swap()
            return real_replace(src, dst, *args, **kwargs)

        def hooked_rename(src, dst, *args, **kwargs):
            if race._same(dst):
                race._swap()
            return real_rename(src, dst, *args, **kwargs)

        Path.write_text = hooked_write_text
        os.open = hooked_os_open
        os.replace = hooked_replace
        os.rename = hooked_rename
        io.open = hooked_open
        sys.modules["builtins"].open = hooked_open
        self._saved = [
            (Path, "write_text", real_write_text),
            (os, "open", real_open),
            (os, "replace", real_replace),
            (os, "rename", real_rename),
            (io, "open", real_io_open),
            (sys.modules["builtins"], "open", real_builtin_open),
        ]
        return self

    def __exit__(self, *exc):
        for owner, name, value in self._saved:
            setattr(owner, name, value)
        return False


class CatalogueGeneratorSymlinkTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cache = _write_cache(self.root)
        self.outside = self.root / "outside"
        self.outside.mkdir()
        self.victim = self.outside / "startup-file"
        self.victim.write_bytes(SENTINEL)
        self.output_dir = self.root / "out"
        self.output_dir.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _assert_target_untouched(self, before: tuple) -> None:
        self.assertEqual(_file_id(self.victim), before,
                         "the symlink target was truncated or replaced")

    def _assert_refused(self, result: subprocess.CompletedProcess[str], link: Path,
                        before_names: list[str], readlink: str) -> None:
        self.assertNotEqual(
            result.returncode, 0,
            f"symlink output was written:\n{result.stdout}\n{result.stderr}")
        self.assertTrue(link.is_symlink(), "the destination symlink was replaced")
        self.assertEqual(os.readlink(link), readlink)
        self.assertEqual(_names(link.parent), before_names,
                         "the generator created or deleted a file before refusing")

    @SYMLINK_REQUIRED
    def test_default_output_symlink_is_refused_without_touching_the_target(self):
        """A checkout that symlinks the default snapshot must not truncate the target.

        The generator's default output is ``catalogue/rates.json`` beside the
        script. This plants a link there, runs the real script with no
        ``--output``, and restores the snapshot afterwards.
        """
        destination = GENERATOR.DEFAULT_OUT
        self.assertEqual(destination, ROOT / "catalogue" / "rates.json")
        original = destination.read_bytes()
        original_mode = stat.S_IMODE(os.lstat(destination).st_mode)
        before = _file_id(self.victim)
        before_names = _names(destination.parent)
        destination.unlink()
        destination.symlink_to(self.victim)
        readlink = os.readlink(destination)
        try:
            result = _run_script(self.cache)
            self._assert_target_untouched(before)
            self._assert_refused(result, destination, before_names, readlink)
        finally:
            if destination.is_symlink() or destination.exists():
                destination.unlink()
            destination.write_bytes(original)
            os.chmod(destination, original_mode)

    @SYMLINK_REQUIRED
    def test_absolute_output_symlink_is_refused_without_touching_the_target(self):
        link = self.output_dir / "rates.json"
        link.symlink_to(self.victim)
        before = _file_id(self.victim)
        before_names = _names(self.output_dir)
        readlink = os.readlink(link)
        result = _run_script(self.cache, link)
        self._assert_target_untouched(before)
        self._assert_refused(result, link, before_names, readlink)

    @SYMLINK_REQUIRED
    def test_relative_output_symlink_is_refused_without_touching_the_target(self):
        link = self.output_dir / "rates.json"
        link.symlink_to(os.path.relpath(self.victim, self.output_dir))
        before = _file_id(self.victim)
        before_names = _names(self.output_dir)
        readlink = os.readlink(link)
        result = _run_script(self.cache, link)
        self._assert_target_untouched(before)
        self._assert_refused(result, link, before_names, readlink)

    @SYMLINK_REQUIRED
    def test_dangling_output_symlink_does_not_create_the_target(self):
        missing = self.outside / "not-created-yet"
        link = self.output_dir / "rates.json"
        link.symlink_to(missing)
        before_names = _names(self.output_dir)
        outside_names = _names(self.outside)
        readlink = os.readlink(link)
        result = _run_script(self.cache, link)
        self.assertFalse(missing.exists(), "the generator created the symlink target")
        self.assertEqual(_names(self.outside), outside_names)
        self._assert_refused(result, link, before_names, readlink)

    @SYMLINK_REQUIRED
    def test_git_checkout_symlink_is_refused_without_touching_the_target(self):
        """Cloning a tree that records the snapshot as a symlink must not follow it."""
        repo = self.root / "repo"
        subprocess.check_call(["git", "init", "-q", str(repo)])
        catalogue = repo / "catalogue"
        catalogue.mkdir()
        planted = catalogue / "rates.json"
        planted.symlink_to(self.victim)
        subprocess.check_call(["git", "-C", str(repo), "add", "-A"])
        subprocess.check_call([
            "git", "-C", str(repo),
            "-c", "user.email=catalogue-tests@example.com",
            "-c", "user.name=catalogue-tests",
            "commit", "-q", "-m", "snapshot symlink",
        ])
        index = subprocess.check_output(
            ["git", "-C", str(repo), "ls-files", "-s", "catalogue/rates.json"],
            text=True)
        self.assertTrue(index.startswith("120000 "), index)
        clone = self.root / "clone"
        subprocess.check_call(["git", "clone", "-q", str(repo), str(clone)])
        link = clone / "catalogue" / "rates.json"
        if not link.is_symlink():
            self.skipTest("git checkout did not materialize a symlink")
        before = _file_id(self.victim)
        before_names = _names(link.parent)
        readlink = os.readlink(link)
        result = _run_script(self.cache, link)
        self._assert_target_untouched(before)
        self._assert_refused(result, link, before_names, readlink)

    @SYMLINK_REQUIRED
    def test_symlink_appearing_at_the_write_is_not_followed(self):
        """A stat that still sees a regular file must not be followed by a following open.

        The destination is a regular file when ``main`` starts. The test turns
        it into a symlink inside the open or replace of that path, which is
        after a check of the same name. The target's bytes and inode must stay
        as they were.
        """
        link = self.output_dir / "rates.json"
        link.write_bytes(b"regular-placeholder\n")
        before = _file_id(self.victim)
        argv = ["gen-catalogue.py", "--input", str(self.cache), "--output", str(link)]
        with _Race(link, self.victim) as race:
            previous = sys.argv
            sys.argv = argv
            try:
                try:
                    GENERATOR.main()
                except (SystemExit, OSError):
                    pass
            finally:
                sys.argv = previous
        self.assertTrue(race.swapped, "the destination write was not reached")
        self._assert_target_untouched(before)

    def test_regular_file_output_is_still_written(self):
        destination = self.output_dir / "rates.json"
        result = _run_script(self.cache, destination)
        self.assertEqual(result.returncode, 0, f"{result.stdout}\n{result.stderr}")
        self.assertTrue(destination.is_file())
        self.assertFalse(destination.is_symlink())
        document = json.loads(destination.read_text(encoding="utf-8"))
        self.assertEqual(document["providers"]["openai"]["gpt-test"]["input"], 1.5)
        self.assertEqual(document["providers"]["openai"]["gpt-test"]["output"], 2.5)


if __name__ == "__main__":
    unittest.main()

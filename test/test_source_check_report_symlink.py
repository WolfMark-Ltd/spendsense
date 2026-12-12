"""Symlink safety for the pricing source-check report and candidate writes.

A checkout can replace ``source-check/report.json`` (the path the daily
workflow and ``python3 scripts/source-check.py --out source-check/report.json``
write) or a candidate baseline file with a symbolic link. The same write is
reached when a parent directory of that path is a link. Either way the write
must fail closed: the link target is not created, truncated, or replaced, the
link itself is left in place, and no temporary file is left behind.

The race cases swap the destination for a symlink inside the ``open`` audit
hook, which runs after any earlier stat of the same path and before the
kernel opens it. A check that looks the path up again and then opens it
without ``O_NOFOLLOW`` still follows the link.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from symlink_targets import link_target

from wolfmark_ledger import source_check as C

ROOT = Path(__file__).resolve().parent.parent
CATALOGUE = ROOT / "catalogue"
FIX = ROOT / "test" / "fixtures" / "catalogue"
SENTINEL = b"sentinel-not-a-credential\n"
PRIOR_JSON = b'{"changes": [], "sentinel": "not-a-credential"}\n'
SCRIPT = ROOT / "scripts" / "source-check.py"

_RACE = {"armed": False, "links": {}, "swapped": False}


def _symlink_supported() -> bool:
    try:
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "target"
            target.write_text("x", encoding="utf-8")
            link = Path(folder) / "link"
            link.symlink_to(target)
            return link.is_symlink()
    except (OSError, NotImplementedError):
        return False


SYMLINK_SUPPORTED = _symlink_supported()
SYMLINK_REQUIRED = unittest.skipUnless(
    SYMLINK_SUPPORTED, "symlink creation is unavailable")


def _audit_open(event, args):
    """Replace an armed path with a symlink before a following open."""
    if event != "open" or not _RACE["armed"]:
        return
    try:
        path, _mode, flags = args
        text = os.fspath(path)
        if not isinstance(flags, int):
            return
    except (TypeError, ValueError):
        return
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if nofollow and flags & nofollow:
        return
    if os.path.isabs(text):
        keys = [os.path.abspath(text)]
    else:
        base = os.path.basename(text)
        keys = [key for key in _RACE["links"] if os.path.basename(key) == base]
    for key in keys:
        target = _RACE["links"].get(key)
        if target is None or os.path.islink(key) or not os.path.lexists(key):
            continue
        os.unlink(key)
        os.symlink(target, key)
        _RACE["swapped"] = True


sys.addaudithook(_audit_open)


class _SwapOnFollowingOpen:
    """Arm ``path`` so a following open becomes a symlink to ``target``."""

    def __init__(self, path: Path, target: Path):
        self.path = os.path.abspath(path)
        self.target = str(target)

    def __enter__(self):
        _RACE["links"][self.path] = self.target
        _RACE["armed"] = True
        _RACE["swapped"] = False
        return self

    def __exit__(self, exc_type, exc, tb):
        _RACE["armed"] = False
        _RACE["links"].pop(self.path, None)
        return False


def _combined_offline(target: Path) -> Path:
    sources = target / "sources"
    sources.mkdir(parents=True, exist_ok=True)
    for name in ("baseline", "ollama", "huggingface", "kilocode"):
        for path in (FIX / name / "sources").iterdir():
            shutil.copy(path, sources / path.name)
    return target


def _snapshot(directory: Path) -> dict:
    """File bytes and link texts under ``directory``, without following links."""
    found = {}
    for path in sorted(directory.rglob("*")):
        rel = str(path.relative_to(directory))
        if path.is_symlink():
            found[rel] = ("symlink", link_target(os.readlink(path)))
        elif path.is_file():
            found[rel] = ("file", path.read_bytes())
    return found


class _ReportWriterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.secret = self.dir / "secret-outside"
        self.secret.write_bytes(SENTINEL)

    def tearDown(self):
        _RACE["armed"] = False
        _RACE["links"].clear()
        self.tmp.cleanup()

    def assert_secret_untouched(self):
        self.assertTrue(self.secret.is_file())
        self.assertFalse(self.secret.is_symlink())
        self.assertEqual(self.secret.read_bytes(), SENTINEL)

    def assert_same_entries(self, directory: Path, before: dict):
        self.assertEqual(_snapshot(directory), before)

    def invoke(self, func) -> bool:
        """Return True when ``func`` completes instead of refusing."""
        try:
            func()
        except (OSError, ValueError):
            return False
        return True


@SYMLINK_REQUIRED
class WriteReportSymlinkTests(_ReportWriterTests):
    def test_existing_parent_below_link_is_refused(self):
        outside = self.dir / "outside"
        (outside / "nested").mkdir(parents=True)
        link = self.dir / "alias"
        link.symlink_to(outside, target_is_directory=True)
        parent = link / "nested"
        with self.assertRaises(OSError):
            C.write_report({}, parent / "report.json")
        with self.assertRaises(OSError):
            C.write_candidates({"candidates": {"example": {}}}, parent)
        self.assertEqual(list((outside / "nested").iterdir()), [])

    def test_regular_report_write_creates_a_regular_file(self):
        out = self.dir / "source-check" / "report.json"
        written = C.write_report({"sentinel": "regular"}, out)
        self.assertFalse(written.is_symlink())
        self.assertTrue(written.is_file())
        self.assertEqual(json.loads(written.read_text(encoding="utf-8"))["sentinel"],
                         "regular")
        self.assert_secret_untouched()

    def test_write_report_refuses_a_symlinked_output(self):
        parent = self.dir / "source-check"
        parent.mkdir()
        out = parent / "report.json"
        out.symlink_to(self.secret)
        before = _snapshot(parent)
        succeeded = self.invoke(lambda: C.write_report({"sentinel": "report"}, out))
        self.assert_secret_untouched()
        self.assertFalse(succeeded)
        self.assertTrue(out.is_symlink())
        self.assertEqual(link_target(os.readlink(out)),
                         link_target(str(self.secret)))
        self.assert_same_entries(parent, before)

    def test_write_report_refuses_a_dangling_symlink(self):
        parent = self.dir / "source-check"
        parent.mkdir()
        missing = self.dir / "missing-target"
        out = parent / "report.json"
        out.symlink_to(missing)
        before = _snapshot(parent)
        succeeded = self.invoke(lambda: C.write_report({"sentinel": "report"}, out))
        self.assertFalse(missing.exists(), "dangling symlink was followed and created")
        self.assertFalse(succeeded)
        self.assertTrue(out.is_symlink())
        self.assertEqual(link_target(os.readlink(out)),
                         link_target(str(missing)))
        self.assert_same_entries(parent, before)

    def test_write_report_refuses_a_symlinked_parent_directory(self):
        outside = self.dir / "outside"
        outside.mkdir()
        secret = outside / "report.json"
        secret.write_bytes(SENTINEL)
        parent = self.dir / "source-check"
        parent.symlink_to(outside, target_is_directory=True)
        out = parent / "report.json"
        before = _snapshot(outside)
        self.assertFalse(out.is_symlink())
        succeeded = self.invoke(lambda: C.write_report({"sentinel": "report"}, out))
        self.assertEqual(secret.read_bytes(), SENTINEL)
        self.assertFalse(succeeded)
        self.assertTrue(parent.is_symlink())
        self.assert_same_entries(outside, before)

    def test_write_report_does_not_follow_a_symlink_swapped_in_at_open(self):
        out = self.dir / "source-check" / "report.json"
        out.parent.mkdir()
        out.write_text("regular", encoding="utf-8")
        with _SwapOnFollowingOpen(out, self.secret):
            try:
                C.write_report({"sentinel": "report"}, out)
            except (OSError, ValueError):
                pass
        self.assertEqual(
            self.secret.read_bytes(), SENTINEL,
            "write followed a symlink swapped in at open time")


class CandidateNameTests(unittest.TestCase):
    def test_candidate_ids_are_plain_filenames_before_any_write(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            report = {"candidates": {"normal": {}, "../escape": {}}}
            with self.assertRaises(ValueError):
                C.write_candidates(report, root / "candidates")
            self.assertEqual(list(root.iterdir()), [])


@SYMLINK_REQUIRED
class WriteCandidatesSymlinkTests(_ReportWriterTests):
    def report(self):
        return {"candidates": {"planted": {"source_id": "planted", "status": "candidate"}}}

    def test_regular_candidate_write_creates_a_regular_file(self):
        directory = self.dir / "candidates"
        written = C.write_candidates(self.report(), directory)
        self.assertEqual(len(written), 1)
        self.assertFalse(written[0].is_symlink())
        self.assertEqual(json.loads(written[0].read_text(encoding="utf-8"))["source_id"],
                         "planted")
        self.assert_secret_untouched()

    def test_write_candidates_refuses_a_symlinked_file(self):
        directory = self.dir / "candidates"
        directory.mkdir()
        out = directory / "planted.json"
        out.symlink_to(self.secret)
        before = _snapshot(directory)
        succeeded = self.invoke(lambda: C.write_candidates(self.report(), directory))
        self.assert_secret_untouched()
        self.assertFalse(succeeded)
        self.assertTrue(out.is_symlink())
        self.assertEqual(link_target(os.readlink(out)),
                         link_target(str(self.secret)))
        self.assert_same_entries(directory, before)

    def test_write_candidates_refuses_a_dangling_symlink(self):
        directory = self.dir / "candidates"
        directory.mkdir()
        missing = self.dir / "missing-candidate"
        out = directory / "planted.json"
        out.symlink_to(missing)
        before = _snapshot(directory)
        succeeded = self.invoke(lambda: C.write_candidates(self.report(), directory))
        self.assertFalse(missing.exists(), "dangling candidate symlink was followed and created")
        self.assertFalse(succeeded)
        self.assertTrue(out.is_symlink())
        self.assert_same_entries(directory, before)

    def test_write_candidates_refuses_a_symlinked_directory(self):
        outside = self.dir / "outside"
        outside.mkdir()
        secret = outside / "planted.json"
        secret.write_bytes(SENTINEL)
        directory = self.dir / "candidates"
        directory.symlink_to(outside, target_is_directory=True)
        before = _snapshot(outside)
        succeeded = self.invoke(lambda: C.write_candidates(self.report(), directory))
        self.assertEqual(secret.read_bytes(), SENTINEL)
        self.assertFalse(succeeded)
        self.assertTrue(directory.is_symlink())
        self.assert_same_entries(outside, before)

    def test_write_candidates_does_not_follow_a_symlink_swapped_in_at_open(self):
        directory = self.dir / "candidates"
        directory.mkdir()
        out = directory / "planted.json"
        out.write_text("regular", encoding="utf-8")
        with _SwapOnFollowingOpen(out, self.secret):
            try:
                C.write_candidates(self.report(), directory)
            except (OSError, ValueError):
                pass
        self.assertEqual(
            self.secret.read_bytes(), SENTINEL,
            "candidate write followed a symlink swapped in at open time")


@SYMLINK_REQUIRED
class SourceCheckCommandSymlinkTests(_ReportWriterTests):
    def setUp(self):
        super().setUp()
        self.catalogue = self.dir / "catalogue"
        shutil.copytree(CATALOGUE, self.catalogue,
                        ignore=shutil.ignore_patterns("revisions", "history", "__pycache__"))
        self.offline = _combined_offline(self.dir / "offline")

    def _main(self, out: Path, *, sources=None, candidates=None, prior=None, cwd=None):
        args = ["--catalogue-dir", str(self.catalogue),
                "--fixtures", str(self.offline),
                "--out", str(out)]
        if sources is not None:
            args.extend(["--sources", sources])
        if candidates is not None:
            args.extend(["--candidates-dir", str(candidates)])
        if prior is not None:
            args.extend(["--prior", str(prior)])
        try:
            return C.main(args)
        except (OSError, ValueError):
            return 2

    def test_main_refuses_a_symlinked_report_path(self):
        parent = self.dir / "source-check"
        parent.mkdir()
        out = parent / "report.json"
        out.symlink_to(self.secret)
        before = _snapshot(parent)
        code = self._main(out, sources="ollama-pricing")
        self.assert_secret_untouched()
        self.assertNotEqual(code, 0)
        self.assertTrue(out.is_symlink())
        self.assertEqual(link_target(os.readlink(out)),
                         link_target(str(self.secret)))
        self.assert_same_entries(parent, before)

    def test_main_refuses_a_symlinked_output_parent(self):
        outside = self.dir / "outside"
        outside.mkdir()
        secret = outside / "report.json"
        secret.write_bytes(SENTINEL)
        parent = self.dir / "source-check"
        parent.symlink_to(outside, target_is_directory=True)
        before = _snapshot(outside)
        code = self._main(parent / "report.json", sources="ollama-pricing")
        self.assertEqual(secret.read_bytes(), SENTINEL)
        self.assertNotEqual(code, 0)
        self.assertTrue(parent.is_symlink())
        self.assert_same_entries(outside, before)

    def test_main_refuses_a_symlinked_candidate_file(self):
        (self.catalogue / "baselines" / "ollama-pricing.json").unlink()
        preview = C.check(self.catalogue, offline_dir=self.offline,
                          source_ids=["ollama-pricing"])
        self.assertIn("ollama-pricing", preview["candidates"])
        parent = self.dir / "source-check"
        parent.mkdir()
        out = parent / "report.json"
        candidates = parent / "candidates"
        candidates.mkdir()
        planted = candidates / "ollama-pricing.json"
        planted.symlink_to(self.secret)
        before = _snapshot(candidates)
        code = self._main(out, sources="ollama-pricing")
        self.assert_secret_untouched()
        self.assertNotEqual(code, 0)
        self.assertTrue(planted.is_symlink())
        self.assertEqual(link_target(os.readlink(planted)),
                         link_target(str(self.secret)))
        self.assert_same_entries(candidates, before)
        if out.exists():
            self.assertFalse(out.is_symlink())
            self.assertTrue(out.is_file())

    def test_main_does_not_follow_a_symlink_swapped_in_at_open(self):
        parent = self.dir / "source-check"
        parent.mkdir()
        out = parent / "report.json"
        out.write_text("regular", encoding="utf-8")
        with _SwapOnFollowingOpen(out, self.secret):
            self._main(out, sources="ollama-pricing")
        self.assertEqual(
            self.secret.read_bytes(), SENTINEL,
            "source-check --out followed a symlink swapped in at open time")

    def test_checked_out_report_symlink_is_not_followed(self):
        """A git checkout of a linked report.json must not overwrite the target.

        This is the maintainer command: ``python3 scripts/source-check.py --out
        source-check/report.json`` from a tree that contains only that link.
        """
        outside = self.secret
        origin = self.dir / "origin"
        link_parent = origin / "source-check"
        link_parent.mkdir(parents=True)
        link = link_parent / "report.json"
        link.symlink_to(Path("..") / ".." / "secret-outside")
        env = os.environ.copy()
        env.update({
            "GIT_AUTHOR_NAME": "Symlink Test",
            "GIT_AUTHOR_EMAIL": "symlink-test@example.com",
            "GIT_COMMITTER_NAME": "Symlink Test",
            "GIT_COMMITTER_EMAIL": "symlink-test@example.com",
        })

        def git(*args, cwd):
            subprocess.run(["git", *args], cwd=cwd, env=env, check=True,
                           capture_output=True, text=True)

        git("init", "-b", "main", cwd=origin)
        git("add", "source-check/report.json", cwd=origin)
        listed = subprocess.run(
            ["git", "ls-files", "-s", "source-check/report.json"],
            cwd=origin, env=env, check=True, capture_output=True, text=True)
        self.assertTrue(listed.stdout.startswith("120000 "), listed.stdout)
        git("commit", "-m", "plant report symlink", cwd=origin)
        clone = self.dir / "clone"
        git("clone", str(origin), str(clone), cwd=self.dir)
        checked = clone / "source-check" / "report.json"
        self.assertTrue(checked.is_symlink())
        self.assertEqual(link_target(os.readlink(checked)),
                         link_target(os.readlink(link)))
        self.assertEqual(checked.resolve(), outside.resolve())
        completed = subprocess.run(
            [sys.executable, str(SCRIPT),
             "--catalogue-dir", str(self.catalogue),
             "--fixtures", str(self.offline),
             "--sources", "ollama-pricing",
             "--out", "source-check/report.json"],
            cwd=clone, env=env, capture_output=True, text=True)
        self.assertEqual(outside.read_bytes(), SENTINEL)
        self.assertNotEqual(completed.returncode, 0, completed.stderr)
        self.assertTrue(checked.is_symlink())
        self.assertEqual(link_target(os.readlink(checked)),
                         link_target("../../secret-outside"))
        self.assertEqual(_snapshot(clone / "source-check"), {
            "report.json": ("symlink", link_target("../../secret-outside")),
        })

    @unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "POSIX workflow")
    def test_workflow_command_does_not_follow_a_json_report_symlink(self):
        """The daily workflow passes ``--prior`` when ``-f`` sees the link.

        ``-f`` follows, so a JSON target is loaded and then written back
        through the same path. The target must stay byte-for-byte.
        """
        parent = self.dir / "workspace" / "source-check"
        parent.mkdir(parents=True)
        self.secret.write_bytes(PRIOR_JSON)
        out = parent / "report.json"
        out.symlink_to(self.secret)
        script = (
            'PRIOR=""\n'
            '[ -f source-check/report.json ] && PRIOR="--prior source-check/report.json"\n'
            'python3 "$SCRIPT" --catalogue-dir "$CATALOGUE" --fixtures "$FIXTURES" '
            '--sources ollama-pricing --out source-check/report.json $PRIOR\n'
        )
        env = os.environ.copy()
        env.update({
            "SCRIPT": str(SCRIPT),
            "CATALOGUE": str(self.catalogue),
            "FIXTURES": str(self.offline),
        })
        completed = subprocess.run(
            ["bash", "-c", script], cwd=parent.parent, env=env,
            capture_output=True, text=True)
        self.assertEqual(self.secret.read_bytes(), PRIOR_JSON)
        self.assertNotEqual(completed.returncode, 0, completed.stderr)
        self.assertTrue(out.is_symlink())
        self.assertEqual(link_target(os.readlink(out)),
                         link_target(str(self.secret)))
        self.assertEqual(_snapshot(parent), {
            "report.json": ("symlink", link_target(str(self.secret))),
        })


if __name__ == "__main__":
    unittest.main()

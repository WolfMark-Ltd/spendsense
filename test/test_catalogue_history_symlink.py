"""History archives must be regular files and reads must stop at a byte cap.

Rollback, activation and reconciliation follow a symlink planted at
``catalogue/history/plans-<version>.json`` and read the target with no size
limit. ``load_revision`` already refuses a non-regular revision record. These
tests run the real operations, including a swap of a regular archive for a
symlink on the open that would follow it, so a check that looks the path up
again still fails.

They fail while that read follows links or keeps going past the cap, and pass
once every history-archive read refuses anything that is not a regular file
and stops after ``SOURCE_MAX_BYTES`` bytes. That refusal is the exception the
operation raises: a ``ValueError`` whose text contains ``not a regular file``,
or, for an oversized regular file, ``exceed`` and the decimal cap. It must not
be swallowed and reported as a content mismatch. The planted symlink stays,
and the call does not publish a catalogue or revision. A rollback that refuses
the archive it was asked to restore also leaves no catalogue lock file.

``status`` and ``next_catalogue_version`` only list archive names. Activation
``dry_run`` returns before the archive comparison. Neither reads archive
bytes, so they are not part of this contract.
"""
from __future__ import annotations

import hashlib
import json
import os
import runpy
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
TEST_DIR = Path(__file__).resolve().parent
if str(TEST_DIR) not in sys.path:
    sys.path.insert(0, str(TEST_DIR))

from approval_fixtures import seed_approved_ancestry  # noqa: E402
from wolfmark_ledger import catalogue_revisions as R  # noqa: E402
from wolfmark_ledger import membership as M  # noqa: E402
from wolfmark_ledger.catalogue_sources import SOURCE_MAX_BYTES  # noqa: E402

REV_ID = "rev-activate-symlink"
CAP_SLACK = 65536


@contextmanager
def _track_reads():
    """Observe both Path.read_bytes and descriptor reads in this child only."""
    archive = os.environ["HISTORY_RACE_ARCHIVE"]
    target = os.environ["HISTORY_RACE_TARGET"]
    tracked = os.environ["HISTORY_READ_TRACK"]
    expected = os.stat(tracked) if tracked else None
    followed = total = 0
    real_open, real_read, read_bytes = os.open, os.read, Path.read_bytes

    def before(path, flags):
        nonlocal followed
        if archive and Path(path).name == Path(archive).name and not flags & getattr(os, "O_NOFOLLOW", 0):
            followed = 1
            if target and not os.path.islink(archive):
                os.unlink(archive)
                os.symlink(target, archive)

    def opening(path, flags, *args, **kwargs):
        before(path, flags)
        return real_open(path, flags, *args, **kwargs)

    def reading(fd, count):
        nonlocal total
        data = real_read(fd, count)
        if expected and os.path.samestat(expected, os.fstat(fd)):
            total += len(data)
        return data

    def reading_path(path):
        nonlocal total
        before(path, 0)
        data = read_bytes(path)
        if expected and os.path.samestat(expected, path.stat()):
            total += len(data)
        return data

    try:
        with (patch.object(os, "open", opening), patch.object(os, "read", reading),
              patch.object(os, "supports_dir_fd", os.supports_dir_fd | {opening}),
              patch.object(Path, "read_bytes", reading_path)):
            yield
    finally:
        Path(os.environ["HISTORY_FOLLOW_REPORT"]).write_text(str(followed), encoding="ascii")
        Path(os.environ["HISTORY_READ_REPORT"]).write_text(str(total), encoding="ascii")


def _catalogue(version: str, name: str) -> bytes:
    return json.dumps({
        "catalogue_version": version,
        "plans": [{
            "id": "p",
            "provider_family": "fam",
            "name": name,
            "price": {"amount": 1, "currency": "USD", "period": "month"},
        }],
    }).encode("utf-8")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _history_child(argv: list[str]) -> None:
    mode, catalogue = argv[2], Path(argv[3])
    info: dict[str, object] = {"exc_type": None, "exc": "", "returned": None}
    try:
        info["returned"] = _dispatch(mode, catalogue)
    except Exception as exc:
        info["exc_type"] = type(exc).__name__
        info["exc"] = str(exc)
    plans = catalogue / "plans.json"
    info["plans_sha256"] = _sha(plans.read_bytes())
    info["plans"] = json.loads(plans.read_text(encoding="utf-8"))
    history = {}
    hist = catalogue / "history"
    if hist.is_dir():
        for path in sorted(hist.iterdir()):
            if path.is_symlink():
                history[path.name] = ["symlink", os.readlink(path)]
            elif path.is_file():
                history[path.name] = ["file", path.stat().st_size]
            else:
                history[path.name] = ["other"]
    info["history"] = history
    revisions = catalogue / "revisions"
    info["revisions"] = sorted(path.name for path in revisions.glob("*.json")) if revisions.is_dir() else []
    Path(os.environ["HISTORY_CHILD_RESULT"]).write_text(json.dumps(info, default=str), encoding="utf-8")


def _dispatch(mode: str, catalogue: Path):
    if mode == "rollback":
        return R.rollback(catalogue, "v0", by="reviewer")
    if mode == "rollback-dry":
        return R.rollback(catalogue, "v0", by="reviewer", dry_run=True)
    if mode == "activate":
        return R.activate(catalogue, REV_ID, by="reviewer")
    if mode == "reconcile":
        digest = _sha((catalogue / "plans.json").read_bytes())
        return R.reconcile(
            catalogue, "rev-test-provenance",
            base_version="v0",
            source_ref="https://github.com/WolfMark-Ltd/spendsense/pull/30",
            source_commit="47b76ef7f2e7ef52f6019477f60426bf8b54d2df",
            merged_by="maintainer", merged_at="2026-11-06T12:17:06Z",
            expected_catalogue_sha256=digest,
            changes=[{
                "key": "name_changed:p",
                "plan_id": "p",
                "family": "fam",
                "action": "name_changed",
                "materiality": "cosmetic",
                "summary": "rename",
                "evidence": {"source_id": "src", "url": "https://example.com/plans"},
            }],
            note="provenance only")
    raise AssertionError(f"unknown child mode {mode}")


@unittest.skipUnless(os.name == "posix", "POSIX FIFO and no-follow probes")
class HistoryArchiveSymlinkTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.catalogue = self.root / "catalogue"
        self.history = self.catalogue / "history"
        self.history.mkdir(parents=True)
        (self.catalogue / "revisions").mkdir()
        self.plans = self.catalogue / "plans.json"
        self.plans.write_bytes(_catalogue("v1", "active"))
        self.before = _sha(self.plans.read_bytes())

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, mode: str, *, timeout: float, race_archive: str = "",
             race_target: str = "", read_track: str = "") -> dict:
        follow_report = self.root / f"{mode}-follow.txt"
        read_report = self.root / f"{mode}-read.txt"
        result_path = self.root / f"{mode}-result.json"
        env = os.environ.copy()
        env.update({
            "HISTORY_FOLLOW_REPORT": str(follow_report),
            "HISTORY_READ_REPORT": str(read_report),
            "HISTORY_RACE_ARCHIVE": race_archive,
            "HISTORY_RACE_TARGET": race_target,
            "HISTORY_READ_TRACK": read_track,
            "HISTORY_CHILD_RESULT": str(result_path),
        })
        try:
            proc = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), "--history-child", mode, str(self.catalogue)],
                env=env, cwd=str(ROOT), timeout=timeout, capture_output=True, text=True, check=False)
        except subprocess.TimeoutExpired as exc:
            return {"timed_out": True, "stdout": exc.stdout, "stderr": exc.stderr,
                    "followed": None, "read_total": None}
        outcome = {"timed_out": False, "returncode": proc.returncode,
                   "stdout": proc.stdout, "stderr": proc.stderr,
                   "followed": int(follow_report.read_text()) if follow_report.exists() else None,
                   "read_total": int(read_report.read_text()) if read_report.exists() else None}
        if result_path.exists():
            outcome.update(json.loads(result_path.read_text(encoding="utf-8")))
        return outcome

    def _plant(self, name: str, target: Path, *, relative: bool = False) -> Path:
        link = self.history / name
        if relative:
            link.symlink_to(os.path.relpath(target, start=link.parent))
        else:
            link.symlink_to(target)
        return link

    def _outside(self, version: str, name: str, filename: str = "outside.json") -> Path:
        path = self.root / filename
        path.write_bytes(_catalogue(version, name))
        return path

    def _approve(self) -> None:
        seed_approved_ancestry(self.catalogue)
        revision = {
            "revision_id": REV_ID,
            "created_at": "2026-01-02T00:00:00+00:00",
            "status": "staged",
            "note": "",
            "base_version": "v1",
            "proposed_version": "v2",
            "sources": [],
            "observations": [{"family": "fam", "usable": True, "source_id": "src", "plans": []}],
            "corrections": [],
            "diff": {"changes": [{
                "key": "name_changed:p",
                "family": "fam",
                "plan_id": "p",
                "action": "name_changed",
                "materiality": "cosmetic",
                "summary": "rename",
                "before": "active",
                "after": "renamed",
                "evidence": {"source_id": "src"},
            }], "counts": {"material": 0, "ambiguous": 0, "review": 0, "cosmetic": 1},
                     "blocking": []},
            "decisions": {},
            "approvals": [],
            "applied_version": None,
            "history": [],
        }
        record = self.catalogue / "revisions" / f"{REV_ID}.json"
        record.write_text(json.dumps(revision), encoding="utf-8")
        approved = R.approve(self.catalogue, REV_ID, {}, by="reviewer",
                             catalogue=M.load_plan_catalogue(self.plans))
        self.assertEqual(approved["status"], "approved", approved.get("validation"))
        self.record_bytes = record.read_bytes()
        self.before = _sha(self.plans.read_bytes())

    def _assert_not_followed(self, outcome: dict, link: Path, link_text: str) -> None:
        self.assertFalse(outcome["timed_out"], outcome.get("stderr"))
        self.assertEqual(outcome.get("returncode"), 0, outcome.get("stderr"))
        self.assertEqual(outcome.get("exc_type"), "ValueError", outcome.get("exc") or outcome)
        self.assertIn("not a regular file", outcome.get("exc") or "")
        self.assertEqual(outcome.get("plans_sha256"), self.before)
        self.assertEqual(outcome.get("followed"), 0, outcome)
        self.assertEqual(outcome.get("read_total"), 0, outcome)
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.readlink(link), link_text)
        self.assertNotIn("rev-rollback-", " ".join(outcome.get("revisions") or []))
        self.assertNotIn("rev-test-provenance.json", outcome.get("revisions") or [])

    def _assert_no_catalogue_lock(self):
        """The source read is before the catalogue lock, so refusal creates nothing."""
        self.assertFalse((self.catalogue / "plans.json.lock").exists())

    def test_oversized_candidate_cannot_become_unarchivable(self):
        self._approve()
        record = self.catalogue / "revisions" / f"{REV_ID}.json"
        before = record.read_bytes()
        with patch.object(R, "serialised_bytes", return_value=b" " * (SOURCE_MAX_BYTES + 1)):
            with self.assertRaisesRegex(ValueError, "candidate exceeds"):
                R.activate(self.catalogue, REV_ID, by="reviewer")
        self.assertEqual(record.read_bytes(), before)
        self.assertEqual(_sha(self.plans.read_bytes()), self.before)
        self.assertFalse((self.history / "plans-v1.json").exists())

    def test_tracker_measures_regular_archive_reads(self):
        archive = self.history / "plans-v0.json"
        original = _catalogue("v0", "tracked")
        archive.write_bytes(original)
        outcome = self._run("rollback", timeout=15, read_track=str(archive))
        self.assertEqual(outcome["read_total"], len(original), outcome)

    def test_regular_archive_still_rolls_back(self):
        archive = self.history / "plans-v0.json"
        archive.write_bytes(_catalogue("v0", "kept"))
        result = R.rollback(self.catalogue, "v0", by="reviewer")
        self.assertTrue(result["rolled_back"])
        restored = json.loads(self.plans.read_text(encoding="utf-8"))
        self.assertEqual(restored["catalogue_version"], "v0")
        self.assertEqual(restored["plans"][0]["name"], "kept")
        self.assertFalse(archive.is_symlink())

    def test_rollback_refuses_a_relative_symlink_to_another_catalogue(self):
        target = self._outside("v0", "FOLLOWED")
        link = self._plant("plans-v0.json", target, relative=True)
        outcome = self._run("rollback", timeout=15, race_archive=str(link), read_track=str(target))
        self._assert_not_followed(outcome, link, os.path.relpath(target, link.parent))
        self._assert_no_catalogue_lock()
        self.assertEqual(json.loads(self.plans.read_text(encoding="utf-8"))["plans"][0]["name"], "active")

    def test_rollback_dry_run_refuses_a_symlink_before_publishing(self):
        target = self._outside("v9", "FOLLOWED")
        link = self._plant("plans-v0.json", target)
        outcome = self._run("rollback-dry", timeout=15, race_archive=str(link), read_track=str(target))
        self._assert_not_followed(outcome, link, str(target))
        self._assert_no_catalogue_lock()
        self.assertEqual(self.plans.read_bytes(), _catalogue("v1", "active"))

    def test_rollback_does_not_block_on_a_symlink_to_a_fifo(self):
        fifo = self.root / "archive.fifo"
        os.mkfifo(fifo)
        link = self._plant("plans-v0.json", fifo)
        outcome = self._run("rollback", timeout=2, race_archive=str(link), read_track=str(fifo))
        self.assertFalse(outcome["timed_out"], "rollback blocked while opening a symlinked fifo")
        self._assert_not_followed(outcome, link, str(fifo))
        self._assert_no_catalogue_lock()

    def test_rollback_refuses_a_symlink_to_a_device(self):
        link = self._plant("plans-v0.json", Path("/dev/null"))
        outcome = self._run("rollback", timeout=15, race_archive=str(link), read_track="/dev/null")
        self._assert_not_followed(outcome, link, "/dev/null")
        self._assert_no_catalogue_lock()

    def test_rollback_refuses_a_symlink_to_a_directory(self):
        folder = self.root / "not-a-file"
        folder.mkdir()
        link = self._plant("plans-v0.json", folder)
        outcome = self._run("rollback", timeout=15, race_archive=str(link), read_track=str(folder))
        self._assert_not_followed(outcome, link, str(folder))
        self._assert_no_catalogue_lock()

    def test_rollback_does_not_follow_a_symlink_swapped_in_at_open(self):
        archive = self.history / "plans-v0.json"
        original = _catalogue("v0", "kept")
        archive.write_bytes(original)
        marker = self._outside("v9", "FOLLOWED", "marker.json")
        outcome = self._run("rollback", timeout=15, race_archive=str(archive),
                            race_target=str(marker), read_track=str(marker))
        self.assertFalse(outcome["timed_out"])
        self.assertEqual(outcome.get("followed"), 0, outcome)
        self.assertEqual(outcome.get("read_total"), 0, outcome)
        self.assertEqual(outcome.get("exc_type"), None, outcome.get("exc"))
        restored = outcome["plans"]
        self.assertEqual(restored["catalogue_version"], "v0")
        self.assertEqual(restored["plans"][0]["name"], "kept")
        self.assertFalse(archive.is_symlink())
        self.assertEqual(archive.read_bytes(), original)

    def test_rollback_refuses_a_regular_archive_over_the_byte_cap(self):
        archive = self.history / "plans-v0.json"
        fd = os.open(archive, os.O_CREAT | os.O_WRONLY, 0o644)
        try:
            os.ftruncate(fd, SOURCE_MAX_BYTES + CAP_SLACK)
        finally:
            os.close(fd)
        outcome = self._run("rollback", timeout=20, read_track=str(archive))
        self.assertFalse(outcome["timed_out"])
        self.assertEqual(outcome.get("exc_type"), "ValueError", outcome)
        self.assertIn("exceed", (outcome.get("exc") or "").lower(), outcome)
        self.assertIn(str(SOURCE_MAX_BYTES), outcome.get("exc") or "", outcome)
        self.assertLessEqual(outcome.get("read_total"), SOURCE_MAX_BYTES + 1, outcome)
        self.assertEqual(outcome.get("plans_sha256"), self.before)
        self.assertNotIn("rev-rollback-", " ".join(outcome.get("revisions") or []))

    def test_rollback_refuses_a_symlink_when_archiving_the_current_version(self):
        kept = _catalogue("v0", "kept")
        (self.history / "plans-v0.json").write_bytes(kept)
        target = self.root / "current.json"
        target.write_bytes(self.plans.read_bytes())
        link = self._plant("plans-v1.json", target)
        outcome = self._run("rollback", timeout=15, race_archive=str(link), read_track=str(target))
        self._assert_not_followed(outcome, link, str(target))
        self.assertEqual((self.history / "plans-v0.json").read_bytes(), kept)

    def test_cli_rollback_refuses_a_symlink(self):
        target = self._outside("v0", "FOLLOWED")
        link = self._plant("plans-v0.json", target)
        follow_report = self.root / "cli-follow.txt"
        read_report = self.root / "cli-read.txt"
        env = os.environ.copy()
        env.update({
            "HISTORY_FOLLOW_REPORT": str(follow_report),
            "HISTORY_READ_REPORT": str(read_report),
            "HISTORY_RACE_ARCHIVE": str(link),
            "HISTORY_RACE_TARGET": "",
            "HISTORY_READ_TRACK": str(target),
        })
        proc = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--history-cli",
             "--catalogue-dir", str(self.catalogue), "rollback", "v0", "--by", "reviewer"],
            env=env, cwd=str(ROOT), timeout=15, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("not a regular file", proc.stderr)
        self.assertEqual(_sha(self.plans.read_bytes()), self.before)
        self.assertEqual(int(follow_report.read_text()), 0)
        self.assertEqual(int(read_report.read_text()), 0)
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.readlink(link), str(target))
        self._assert_no_catalogue_lock()

    def test_git_checkout_of_a_history_symlink_is_refused_on_rollback(self):
        target = self._outside("v0", "FOLLOWED", "git-target.json")
        repo = self.root / "repo"
        catalogue = repo / "catalogue"
        (catalogue / "history").mkdir(parents=True)
        (catalogue / "plans.json").write_bytes(_catalogue("v1", "active"))
        link = catalogue / "history" / "plans-v0.json"
        link.symlink_to(target)
        git = ["git", "-c", "user.email=history-symlink@example.com",
               "-c", "user.name=History Symlink Test", "-c", "commit.gpgsign=false",
               "-c", "init.defaultBranch=main"]
        subprocess.run([*git, "init", str(repo)], check=True, capture_output=True, text=True)
        subprocess.run([*git, "-C", str(repo), "add", "catalogue"], check=True, capture_output=True, text=True)
        subprocess.run([*git, "-C", str(repo), "commit", "-m", "plant a history symlink"],
                       check=True, capture_output=True, text=True)
        clone = self.root / "clone"
        subprocess.run([*git, "-c", "core.symlinks=true", "clone", str(repo), str(clone)],
                       check=True, capture_output=True, text=True)
        checked = clone / "catalogue" / "history" / "plans-v0.json"
        mode = os.lstat(checked).st_mode
        self.assertTrue(stat.S_ISLNK(mode), "git checkout did not materialise the history symlink")
        self.assertEqual(os.readlink(checked), str(target))
        self.catalogue = clone / "catalogue"
        self.plans = self.catalogue / "plans.json"
        self.before = _sha(self.plans.read_bytes())
        outcome = self._run("rollback", timeout=15, race_archive=str(checked), read_track=str(target))
        self._assert_not_followed(outcome, checked, str(target))
        self._assert_no_catalogue_lock()

    def test_activate_refuses_a_symlink_whose_target_matches_the_catalogue(self):
        self._approve()
        target = self.root / "same.json"
        target.write_bytes(self.plans.read_bytes())
        link = self._plant("plans-v1.json", target)
        record = self.catalogue / "revisions" / f"{REV_ID}.json"
        before_record = record.read_bytes()
        outcome = self._run("activate", timeout=15, race_archive=str(link), read_track=str(target))
        self._assert_not_followed(outcome, link, str(target))
        self.assertEqual(record.read_bytes(), before_record)
        self.assertEqual(json.loads(self.plans.read_text(encoding="utf-8"))["catalogue_version"], "v1")

    def test_activate_does_not_block_on_a_symlink_to_a_fifo(self):
        self._approve()
        fifo = self.root / "archive.fifo"
        os.mkfifo(fifo)
        link = self._plant("plans-v1.json", fifo)
        outcome = self._run("activate", timeout=2, race_archive=str(link), read_track=str(fifo))
        self.assertFalse(outcome["timed_out"], "activation blocked while opening a symlinked fifo")
        self._assert_not_followed(outcome, link, str(fifo))

    def test_activate_does_not_follow_a_symlink_swapped_in_at_open(self):
        self._approve()
        archive = self.history / "plans-v1.json"
        original = self.plans.read_bytes()
        archive.write_bytes(original)
        marker = self.root / "marker.json"
        marker.write_bytes(b'{"different": true}\n')
        outcome = self._run("activate", timeout=15, race_archive=str(archive),
                            race_target=str(marker), read_track=str(marker))
        self.assertFalse(outcome["timed_out"])
        self.assertEqual(outcome.get("followed"), 0, outcome)
        self.assertEqual(outcome.get("read_total"), 0, outcome)
        self.assertEqual(outcome.get("exc_type"), None, outcome.get("exc"))
        self.assertTrue((outcome.get("returned") or {}).get("activated"))
        self.assertFalse(archive.is_symlink())
        self.assertEqual(archive.read_bytes(), original)
        self.assertEqual(json.loads(self.plans.read_text(encoding="utf-8"))["catalogue_version"], "v2")

    def test_activate_refuses_a_regular_archive_over_the_byte_cap(self):
        self._approve()
        archive = self.history / "plans-v1.json"
        fd = os.open(archive, os.O_CREAT | os.O_WRONLY, 0o644)
        try:
            os.ftruncate(fd, SOURCE_MAX_BYTES + CAP_SLACK)
        finally:
            os.close(fd)
        record = (self.catalogue / "revisions" / f"{REV_ID}.json").read_bytes()
        outcome = self._run("activate", timeout=20, read_track=str(archive))
        self.assertFalse(outcome["timed_out"])
        self.assertEqual(outcome.get("exc_type"), "ValueError", outcome)
        self.assertIn("exceed", (outcome.get("exc") or "").lower(), outcome)
        self.assertIn(str(SOURCE_MAX_BYTES), outcome.get("exc") or "", outcome)
        self.assertLessEqual(outcome.get("read_total"), SOURCE_MAX_BYTES + 1, outcome)
        self.assertEqual(outcome.get("plans_sha256"), self.before)
        self.assertEqual((self.catalogue / "revisions" / f"{REV_ID}.json").read_bytes(), record)

    def test_reconcile_refuses_a_symlink_base_archive(self):
        target = self._outside("v0", "FOLLOWED", "base.json")
        link = self._plant("plans-v0.json", target)
        outcome = self._run("reconcile", timeout=15, race_archive=str(link), read_track=str(target))
        self._assert_not_followed(outcome, link, str(target))
        self.assertNotIn("plans-v1.json", outcome.get("history") or {})

    def test_reconcile_refuses_a_symlink_when_archiving_the_active_catalogue(self):
        (self.history / "plans-v0.json").write_bytes(_catalogue("v0", "base"))
        target = self.root / "active-copy.json"
        target.write_bytes(self.plans.read_bytes())
        link = self._plant("plans-v1.json", target)
        outcome = self._run("reconcile", timeout=15, race_archive=str(link), read_track=str(target))
        self._assert_not_followed(outcome, link, str(target))

    def test_reconcile_does_not_follow_a_symlink_swapped_in_at_open(self):
        archive = self.history / "plans-v0.json"
        original = _catalogue("v0", "base")
        archive.write_bytes(original)
        marker = self._outside("v9", "FOLLOWED", "marker.json")
        outcome = self._run("reconcile", timeout=15, race_archive=str(archive),
                            race_target=str(marker), read_track=str(marker))
        self.assertFalse(outcome["timed_out"])
        self.assertEqual(outcome.get("followed"), 0, outcome)
        self.assertEqual(outcome.get("read_total"), 0, outcome)
        self.assertEqual(outcome.get("exc_type"), None, outcome.get("exc"))
        self.assertTrue((outcome.get("returned") or {}).get("reconciled"))
        self.assertEqual(outcome.get("plans_sha256"), self.before)
        self.assertFalse(archive.is_symlink())
        self.assertEqual(archive.read_bytes(), original)

    def test_reconcile_refuses_a_base_archive_over_the_byte_cap(self):
        archive = self.history / "plans-v0.json"
        fd = os.open(archive, os.O_CREAT | os.O_WRONLY, 0o644)
        try:
            os.ftruncate(fd, SOURCE_MAX_BYTES + CAP_SLACK)
        finally:
            os.close(fd)
        outcome = self._run("reconcile", timeout=20, read_track=str(archive))
        self.assertFalse(outcome["timed_out"])
        self.assertEqual(outcome.get("exc_type"), "ValueError", outcome)
        self.assertIn("exceed", (outcome.get("exc") or "").lower(), outcome)
        self.assertIn(str(SOURCE_MAX_BYTES), outcome.get("exc") or "", outcome)
        self.assertLessEqual(outcome.get("read_total"), SOURCE_MAX_BYTES + 1, outcome)
        self.assertEqual(outcome.get("plans_sha256"), self.before)
        self.assertNotIn("rev-test-provenance.json", outcome.get("revisions") or [])


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--history-child":
        with _track_reads():
            _history_child(sys.argv)
    elif len(sys.argv) > 1 and sys.argv[1] == "--history-cli":
        script = str(ROOT / "scripts" / "catalogue-maintain.py")
        sys.argv[:2] = [script]
        with _track_reads():
            runpy.run_path(script, run_name="__main__")
    else:
        unittest.main()

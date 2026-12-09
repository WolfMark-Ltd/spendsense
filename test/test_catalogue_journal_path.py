"""Journal revision ids must not escape the revisions directory.

Activation and rollback treat ``catalogue/revisions/activation-journal.json`` as a
crash marker and join its ``revision_id`` onto that directory. These tests plant
a journal the way a checkout can contain one, then run the real ``activate`` and
``rollback`` paths. A traversal id must be refused before any file is created,
replaced, or deleted. The refusal has to apply to the path that is actually
written: a check that accepts a different path from the one ``atomic_writer``
replaces still fails.

``activate(..., dry_run=True)`` is not covered. It raises as soon as a journal
exists and does not build the recovery path.

Legitimate ``rev-`` recovery stays covered by ``test_catalogue_workflow.py``.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from wolfmark_ledger import catalogue_revisions as R

ROOT = Path(__file__).resolve().parents[1]
REVISION_ID = "rev-legit"
OUTSIDE_BYTES = b'{"keep":"placeholder"}\n'
PREVIOUS = {"planted": "previous-payload"}
ACTIVATED = {"planted": "activated-payload", "revision_id": REVISION_ID,
             "status": "activated", "applied_version": "v2"}


def _symlink_supported() -> bool:
    """True only when this interpreter/account can create a symlink.

    Windows without Developer Mode or the symlink privilege raises ``OSError``
    (WinError 1314). The capability is probed once in a disposable directory so
    the symlink fixtures skip instead of failing the whole module.
    """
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
SYMLINK_REQUIRED = unittest.skipUnless(SYMLINK_SUPPORTED,
                                       "symlink creation is unavailable")


def _catalogue_bytes() -> bytes:
    return json.dumps({
        "catalogue_version": "v1",
        "plans": [{
            "id": "p",
            "provider_family": "fam",
            "name": "P",
            "price": {"amount": None, "currency": None, "period": "month"},
        }],
    }).encode("utf-8")


def _snapshot(root: Path) -> dict[str, object]:
    """File bytes and symlink targets under ``root``, without following links."""
    found: dict[str, object] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in dirnames + filenames:
            path = Path(dirpath) / name
            rel = str(path.relative_to(root))
            if path.is_symlink():
                found[rel] = ("symlink", os.readlink(path))
            elif path.is_file():
                found[rel] = ("file", path.read_bytes())
    return found


class JournalRevisionPathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.catalogue = self.root / "catalogue"
        self.revisions = self.catalogue / "revisions"
        self.revisions.mkdir(parents=True)
        history = self.catalogue / "history"
        history.mkdir()
        self.plans = self.catalogue / "plans.json"
        self.plans.write_bytes(_catalogue_bytes())
        (history / "plans-v0.json").write_bytes(_catalogue_bytes())
        (self.revisions / f"{REVISION_ID}.json").write_text(
            json.dumps({"revision_id": REVISION_ID, "status": "approved"}),
            encoding="utf-8")
        self.outside = self.root / "outside"
        self.outside.mkdir()
        self.marker = self.outside / "marker.json"
        self.marker.write_bytes(OUTSIDE_BYTES)
        self.journal = self.revisions / R.ACTIVATION_JOURNAL

    def tearDown(self):
        self.tmp.cleanup()

    def _plant(self, revision_id: str, *, catalogue_sha256: str | None = None,
               previous: dict | None = None, activated: dict | None = None) -> None:
        entry = {
            "revision_id": revision_id,
            "previous": PREVIOUS if previous is None else previous,
            "activated": ACTIVATED if activated is None else activated,
        }
        if catalogue_sha256 is not None:
            entry["active_catalogue_sha256"] = catalogue_sha256
        self.journal.write_text(json.dumps(entry), encoding="utf-8")

    def _digest(self) -> str:
        return hashlib.sha256(self.plans.read_bytes()).hexdigest()

    def _significant(self, snap: dict[str, object]) -> dict[str, object]:
        # The catalogue lock is taken before recovery reads the journal. A
        # refusal inside recovery still leaves these empty lock files. Paths are
        # normalised: Windows renders relative paths with backslashes.
        allowed = {
            "catalogue/plans.json.lock",
            f"catalogue/revisions/{REVISION_ID}.json.lock",
        }
        return {key: value for key, value in snap.items()
                if key.replace("\\", "/") not in allowed}

    def assert_refused_without_writes(self, call) -> None:
        before = self._significant(_snapshot(self.root))
        raised = None
        try:
            call()
        except Exception as exc:  # noqa: BLE001 - the assertion below is the type check
            raised = exc
        after = self._significant(_snapshot(self.root))
        changed = [key for key in sorted(set(before) | set(after))
                   if before.get(key) != after.get(key)]
        self.assertEqual(changed, [],
                         "journal recovery changed a file before it refused")
        self.assertIsInstance(raised, ValueError, msg=repr(raised))
        self.assertTrue(self.journal.is_file(), "the journal must still be on disk")

    def assert_cli_refused(self, *args: str) -> None:
        before = self._significant(_snapshot(self.root))
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "catalogue-maintain.py"),
             "--catalogue-dir", str(self.catalogue), *args],
            capture_output=True, text=True, check=False)
        after = self._significant(_snapshot(self.root))
        changed = [key for key in sorted(set(before) | set(after))
                   if before.get(key) != after.get(key)]
        self.assertEqual(changed, [],
                         "journal recovery changed a file before it refused")
        self.assertEqual(result.returncode, 2, msg=f"{result.stdout}\n{result.stderr}")
        self.assertTrue(self.journal.is_file(), "the journal must still be on disk")

    def test_activate_restore_does_not_create_a_parent_path(self):
        self.marker.unlink()
        self._plant("../../outside/marker")
        self.assert_refused_without_writes(
            lambda: R.activate(self.catalogue, REVISION_ID, by="maintainer"))
        self.assertFalse(self.marker.exists())

    def test_activate_restore_does_not_replace_matching_json(self):
        # Approval fields are absent on both sides, so the restore branch treats
        # the destination as its own half-written record.
        self._plant("../../outside/marker",
                    activated={"revision_id": REVISION_ID})
        self.assert_refused_without_writes(
            lambda: R.activate(self.catalogue, REVISION_ID, by="maintainer"))

    def test_activate_commit_branch_does_not_replace_an_outside_file(self):
        self._plant("../../outside/marker", catalogue_sha256=self._digest(),
                    activated={**ACTIVATED, "active_catalogue_sha256": self._digest()})
        self.assert_refused_without_writes(
            lambda: R.activate(self.catalogue, REVISION_ID, by="maintainer"))

    def test_activate_absolute_revision_id_stays_inside_revisions(self):
        absolute = self.root / "outside" / "marker"
        self._plant(str(absolute), activated={"revision_id": REVISION_ID})
        self.assert_refused_without_writes(
            lambda: R.activate(self.catalogue, REVISION_ID, by="maintainer"))

    @SYMLINK_REQUIRED
    def test_activate_refuses_a_rev_token_that_resolves_outside(self):
        """A rev- token whose file is a symlink must not be opened again to write.

        The id matches the reconciliation token pattern, and a lexical check
        still sees ``revisions/rev-out.json``. Resolving that path leaves the
        revisions directory. Replacing the symlink, or writing the resolved
        path, both fail this test.
        """
        link = self.revisions / "rev-out.json"
        link.symlink_to(self.marker)
        self._plant("rev-out", activated={"revision_id": "rev-out"})
        self.assert_refused_without_writes(
            lambda: R.activate(self.catalogue, REVISION_ID, by="maintainer"))
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.path.realpath(link), os.path.realpath(self.marker))

    @SYMLINK_REQUIRED
    def test_rollback_refuses_a_rev_token_that_resolves_outside(self):
        link = self.revisions / "rev-out.json"
        link.symlink_to(self.marker)
        self._plant("rev-out", activated={"revision_id": "rev-out"})
        self.assert_refused_without_writes(
            lambda: R.rollback(self.catalogue, "v0", by="maintainer"))
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.path.realpath(link), os.path.realpath(self.marker))

    @SYMLINK_REQUIRED
    def test_activate_symlink_component_is_not_followed(self):
        link = self.revisions / "escape"
        link.symlink_to(self.outside, target_is_directory=True)
        self._plant("escape/marker", activated={"revision_id": REVISION_ID})
        self.assert_refused_without_writes(
            lambda: R.activate(self.catalogue, REVISION_ID, by="maintainer"))

    def test_activate_rejects_a_revision_id_that_is_not_a_rev_token(self):
        created = self.revisions / "not-a-rev.json"
        self._plant("not-a-rev")
        self.assert_refused_without_writes(
            lambda: R.activate(self.catalogue, REVISION_ID, by="maintainer"))
        self.assertFalse(created.exists())

    def test_activate_rejects_an_empty_revision_id(self):
        created = self.revisions / ".json"
        self._plant("")
        self.assert_refused_without_writes(
            lambda: R.activate(self.catalogue, REVISION_ID, by="maintainer"))
        self.assertFalse(created.exists())

    def test_activate_rejects_an_invalid_revision_id_before_locking(self):
        """A traversal id must not become a record path or a lock sidecar."""
        self._plant(REVISION_ID)
        self.assert_refused_without_writes(
            lambda: R.activate(self.catalogue, "../outside/marker", by="maintainer"))

    def test_rollback_restore_does_not_replace_an_outside_file(self):
        self._plant("../../outside/marker",
                    activated={"revision_id": REVISION_ID})
        self.assert_refused_without_writes(
            lambda: R.rollback(self.catalogue, "v0", by="maintainer"))

    def test_rollback_commit_branch_does_not_replace_an_outside_file(self):
        self._plant("../../outside/marker", catalogue_sha256=self._digest(),
                    activated={**ACTIVATED, "active_catalogue_sha256": self._digest()})
        self.assert_refused_without_writes(
            lambda: R.rollback(self.catalogue, "v0", by="maintainer"))

    @SYMLINK_REQUIRED
    def test_rollback_symlink_component_is_not_followed(self):
        link = self.revisions / "escape"
        link.symlink_to(self.outside, target_is_directory=True)
        self._plant("escape/marker", activated={"revision_id": REVISION_ID})
        self.assert_refused_without_writes(
            lambda: R.rollback(self.catalogue, "v0", by="maintainer"))

    @SYMLINK_REQUIRED
    def test_activate_refuses_a_journal_record_that_is_a_symlink(self):
        """Recovery must validate the journal record before any load.

        The initial load used the caller's id, so a journal naming the same
        id opened the record before containment ran. A directory symlink makes
        that load fail with the wrong exception; the recovery guard must be the
        one that refuses, before the target is opened or written.
        """
        link = self.revisions / "rev-out.json"
        link.symlink_to(self.outside, target_is_directory=True)
        self._plant("rev-out", activated={"revision_id": "rev-out"})
        self.assert_refused_without_writes(
            lambda: R.activate(self.catalogue, "rev-out", by="maintainer"))

    @SYMLINK_REQUIRED
    def test_activate_refuses_a_symlinked_revision_lock(self):
        """A planted ``rev-*.json.lock`` must not be opened through its link."""
        lock = self.revisions / f"{REVISION_ID}.json.lock"
        lock.symlink_to(self.marker)
        self._plant(REVISION_ID)
        self.assert_refused_without_writes(
            lambda: R.activate(self.catalogue, REVISION_ID, by="maintainer"))
        self.assertTrue(lock.is_symlink())
        self.assertEqual(self.marker.read_bytes(), OUTSIDE_BYTES)

    @SYMLINK_REQUIRED
    def test_activate_refuses_a_symlinked_catalogue_lock(self):
        """The catalogue's own lock sidecar is checked before it is opened."""
        lock = self.catalogue / "plans.json.lock"
        lock.symlink_to(self.marker)
        self._plant(REVISION_ID)
        self.assert_refused_without_writes(
            lambda: R.activate(self.catalogue, REVISION_ID, by="maintainer"))
        self.assertTrue(lock.is_symlink())
        self.assertEqual(self.marker.read_bytes(), OUTSIDE_BYTES)

    @SYMLINK_REQUIRED
    def test_rollback_refuses_a_symlinked_catalogue_lock(self):
        lock = self.catalogue / "plans.json.lock"
        lock.symlink_to(self.marker)
        self._plant(REVISION_ID)
        self.assert_refused_without_writes(
            lambda: R.rollback(self.catalogue, "v0", by="maintainer"))
        self.assertTrue(lock.is_symlink())
        self.assertEqual(self.marker.read_bytes(), OUTSIDE_BYTES)

    def test_cli_activate_does_not_write_the_journal_path(self):
        self._plant("../../outside/marker", catalogue_sha256=self._digest(),
                    activated={**ACTIVATED, "active_catalogue_sha256": self._digest()})
        self.assert_cli_refused("activate", REVISION_ID, "--by", "maintainer")

    def test_cli_rollback_does_not_write_the_journal_path(self):
        self._plant("../../outside/marker",
                    activated={"revision_id": REVISION_ID})
        self.assert_cli_refused("rollback", "v0", "--by", "maintainer")

    def _swap_revisions_for_symlink(self) -> Path:
        real = self.root / "real-revisions"
        self.revisions.rename(real)
        self.revisions.symlink_to(real, target_is_directory=True)
        return real

    @SYMLINK_REQUIRED
    def test_activate_refuses_a_symlinked_revisions_directory(self):
        """A symlinked revisions/ escapes every name check; refuse the directory."""
        self._swap_revisions_for_symlink()
        self._plant("../catalogue/dummy")  # content is irrelevant: the dir is refused
        self.assert_refused_without_writes(
            lambda: R.activate(self.catalogue, REVISION_ID, by="maintainer"))
        self.assertTrue(self.revisions.is_symlink())

    @SYMLINK_REQUIRED
    def test_rollback_refuses_a_symlinked_revisions_directory(self):
        self._swap_revisions_for_symlink()
        self._plant("../catalogue/dummy")
        self.assert_refused_without_writes(
            lambda: R.rollback(self.catalogue, "v0", by="maintainer"))
        self.assertTrue(self.revisions.is_symlink())

    @SYMLINK_REQUIRED
    def test_activate_refuses_a_symlinked_revision_status_directory(self):
        target = self.root / "outside-status"
        target.mkdir()
        (self.catalogue / "revision-status").symlink_to(target, target_is_directory=True)
        self._plant(REVISION_ID)
        self.assert_refused_without_writes(
            lambda: R.activate(self.catalogue, REVISION_ID, by="maintainer"))
        self.assertEqual(list(target.iterdir()), [])

    @SYMLINK_REQUIRED
    def test_activate_refuses_a_symlinked_history_directory(self):
        real = self.root / "real-history"
        (self.catalogue / "history").rename(real)
        (self.catalogue / "history").symlink_to(real, target_is_directory=True)
        self._plant(REVISION_ID)
        self.assert_refused_without_writes(
            lambda: R.activate(self.catalogue, REVISION_ID, by="maintainer"))

    @SYMLINK_REQUIRED
    def test_activate_refuses_a_symlinked_journal(self):
        self._plant(REVISION_ID)
        target = self.root / "outside-journal.json"
        self.journal.rename(target)
        self.journal.symlink_to(target)
        before = target.read_bytes()
        self.assert_refused_without_writes(
            lambda: R.activate(self.catalogue, REVISION_ID, by="maintainer"))
        self.assertTrue(self.journal.is_symlink(), "the planted link stays for inspection")
        self.assertEqual(target.read_bytes(), before, "the link target is never read")

    def test_journal_is_owner_only(self):
        if os.name != "posix":
            return
        R._journal_write(self.journal, {"revision_id": REVISION_ID})
        self.assertEqual(self.journal.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()

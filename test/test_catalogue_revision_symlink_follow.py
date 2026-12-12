"""Revision scans must not follow a symlink planted under catalogue/revisions.

``list_revisions`` and the legacy-mode repair both glob ``rev-*.json`` and then
open or chmod that path. A named load already refuses anything that is not a
regular file. These tests plant the link the way a checkout of a pull request
would: a ``rev-`` name whose target is a relative path outside the revisions
directory.

They fail while the scan follows the link. A fix that only lstats the path and
then opens or chmods it again still fails: after the first lookup the test
replaces a regular record with a symlink, and the later use must not follow it.
Skipping one planted name must still leave the other records readable, and a
genuinely wide regular record must still be narrowed to owner read/write.

``review`` and ``load_revision`` of one named id are not the bug. ``check`` does
not scan revision files. A dry-run rollback returns before mode repair and does
not list them. Those paths are not covered here.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from unittest.mock import patch
from pathlib import Path

from wolfmark_ledger import catalogue_revisions as R

try:
    from test_catalogue_workflow import ROOT, ApprovedAncestryCase
except ImportError:  # pragma: no cover - package-style discovery
    from test.test_catalogue_workflow import ROOT, ApprovedAncestryCase

SCRIPT = ROOT / "scripts" / "catalogue-maintain.py"
SECRET_ID = "rev-followed-secret"
MARKER = "FOLLOWED-SYMLINK-MARKER"
TRAP_NAME = "rev-000-trap.json"
RACE_NAME = "rev-000-race.json"
BLOCK_NAME = "rev-000-block.json"
LEGACY_NAME = "rev-legacy-wide.json"
BUDGET_SECONDS = 2.0

DECISIONS = {
    "price_changed:opencode-go.go": "accept",
    "price_changed:opencode-go.go-plus": "accept",
}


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
SYMLINK_CASE = unittest.skipUnless(
    SYMLINK_SUPPORTED and os.name == "posix",
    "POSIX symlink creation is unavailable",
)


def _mode(path: Path) -> int:
    return os.lstat(path).st_mode & 0o777


def _secret_text() -> str:
    return json.dumps({
        "revision_id": SECRET_ID,
        "created_at": "2099-01-01T00:00:00Z",
        "status": "staged",
        "note": MARKER,
    }) + "\n"


def _legacy_text() -> str:
    return json.dumps({
        "revision_id": "rev-legacy-wide",
        "created_at": "2020-01-01T00:00:00Z",
        "status": "staged",
    }) + "\n"


def _race_text() -> str:
    return json.dumps({
        "revision_id": "rev-000-race",
        "created_at": "2021-01-01T00:00:00Z",
        "status": "staged",
    }) + "\n"


@contextmanager
def _replace_with_symlink_after_lookup(race: Path, target: Path):
    """After the first stat or open of ``race``, point that path at ``target``.

    The stat result the caller already received still describes the regular
    file. A later open or chmod of the same path follows the link unless it
    uses the descriptor from the check, or an open that does not follow.
    """
    swapped = False
    real_stat = os.stat
    real_lstat = os.lstat
    real_io_open = io.open
    race_abs = os.path.abspath(race)

    def matches(path) -> bool:
        try:
            text = os.fspath(path)
        except TypeError:
            return False
        return os.path.abspath(text) == race_abs

    def swap() -> None:
        nonlocal swapped
        if swapped:
            return
        swapped = True
        os.unlink(race)
        os.symlink(os.path.relpath(target, race.parent), race)

    def hooked_stat(path, *, dir_fd=None, follow_symlinks=True):
        result = real_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
        if dir_fd is None and matches(path):
            swap()
        return result

    def hooked_lstat(path, *, dir_fd=None):
        result = real_lstat(path, dir_fd=dir_fd)
        if dir_fd is None and matches(path):
            swap()
        return result

    def hooked_open(file, mode="r", buffering=-1, encoding=None, errors=None,
                    newline=None, closefd=True, opener=None):
        if matches(file):
            swap()
        return real_io_open(file, mode, buffering, encoding, errors, newline,
                            closefd, opener)

    os.stat = hooked_stat
    os.lstat = hooked_lstat
    io.open = hooked_open
    try:
        yield
    finally:
        os.stat = real_stat
        os.lstat = real_lstat
        io.open = real_io_open


@SYMLINK_CASE
class RevisionSymlinkFollow(ApprovedAncestryCase):
    def setUp(self):
        super().setUp()
        self.revisions = self.catalogue_dir / "revisions"
        self.outside = self.dir / "outside"
        self.outside.mkdir()
        self.fifos: list[Path] = []

    def tearDown(self):
        self._release_fifos()
        super().tearDown()

    def _outside_file(self, name: str, text: str, mode: int) -> Path:
        path = self.outside / name
        path.write_text(text, encoding="utf-8")
        os.chmod(path, mode)
        return path

    def _outside_dir(self, name: str) -> Path:
        path = self.outside / name
        path.mkdir()
        (path / "keep.txt").write_text("keep\n", encoding="utf-8")
        os.chmod(path, 0o755)
        return path

    def _plant(self, name: str, target: Path) -> Path:
        link = self.revisions / name
        if link.exists() or link.is_symlink():
            link.unlink()
        link.symlink_to(os.path.relpath(target, link.parent))
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.readlink(link), os.path.relpath(target, link.parent))
        return link

    def _legacy(self) -> Path:
        path = self.revisions / LEGACY_NAME
        path.write_text(_legacy_text(), encoding="utf-8")
        os.chmod(path, 0o644)
        return path

    def _secret(self, mode: int = 0o644) -> Path:
        return self._outside_file("secret.json", _secret_text(), mode)

    def _ids(self, rows) -> set[str]:
        return {str(row.get("revision_id")) for row in rows}

    def _assert_secret_absent(self, rows) -> None:
        ids = self._ids(rows)
        self.assertNotIn(SECRET_ID, ids)
        self.assertTrue(any(item != SECRET_ID for item in ids),
                        "skipping a planted name must not drop the real records")
        blob = json.dumps(rows)
        self.assertNotIn(MARKER, blob)

    def _assert_link_untouched(self, link: Path, target: Path, mode: int, text: str | None) -> None:
        self.assertTrue(link.is_symlink(), "the planted name must still be a symlink")
        self.assertEqual(os.readlink(link), os.path.relpath(target, link.parent))
        self.assertEqual(_mode(target), mode)
        if text is not None:
            self.assertEqual(target.read_text(encoding="utf-8"), text)
        self.assertFalse(stat.S_ISLNK(os.lstat(target).st_mode))

    def _assert_legacy_narrowed(self, legacy: Path) -> None:
        self.assertTrue(legacy.is_file())
        self.assertFalse(legacy.is_symlink())
        self.assertEqual(_mode(legacy), R.RECORD_MODE)

    def _projection_has_marker(self, name: str) -> bool:
        path = self.catalogue_dir / "revision-status" / name
        if path.is_symlink():
            return True
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, ValueError):
            return False
        return MARKER in text or SECRET_ID in text

    def _release_fifos(self) -> None:
        for fifo in self.fifos:
            try:
                fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
            except OSError:
                continue
            try:
                os.write(fd, b"{}\n")
            except OSError:
                pass
            finally:
                os.close(fd)

    def _call_within(self, fn):
        box: dict = {}

        def run():
            try:
                box["value"] = fn()
            except BaseException as exc:  # noqa: BLE001 - re-raised on the test thread
                box["error"] = exc

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(BUDGET_SECONDS)
        if thread.is_alive():
            self._release_fifos()
            thread.join(BUDGET_SECONDS)
            self.fail("revision scan blocked on a planted rev-*.json name")
        if "error" in box:
            raise box["error"]
        return box.get("value")

    def _plant_fifo(self) -> tuple[Path, Path, int]:
        fifo = self.outside / "block.fifo"
        os.mkfifo(fifo)
        os.chmod(fifo, 0o644)
        self.fifos.append(fifo)
        link = self._plant(BLOCK_NAME, fifo)
        return link, fifo, _mode(fifo)

    def _cli(self, *args: str, timeout: float = BUDGET_SECONDS) -> subprocess.CompletedProcess:
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPT), "--catalogue-dir", str(self.catalogue_dir), *args],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate(timeout=BUDGET_SECONDS)
            self._release_fifos()
            self.fail(f"catalogue-maintain {' '.join(args)} blocked on a planted rev-*.json name")
        return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)

    def _approve(self):
        revision = self.stage("demo-change")
        return R.approve(self.catalogue_dir, revision["revision_id"], DECISIONS,
                         by="reviewer", catalogue=self.active)

    def test_list_revisions_and_status_do_not_follow_a_planted_symlink(self):
        secret = self._secret()
        link = self._plant(TRAP_NAME, secret)
        text = secret.read_text(encoding="utf-8")
        self._assert_secret_absent(R.list_revisions(self.catalogue_dir))
        self._assert_secret_absent(R.status(self.catalogue_dir)["revisions"])
        self._assert_link_untouched(link, secret, 0o644, text)

    def test_status_cli_does_not_follow_a_planted_symlink(self):
        secret = self._secret()
        link = self._plant(TRAP_NAME, secret)
        text = secret.read_text(encoding="utf-8")
        result = self._cli("--json", "status")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(SECRET_ID, result.stdout)
        self.assertNotIn(MARKER, result.stdout)
        self.assertIn("rev-fixture-ancestry", result.stdout)
        self._assert_link_untouched(link, secret, 0o644, text)

    def test_list_revisions_does_not_block_on_a_fifo_symlink(self):
        self._legacy()
        link, fifo, mode = self._plant_fifo()
        rows = self._call_within(lambda: R.list_revisions(self.catalogue_dir))
        self._assert_secret_absent(rows)
        self.assertIn("rev-legacy-wide", self._ids(rows))
        self.assertTrue(link.is_symlink())
        self.assertEqual(_mode(fifo), mode)

    def test_status_cli_does_not_block_on_a_fifo_symlink(self):
        link, fifo, mode = self._plant_fifo()
        result = self._cli("--json", "status")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("rev-fixture-ancestry", result.stdout)
        self.assertTrue(link.is_symlink())
        self.assertEqual(_mode(fifo), mode)

    def test_ancestry_and_publishable_revision_do_not_block_on_a_fifo_symlink(self):
        """Activation and validate read every record through these two scans."""
        link, fifo, mode = self._plant_fifo()
        evidence = self._call_within(lambda: R.ancestry_evidence(self.catalogue_dir))
        self.assertEqual(evidence["state"], "approved")
        self.assertEqual([item["revision_id"] for item in evidence["matches"]],
                         ["rev-fixture-ancestry"])
        found = self._call_within(lambda: R.publishable_revision(self.catalogue_dir))
        self.assertEqual(found["revision_id"], "rev-fixture-ancestry")
        self.assertTrue(link.is_symlink())
        self.assertEqual(_mode(fifo), mode)

    def test_validate_cli_does_not_block_on_a_fifo_symlink(self):
        revision = self.stage("demo-change")
        link, fifo, mode = self._plant_fifo()
        result = self._cli("validate", revision["revision_id"])
        self.assertIn(result.returncode, (0, 1), result.stderr)
        self.assertTrue(link.is_symlink())
        self.assertEqual(_mode(fifo), mode)

    def test_replaced_regular_record_does_not_count_as_private(self):
        path = self._legacy()
        replacement = self._secret()
        original = os.lstat

        def swap(name, **kwargs):
            result = original(name, **kwargs)
            if name == path and replacement.exists():
                os.replace(replacement, path)
            return result

        with patch.object(os, "lstat", swap), self.assertRaisesRegex(OSError, "changed"):
            R._repair_legacy_record_modes(self.catalogue_dir)

    def test_read_retries_when_name_is_replaced_after_open(self):
        path = self._legacy()
        replacement = self._secret()
        original = R._read_fd

        def swap(fd, name):
            if replacement.exists():
                os.replace(replacement, path)
            return original(fd, name)

        with patch.object(R, "_read_fd", swap):
            payload, identity = R._read_record_with_identity(path)
        self.assertEqual(payload["revision_id"], SECRET_ID)
        self.assertEqual(identity, R.record_identity(path))

    def test_mode_repair_refuses_to_chmod_a_hard_link(self):
        secret = self._secret()
        os.link(secret, self.revisions / TRAP_NAME)
        with self.assertRaises(OSError):
            R._repair_legacy_record_modes(self.catalogue_dir)
        self.assertEqual(_mode(secret), 0o644)

    def test_backfill_does_not_chmod_or_publish_through_a_symlink(self):
        secret = self._secret()
        directory = self._outside_dir("tree")
        legacy = self._legacy()
        file_link = self._plant(TRAP_NAME, secret)
        dir_link = self._plant("rev-000-dir.json", directory)
        text = secret.read_text(encoding="utf-8")
        result = self._call_within(lambda: R.backfill_revision_status(self.catalogue_dir))
        self._assert_link_untouched(file_link, secret, 0o644, text)
        self._assert_link_untouched(dir_link, directory, 0o755, None)
        self.assertEqual(result["failed"], 0, result["failures"])
        self.assertEqual((directory / "keep.txt").read_text(encoding="utf-8"), "keep\n")
        self.assertFalse(self._projection_has_marker(TRAP_NAME))
        self.assertFalse(self._projection_has_marker("rev-000-dir.json"))
        self._assert_legacy_narrowed(legacy)

    def test_backfill_does_not_block_on_a_fifo_symlink(self):
        legacy = self._legacy()
        link, fifo, mode = self._plant_fifo()
        result = self._call_within(lambda: R.backfill_revision_status(self.catalogue_dir))
        self.assertEqual(result["failed"], 0, result["failures"])
        self.assertTrue(link.is_symlink())
        self.assertEqual(_mode(fifo), mode)
        self._assert_legacy_narrowed(legacy)

    def test_backfill_check_does_not_block_or_chmod_a_fifo_symlink(self):
        legacy = self._legacy()
        link, fifo, mode = self._plant_fifo()
        result = self._call_within(
            lambda: R.backfill_revision_status(self.catalogue_dir, check=True))
        self.assertEqual(result["failed"], 0, result["failures"])
        self.assertTrue(link.is_symlink())
        self.assertEqual(_mode(fifo), mode)
        self.assertEqual(_mode(legacy), 0o644, "check must not chmod a real record either")

    def test_backfill_cli_does_not_chmod_a_symlink_target(self):
        secret = self._secret()
        legacy = self._legacy()
        link = self._plant(TRAP_NAME, secret)
        text = secret.read_text(encoding="utf-8")
        result = self._cli("status-backfill")
        self.assertEqual(result.returncode, 0, result.stderr)
        self._assert_link_untouched(link, secret, 0o644, text)
        self.assertFalse(self._projection_has_marker(TRAP_NAME))
        self._assert_legacy_narrowed(legacy)

    def test_stage_does_not_chmod_a_symlink_target(self):
        secret = self._secret()
        legacy = self._legacy()
        link = self._plant(TRAP_NAME, secret)
        text = secret.read_text(encoding="utf-8")
        self.stage("demo-change", note="symlink scan")
        self._assert_link_untouched(link, secret, 0o644, text)
        self.assertFalse(self._projection_has_marker(TRAP_NAME))
        self._assert_legacy_narrowed(legacy)

    def test_approve_does_not_chmod_a_sibling_symlink(self):
        revision = self.stage("demo-change")
        secret = self._secret()
        legacy = self._legacy()
        link = self._plant(TRAP_NAME, secret)
        text = secret.read_text(encoding="utf-8")
        R.approve(self.catalogue_dir, revision["revision_id"], DECISIONS,
                  by="reviewer", catalogue=self.active)
        self._assert_link_untouched(link, secret, 0o644, text)
        self._assert_legacy_narrowed(legacy)

    def test_activate_does_not_chmod_a_sibling_symlink(self):
        revision = self._approve()
        secret = self._secret()
        legacy = self._legacy()
        link = self._plant(TRAP_NAME, secret)
        text = secret.read_text(encoding="utf-8")
        result = self._call_within(
            lambda: R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer"))
        self.assertTrue(result["activated"])
        self._assert_link_untouched(link, secret, 0o644, text)
        self._assert_legacy_narrowed(legacy)

    def test_activate_dry_run_does_not_block_on_a_fifo_symlink(self):
        revision = self._approve()
        link, fifo, mode = self._plant_fifo()
        result = self._call_within(
            lambda: R.activate(self.catalogue_dir, revision["revision_id"],
                               by="reviewer", dry_run=True))
        self.assertFalse(result["activated"])
        self.assertTrue(link.is_symlink())
        self.assertEqual(_mode(fifo), mode)

    def test_rollback_does_not_chmod_a_sibling_symlink(self):
        revision = self._approve()
        R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")
        secret = self._secret()
        legacy = self._legacy()
        link = self._plant(TRAP_NAME, secret)
        text = secret.read_text(encoding="utf-8")
        result = self._call_within(
            lambda: R.rollback(self.catalogue_dir, "2026-11-06.1", by="reviewer",
                               reason="restore"))
        self.assertTrue(result["rolled_back"])
        self._assert_link_untouched(link, secret, 0o644, text)
        self._assert_legacy_narrowed(legacy)

    def test_reconcile_does_not_chmod_a_sibling_symlink(self):
        history = self.catalogue_dir / "history"
        history.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / "catalogue" / "history" / "plans-2026-11-04.3.json",
                    history / "plans-2026-11-04.3.json")
        secret = self._secret()
        legacy = self._legacy()
        link = self._plant(TRAP_NAME, secret)
        text = secret.read_text(encoding="utf-8")
        digest = hashlib.sha256((self.catalogue_dir / "plans.json").read_bytes()).hexdigest()
        plan = next(item for item in self.active["plans"]
                    if item["id"] == "openai-codex.chatgpt-business")
        R.reconcile(
            self.catalogue_dir, "rev-test-provenance",
            base_version="2026-11-04.3",
            source_ref="https://github.com/WolfMark-Ltd/spendsense/pull/30",
            source_commit="47b76ef7f2e7ef52f6019477f60426bf8b54d2df",
            merged_by="maintainer", merged_at="2026-11-06T12:17:06Z",
            expected_catalogue_sha256=digest,
            changes=[{
                "key": "seat_pricing_structured:openai-codex.chatgpt-business",
                "plan_id": plan["id"],
                "family": "openai-codex",
                "action": "seat_pricing_structured",
                "materiality": "review",
                "summary": "Catalogue structure records annual seat pricing.",
                "evidence": {
                    "source_id": "openai-business-help",
                    "url": "https://help.openai.com/en/articles/8542115-chatgpt-business-general-faq",
                },
            }],
        )
        self._assert_link_untouched(link, secret, 0o644, text)
        self._assert_legacy_narrowed(legacy)

    def test_named_load_and_approve_refuse_a_symlink_without_changing_its_target(self):
        secret = self._secret()
        link = self._plant("rev-named-trap.json", secret)
        text = secret.read_text(encoding="utf-8")
        with self.assertRaises(ValueError):
            R.load_revision(self.catalogue_dir, "rev-named-trap")
        with self.assertRaises(ValueError):
            R.approve(self.catalogue_dir, "rev-named-trap", {}, by="reviewer",
                      catalogue=self.active)
        self._assert_link_untouched(link, secret, 0o644, text)

    def test_toctou_list_and_status_do_not_read_a_path_replaced_after_lookup(self):
        secret = self._secret()
        text = secret.read_text(encoding="utf-8")
        race = self.revisions / RACE_NAME
        race.write_text(_race_text(), encoding="utf-8")
        os.chmod(race, 0o644)
        with _replace_with_symlink_after_lookup(race, secret):
            self._assert_secret_absent(R.list_revisions(self.catalogue_dir))
            self._assert_secret_absent(R.status(self.catalogue_dir)["revisions"])
        self.assertEqual(secret.read_text(encoding="utf-8"), text)
        self.assertEqual(_mode(secret), 0o644)
        self.assertTrue(race.is_symlink())

    def test_toctou_backfill_does_not_chmod_or_publish_a_replaced_path(self):
        secret = self._secret()
        text = secret.read_text(encoding="utf-8")
        legacy = self._legacy()
        race = self.revisions / RACE_NAME
        race.write_text(_race_text(), encoding="utf-8")
        os.chmod(race, 0o644)
        with _replace_with_symlink_after_lookup(race, secret):
            result = R.backfill_revision_status(self.catalogue_dir)
        self.assertEqual(result["failed"], 0, result["failures"])
        self.assertEqual(secret.read_text(encoding="utf-8"), text)
        self.assertEqual(_mode(secret), 0o644)
        self.assertFalse(self._projection_has_marker(RACE_NAME))
        self._assert_legacy_narrowed(legacy)
        self.assertTrue(race.is_symlink())

    def test_toctou_approve_activate_and_rollback_do_not_chmod_a_replaced_path(self):
        secret = self._secret()
        text = secret.read_text(encoding="utf-8")
        legacy = self._legacy()
        revision = self.stage("demo-change")
        race = self.revisions / RACE_NAME
        race.write_text(_race_text(), encoding="utf-8")
        os.chmod(race, 0o644)

        def replaced(fn):
            # The previous call left the name as a symlink. Put a regular file
            # back so this call's own lookup is the one that loses the race.
            if race.is_symlink() or race.exists():
                race.unlink()
            race.write_text(_race_text(), encoding="utf-8")
            os.chmod(race, 0o644)
            with _replace_with_symlink_after_lookup(race, secret):
                return fn()

        replaced(lambda: R.approve(self.catalogue_dir, revision["revision_id"], DECISIONS,
                                   by="reviewer", catalogue=self.active))
        self.assertEqual(_mode(secret), 0o644, "approve followed a replaced revision path")
        activated = replaced(lambda: R.activate(self.catalogue_dir, revision["revision_id"],
                                                by="reviewer"))
        self.assertTrue(activated["activated"])
        self.assertEqual(_mode(secret), 0o644, "activate followed a replaced revision path")
        rolled = replaced(lambda: R.rollback(self.catalogue_dir, "2026-11-06.1",
                                              by="reviewer", reason="restore"))
        self.assertTrue(rolled["rolled_back"])
        self.assertEqual(secret.read_text(encoding="utf-8"), text)
        self.assertEqual(_mode(secret), 0o644, "rollback followed a replaced revision path")
        self._assert_legacy_narrowed(legacy)


if __name__ == "__main__":
    unittest.main()

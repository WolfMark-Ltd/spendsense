"""Catalogue maintenance workflow: sources, diff, staging, approval, rollback.

Everything runs offline against fixtures — no provider is contacted and the real
catalogue is copied into a temporary directory before anything writes to it.
"""
from __future__ import annotations

import errno
import json
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from wolfmark_ledger import catalogue_revisions as R
from wolfmark_ledger import catalogue_sources as S
from wolfmark_ledger import membership as M
from wolfmark_ledger import membership_store as store
from wolfmark_ledger.atomic_file import AtomicWriteUncertain

try:  # unittest discover puts test/ on the path; package imports do not
    from .approval_fixtures import seed_approved_ancestry
except ImportError:  # pragma: no cover - exercised by discover
    from approval_fixtures import seed_approved_ancestry

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "test" / "fixtures" / "catalogue"


class CatalogueCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.catalogue_dir = self.dir / "catalogue"
        shutil.copytree(ROOT / "catalogue", self.catalogue_dir,
                        ignore=shutil.ignore_patterns("revisions", "history", "__pycache__"))
        # Pin the revision workflow to the same fixed anchor the ancestry suite
        # uses: activating the live catalogue must not change what these tests
        # mean, only what they would be measuring by accident.
        shutil.copyfile(FIXTURES / "anchor" / "plans.json", self.catalogue_dir / "plans.json")
        # The register is evidence metadata, not part of the catalogue bytes.
        # Pin it with the anchor so a future live source-register change cannot
        # silently alter which sources these historical fixtures exercise.
        shutil.copyfile(FIXTURES / "anchor" / "sources.json", self.catalogue_dir / "sources.json")
        self.register = S.load_sources(self.catalogue_dir / "sources.json")
        self.active = M.load_plan_catalogue(self.catalogue_dir / "plans.json")

    def tearDown(self):
        self.tmp.cleanup()

    # -- helpers ---------------------------------------------------------
    def observe(self, fixture: str) -> tuple[list[dict], list[dict]]:
        """Read the sources this fixture set actually provides.

        The demo fixtures cover the CommandCode and OpenCode Go tables; a source
        with no capture here is not part of the comparison.
        """
        snapshots, observations = [], []
        base = FIXTURES / fixture / "sources"
        for source in self.register["sources"]:
            if not source.get("parsed"):
                continue
            if not any((base / f"{source['id']}{ext}").exists() for ext in (".txt", ".html")):
                continue
            snapshot = S.fetch(source, offline_dir=FIXTURES / fixture)
            snapshots.append(snapshot)
            observations.append(S.observe(snapshot, source))
        return snapshots, observations

    def stage(self, fixture: str, **kwargs):
        snapshots, observations = self.observe(fixture)
        return R.stage(self.catalogue_dir, self.active, observations, snapshots, **kwargs)

    def plan(self, catalogue, plan_id):
        return next(p for p in catalogue["plans"] if p["id"] == plan_id)


class SourceParsing(CatalogueCase):
    def test_the_source_register_is_pinned_with_the_anchor(self):
        pinned = json.loads((FIXTURES / "anchor" / "sources.json").read_text(encoding="utf-8"))
        self.assertEqual(self.register["sources"], pinned["sources"])
        self.assertEqual(sorted(s["id"] for s in self.register["sources"] if s.get("parsed")),
                         ["commandcode-pricing", "huggingface-pricing", "kilocode-pricing",
                          "ollama-pricing", "opencode-go-plan"])

    def test_a_fixture_snapshot_records_what_was_read(self):
        snapshots, observations = self.observe("baseline")
        self.assertEqual(len(snapshots), 2, "the two fixture-backed sources")
        for snapshot in snapshots:
            self.assertEqual(snapshot["status"], "fixture")
            self.assertEqual(snapshot["http_status"], 200)
            self.assertRegex(snapshot["sha256"], r"^[0-9a-f]{64}$")
        go = next(o for o in observations if o["family"] == "opencode-go")
        self.assertTrue(go["usable"])
        self.assertEqual({p["id"] for p in go["plans"]},
                         {"opencode-go.go", "opencode-go.go-plus", "opencode-go.go-teams"})
        self.assertEqual(next(p for p in go["plans"] if p["id"] == "opencode-go.go")["price"]["amount"], 10.0)

    def test_a_missing_fixture_is_unusable_not_empty(self):
        snapshot = S.fetch({"id": "nope", "url": "https://example.invalid"}, offline_dir=FIXTURES / "baseline")
        self.assertEqual(snapshot["status"], "missing_fixture")
        observation = S.observe(snapshot, {"id": "nope", "family": "x", "adapter": "opencode_go"})
        self.assertFalse(observation["usable"])
        self.assertIn("source not read", observation["notes"][0])

    def test_a_page_without_a_parser_is_reported_for_manual_review(self):
        snapshot = {"status": "fixture", "body": "| a | b |", "retrieved_at": "x", "http_status": 200, "sha256": "s"}
        observation = S.observe(snapshot, {"id": "huggingface-pricing", "family": "huggingface", "adapter": "manual"})
        self.assertFalse(observation["usable"])
        self.assertIn("review by hand", observation["notes"][0])

    def test_a_not_fetched_source_is_skipped_without_inventing_a_value(self):
        snapshot = S.fetch({"id": "xai-supergrok", "url": "https://x.ai/grok", "status": "not_fetched"})
        self.assertEqual(snapshot["status"], "not_fetched")
        self.assertIsNone(snapshot["sha256"])
        self.assertEqual(snapshot["body"], "")


class Diffing(CatalogueCase):
    def test_the_approved_catalogue_matches_its_own_sources(self):
        _, observations = self.observe("baseline")
        report = R.diff_report(observations, self.active)
        self.assertEqual(report["changes"], [])
        self.assertEqual(report["blocking"], [])

    def test_a_price_change_is_material_and_blocks_activation(self):
        _, observations = self.observe("demo-change")
        report = R.diff_report(observations, self.active)
        keys = [c["key"] for c in report["changes"]]
        self.assertIn("price_changed:opencode-go.go", keys)
        change = next(c for c in report["changes"] if c["key"] == "price_changed:opencode-go.go")
        self.assertEqual(change["materiality"], "material")
        self.assertEqual(change["before"]["amount"], 10.0)
        self.assertEqual(change["after"]["amount"], 12.0)
        self.assertIn("price_changed:opencode-go.go", report["blocking"])
        self.assertTrue(report["requires_owner"])
        self.assertEqual(change["evidence"]["source_id"], "opencode-go-plan")

    def test_a_plan_missing_from_a_complete_source_is_a_material_removal(self):
        _, observations = self.observe("demo-reject")
        self.assertTrue(next(o for o in observations if o["family"] == "commandcode")["complete"])
        report = R.diff_report(observations, self.active)
        removal = next(c for c in report["changes"] if c["key"] == "plan_removed:commandcode.team-pro")
        self.assertEqual(removal["materiality"], "material")

    def test_a_plan_missing_from_an_incomplete_source_is_ambiguous(self):
        _, observations = self.observe("baseline")
        for observation in observations:
            observation["complete"] = False
        report = R.diff_report([{**observations[0], "plans": []}], self.active)
        self.assertTrue(report["changes"])
        self.assertTrue(all(c["materiality"] == "ambiguous" for c in report["changes"]))
        self.assertIn("may be incomplete", report["changes"][0]["summary"])

    def test_a_retired_plan_is_not_reported_as_removed(self):
        _, observations = self.observe("baseline")
        cline = next(p for p in self.active["plans"] if p["id"] == "cline-pass.standard")
        self.assertEqual(cline["verification"]["status"], "retired")
        families = {o["family"] for o in observations}
        self.assertNotIn("cline-pass", families)
        keys = [c["key"] for c in R.diff_report(observations, self.active)["changes"]]
        self.assertNotIn("plan_removed:cline-pass.standard", keys)


class ApprovedAncestryCase(CatalogueCase):
    """A copied catalogue with explicit approval, for activation tests."""

    def setUp(self):
        super().setUp()
        seed_approved_ancestry(self.catalogue_dir)


class StagingAndApproval(ApprovedAncestryCase):
    def test_staging_writes_a_revision_and_leaves_the_active_catalogue_alone(self):
        before = (self.catalogue_dir / "plans.json").read_bytes()
        revision = self.stage("demo-change", note="october review")
        self.assertEqual(revision["status"], "staged")
        self.assertEqual(revision["base_version"], "2026-11-06.1")
        self.assertEqual(revision["proposed_version"], "2026-11-06.2")
        self.assertTrue((self.catalogue_dir / "revisions" / f"{revision['revision_id']}.json").exists())
        self.assertEqual((self.catalogue_dir / "plans.json").read_bytes(), before,
                         "staging must not touch the active catalogue")

    def test_validation_blocks_until_every_material_change_is_decided(self):
        revision = self.stage("demo-change")
        problems = R.validate(revision, self.active)
        self.assertTrue(any("no decision recorded" in p for p in problems))
        approved = R.approve(self.catalogue_dir, revision["revision_id"],
                             {"price_changed:opencode-go.go": "accept",
                              "price_changed:opencode-go.go-plus": "accept"},
                             by="reviewer")
        self.assertEqual(approved["status"], "approved")
        self.assertTrue(approved["validation"]["ok"], approved["validation"]["problems"])
        self.assertEqual(approved["approvals"][0]["by"], "reviewer")

    def test_an_unrelated_decision_key_is_refused(self):
        revision = self.stage("demo-change")
        with self.assertRaises(ValueError):
            R.approve(self.catalogue_dir, revision["revision_id"], {"price_changed:nope": "accept"},
                      by="reviewer")

    def test_an_approval_needs_a_named_approver(self):
        revision = self.stage("demo-change")
        with self.assertRaises(ValueError):
            R.approve(self.catalogue_dir, revision["revision_id"], {}, by="")

    def test_activation_refuses_while_a_material_change_is_undecided(self):
        revision = self.stage("demo-change")
        with self.assertRaises(ValueError) as ctx:
            R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")
        self.assertIn("no decision recorded", str(ctx.exception))


class Activation(ApprovedAncestryCase):
    def _approve(self, fixture, decisions, note=""):
        revision = self.stage(fixture, note=note)
        return R.approve(self.catalogue_dir, revision["revision_id"], decisions, by="reviewer",
                         catalogue=self.active)

    def record_path(self, revision):
        return self.catalogue_dir / "revisions" / f"{revision['revision_id']}.json"

    @contextmanager
    def catalogue_sync_fails(self):
        """Make only the *catalogue* directory fsync fail, as a real one would.

        Patching the writer instead would prove nothing: ``atomic_writer`` wraps
        a failing directory sync in ``AtomicWriteUncertain`` itself, and recovery
        calls ``sync_parent_directory`` directly. Scoping the failure to
        ``catalogue_dir`` leaves the record and journal writes (which sync
        ``revisions/`` and ``revision-status/``) unaffected, so the fixture
        reproduces the real crash window rather than a synthetic raise.
        """
        real = R.sync_parent_directory

        def sync(directory):
            if Path(directory) == self.catalogue_dir:
                raise OSError(errno.EIO, "simulated directory sync failure")
            return real(directory)

        with mock.patch("wolfmark_ledger.atomic_file.sync_parent_directory", side_effect=sync), \
                mock.patch.object(R, "sync_parent_directory", side_effect=sync):
            yield

    def test_activation_applies_accepted_changes_and_keeps_rejected_ones(self):
        revision = self._approve("demo-change", {"price_changed:opencode-go.go": "accept",
                                                 "price_changed:opencode-go.go-plus": "reject"})
        result = R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")
        self.assertTrue(result["activated"])
        self.assertEqual(result["to_version"], "2026-11-06.2")
        updated = M.load_plan_catalogue(self.catalogue_dir / "plans.json")
        self.assertEqual(self.plan(updated, "opencode-go.go")["price"]["amount"], 12.0)
        self.assertEqual(self.plan(updated, "opencode-go.go-plus")["price"]["amount"], 40.0,
                         "a rejected change keeps the approved value")
        self.assertEqual(self.plan(updated, "opencode-go.go")["verification"]["source_id"], "opencode-go-plan")

    def test_activation_archives_the_outgoing_version(self):
        revision = self._approve("demo-change", {"price_changed:opencode-go.go": "accept",
                                                 "price_changed:opencode-go.go-plus": "accept"})
        R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")
        archived = list((self.catalogue_dir / "history").glob("plans-*.json"))
        self.assertEqual(len(archived), 1)
        restored = M.load_plan_catalogue(archived[0])
        self.assertEqual(restored["catalogue_version"], "2026-11-06.1")
        self.assertEqual(self.plan(restored, "opencode-go.go")["price"]["amount"], 10.0)

    def test_a_dry_run_changes_nothing(self):
        revision = self._approve("demo-change", {"price_changed:opencode-go.go": "accept",
                                                 "price_changed:opencode-go.go-plus": "accept"})
        before = (self.catalogue_dir / "plans.json").read_bytes()
        result = R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer", dry_run=True)
        self.assertFalse(result["activated"])
        self.assertIn("candidate", result)
        self.assertEqual((self.catalogue_dir / "plans.json").read_bytes(), before)

    def test_a_partially_committed_record_publication_restores_the_approval(self):
        """The record replaces, then its projection publication fails.

        The catalogue never moves, but the record now says ``activated``, so a
        plain retry is refused as "revision is activated, not approved". The
        recovery boundary must therefore include the record publication, not
        just the catalogue write.
        """
        revision = self._approve("demo-change", {"price_changed:opencode-go.go": "accept",
                                                 "price_changed:opencode-go.go-plus": "accept"})
        before = (self.catalogue_dir / "plans.json").read_bytes()
        record_path = self.catalogue_dir / "revisions" / f"{revision['revision_id']}.json"
        real_write_revision = R._write_revision
        real_plain = R._write_plain_json

        def fail_on_projection(target, payload):
            # Let the record commit, then fail its projection exactly once.
            if Path(target).name == record_path.name and Path(target).parent.name == "revision-status":
                raise OSError("simulated projection publication failure")
            return real_plain(target, payload)

        with mock.patch.object(R, "_write_plain_json", side_effect=fail_on_projection):
            with self.assertRaises(OSError):
                R._write_revision(record_path, dict(R.load_revision(self.catalogue_dir,
                                                                    revision["revision_id"]),
                                                    status="activated"))
        committed = json.loads(record_path.read_text())
        self.assertEqual(committed["status"], "activated",
                         "the fixture must reproduce the half-committed state")

        # Now the real path: activation must recover rather than refuse its own retry.
        R._write_revision(record_path, revision)  # reset to the approved record
        def fail_on_projection_during_activation(target, payload):
            if Path(target).name == record_path.name and Path(target).parent.name == "revision-status":
                raise OSError("simulated projection publication failure")
            return real_plain(target, payload)

        with mock.patch.object(R, "_write_plain_json", side_effect=fail_on_projection_during_activation):
            with self.assertRaises(OSError):
                R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")
        self.assertEqual((self.catalogue_dir / "plans.json").read_bytes(), before,
                         "the catalogue must not move when the record publication fails")

        retry = R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")
        self.assertTrue(retry["activated"], "the retry must not be refused by our own half-write")
        self.assertEqual(json.loads(record_path.read_text())["status"], "activated")

    def test_atomic_write_uncertain_after_replacement_is_not_success(self):
        """A directory fsync that fails does not confirm the replacement.

        ``atomic_writer`` replaces the file and then fsyncs the directory,
        raising ``AtomicWriteUncertain`` when that sync fails — so the bytes are
        visible but a crash can still lose the rename. Activation must not report
        success, must not rewrite the record it already published, and must keep
        the journal so the next attempt can tell this state from a pair that
        never published. The failure is injected as a real one, not by raising
        from a successful write.
        """
        revision = self._approve("demo-change", {"price_changed:opencode-go.go": "accept",
                                                 "price_changed:opencode-go.go-plus": "accept"})
        target = self.catalogue_dir / "plans.json"
        before = target.read_bytes()

        with self.catalogue_sync_fails():
            with self.assertRaises(AtomicWriteUncertain):
                R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")

        self.assertNotEqual(target.read_bytes(), before,
                            "the fixture must really have replaced the catalogue")
        record = R.load_revision(self.catalogue_dir, revision["revision_id"])
        self.assertEqual(record["status"], "activated",
                         "the record already describes the bytes on disk; rewriting it "
                         "would unlink a valid projection for no gain")
        self.assertTrue((self.catalogue_dir / "revisions"
                         / R.ACTIVATION_JOURNAL).exists(),
                        "the journal survives an unconfirmed rename")

        # The retry must not claim success while the sync still fails either.
        with self.catalogue_sync_fails():
            with self.assertRaises(OSError) as ctx:
                R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")
        self.assertIn("durable", str(ctx.exception),
                      "recovery confirms the rename before returning success")
        self.assertTrue((self.catalogue_dir / "revisions"
                         / R.ACTIVATION_JOURNAL).exists(),
                        "a failed recovery sync keeps the journal")

        # Once the filesystem behaves, the same retry completes the pair.
        result = R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")
        self.assertTrue(result["activated"])
        self.assertIn("recovered", result)
        record = R.load_revision(self.catalogue_dir, revision["revision_id"])
        self.assertEqual(record["status"], "activated")
        self.assertEqual(record["active_catalogue_sha256"],
                         hashlib.sha256(target.read_bytes()).hexdigest())
        self.assertFalse((self.catalogue_dir / "revisions"
                          / R.ACTIVATION_JOURNAL).exists(),
                         "the journal is cleared once the pair agrees")

    def test_approve_cannot_overwrite_a_record_activated_meanwhile(self):
        """The status is re-read under the write lock, not just at entry.

        Sequence: ``approve`` loads an ``approved`` record, activation finishes
        and publishes ``activated``, then ``approve`` writes. Without the
        re-read its stale copy lands on top of the published record and the live
        catalogue loses the evidence the approval contract checks.
        """
        revision = self._approve("demo-change", {"price_changed:opencode-go.go": "accept",
                                                 "price_changed:opencode-go.go-plus": "accept"})
        stale = R.load_revision(self.catalogue_dir, revision["revision_id"])
        self.assertEqual(stale["status"], "approved")
        R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")
        real = R.load_revision
        seen = []

        def racy(catalogue_dir, revision_id):
            seen.append(1)
            if len(seen) == 1:
                return dict(stale)          # what approve saw before activation
            return real(catalogue_dir, revision_id)

        with mock.patch.object(R, "load_revision", side_effect=racy):
            with self.assertRaises(ValueError) as ctx:
                R.approve(self.catalogue_dir, revision["revision_id"],
                          {"price_changed:opencode-go.go": "accept"}, by="reviewer")
        self.assertIn("not approvable", str(ctx.exception))
        self.assertEqual(real(self.catalogue_dir, revision["revision_id"])["status"],
                         "activated", "the published record is untouched")

    def test_activation_refuses_a_record_that_changed_while_it_validated(self):
        """The mirror image: activation must not publish over a newer decision.

        It validates the record, then publishes it later. If an approval landed
        in between, the activated record would carry decisions this activation
        never checked.
        """
        revision = self._approve("demo-change", {"price_changed:opencode-go.go": "accept",
                                                 "price_changed:opencode-go.go-plus": "accept"})
        before = (self.catalogue_dir / "plans.json").read_bytes()
        real_read = R._read_record_with_identity

        def changed(path):
            payload, identity = real_read(path)
            if Path(path).name == f"{revision['revision_id']}.json":
                payload = {**payload, "decisions": {"price_changed:opencode-go.go": "reject"}}
            return payload, identity

        with mock.patch.object(R, "_read_record_with_identity", side_effect=changed):
            with self.assertRaises(ValueError) as ctx:
                R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")
        self.assertIn("changed while it was being activated", str(ctx.exception))
        self.assertEqual((self.catalogue_dir / "plans.json").read_bytes(), before,
                         "nothing was published")
        self.assertFalse((self.catalogue_dir / "revisions" / R.ACTIVATION_JOURNAL).exists(),
                         "and no journal is left behind")
        self.assertEqual(R.load_revision(self.catalogue_dir, revision["revision_id"])["status"],
                         "approved", "the revision is still approvable")
    def test_recovery_keeps_a_newer_approval_than_the_journal_snapshot(self):
        """A decision taken after the interruption outranks the journal.

        If activation stopped before the activated record was written, the
        revision is still ``approved`` and a reviewer may legitimately change a
        decision. Restoring the journal's snapshot would silently discard it and
        then build the catalogue from the decision the journal happened to
        remember.
        """
        revision = self._approve("demo-change", {"price_changed:opencode-go.go": "accept",
                                                 "price_changed:opencode-go.go-plus": "accept"})
        record_path = self.record_path(revision)
        target = self.catalogue_dir / "plans.json"
        base_bytes = target.read_bytes()
        dry = R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer", dry_run=True)
        candidate_bytes = R.serialised_bytes(dry["candidate"])
        activated = {**revision, "status": "activated", "applied_version": dry["to_version"],
                     "active_catalogue_sha256": hashlib.sha256(candidate_bytes).hexdigest()}
        # The interruption happened *before* the activated record was written, so
        # the record on disk is still the approved one the journal snapshots.
        R._journal_write(R._journal_path(self.catalogue_dir), {
            "revision_id": revision["revision_id"],
            "active_catalogue_sha256": activated["active_catalogue_sha256"],
            "previous": dict(revision), "activated": activated,
        })
        self.assertEqual(target.read_bytes(), base_bytes)
        self.assertEqual(R.load_revision(self.catalogue_dir, revision["revision_id"])["status"],
                         "approved")

        # The reviewer changes their mind after the interruption.
        changed = R.approve(self.catalogue_dir, revision["revision_id"],
                            {"price_changed:opencode-go.go": "reject",
                             "price_changed:opencode-go.go-plus": "accept"},
                            by="reviewer", catalogue=self.active)
        self.assertEqual(changed["status"], "approved")

        result = R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")
        self.assertTrue(result["activated"])
        record = R.load_revision(self.catalogue_dir, revision["revision_id"])
        self.assertEqual(record["decisions"]["price_changed:opencode-go.go"], "reject",
                         "the reviewer's newer decision survives recovery")
        # And the catalogue was built from it: the rejected plan kept its value
        # while the still-accepted one moved.
        active = {p["id"]: p for p in json.loads(target.read_text())["plans"]}
        before = {p["id"]: p for p in json.loads(base_bytes)["plans"]}
        rejected = "opencode-go.go"
        accepted = "opencode-go.go-plus"
        self.assertEqual(active[rejected].get("price"), before[rejected].get("price"),
                         "the rejected change must not have been applied")
        self.assertNotEqual(active[accepted].get("price"), before[accepted].get("price"),
                            "the accepted change must have been applied")

    def test_dry_run_is_read_only_with_a_pending_journal(self):
        """A preview must not resolve an interrupted activation."""
        revision = self._approve("demo-change", {"price_changed:opencode-go.go": "accept",
                                                 "price_changed:opencode-go.go-plus": "accept"})
        record_path = self.record_path(revision)
        target = self.catalogue_dir / "plans.json"
        base_bytes = target.read_bytes()
        dry = R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer", dry_run=True)
        candidate_bytes = R.serialised_bytes(dry["candidate"])
        activated = {**revision, "status": "activated", "applied_version": dry["to_version"],
                     "active_catalogue_sha256": hashlib.sha256(candidate_bytes).hexdigest()}
        R._journal_write(R._journal_path(self.catalogue_dir), {
            "revision_id": revision["revision_id"],
            "active_catalogue_sha256": activated["active_catalogue_sha256"],
            "previous": dict(revision), "activated": activated,
        })
        record_before = record_path.read_bytes()

        with self.assertRaises(ValueError) as ctx:
            R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer", dry_run=True)
        self.assertIn("before a preview", str(ctx.exception))
        self.assertEqual(target.read_bytes(), base_bytes, "the catalogue is untouched")
        self.assertEqual(record_path.read_bytes(), record_before, "and so is the record")
        self.assertTrue(R._journal_path(self.catalogue_dir).exists(),
                        "the journal still marks the unresolved activation")
        self.assertEqual(R.load_revision(self.catalogue_dir, revision["revision_id"])["status"],
                         "approved", "the preview restored nothing")

    def test_completing_another_revisions_activation_is_not_reported_as_this_one(self):
        """Activating B while A's journal commits must not print success for B."""
        first = self._approve("demo-change", {"price_changed:opencode-go.go": "accept",
                                             "price_changed:opencode-go.go-plus": "accept"})
        target = self.catalogue_dir / "plans.json"
        dry = R.activate(self.catalogue_dir, first["revision_id"], by="reviewer", dry_run=True)
        candidate_bytes = R.serialised_bytes(dry["candidate"])
        activated = {**first, "status": "activated", "applied_version": dry["to_version"],
                     "active_catalogue_sha256": hashlib.sha256(candidate_bytes).hexdigest()}
        R._journal_write(R._journal_path(self.catalogue_dir), {
            "revision_id": first["revision_id"],
            "active_catalogue_sha256": activated["active_catalogue_sha256"],
            "previous": dict(first), "activated": activated,
        })
        R._write_revision(self.record_path(first), activated)
        R._write_bytes_atomic(target, candidate_bytes)      # the pair the journal describes
        second = self.stage("demo-change", note="later")

        with self.assertRaises(ValueError) as ctx:
            R.activate(self.catalogue_dir, second["revision_id"], by="reviewer")
        message = str(ctx.exception)
        self.assertIn(first["revision_id"], message, "the completed revision is named")
        self.assertIn("was not activated", message)
        self.assertEqual(R.load_revision(self.catalogue_dir, second["revision_id"])["status"],
                         "staged", "the caller's revision is untouched")

    def test_lock_order_is_catalogue_then_revision(self):
        """Both orders are used, so they must agree or the two deadlock.

        Activation needs the catalogue lock and, through recovery and the record
        publication, a revision lock. Rollback takes the catalogue lock first.
        A retry of A holding A's revision lock while waiting for the catalogue,
        against an activation of B holding the catalogue and reaching for A,
        is the deadlock this ordering prevents.
        """
        revision = self._approve("demo-change", {"price_changed:opencode-go.go": "accept",
                                                 "price_changed:opencode-go.go-plus": "accept"})
        order = []
        real_locked = R._locked
        real_revision = R._revision_write_lock

        def note_locked(path):
            order.append("catalogue")
            return real_locked(path)

        def note_revision(path):
            order.append("revision")
            return real_revision(path)

        with mock.patch.object(R, "_locked", side_effect=note_locked), \
                mock.patch.object(R, "_revision_write_lock", side_effect=note_revision):
            R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")

        self.assertGreaterEqual(len(order), 2)
        self.assertEqual(order[:2], ["catalogue", "revision"],
                         "the catalogue lock is taken before any revision lock")

    def test_rollback_resolves_a_pending_activation_first(self):
        """Archiving a half-published candidate would strand its approval."""
        revision = self._approve("demo-change", {"price_changed:opencode-go.go": "accept",
                                                 "price_changed:opencode-go.go-plus": "accept"})
        target = self.catalogue_dir / "plans.json"
        done = R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")
        base_version = done["from_version"]
        archived = self.catalogue_dir / "history" / f"plans-{base_version}.json"
        self.assertTrue(archived.exists(), "the activation archived the base catalogue")
        # Leave the marker a directory-sync failure would have left behind: the
        # catalogue and its record already agree, only the journal survived.
        served = target.read_bytes()
        R._journal_write(R._journal_path(self.catalogue_dir), {
            "revision_id": revision["revision_id"], "from_version": base_version,
            "to_version": done["to_version"], "changes": done["changes"],
            "active_catalogue_sha256": hashlib.sha256(served).hexdigest(),
            "previous": dict(revision),
            "activated": R.load_revision(self.catalogue_dir, revision["revision_id"]),
        })

        with self.assertRaises(ValueError) as ctx:
            R.rollback(self.catalogue_dir, base_version, by="reviewer")
        self.assertIn("interrupted activation was completed", str(ctx.exception))
        self.assertEqual(target.read_bytes(), served,
                         "the refusal changed no catalogue bytes")
        # The pair is now resolved, so a second rollback is safe.
        self.assertFalse(R._journal_path(self.catalogue_dir).exists())
        result = R.rollback(self.catalogue_dir, base_version, by="reviewer")
        self.assertTrue(result["rolled_back"])
        self.assertEqual(target.read_bytes(), archived.read_bytes())

    def test_clearing_the_journal_syncs_its_directory(self):
        """The marker removal must be as durable as the publications it follows.

        Otherwise a crash resurrects a journal for a pair that already agrees,
        and the next attempt reports a "recovered" activation that never
        happened.
        """
        revision = self._approve("demo-change", {"price_changed:opencode-go.go": "accept",
                                                 "price_changed:opencode-go.go-plus": "accept"})
        calls = []
        real = R.sync_parent_directory

        def note(directory):
            calls.append(Path(directory))
            return real(directory)

        with mock.patch.object(R, "sync_parent_directory", side_effect=note):
            R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")
        self.assertIn(self.catalogue_dir / "revisions", calls,
                      "removing the journal is followed by a directory sync")

    def test_a_resurrected_journal_replays_without_changing_anything(self):
        """Clearing is synced, but a replay must be harmless if it happens.

        A crash that resurrects a cleared marker is survivable only because the
        replay is idempotent: the pair already agrees, so completing it changes
        no bytes and reports the same revision.
        """
        revision = self._approve("demo-change", {"price_changed:opencode-go.go": "accept",
                                                 "price_changed:opencode-go.go-plus": "accept"})
        done = R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")
        target = self.catalogue_dir / "plans.json"
        served = target.read_bytes()
        record_before = self.record_path(revision).read_bytes()
        journal = R._journal_path(self.catalogue_dir)
        self.assertFalse(journal.exists())
        # Recreate the marker exactly as a failed directory sync could.
        R._journal_write(journal, {
            "revision_id": revision["revision_id"], "from_version": done["from_version"],
            "to_version": done["to_version"], "changes": done["changes"],
            "active_catalogue_sha256": hashlib.sha256(served).hexdigest(),
            "previous": dict(revision),
            "activated": R.load_revision(self.catalogue_dir, revision["revision_id"]),
        })

        replay = R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")
        self.assertTrue(replay["activated"])
        self.assertEqual(replay["revision_id"], revision["revision_id"])
        self.assertIn("recovered", replay)
        self.assertEqual(target.read_bytes(), served, "no bytes changed")
        self.assertEqual(self.record_path(revision).read_bytes(), record_before)
        self.assertFalse(journal.exists())
    def test_rollback_refuses_a_record_it_cannot_make_visible(self):
        """Rollback has the same ordering requirement as activation.

        It archives the outgoing catalogue and then replaces ``plans.json``. If
        the status directory cannot be prepared, doing that after the swap would
        leave the previous catalogue live with a record saying it was rolled
        back — and no projection the observer can read. Asserted on ordering.
        """
        revision = self._approve("demo-change", {"price_changed:opencode-go.go": "accept",
                                                 "price_changed:opencode-go.go-plus": "accept"})
        R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")
        archived = sorted(p.stem.removeprefix("plans-")
                          for p in (self.catalogue_dir / "history").glob("plans-*.json"))
        self.assertTrue(archived, "activation must archive the outgoing catalogue")
        before = (self.catalogue_dir / "plans.json").read_bytes()
        history_before = sorted(p.name for p in (self.catalogue_dir / "history").iterdir())
        order = []

        def refuse(catalogue_dir, **kwargs):
            order.append("observer-access")
            raise PermissionError("simulated: revision-status is not ours")

        real_archive = R._ensure_archive
        real_write = R._write_bytes_atomic

        def archive(history, version, raw):
            order.append("archive")
            return real_archive(history, version, raw)

        def write(path, data):
            order.append("catalogue")
            return real_write(path, data)

        with mock.patch.object(R, "_ensure_observer_access", side_effect=refuse), \
                mock.patch.object(R, "_ensure_archive", side_effect=archive), \
                mock.patch.object(R, "_write_bytes_atomic", side_effect=write):
            with self.assertRaises(PermissionError):
                R.rollback(self.catalogue_dir, archived[0], by="reviewer")

        self.assertEqual(order, ["observer-access"],
                         "observer access must be prepared before anything is written")
        self.assertEqual((self.catalogue_dir / "plans.json").read_bytes(), before,
                         "the catalogue is untouched when preparation fails")
        self.assertEqual(sorted(p.name for p in (self.catalogue_dir / "history").iterdir()),
                         history_before, "and nothing was archived")
        self.assertEqual(R.load_revision(self.catalogue_dir, revision["revision_id"])["status"],
                         "activated", "the revision is still activated, so rollback is retryable")

    def test_backfill_withholds_traversal_when_records_stay_readable(self):
        """A failed mode repair must not admit the observer anyway.

        Narrowing can fail (immutable record, wrong owner, read-only filesystem).
        The safe outcome is an unsearchable ``revisions/``: the observer reports
        every projection missing, which is honest, rather than being let into a
        directory of records any local account could open.
        """
        if os.name != "posix":
            return
        self.stage("demo-change")
        revisions = self.catalogue_dir / "revisions"
        os.chmod(revisions, 0o700)
        real = R._repair_legacy_record_modes

        def refuses(catalogue_dir):
            raise PermissionError("simulated: record mode repair refused")

        with mock.patch.object(R, "_repair_legacy_record_modes", side_effect=refuses):
            result = R.backfill_revision_status(self.catalogue_dir)
        self.assertGreater(result["failed"], 0, "the failure is reported")
        self.assertEqual(revisions.stat().st_mode & 0o777, 0o700,
                         "no traversal is granted while records may be readable")
        # And once the repair works, the same call grants it.
        R.backfill_revision_status(self.catalogue_dir)
        self.assertEqual(revisions.stat().st_mode & 0o777, R.REVISIONS_DIR_MODE)
    def test_atomic_write_uncertain_without_replacement_rolls_back(self):
        revision = self._approve("demo-change", {"price_changed:opencode-go.go": "accept",
                                                 "price_changed:opencode-go.go-plus": "accept"})
        target = self.catalogue_dir / "plans.json"
        before = target.read_bytes()
        real_write = R._write_bytes_atomic

        def fail_only_for_catalogue(path, data):
            if Path(path) == target:
                raise AtomicWriteUncertain("simulated failure before replacement")
            return real_write(path, data)

        with mock.patch.object(R, "_write_bytes_atomic", side_effect=fail_only_for_catalogue):
            with self.assertRaises(AtomicWriteUncertain):
                R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")
        self.assertEqual(target.read_bytes(), before)
        retry = R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")
        self.assertTrue(retry["activated"], "a clean retry must still work")

    def test_activation_record_is_published_before_the_catalogue_moves(self):
        """A failed record write must not publish prices with no approval record.

        The projection publication can fail (a status directory the process does
        not own, a full disk). If it ran after ``plans.json``, the new catalogue
        would be live while the revision still read ``approved``, and no retry
        could recover because the base version would already have moved.
        """
        revision = self._approve("demo-change", {"price_changed:opencode-go.go": "accept",
                                                 "price_changed:opencode-go.go-plus": "accept"})
        before = (self.catalogue_dir / "plans.json").read_bytes()
        record_path = self.catalogue_dir / "revisions" / f"{revision['revision_id']}.json"
        real_write = R._write_plain_json

        def fail_for_record(target, payload):
            # The record itself never commits, so the recovery path has nothing
            # half-written to undo and the catalogue must stay untouched.
            if Path(target) == record_path:
                raise OSError("simulated publication failure")
            return real_write(target, payload)

        with mock.patch.object(R, "_write_plain_json", side_effect=fail_for_record):
            with self.assertRaises(OSError):
                R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")
        self.assertEqual((self.catalogue_dir / "plans.json").read_bytes(), before,
                         "a record failure leaves the active catalogue untouched")
        self.assertEqual(R.load_revision(self.catalogue_dir, revision["revision_id"])["status"],
                         "approved", "the revision is still approved and retryable")

    def test_a_failed_catalogue_write_restores_the_approval_record(self):
        revision = self._approve("demo-change", {"price_changed:opencode-go.go": "accept",
                                                 "price_changed:opencode-go.go-plus": "accept"})
        before = (self.catalogue_dir / "plans.json").read_bytes()
        target = self.catalogue_dir / "plans.json"
        real_write = R._write_bytes_atomic

        def fail_for_catalogue(path, data):
            if Path(path) == target:
                raise OSError("simulated catalogue write failure")
            return real_write(path, data)

        with mock.patch.object(R, "_write_bytes_atomic", side_effect=fail_for_catalogue):
            with self.assertRaises(OSError):
                R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")
        self.assertEqual(target.read_bytes(), before)
        record = R.load_revision(self.catalogue_dir, revision["revision_id"])
        self.assertEqual(record["status"], "approved",
                         "the rolled-back record must not claim a version that is not live")
        # The retry path works, which is the property the ordering exists for.
        result = R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")
        self.assertTrue(result["activated"])

    def test_activation_refuses_a_record_it_cannot_make_visible(self):
        """Preparation must fail *before* the archive or the catalogue swap.

        A status directory this process cannot create or chmod leaves the new
        catalogue live with no record of who approved it if the failure comes
        after the swap. Asserted on ordering, not just on the raise: the old
        code also called this helper, only too late.
        """
        revision = self._approve("demo-change", {"price_changed:opencode-go.go": "accept",
                                                 "price_changed:opencode-go.go-plus": "accept"})
        before = (self.catalogue_dir / "plans.json").read_bytes()
        order = []

        def refuse(catalogue_dir):
            order.append("status-dir")
            raise PermissionError("simulated: revision-status is not ours")

        real_archive = R._ensure_archive
        real_write = R._write_bytes_atomic

        def archive(history, version, raw):
            order.append("archive")
            return real_archive(history, version, raw)

        def write(path, data):
            order.append("catalogue")
            return real_write(path, data)

        with mock.patch.object(R, "_ensure_status_dir", side_effect=refuse), \
                mock.patch.object(R, "_ensure_archive", side_effect=archive), \
                mock.patch.object(R, "_write_bytes_atomic", side_effect=write):
            with self.assertRaises(PermissionError):
                R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")
        self.assertEqual(order, ["status-dir"],
                         "preparation must fail before anything is replaced")
        self.assertEqual((self.catalogue_dir / "plans.json").read_bytes(), before,
                         "the catalogue is untouched when preparation fails")
        self.assertEqual(R.load_revision(self.catalogue_dir, revision["revision_id"])["status"],
                         "approved", "and the revision is still approvable")

    def test_approve_cannot_demote_an_activated_revision(self):
        """A live catalogue's approval evidence must not be rewritten.

        ``approve`` used to load any record and write it back with this call's
        status, so a concurrent approval during activation could turn a
        published record into ``approved`` — and the approval contract then
        refuses the served catalogue.
        """
        revision = self._approve("demo-change", {"price_changed:opencode-go.go": "accept",
                                                 "price_changed:opencode-go.go-plus": "accept"})
        R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")
        with self.assertRaises(ValueError) as ctx:
            R.approve(self.catalogue_dir, revision["revision_id"],
                      {"price_changed:opencode-go.go": "accept"}, by="reviewer")
        self.assertIn("not approvable", str(ctx.exception))
        self.assertEqual(R.load_revision(self.catalogue_dir, revision["revision_id"])["status"],
                         "activated", "the published record is untouched")
        # Staged revisions are still approvable, which is the normal path.
        fresh = self.stage("demo-change")
        approved = R.approve(self.catalogue_dir, fresh["revision_id"],
                             {"price_changed:opencode-go.go": "accept",
                              "price_changed:opencode-go.go-plus": "accept"},
                             by="reviewer", catalogue=self.active)
        self.assertEqual(approved["status"], "approved")

    def test_unknown_commit_state_outranks_the_uncertainty_branch(self):
        """Uncertain write *and* an unreadable catalogue: touch nothing.

        The two conditions together are the worst case — the replacement may or
        may not be live and cannot be inspected. Any record rewrite here would
        be a guess, so the record, its projection and the journal all survive
        and the caller is refused.
        """
        revision = self._approve("demo-change", {"price_changed:opencode-go.go": "accept",
                                                 "price_changed:opencode-go.go-plus": "accept"})
        target = self.catalogue_dir / "plans.json"
        record_path = self.record_path(revision)
        real_write = R._write_bytes_atomic
        published = {}

        def replace_then_raise(path, data):
            if Path(path) == target:
                # Capture the record exactly as this call published it, before
                # the catalogue write: that is the bytes recovery must not touch.
                published["record"] = record_path.read_bytes()
                real_write(path, data)
                raise AtomicWriteUncertain("simulated directory sync failure")
            return real_write(path, data)

        def unreadable(_target, _expected):
            return None

        with mock.patch.object(R, "_write_bytes_atomic", side_effect=replace_then_raise), \
                mock.patch.object(R, "_catalogue_holds", side_effect=unreadable):
            with self.assertRaises(AtomicWriteUncertain):
                R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")

        self.assertIn("record", published, "the fixture must reach the catalogue write")
        self.assertEqual(record_path.read_bytes(), published["record"],
                         "an unreadable catalogue means no decision: the record the "
                         "activation published is left exactly as it stands")
        self.assertEqual(R.load_revision(self.catalogue_dir, revision["revision_id"])["status"],
                         "activated", "and it is not rolled back on a failed read")
        self.assertTrue((self.catalogue_dir / "revisions" / R.ACTIVATION_JOURNAL).exists(),
                        "the journal is kept so a later attempt can resolve the pair")

    def test_interrupted_activation_is_completed_by_the_next_attempt(self):
        """A process killed between the two publications must be recoverable.

        Simulated by publishing the record and the candidate catalogue without
        clearing the journal, exactly as a process killed after the swap would
        leave them. The next attempt must *complete* the pair rather than be
        refused by the base-version guard it can no longer satisfy.
        """
        revision = self._approve("demo-change", {"price_changed:opencode-go.go": "accept",
                                                 "price_changed:opencode-go.go-plus": "accept"})
        record_path = self.record_path(revision)
        target = self.catalogue_dir / "plans.json"
        dry = R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer", dry_run=True)
        candidate_bytes = R.serialised_bytes(dry["candidate"])
        activated = {**revision, "status": "activated",
                     "applied_version": dry["to_version"],
                     "active_catalogue_sha256": hashlib.sha256(candidate_bytes).hexdigest(),
                     "activated_at": "2026-12-08T00:00:00+00:00", "activated_by": "reviewer",
                     "history": [*(revision.get("history") or []),
                                 {"action": "activated", "at": "2026-12-08T00:00:00+00:00",
                                  "by": "reviewer", "version": dry["to_version"]}]}
        R._journal_write(R._journal_path(self.catalogue_dir), {
            "revision_id": revision["revision_id"], "from_version": dry["from_version"],
            "to_version": dry["to_version"], "changes": dry["changes"],
            "active_catalogue_sha256": activated["active_catalogue_sha256"],
            "previous": dict(revision), "activated": activated,
        })
        R._write_revision(record_path, activated)   # the record half committed
        R._write_bytes_atomic(target, candidate_bytes)  # and so did the catalogue

        result = R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")
        self.assertTrue(result["activated"], "the next attempt completes the pair")
        self.assertIn("recovered", result)
        self.assertEqual(result["to_version"], dry["to_version"])
        self.assertEqual(R.load_revision(self.catalogue_dir, revision["revision_id"])["status"],
                         "activated")
        self.assertEqual(target.read_bytes(), candidate_bytes)
        self.assertFalse(R._journal_path(self.catalogue_dir).exists())

    def test_interrupted_activation_before_the_swap_is_rolled_back(self):
        """Killed after the record, before the catalogue: nothing was published."""
        revision = self._approve("demo-change", {"price_changed:opencode-go.go": "accept",
                                                 "price_changed:opencode-go.go-plus": "accept"})
        record_path = self.record_path(revision)
        before = (self.catalogue_dir / "plans.json").read_bytes()
        dry = R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer", dry_run=True)
        candidate_bytes = R.serialised_bytes(dry["candidate"])
        activated = {**revision, "status": "activated", "applied_version": dry["to_version"],
                     "active_catalogue_sha256": hashlib.sha256(candidate_bytes).hexdigest()}
        R._journal_write(R._journal_path(self.catalogue_dir), {
            "revision_id": revision["revision_id"], "active_catalogue_sha256":
                activated["active_catalogue_sha256"],
            "previous": dict(revision), "activated": activated,
        })
        R._write_revision(record_path, activated)

        result = R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")
        self.assertTrue(result["activated"], "the restored approval allows a clean retry")
        self.assertNotIn("recovered", result)
        self.assertEqual(R.load_revision(self.catalogue_dir, revision["revision_id"])["status"],
                         "activated")
        self.assertNotEqual(before, (self.catalogue_dir / "plans.json").read_bytes())
        self.assertFalse(R._journal_path(self.catalogue_dir).exists())

    def test_rollback_restores_the_archive(self):
        """Verify rollback restores the archive."""
        revision = self._approve("demo-change", {"price_changed:opencode-go.go": "accept",
                                                 "price_changed:opencode-go.go-plus": "accept"})
        R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")
        rolled = M.load_plan_catalogue(self.catalogue_dir / "plans.json")
        self.assertEqual(self.plan(rolled, "opencode-go.go")["price"]["amount"], 12.0)
        result = R.rollback(self.catalogue_dir, "2026-11-06.1", by="reviewer", reason="revert the trial price")
        self.assertTrue(result["rolled_back"])
        back = M.load_plan_catalogue(self.catalogue_dir / "plans.json")
        self.assertEqual(back["catalogue_version"], "2026-11-06.1")
        self.assertEqual(self.plan(back, "opencode-go.go")["price"]["amount"], 10.0)
        record = R.load_revision(self.catalogue_dir, result["revision_id"])
        self.assertEqual(record["status"], "rollback")
        self.assertEqual(record["history"][0]["reason"] if "reason" in record["history"][0] else
                         record["history"][0]["action"], "rollback")

    def test_a_rollback_to_a_missing_version_is_a_lookup_miss(self):
        with self.assertRaises(KeyError):
            R.rollback(self.catalogue_dir, "1999-01-01.1", by="reviewer")

    def test_rollback_refuses_to_overwrite_a_conflicting_archive(self):
        """Verify rollback refuses to overwrite a conflicting archive."""
        revision = self._approve("demo-change", {"price_changed:opencode-go.go": "accept",
                                                 "price_changed:opencode-go.go-plus": "accept"})
        R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")
        planted = dict(M.load_plan_catalogue(self.catalogue_dir / "plans.json"))
        planted["plans"] = [{**p, "price": {**p["price"], "amount": 999.0}}
                            if p["id"] == "opencode-go.go" else p for p in planted["plans"]]
        archive = self.catalogue_dir / "history" / "plans-2026-11-06.2.json"
        archive.write_text(json.dumps(planted, indent=2, sort_keys=True))
        before_active = (self.catalogue_dir / "plans.json").read_bytes()
        before_archive = archive.read_bytes()
        with self.assertRaises(ValueError):
            R.rollback(self.catalogue_dir, "2026-11-06.1", by="reviewer")
        self.assertEqual((self.catalogue_dir / "plans.json").read_bytes(), before_active)
        self.assertEqual(archive.read_bytes(), before_archive)

    def test_rollback_reuses_an_identical_archive(self):
        revision = self._approve("demo-change", {"price_changed:opencode-go.go": "accept",
                                                 "price_changed:opencode-go.go-plus": "accept"})
        R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")
        # Archives store the raw persisted bytes, so an identical archive is a
        # byte copy of the active catalogue — not the loader-normalised form.
        current = (self.catalogue_dir / "plans.json").read_bytes()
        (self.catalogue_dir / "history" / "plans-2026-11-06.2.json").write_bytes(current)
        result = R.rollback(self.catalogue_dir, "2026-11-06.1", by="reviewer")
        self.assertTrue(result["rolled_back"])

    def test_personal_fee_overrides_survive_activation_and_rollback(self):
        memberships = self.dir / "memberships.json"
        account = {
            "id": "opencode-go:default", "family": "opencode-go", "label": "Go",
            "route_slugs": ["opencode-go"], "credential_present": True, "identity": None,
            "identity_source": "provider_default_slot", "discovered_at": "2026-10-30T00:00:00Z",
            "plan_id": "opencode-go.go", "plan_hint": "Go", "fee_overrides": [
                {"id": "o1", "amount": 8.5, "currency": "GBP", "period": "month", "reason": "discount",
                 "effective_from": "2026-01-01T00:00:00Z", "recorded_at": "2026-10-30T00:00:00Z"}],
            "manual_exhaustions": [], "advanced": {"model_mapping": {}, "rate_override": {}},
        }
        store.save_account(account, memberships)
        before = memberships.read_bytes()
        revision = self._approve("demo-change", {"price_changed:opencode-go.go": "accept",
                                                 "price_changed:opencode-go.go-plus": "accept"})
        R.activate(self.catalogue_dir, revision["revision_id"], by="reviewer")
        R.rollback(self.catalogue_dir, "2026-11-06.1", by="reviewer")
        self.assertEqual(memberships.read_bytes(), before,
                         "a catalogue change must never rewrite a personal fee override")
        fee = M.resolve_fee(store.accounts_by_id(memberships)["opencode-go:default"],
                            M.load_plan_catalogue(self.catalogue_dir / "plans.json"))
        self.assertEqual(fee["basis"], "declared")
        self.assertEqual(fee["effective"]["amount"], 8.5)


class ActivationRoundTripTests(ApprovedAncestryCase):
    """Activation and rollback preserve the catalogue they were given."""

    def _activate_demo_change(self, catalogue=None):
        revision = self.stage("demo-change")
        R.approve(self.catalogue_dir, revision["revision_id"],
                  {"price_changed:opencode-go.go": "accept",
                   "price_changed:opencode-go.go-plus": "accept"},
                  by="reviewer")
        return R.activate(self.catalogue_dir, revision["revision_id"],
                          by="reviewer")

    def _account(self, plan_id, family, amount=None):
        overrides = []
        if amount is not None:
            overrides.append({"id": "o1", "amount": amount, "currency": "USD",
                              "period": "month", "reason": "custom",
                              "effective_from": "2026-01-01T00:00:00Z",
                              "recorded_at": "2026-11-01T00:00:00Z"})
        return {"id": f"{family}:demo", "family": family, "label": "Demo",
                "route_slugs": [family], "credential_present": True,
                "identity": None, "identity_source": "provider_default_slot",
                "discovered_at": "2026-10-30T00:00:00Z", "plan_id": plan_id,
                "plan_hint": None, "fee_overrides": overrides,
                "manual_exhaustions": [],
                "advanced": {"model_mapping": {}, "rate_override": {}}}

    def test_activation_preserves_existing_notes(self):
        before = json.loads(
            (self.catalogue_dir / "plans.json").read_text(encoding="utf-8"))["notes"]
        self.assertTrue(before, "the fixture catalogue carries notes")
        self._activate_demo_change()
        after = json.loads(
            (self.catalogue_dir / "plans.json").read_text(encoding="utf-8"))["notes"]
        self.assertEqual(after[:len(before)], before)
        self.assertIn("accepted change(s)", after[-1])

    def test_activation_introduces_no_unexpected_plan_fields(self):
        before = {p["id"]: set(p) for p in json.loads(
            (self.catalogue_dir / "plans.json").read_text(encoding="utf-8"))["plans"]}
        self._activate_demo_change()
        after = json.loads(
            (self.catalogue_dir / "plans.json").read_text(encoding="utf-8"))["plans"]
        self.assertEqual({p["id"] for p in after}, set(before))
        for plan in after:
            self.assertEqual(set(plan) - before[plan["id"]], set(), plan["id"])

    def test_rollback_restores_the_archived_bytes(self):
        self._activate_demo_change()
        archive = self.catalogue_dir / "history" / "plans-2026-11-06.1.json"
        result = R.rollback(self.catalogue_dir, "2026-11-06.1", by="reviewer",
                            reason="revert the trial price")
        self.assertTrue(result["rolled_back"])
        self.assertEqual((self.catalogue_dir / "plans.json").read_bytes(),
                         archive.read_bytes())

    def test_activation_after_rollback_succeeds(self):
        raw_before = (self.catalogue_dir / "plans.json").read_bytes()
        self._activate_demo_change()
        archive = self.catalogue_dir / "history" / "plans-2026-11-06.1.json"
        self.assertEqual(archive.read_bytes(), raw_before,
                         "activation archives the original plans.json bytes")
        R.rollback(self.catalogue_dir, "2026-11-06.1", by="reviewer")
        self.active = M.load_plan_catalogue(self.catalogue_dir / "plans.json")
        archive_before = archive.read_bytes()
        result = self._activate_demo_change()
        self.assertTrue(result["activated"])
        self.assertEqual(result["to_version"], "2026-11-06.3")
        self.assertEqual(archive.read_bytes(), archive_before,
                         "a matching archive is reused, not rewritten")

    def test_activation_rejects_a_stale_base_version(self):
        stale = self.stage("demo-change")
        mover = R.stage(self.catalogue_dir, self.active, [], [], corrections=[{
            "plan_id": "openai-codex.chatgpt-plus", "field": "verification_note",
            "value": "mover probe", "why": "advance the disk version",
            "evidence": {"source_id": "openai-chatgpt-pricing"}}])
        R.approve(self.catalogue_dir, mover["revision_id"], {}, by="reviewer")
        R.activate(self.catalogue_dir, mover["revision_id"], by="reviewer")
        R.approve(self.catalogue_dir, stale["revision_id"],
                  {"price_changed:opencode-go.go": "accept",
                   "price_changed:opencode-go.go-plus": "accept"},
                  by="reviewer")
        before = (self.catalogue_dir / "plans.json").read_bytes()
        with self.assertRaises(ValueError) as ctx:
            R.activate(self.catalogue_dir, stale["revision_id"], by="reviewer")
        self.assertIn("does not match the active catalogue", str(ctx.exception))
        self.assertEqual((self.catalogue_dir / "plans.json").read_bytes(), before,
                         "a rejected activation must not touch the catalogue")

    def test_a_conflicting_archive_still_blocks_activation(self):
        forged = json.loads((self.catalogue_dir / "plans.json").read_text(encoding="utf-8"))
        forged["plans"][0]["price"]["amount"] = 999.0
        history = self.catalogue_dir / "history"
        history.mkdir(parents=True, exist_ok=True)
        (history / "plans-2026-11-06.1.json").write_text(json.dumps(forged))
        revision = self.stage("demo-change")
        R.approve(self.catalogue_dir, revision["revision_id"],
                  {"price_changed:opencode-go.go": "accept",
                   "price_changed:opencode-go.go-plus": "accept"},
                  by="reviewer")
        with self.assertRaises(ValueError) as ctx:
            R.activate(self.catalogue_dir, revision["revision_id"],
                       by="reviewer")
        self.assertIn("history archive already exists with different content",
                      str(ctx.exception))

    def test_catalogue_moves_do_not_rewrite_personal_fees(self):
        catalogue = M.load_plan_catalogue(self.catalogue_dir / "plans.json")
        overridden = self._account("opencode-go.go", "opencode-go", amount=9.0)
        tracking = self._account("opencode-go.go", "opencode-go")
        untouched = self._account("openai-codex.chatgpt-plus", "openai-codex")
        before = [M.resolve_fee(a, catalogue) for a in
                  (overridden, tracking, untouched)]
        self._activate_demo_change()
        updated = M.load_plan_catalogue(self.catalogue_dir / "plans.json")
        after = [M.resolve_fee(a, updated) for a in
                 (overridden, tracking, untouched)]
        self.assertEqual(after[0]["basis"], "declared")
        self.assertEqual(after[0]["effective"], before[0]["effective"])
        self.assertEqual(after[1]["effective"]["amount"], 12.0)
        self.assertEqual(after[1]["published"]["plan_id"], "opencode-go.go")
        self.assertEqual(after[2]["effective"], before[2]["effective"])


class RouteEligibility(CatalogueCase):
    def test_commandcode_go_is_catalogue_only_for_the_api_route(self):
        eligible, excluded = M.selectable_plans(self.active, "commandcode", requires_api=True)
        self.assertNotIn("commandcode.go", {p["id"] for p in eligible})
        self.assertIn("commandcode.go", {p["id"] for p in excluded})
        verdict = excluded[0]["eligibility"] if excluded[0]["id"] == "commandcode.go" else \
            next(p for p in excluded if p["id"] == "commandcode.go")["eligibility"]
        self.assertFalse(verdict["eligible"])
        self.assertIn("no Provider API access", verdict["reasons"][0])

    def test_goat_provider_api_access_is_confirmed_from_the_dedicated_plan_page(self):
        eligible, _ = M.selectable_plans(self.active, "commandcode", requires_api=True)
        goat = next(p for p in eligible if p["id"] == "commandcode.goat")
        self.assertTrue(goat["eligibility"]["eligible"])
        self.assertNotIn("unstated", goat["eligibility"])
        self.assertTrue(goat["access"]["provider_api"])

    def test_opencode_go_and_zen_are_separate_families(self):
        go = [p for p in self.active["plans"] if p["provider_family"] == "opencode-go"]
        zen = [p for p in self.active["plans"] if p["provider_family"] == "opencode-zen"]
        self.assertEqual({p["id"] for p in go}, {"opencode-go.go", "opencode-go.go-plus", "opencode-go.go-teams"})
        self.assertEqual([p["id"] for p in zen], ["opencode-zen.zen"])
        self.assertEqual(zen[0]["kind"], "prepaid")
        self.assertIsNone(zen[0]["price"]["amount"])
        self.assertIn("not OpenCode Go coverage", zen[0]["notes"])
        for plan in go:
            self.assertEqual(plan["price"]["currency"], "USD")
            self.assertEqual(plan["verification"]["status"], "verified")

    def test_go_plus_is_not_an_alias_of_go(self):
        plans = M.plan_index(self.active)
        self.assertNotEqual(plans["opencode-go.go"]["price"]["amount"],
                            plans["opencode-go.go-plus"]["price"]["amount"])
        self.assertEqual(plans["opencode-go.go-plus"]["price"]["amount"], 40.0)

    def test_a_retired_plan_is_never_selectable(self):
        eligible, excluded = M.selectable_plans(self.active, "cline-pass", requires_api=True)
        self.assertEqual(eligible, [])
        self.assertEqual(excluded[0]["eligibility"]["reasons"][0][:7], "retired")


class ProvenanceReconciliation(CatalogueCase):
    CHANGE_KEY = "seat_pricing_structured:openai-codex.chatgpt-business"

    def _reconciliation_change(self):
        plan = next(p for p in self.active["plans"]
                    if p["id"] == "openai-codex.chatgpt-business")
        return {
            "key": self.CHANGE_KEY,
            "plan_id": plan["id"],
            "family": "openai-codex",
            "action": "seat_pricing_structured",
            "materiality": "review",
            "before": {"price": plan["price"], "seat_pricing": None},
            "after": plan["seat_pricing"],
            "evidence": {"source_id": "openai-business-help",
                         "url": "https://help.openai.com/en/articles/8542115-chatgpt-business-general-faq",
                         "retrieved_at": "2026-11-04T05:29:18Z"},
            "summary": "Catalogue structure records annual seat pricing; the monthly price is unchanged.",
        }

    def reconcile(self, changes=None):
        history = self.catalogue_dir / "history"
        history.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / "catalogue" / "history" / "plans-2026-11-04.3.json",
                    history / "plans-2026-11-04.3.json")
        active_path = self.catalogue_dir / "plans.json"
        digest = hashlib.sha256(active_path.read_bytes()).hexdigest()
        return R.reconcile(
            self.catalogue_dir, "rev-test-provenance",
            base_version="2026-11-04.3",
            source_ref="https://github.com/WolfMark-Ltd/spendsense/pull/30",
            source_commit="47b76ef7f2e7ef52f6019477f60426bf8b54d2df",
            merged_by="WolfMarkTools", merged_at="2026-11-06T12:17:06Z",
            expected_catalogue_sha256=digest,
            changes=changes if changes is not None else [self._reconciliation_change()],
            note="Merge provenance only; no GitHub reviewDecision or owner approval is asserted.")

    def test_reconciliation_preserves_data_without_fabricating_approval(self):
        active_before = (self.catalogue_dir / "plans.json").read_bytes()
        result = self.reconcile()
        revision = R.load_revision(self.catalogue_dir, result["revision_id"])
        self.assertEqual(revision["status"], "reconciled")
        self.assertEqual(revision["approvals"], [])
        self.assertEqual(revision["decisions"], {})
        self.assertEqual(revision["reconciliation"]["review_decision"], None)
        self.assertEqual(revision["diff"]["changes"][0]["materiality"], "review")
        self.assertIn("monthly price is unchanged", revision["diff"]["changes"][0]["summary"])
        self.assertEqual((self.catalogue_dir / "plans.json").read_bytes(), active_before)
        self.assertTrue((self.catalogue_dir / "history" / "plans-2026-11-06.1.json").exists())
        with self.assertRaises(ValueError):
            R.publishable_revision(self.catalogue_dir)

    def test_named_owner_review_is_required_before_publication(self):
        self.reconcile()
        approved = R.approve(self.catalogue_dir, "rev-test-provenance",
                             {self.CHANGE_KEY: "accept"}, by="fixture-owner",
                             note="explicit fixture review")
        self.assertEqual(approved["status"], "reconciled")
        self.assertTrue(approved["validation"]["ok"], approved["validation"]["problems"])
        self.assertEqual(approved["approvals"][-1]["kind"], "owner_review")
        self.assertTrue(approved["approvals"][-1]["complete"])
        self.assertEqual(R.publishable_revision(self.catalogue_dir)["revision_id"],
                         "rev-test-provenance")

    def test_reconciliation_cannot_be_approved_after_active_catalogue_changes(self):
        self.reconcile()
        active_path = self.catalogue_dir / "plans.json"
        active = json.loads(active_path.read_text(encoding="utf-8"))
        active["generated_at"] = "2026-12-01T00:00:00Z"
        active_path.write_text(json.dumps(active, sort_keys=True), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "checksum changed"):
            R.approve(self.catalogue_dir, "rev-test-provenance",
                      {self.CHANGE_KEY: "accept"}, by="fixture-owner")

    def test_rejected_reconciled_change_is_not_publishable(self):
        self.reconcile()
        revision = R.approve(self.catalogue_dir, "rev-test-provenance",
                             {self.CHANGE_KEY: "reject"}, by="fixture-owner")
        self.assertFalse(revision["validation"]["ok"])
        with self.assertRaises(ValueError):
            R.publishable_revision(self.catalogue_dir)

    def test_reconciliation_rejects_unreviewable_change_fields_and_non_string_keys(self):
        for missing in ("family", "action", "summary"):
            change = self._reconciliation_change()
            del change[missing]
            with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, "required for review"):
                self.reconcile([change])
        change = self._reconciliation_change()
        change["key"] = 123
        with self.assertRaisesRegex(ValueError, "non-empty strings"):
            self.reconcile([change])
        with self.assertRaisesRegex(ValueError, "change entries must be mappings"):
            self.reconcile([1])

    def test_complete_flag_without_named_reviewer_is_not_publishable(self):
        self.reconcile()
        path = self.catalogue_dir / "revisions" / "rev-test-provenance.json"
        revision = json.loads(path.read_text(encoding="utf-8"))
        revision["decisions"] = {self.CHANGE_KEY: "accept"}
        revision["approvals"] = [{"complete": True, "kind": "owner_review"}]
        path.write_text(json.dumps(revision, sort_keys=True), encoding="utf-8")
        with self.assertRaises(ValueError):
            R.publishable_revision(self.catalogue_dir)

    def test_reconciliation_validation_reports_publication_checks_not_activation(self):
        self.reconcile()
        R.approve(self.catalogue_dir, "rev-test-provenance",
                  {self.CHANGE_KEY: "accept"}, by="fixture-owner")
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "catalogue-maintain.py"),
             "--catalogue-dir", str(self.catalogue_dir), "validate", "rev-test-provenance"],
            capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIn("PASS — reconciliation publication checks passed", result.stdout)
        self.assertNotIn("revision can be activated", result.stdout)

    def test_reconciliation_validation_rejects_active_file_digest_drift(self):
        self.reconcile()
        R.approve(self.catalogue_dir, "rev-test-provenance",
                  {self.CHANGE_KEY: "accept"}, by="fixture-owner")
        active_path = self.catalogue_dir / "plans.json"
        active = json.loads(active_path.read_text(encoding="utf-8"))
        active["generated_at"] = "2026-12-02T00:00:00Z"
        active_path.write_text(json.dumps(active, sort_keys=True), encoding="utf-8")
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "catalogue-maintain.py"),
             "--catalogue-dir", str(self.catalogue_dir), "validate", "rev-test-provenance"],
            capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 1, msg=result.stderr)
        self.assertIn("FAIL", result.stdout)
        self.assertIn("active catalogue", result.stdout)


class RevisionStatusProjection(ApprovedAncestryCase):
    """Read-only approval metadata for the unprivileged health observer.

    The observer cannot read the revision record: it carries observations and
    the proposed price payload, so a root-owned workflow quite rightly writes
    it 0600. Publishing the record itself to answer "is this approved?" would
    leak unapproved pricing. A projection with only the decision is written
    beside it instead, carrying the record's stat identity so the observer can
    detect a projection that no longer describes the record without reading it.
    """

    def status_path(self, revision):
        return (self.catalogue_dir / "revision-status"
                / f"{revision['revision_id']}.json")

    def record_path(self, revision):
        return self.catalogue_dir / "revisions" / f"{revision['revision_id']}.json"

    def projection(self, revision):
        return json.loads(self.status_path(revision).read_text())

    def test_staging_publishes_a_readable_projection_next_to_a_private_record(self):
        revision = self.stage("demo-change")
        status = self.status_path(revision)
        self.assertTrue(status.exists(), "every revision publishes its status")
        if os.name == "posix":
            self.assertEqual(status.stat().st_mode & 0o777, 0o644,
                             "the observer must be able to read the decision")
            status_dir = self.catalogue_dir / "revision-status"
            self.assertEqual(status_dir.stat().st_mode & 0o777, 0o755,
                             "a restrictive umask must not hide the projection directory")
            record = self.record_path(revision)
            self.assertEqual(record.stat().st_mode & 0o777, 0o600,
                             "the record keeps its prices private")

    def test_projection_carries_the_decision_and_no_catalogue_content(self):
        revision = self.stage("demo-change")
        payload = self.projection(revision)
        self.assertEqual(payload["revision_id"], revision["revision_id"])
        self.assertEqual(payload["status"], "staged")
        self.assertEqual(payload["proposed_version"], revision["proposed_version"])
        for forbidden in ("observations", "diff", "changes",
                          "corrections", "sources", "preconditions"):
            self.assertNotIn(forbidden, payload)
        self.assertNotIn("input", self.status_path(revision).read_text(),
                         "no rate survives into the projection")

    def test_projection_publishes_the_contract_verdict_and_decisions(self):
        revision = self.stage("demo-change")
        approved = R.approve(self.catalogue_dir, revision["revision_id"],
                             {"price_changed:opencode-go.go": "accept",
                              "price_changed:opencode-go.go-plus": "reject"},
                             by="reviewer")
        payload = self.projection(revision)
        self.assertEqual(payload["validation"]["ok"], approved["validation"]["ok"])
        self.assertEqual(payload["decisions"],
                         {"price_changed:opencode-go.go": "accept",
                          "price_changed:opencode-go.go-plus": "reject"})
        self.assertNotIn("problems", payload["validation"],
                         "problem prose can quote rates; only the verdict travels")
        self.assertNotIn("input", self.status_path(revision).read_text())

    def test_reconciled_reject_all_cannot_publish_as_complete_approval(self):
        """A rejected reconciled change is not settled, so it is not approval.

        ``approve`` used to count ``reject`` as decided for a reconciled record
        and publish ``complete: true``, while ``validate`` and
        ``_approved_record`` both require ``accept``. The projection would then
        have carried approval evidence the contract refuses.
        """
        active_bytes = (self.catalogue_dir / "plans.json").read_bytes()
        record = {
            "revision_id": "rev-reconciled-reject-all",
            "created_at": "2026-12-01T00:00:00+00:00",
            "status": "reconciled",
            "base_version": self.active["catalogue_version"],
            "proposed_version": self.active["catalogue_version"],
            "applied_version": self.active["catalogue_version"],
            "active_catalogue_sha256": hashlib.sha256(active_bytes).hexdigest(),
            "approvals": [],
            "decisions": {},
            "observations": [],
            "corrections": [],
            "diff": {"changes": [{"key": "price_changed:opencode-go.go",
                                  "family": "price", "plan_id": "opencode-go.go",
                                  "action": "changed", "materiality": "material",
                                  "summary": "Rate changed", "evidence": {}}],
                     "blocking": ["price_changed:opencode-go.go"],
                     "counts": {}},
            "history": [{"action": "reconciled", "at": "2026-12-01T00:00:00+00:00",
                         "by": "merger"}],
        }
        R._write_revision(self.record_path(record), record)

        rejected = R.approve(self.catalogue_dir, record["revision_id"],
                             {"price_changed:opencode-go.go": "reject"},
                             by="reviewer", catalogue=self.active)
        self.assertFalse(rejected["validation"]["ok"],
                         "the contract refuses a rejected reconciled change")
        self.assertFalse(rejected["approvals"][-1]["complete"],
                         "a rejected reconciled change is outstanding, not settled")
        payload = self.projection(record)
        self.assertFalse(payload["validation"]["ok"],
                         "the projection must publish the failing verdict")
        self.assertEqual(payload["decisions"], {"price_changed:opencode-go.go": "reject"})

    def test_projection_carries_the_record_identity_the_observer_can_stat(self):
        revision = self.stage("demo-change")
        payload = self.projection(revision)
        record = self.record_path(revision)
        self.assertEqual(payload["record_identity"], R.record_identity(record))

        if os.name != "posix" or not hasattr(os, "geteuid"):
            return  # Windows ACLs do not model 000 the way the observer's stat check does

        # The observer never needs read permission for this check. Drop the
        # record's mode to 000 and stat still answers; reading it would fail.
        os.chmod(record, 0o000)
        try:
            self.assertEqual(R.record_identity(record),
                             payload["record_identity"],
                             "stat identity must be verifiable without read access")
            if os.geteuid() != 0:  # root can read a 000 file; the point needs an unprivileged reader
                with self.assertRaises(OSError):
                    record.read_bytes()
        finally:
            os.chmod(record, 0o600)

    def test_approval_rewrites_the_projection(self):
        revision = self.stage("demo-change")
        R.approve(self.catalogue_dir, revision["revision_id"],
                  {"price_changed:opencode-go.go": "accept",
                   "price_changed:opencode-go.go-plus": "accept"},
                  by="reviewer")
        payload = self.projection(revision)
        self.assertEqual(payload["status"], "approved")
        self.assertEqual([item.get("by") for item in payload["approvals"]], ["reviewer"])
        self.assertTrue(all(item.get("complete") is not None
                            for item in payload["approvals"]))
        self.assertEqual(payload["record_identity"],
                         R.record_identity(self.record_path(revision)),
                         "an approval rebinds the projection to the new record")

    def test_projection_is_not_read_as_a_revision(self):
        revision = self.stage("demo-change")
        listed = sorted(item["revision_id"] for item in R.list_revisions(self.catalogue_dir))
        records = sorted(path.stem for path in
                         (self.catalogue_dir / "revisions").glob("rev-*.json"))
        self.assertEqual(listed, records,
                         "the status directory must not pollute the revision list")
        self.assertIn(revision["revision_id"], listed)

    def test_projection_identity_changes_when_the_record_is_replaced(self):
        revision = self.stage("demo-change")
        status = self.projection(revision)
        path = self.record_path(revision)
        payload = json.loads(path.read_text())
        payload["status"] = "approved"
        with R.atomic_writer(path) as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")

        self.assertNotEqual(R.record_identity(path), status["record_identity"],
                            "a replacement changes the identity the projection claims")

    def test_interruption_before_the_record_write_leaves_no_projection(self):
        revision = self.stage("demo-change")
        path = self.record_path(revision)
        before = path.read_bytes()
        rewritten = dict(revision, status="approved")
        real_write = R._write_plain_json

        def fail_on_record(target, payload):
            if target == path:
                raise OSError("simulated death before the record write")
            return real_write(target, payload)

        with mock.patch.object(R, "_write_plain_json", side_effect=fail_on_record):
            with self.assertRaises(OSError):
                R._write_revision(path, rewritten)
        self.assertFalse(self.status_path(revision).exists(),
                         "invalidation happens before the record is touched")
        self.assertEqual(path.read_bytes(), before,
                         "the previous record is still intact and unapproved by default")

    def test_interruption_between_record_and_projection_leaves_no_projection(self):
        revision = self.stage("demo-change")
        path = self.record_path(revision)
        status = self.status_path(revision)
        rewritten = dict(revision, status="approved")
        real_write = R._write_plain_json

        def fail_on_status(target, payload):
            if target == status:
                raise OSError("simulated death before the projection write")
            return real_write(target, payload)

        with mock.patch.object(R, "_write_plain_json", side_effect=fail_on_status):
            with self.assertRaises(OSError):
                R._write_revision(path, rewritten)
        self.assertFalse(status.exists(),
                         "no stale projection may outlive the record it described")
        self.assertEqual(json.loads(path.read_text())["status"], "approved",
                         "the record write itself committed")

    def test_sidecar_writer_cannot_bypass_the_projection(self):
        revision = self.stage("demo-change")
        path = self.record_path(revision)
        payload = json.loads(path.read_text())
        payload["status"] = "approved"
        R._write_json(path, payload)
        status = self.projection(revision)
        self.assertEqual(status["status"], "approved")
        self.assertEqual(status["record_identity"], R.record_identity(path))

    def test_backfill_publishes_projections_for_records_that_predate_them(self):
        revision = self.stage("demo-change")
        status = self.status_path(revision)
        status.unlink()

        checked = R.backfill_revision_status(self.catalogue_dir, check=True)
        self.assertEqual(checked["would_write"], 2,
                         "the staged revision and the seeded ancestry record both predate projections")
        self.assertFalse(status.exists(), "--check writes nothing")

        result = R.backfill_revision_status(self.catalogue_dir)
        self.assertEqual(result["written"], 2)
        self.assertEqual(result["failed"], 0)
        payload = self.projection(revision)
        self.assertEqual(payload["record_identity"],
                         R.record_identity(self.record_path(revision)))
        if os.name == "posix":
            self.assertEqual(status.stat().st_mode & 0o777, 0o644)

        again = R.backfill_revision_status(self.catalogue_dir)
        self.assertEqual(again["written"], 0)
        self.assertEqual(again["unchanged"], 2, "backfill is idempotent")

    def test_backfill_replaces_a_stale_projection(self):
        revision = self.stage("demo-change")
        stale = self.projection(revision)
        stale["status"] = "activated"  # an over-claim the record no longer supports
        self.status_path(revision).write_text(json.dumps(stale))

        result = R.backfill_revision_status(self.catalogue_dir)
        self.assertEqual(result["written"], 2,
                         "the stale projection and the unprojected ancestry record are rewritten")
        self.assertEqual(self.projection(revision)["status"], "staged")

    def test_backfill_reports_an_unreadable_record_instead_of_inventing_one(self):
        revision = self.stage("demo-change")
        self.status_path(revision).unlink()
        self.record_path(revision).write_text("{not json")

        result = R.backfill_revision_status(self.catalogue_dir)
        self.assertEqual(result["failed"], 1)
        self.assertTrue(result["failures"])
        self.assertFalse(self.status_path(revision).exists(),
                         "a record that cannot be read publishes no authority")

    def test_backfill_isolates_a_non_object_record(self):
        """``null`` parses; it must not abort the batch on the first ``.get``."""
        revision = self.stage("demo-change")
        poison = self.catalogue_dir / "revisions" / "rev-a-not-an-object.json"
        poison.write_text("null")
        try:
            result = R.backfill_revision_status(self.catalogue_dir)
            self.assertEqual(result["failed"], 1)
            self.assertTrue(any("rev-a-not-an-object.json" in f for f in result["failures"]))
            self.assertFalse((self.catalogue_dir / "revision-status"
                              / "rev-a-not-an-object.json").exists())
            self.assertEqual(result["written"], 1,
                             "the healthy record is still processed")
            self.assertTrue(self.status_path(revision).exists())
        finally:
            poison.unlink(missing_ok=True)
            (self.catalogue_dir / "revision-status"
             / "rev-a-not-an-object.json").unlink(missing_ok=True)

    def test_backfill_detects_an_untraversable_revisions_directory(self):
        """A matching projection is useless if the record cannot be stat-ed.

        ``_projection_is_readable`` used to check only the projection and its
        own directory, so every record counted as unchanged while ``revisions/``
        stayed 0700 and the observer could not verify a single identity.
        """
        if os.name != "posix":
            return
        revision = self.stage("demo-change")
        R.backfill_revision_status(self.catalogue_dir)  # settle both records
        revisions = self.catalogue_dir / "revisions"
        os.chmod(revisions, 0o700)

        checked = R.backfill_revision_status(self.catalogue_dir, check=True)
        self.assertGreater(checked["would_write"], 0,
                           "--check must notice the directory, not just the files")
        self.assertEqual(checked["unchanged"], 0)

        result = R.backfill_revision_status(self.catalogue_dir)
        self.assertGreater(result["written"], 0)
        self.assertEqual(revisions.stat().st_mode & 0o777, R.REVISIONS_DIR_MODE,
                         "the write run repairs traversal")
        self.assertEqual(self.record_path(revision).stat().st_mode & 0o777, 0o600,
                         "record contents stay private")
        settled = R.backfill_revision_status(self.catalogue_dir)
        self.assertEqual(settled["written"], 0, "and is idempotent afterwards")
        self.assertEqual(settled["unchanged"], settled["records"])

    def test_revisions_directory_is_searchable_for_the_observer(self):
        if os.name != "posix":
            return
        revision = self.stage("demo-change")
        revisions = self.catalogue_dir / "revisions"
        os.chmod(revisions, 0o700)  # created under UMask=0077
        R.backfill_revision_status(self.catalogue_dir)
        self.assertEqual(revisions.stat().st_mode & 0o777, R.REVISIONS_DIR_MODE,
                         "the observer must be able to enumerate and stat records")
        # glob() needs read as well as execute; 0711 returned no names at all
        # for the unprivileged observer and made every approval unprovable.
        self.assertEqual(revisions.stat().st_mode & 0o555, 0o555,
                         "the observer must be able to list record names")
        self.assertEqual(self.record_path(revision).stat().st_mode & 0o777, 0o600,
                         "record contents stay private")

    def test_backfill_repairs_a_search_only_revisions_directory(self):
        """0711 gives execute but not the read that glob() needs to enumerate."""
        if os.name != "posix":
            return
        revision = self.stage("demo-change")
        R.backfill_revision_status(self.catalogue_dir)  # settle both records
        revisions = self.catalogue_dir / "revisions"
        os.chmod(revisions, 0o711)

        checked = R.backfill_revision_status(self.catalogue_dir, check=True)
        self.assertGreater(checked["would_write"], 0,
                           "--check must notice the unlistable directory")
        self.assertEqual(revisions.stat().st_mode & 0o777, 0o711,
                         "--check must not change the mode")

        result = R.backfill_revision_status(self.catalogue_dir)
        self.assertGreater(result["written"], 0)
        self.assertEqual(revisions.stat().st_mode & 0o777, 0o755)
        self.assertEqual(revisions.stat().st_mode & 0o555, 0o555,
                         "the observer can enumerate and stat")
        self.assertEqual(self.record_path(revision).stat().st_mode & 0o777, 0o600,
                         "record contents stay private")
        settled = R.backfill_revision_status(self.catalogue_dir)
        self.assertEqual(settled["written"], 0, "and is idempotent afterwards")

    def test_cli_backfill_checks_without_writing(self):
        revision = self.stage("demo-change")
        status = self.status_path(revision)
        status.unlink()
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "catalogue-maintain.py"),
             "--catalogue-dir", str(self.catalogue_dir), "status-backfill", "--check"],
            capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        self.assertIn("would-write=", result.stdout)
        self.assertFalse(status.exists(), "--check must not publish")

    def test_two_writers_cannot_interleave_the_record_and_projection(self):
        revision = self.stage("demo-change")
        path = self.record_path(revision)
        real_write = R._write_plain_json
        competitor_acquired = threading.Event()
        observed_while_held = []
        thread_holder = []

        def compete():
            with R._revision_write_lock(path):
                competitor_acquired.set()

        def hook(target, payload):
            result = real_write(target, payload)
            if target == path and not thread_holder:
                thread = threading.Thread(target=compete)
                thread_holder.append(thread)
                thread.start()
                # Give the competitor time to take the lock if it were not
                # serialised against this publication.
                time.sleep(0.5)
                observed_while_held.append(competitor_acquired.is_set())
            return result

        with mock.patch.object(R, "_write_plain_json", side_effect=hook):
            R._write_revision(path, dict(revision, status="approved"))
        for thread in thread_holder:
            thread.join(5)

        self.assertEqual(observed_while_held, [False],
                         "a competing writer must not enter the record/projection pair")
        self.assertTrue(competitor_acquired.is_set(),
                        "the competing writer proceeds once the pair completes")
        self.assertEqual(self.projection(revision)["status"], "approved")
        self.assertEqual(self.projection(revision)["record_identity"],
                         R.record_identity(path),
                         "the projection still describes the record it published")

    def test_backfill_repairs_a_legacy_record_before_granting_traversal(self):
        """Widening ``revisions/`` must not expose a record whose mode is too wide.

        The live tree still carries a 0664 record from before the 0600 rule, so
        this is not hypothetical: granting search permission first would let any
        local account read the price payload inside it.
        """
        if os.name != "posix":
            return
        revision = self.stage("demo-change")
        record = self.record_path(revision)
        os.chmod(record, 0o664)
        revisions = self.catalogue_dir / "revisions"
        os.chmod(revisions, 0o700)

        checked = R.backfill_revision_status(self.catalogue_dir, check=True)
        self.assertGreater(checked["would_write"], 0)

        R.backfill_revision_status(self.catalogue_dir)
        self.assertEqual(record.stat().st_mode & 0o777, R.RECORD_MODE,
                         "the record is narrowed before the directory is widened")
        self.assertEqual(revisions.stat().st_mode & 0o777, R.REVISIONS_DIR_MODE)
        self.assertEqual(R._legacy_record_modes(self.catalogue_dir), [])

    def test_backfill_repairs_an_unreadable_projection_with_matching_content(self):
        if os.name != "posix":
            return  # Windows ACL inheritance does not expose this residue
        revision = self.stage("demo-change")
        R.backfill_revision_status(self.catalogue_dir)  # settle the other record
        status = self.status_path(revision)
        self.assertEqual(R.backfill_revision_status(self.catalogue_dir)["written"], 0)

        os.chmod(status, 0o600)  # died between the atomic replace and the chmod
        checked = R.backfill_revision_status(self.catalogue_dir, check=True)
        self.assertEqual(checked["would_write"], 1,
                         "--check must report an unreadable projection")

        result = R.backfill_revision_status(self.catalogue_dir)
        self.assertEqual(result["written"], 1)
        self.assertEqual(status.stat().st_mode & 0o777, 0o644,
                         "backfill must restore readability, not just equality")

        os.chmod(status.parent, 0o700)  # a restrictive directory hides it too
        result = R.backfill_revision_status(self.catalogue_dir)
        self.assertEqual(result["written"], 1)
        self.assertEqual(status.parent.stat().st_mode & 0o777, 0o755)


if __name__ == "__main__":
    unittest.main()

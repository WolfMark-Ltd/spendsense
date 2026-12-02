"""Explicit, hash-bound catalogue ancestry and revision dependencies.

Two financial boundaries are enforced here:

* a revision may only be activated when the catalogue it builds on already has
  exactly one explicit, hash-bound approval — approving the later revision must
  never launder an unapproved base (the 06.1 reconciliation);
* a revision that declares a predecessor (the CommandCode wallet after the
  retirement) cannot be activated before that predecessor, and must be re-staged
  against the version the predecessor produced.

The same file carries the news contract: a verification-only re-read is
cosmetic and is never publishable as a subscription event.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from wolfmark_ledger import catalogue_revisions as R
from wolfmark_ledger import membership as M

try:  # unittest discover puts test/ on the path; package imports do not
    from .approval_fixtures import seed_approved_ancestry
except ImportError:  # pragma: no cover - exercised by discover
    from approval_fixtures import seed_approved_ancestry

ROOT = Path(__file__).resolve().parents[1]
RECONCILED = "rev-reconciled-20261106-2026-11-06.1"


def name_correction(plan_id: str, value: str) -> dict:
    return {"plan_id": plan_id, "field": "name", "value": value,
            "why": "fixture rename to exercise activation",
            "evidence": {"source_id": "opencode-go-plan"}}


def price_correction(plan_id: str, amount: float) -> dict:
    return {"plan_id": plan_id, "field": "price",
            "value": {"amount": amount, "currency": "USD", "period": "month"},
            "why": "fixture fee change to exercise publication eligibility",
            "evidence": {"source_id": "opencode-go-plan"}}


def verification_refresh(plan_id: str, checked_at: str) -> dict:
    return {"plan_id": plan_id, "field": "verification_status", "value": "verified",
            "checked_at": checked_at,
            "why": "re-read the provider page; the status did not move",
            "evidence": {"source_id": "opencode-go-plan"}}


class AncestryCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "catalogue"
        shutil.copytree(ROOT / "catalogue", self.dir,
                        ignore=shutil.ignore_patterns("history", "__pycache__"))
        self.active = M.load_plan_catalogue(self.dir / "plans.json")
        self._rebind_reconciled_digest()

    def _rebind_reconciled_digest(self):
        """Bind the copied reconciliation record to the copied bytes.

        The checked-in digest was computed on LF bytes; a Windows checkout may
        produce CRLF, and reconcile() would have hashed the bytes it saw. The
        record is fixture data here, so rebind it to this copy rather than
        asserting a line-ending-specific digest.
        """
        path = self.dir / "revisions" / f"{RECONCILED}.json"
        if not path.exists():
            return
        digest = hashlib.sha256((self.dir / "plans.json").read_bytes()).hexdigest()
        record = json.loads(path.read_text(encoding="utf-8"))
        record["active_catalogue_sha256"] = digest
        record["reconciliation"]["active_catalogue_sha256"] = digest
        for entry in record.get("history") or []:
            if entry.get("action") == "reconciled":
                entry["catalogue_sha256"] = digest
        path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def stage(self, corrections, requires=None):
        return R.stage(self.dir, self.active, [], [], corrections=corrections,
                       requires=requires)

    def approve(self, revision, decisions=None):
        return R.approve(self.dir, revision["revision_id"], decisions or {},
                         by="fixture-owner", catalogue=self.active)


class AncestryApproval(AncestryCase):
    def test_activation_refuses_a_base_without_explicit_approval(self):
        revision = self.stage([name_correction("opencode-go.go", "Go (renamed)")])
        self.approve(revision)
        with self.assertRaisesRegex(ValueError,
                                    r"ancestry is not explicitly approved \(unapproved\)"):
            R.activate(self.dir, revision["revision_id"], by="fixture-owner")

    def test_a_later_approval_does_not_approve_its_base(self):
        # The reconciled 06.1 record exists and is copied with the catalogue;
        # it carries evidence but no owner approval.
        records = {r["revision_id"]: r for r in R.list_revisions(self.dir)}
        self.assertIn(RECONCILED, records)
        self.assertEqual(records[RECONCILED]["approvals"], [])
        revision = self.stage([name_correction("opencode-go.go", "Go (renamed)")])
        self.approve(revision)
        self.assertEqual(R.ancestry_evidence(self.dir)["state"], "unapproved")
        with self.assertRaisesRegex(ValueError, "ancestry is not explicitly approved"):
            R.activate(self.dir, revision["revision_id"], by="fixture-owner")
        # The later revision's own approval is complete and proves nothing about
        # the base: it must not have been mutated into ancestry evidence.
        stored = R.load_revision(self.dir, revision["revision_id"])
        self.assertEqual([a["complete"] for a in stored["approvals"]], [True])
        self.assertEqual(R.load_revision(self.dir, RECONCILED)["approvals"], [])

    def test_the_reconciled_record_can_be_approved_explicitly_and_then_unblocks(self):
        record = R.load_revision(self.dir, RECONCILED)
        decisions = {change["key"]: "accept" for change in record["diff"]["changes"]}
        approved = R.approve(self.dir, RECONCILED, decisions, by="fixture-owner")
        self.assertTrue(approved["approvals"][-1]["complete"])
        self.assertEqual(approved["validation"]["ok"], True)
        evidence = R.ancestry_evidence(self.dir)
        self.assertEqual(evidence["state"], "approved")
        self.assertEqual(evidence["matches"][0]["revision_id"], RECONCILED)
        self.assertEqual(evidence["matches"][0]["approved_by"], "fixture-owner")

        revision = self.stage([name_correction("opencode-go.go", "Go (renamed)")])
        self.approve(revision)
        result = R.activate(self.dir, revision["revision_id"], by="fixture-owner")
        self.assertTrue(result["activated"])
        self.assertNotEqual(result["from_version"], result["to_version"])

    def test_ancestry_is_bound_to_the_catalogue_bytes(self):
        seed_approved_ancestry(self.dir)
        original = (self.dir / "plans.json").read_bytes()
        # Same version, same parsed content, different bytes: the recorded
        # digest must not match. Trailing whitespace is valid JSON and does not
        # depend on the checkout's line endings.
        (self.dir / "plans.json").write_bytes(original + b" ")
        self.assertEqual(R.ancestry_evidence(self.dir)["state"], "unapproved")
        revision = self.stage([name_correction("opencode-go.go", "Go (renamed)")])
        self.approve(revision)
        with self.assertRaisesRegex(ValueError, "ancestry is not explicitly approved"):
            R.activate(self.dir, revision["revision_id"], by="fixture-owner")
        (self.dir / "plans.json").write_bytes(original)
        self.assertEqual(R.ancestry_evidence(self.dir)["state"], "approved")

    def test_two_matching_records_are_ambiguous_and_never_resolved_by_picking_one(self):
        seed_approved_ancestry(self.dir)
        record = R.load_revision(self.dir, "rev-fixture-ancestry")
        duplicate = {**record, "revision_id": "rev-fixture-ancestry-two"}
        (self.dir / "revisions" / "rev-fixture-ancestry-two.json").write_text(
            json.dumps(duplicate, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        self.assertEqual(R.ancestry_evidence(self.dir)["state"], "ambiguous")
        revision = self.stage([name_correction("opencode-go.go", "Go (renamed)")])
        self.approve(revision)
        with self.assertRaisesRegex(ValueError,
                                    r"ancestry is not explicitly approved \(ambiguous\)"):
            R.activate(self.dir, revision["revision_id"], by="fixture-owner")


class RevisionDependencies(AncestryCase):
    def test_a_dependent_revision_cannot_activate_before_its_requirement(self):
        seed_approved_ancestry(self.dir)
        predecessor = self.stage([name_correction("opencode-go.go", "Go (renamed)")])
        dependent = self.stage([name_correction("anthropic.claude-max-5x", "Claude Max 5x (renamed)")],
                               requires=[predecessor["revision_id"]])
        self.assertEqual(dependent["requires"], [predecessor["revision_id"]])
        self.approve(dependent)
        with self.assertRaisesRegex(ValueError, "activate it first"):
            R.activate(self.dir, dependent["revision_id"], by="fixture-owner")

        self.approve(predecessor)
        R.activate(self.dir, predecessor["revision_id"], by="fixture-owner")

        # The dependent revision was staged against the old version: after its
        # predecessor lands it must be re-staged, not force-applied.
        with self.assertRaisesRegex(ValueError, "does not match the active catalogue"):
            R.activate(self.dir, dependent["revision_id"], by="fixture-owner")

        self.active = M.load_plan_catalogue(self.dir / "plans.json")
        restaged = self.stage([name_correction("anthropic.claude-max-5x", "Claude Max 5x (renamed)")],
                              requires=[predecessor["revision_id"]])
        self.approve(restaged)
        result = R.activate(self.dir, restaged["revision_id"], by="fixture-owner")
        self.assertTrue(result["activated"])
        final = M.load_plan_catalogue(self.dir / "plans.json")
        names = {p["id"]: p["name"] for p in final["plans"]}
        self.assertEqual(names["opencode-go.go"], "Go (renamed)")
        self.assertEqual(names["anthropic.claude-max-5x"], "Claude Max 5x (renamed)")

    def test_a_dependency_on_an_unknown_revision_is_refused_at_staging(self):
        with self.assertRaisesRegex(ValueError, "does not exist"):
            self.stage([name_correction("opencode-go.go", "Go (renamed)")],
                       requires=["rev-20990101T000000Z-ffffffffffff"])

    def test_a_revision_cannot_require_itself(self):
        revision = self.stage([name_correction("opencode-go.go", "Go (renamed)")])
        tampered = {**revision, "requires": [revision["revision_id"]]}
        problems = R.validate(tampered, self.active, catalogue_dir=self.dir)
        self.assertTrue(any("cannot require itself" in problem for problem in problems), problems)


class SubscriptionNewsEligibility(AncestryCase):
    def test_a_verification_only_revision_cannot_become_subscription_news(self):
        revision = self.stage([verification_refresh("opencode-go.go", "2026-12-02")])
        changes = revision["diff"]["changes"]
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]["action"], "verification_refreshed")
        self.assertEqual(changes[0]["materiality"], "cosmetic")
        self.assertNotIn(changes[0]["key"], revision["diff"]["blocking"])
        self.assertEqual(R.publishable_changes(revision), [])
        self.assertEqual(revision["diff"]["counts"].get("material", 0), 0)

    def test_only_accepted_material_changes_are_publishable_alongside_a_refresh(self):
        revision = self.stage([price_correction("opencode-go.go", 12.0),
                               verification_refresh("opencode-go.go", "2026-12-02")])
        actions = {change["action"] for change in revision["diff"]["changes"]}
        self.assertIn("verification_refreshed", actions)
        approved = self.approve(revision, {"price_changed:opencode-go.go": "accept"})
        publishable = R.publishable_changes(approved)
        self.assertEqual([change["key"] for change in publishable],
                         ["price_changed:opencode-go.go"])
        self.assertTrue(all(change["materiality"] == "material" for change in publishable))

    def test_a_rejected_material_change_is_not_publishable(self):
        revision = self.stage([price_correction("opencode-go.go", 12.0)])
        rejected = self.approve(revision, {"price_changed:opencode-go.go": "reject"})
        self.assertEqual(R.publishable_changes(rejected), [])

    def test_an_accepted_retirement_survives_a_price_correction(self):
        seed_approved_ancestry(self.dir)
        revision = self.stage([
            price_correction("opencode-go.go", 12.0),
            {"plan_id": "opencode-go.go", "field": "verification_status", "value": "retired",
             "checked_at": "2026-12-02",
             "why": "the vendor withdrew the plan; the price is recorded for history",
             "evidence": {"source_id": "opencode-go-plan"}},
        ])
        keys = [change["key"] for change in revision["diff"]["changes"]]
        self.assertIn("verification_changed:opencode-go.go", keys)
        self.approve(revision, {change["key"]: "accept" for change in revision["diff"]["changes"]})
        R.activate(self.dir, revision["revision_id"], by="fixture-owner")
        final = M.load_plan_catalogue(self.dir / "plans.json")
        plan = next(p for p in final["plans"] if p["id"] == "opencode-go.go")
        self.assertEqual(plan["verification"]["status"], "retired")
        self.assertEqual(plan["price"]["amount"], 12.0)


if __name__ == "__main__":
    unittest.main()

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
ANCHOR = ROOT / "test" / "fixtures" / "catalogue" / "anchor"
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
                        ignore=shutil.ignore_patterns("revisions", "history", "__pycache__"))
        # Run against a fixed, unapproved historical anchor. Copying the live
        # revisions would import whatever approval state the repository is in:
        # once the anchor is approved, the negative tests below would stop
        # exercising the refusal they exist to prove.
        shutil.copyfile(ANCHOR / "plans.json", self.dir / "plans.json")
        shutil.copytree(ANCHOR / "revisions", self.dir / "revisions")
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

    def stage(self, corrections, requires=None, preconditions=None):
        return R.stage(self.dir, self.active, [], [], corrections=corrections,
                       requires=requires, preconditions=preconditions)

    def approve(self, revision, decisions=None):
        return R.approve(self.dir, revision["revision_id"], decisions or {},
                         by="fixture-owner", catalogue=self.active)


class AncestryApproval(AncestryCase):
    def test_the_suite_runs_against_an_unapproved_fixture_anchor(self):
        """Guard the fixture, not the checkout.

        If this suite copied live revisions, approving the catalogue in the
        repository would silently turn every refusal test below into a no-op.
        """
        record = R.load_revision(self.dir, RECONCILED)
        self.assertEqual(record["approvals"], [])
        self.assertEqual(record["proposed_version"], self.active["catalogue_version"])
        self.assertEqual(record["active_catalogue_sha256"],
                         hashlib.sha256((self.dir / "plans.json").read_bytes()).hexdigest())
        self.assertEqual(R.ancestry_evidence(self.dir)["state"], "unapproved")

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

    def test_activation_requires_a_named_approval_even_when_nothing_blocks(self):
        seed_approved_ancestry(self.dir)
        revision = self.stage([name_correction("opencode-go.go", "Go (renamed)")])
        self.assertEqual(revision["diff"]["blocking"], [])
        with self.assertRaisesRegex(ValueError, r"revision is staged, not approved"):
            R.activate(self.dir, revision["revision_id"], by="fixture-owner")
        self.approve(revision)
        result = R.activate(self.dir, revision["revision_id"], by="fixture-owner")
        self.assertTrue(result["activated"])

    def test_activation_requires_the_approval_record_to_name_someone(self):
        seed_approved_ancestry(self.dir)
        revision = self.stage([name_correction("opencode-go.go", "Go (renamed)")])
        approved = self.approve(revision)
        tampered = {**approved, "approvals": [{"complete": True, "by": "  "}]}
        problems = R.activation_problems(tampered, self.active, self.dir)
        self.assertTrue(any("no complete named approval" in problem for problem in problems), problems)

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


class WalletRetirementPreconditions(AncestryCase):
    """The wallet needs the accepted retirement, not merely an active ancestor."""

    def retirement(self):
        return {"plan_id": "commandcode.provider", "field": "verification_status",
                "value": "retired", "checked_at": "2026-12-01",
                "why": "the plan is no longer published",
                "evidence": {"source_id": "commandcode-pricing"}}

    def dependent(self, predecessor, preconditions):
        return self.stage([name_correction("anthropic.claude-max-5x", "Claude Max 5x (renamed)")],
                          requires=[predecessor], preconditions=preconditions)

    def test_rejecting_the_retirement_blocks_the_dependent_revision(self):
        seed_approved_ancestry(self.dir)
        predecessor = self.stage([self.retirement(),
                                  name_correction("opencode-go.go", "Go (renamed)")])
        retirement_key = "verification_changed:commandcode.provider"
        self.approve(predecessor, {retirement_key: "reject",
                                   "name_changed:opencode-go.go": "accept"})
        R.activate(self.dir, predecessor["revision_id"], by="fixture-owner")
        self.active = M.load_plan_catalogue(self.dir / "plans.json")
        dependent = self.dependent(predecessor["revision_id"], [
            {"kind": "decision", "revision_id": predecessor["revision_id"], "key": retirement_key},
            {"kind": "plan_field", "plan_id": "commandcode.provider",
             "field": "verification.status", "value": "retired"},
        ])
        self.approve(dependent)
        problems = R.activation_problems(dependent, self.active, self.dir)
        self.assertTrue(any("was not accepted" in problem for problem in problems), problems)
        self.assertTrue(any("verification.status is 'verified', not 'retired'" in problem
                            for problem in problems), problems)
        with self.assertRaisesRegex(ValueError, "was not accepted"):
            R.activate(self.dir, dependent["revision_id"], by="fixture-owner")

    def test_accepting_the_retirement_satisfies_the_preconditions(self):
        seed_approved_ancestry(self.dir)
        predecessor = self.stage([self.retirement()])
        retirement_key = "verification_changed:commandcode.provider"
        self.approve(predecessor, {retirement_key: "accept"})
        R.activate(self.dir, predecessor["revision_id"], by="fixture-owner")
        self.active = M.load_plan_catalogue(self.dir / "plans.json")
        dependent = self.dependent(predecessor["revision_id"], [
            {"kind": "decision", "revision_id": predecessor["revision_id"], "key": retirement_key},
            {"kind": "plan_field", "plan_id": "commandcode.provider",
             "field": "verification.status", "value": "retired"},
        ])
        self.approve(dependent)
        result = R.activate(self.dir, dependent["revision_id"], by="fixture-owner")
        self.assertTrue(result["activated"])

    def test_a_decision_precondition_must_name_a_required_revision(self):
        with self.assertRaisesRegex(ValueError, "outside requires"):
            self.stage([name_correction("opencode-go.go", "Go (renamed)")],
                       preconditions=[{"kind": "decision", "revision_id": "rev-elsewhere",
                                       "key": "verification_changed:commandcode.provider"}])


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

    def test_a_dependency_is_bound_to_the_predecessor_bytes(self):
        seed_approved_ancestry(self.dir)
        predecessor = self.stage([name_correction("opencode-go.go", "Go (renamed)")])
        self.approve(predecessor)
        R.activate(self.dir, predecessor["revision_id"], by="fixture-owner")
        # Same version, different bytes: the rollback/replacement scenario.
        original = (self.dir / "plans.json").read_bytes()
        (self.dir / "plans.json").write_bytes(original + b" ")
        seed_approved_ancestry(self.dir)
        self.active = M.load_plan_catalogue(self.dir / "plans.json")
        dependent = self.stage([name_correction("anthropic.claude-max-5x", "Claude Max 5x (renamed)")],
                               requires=[predecessor["revision_id"]])
        self.approve(dependent)
        with self.assertRaisesRegex(ValueError, "did not produce the active catalogue bytes"):
            R.activate(self.dir, dependent["revision_id"], by="fixture-owner")

    def test_validate_and_activate_share_prerequisites(self):
        seed_approved_ancestry(self.dir)
        predecessor = self.stage([name_correction("opencode-go.go", "Go (renamed)")])
        dependent = self.stage([name_correction("anthropic.claude-max-5x", "Claude Max 5x (renamed)")],
                               requires=[predecessor["revision_id"]])
        self.approve(dependent)
        problems = R.activation_problems(dependent, self.active, self.dir)
        self.assertTrue(any("activate it first" in problem for problem in problems), problems)
        with self.assertRaises(ValueError) as caught:
            R.activate(self.dir, dependent["revision_id"], by="fixture-owner")
        shared = [problem for problem in problems if problem in str(caught.exception)]
        self.assertTrue(shared, (problems, str(caught.exception)))

    def test_a_stale_approved_revision_fails_the_shared_prerequisites(self):
        seed_approved_ancestry(self.dir)
        stale = self.stage([name_correction("opencode-go.go", "Go (renamed)")])
        self.approve(stale)
        # A different approved revision takes the active catalogue forward.
        mover = self.stage([name_correction("anthropic.claude-max-5x", "Claude Max 5x (renamed)")])
        self.approve(mover)
        R.activate(self.dir, mover["revision_id"], by="fixture-owner")
        self.active = M.load_plan_catalogue(self.dir / "plans.json")
        problems = R.activation_problems(stale, self.active, self.dir)
        self.assertTrue(any("does not match the active catalogue" in problem for problem in problems),
                        problems)
        with self.assertRaisesRegex(ValueError, "does not match the active catalogue"):
            R.activate(self.dir, stale["revision_id"], by="fixture-owner")

    def test_a_dependency_on_an_unknown_revision_is_refused_at_staging(self):
        with self.assertRaisesRegex(ValueError, "does not exist"):
            self.stage([name_correction("opencode-go.go", "Go (renamed)")],
                       requires=["rev-20990101T000000Z-ffffffffffff"])

    def test_a_blank_dependency_is_refused(self):
        with self.assertRaisesRegex(ValueError, "blank"):
            self.stage([name_correction("opencode-go.go", "Go (renamed)")], requires=["   "])

    def test_a_revision_cannot_require_itself(self):
        revision = self.stage([name_correction("opencode-go.go", "Go (renamed)")])
        tampered = {**revision, "requires": [revision["revision_id"]]}
        problems = R.validate(tampered, self.active, catalogue_dir=self.dir)
        self.assertTrue(any("cannot require itself" in problem for problem in problems), problems)


class CatalogueSemantics(AncestryCase):
    def test_a_price_only_revision_keeps_a_retirement(self):
        path = self.dir / "plans.json"
        doc = json.loads(path.read_text(encoding="utf-8"))
        plan = next(p for p in doc["plans"] if p["id"] == "commandcode.provider")
        plan["verification"]["status"] = "retired"
        path.write_text(json.dumps(doc), encoding="utf-8")
        seed_approved_ancestry(self.dir)
        self.active = M.load_plan_catalogue(path)
        revision = self.stage([price_correction("commandcode.provider", 16.0)])
        self.approve(revision, {"price_changed:commandcode.provider": "accept"})
        R.activate(self.dir, revision["revision_id"], by="fixture-owner")
        final = M.load_plan_catalogue(path)
        plan = next(p for p in final["plans"] if p["id"] == "commandcode.provider")
        self.assertEqual(plan["verification"]["status"], "retired")
        self.assertEqual(plan["price"]["amount"], 16.0)

    def test_malformed_windows_are_refused(self):
        with self.assertRaisesRegex(ValueError, "windows must be objects"):
            self.stage([{"plan_id": "opencode-go.go", "field": "windows", "value": [None],
                         "why": "malformed fixture", "evidence": {"source_id": "opencode-go-plan"}}])

    def test_a_missing_plan_cannot_satisfy_a_null_precondition(self):
        seed_approved_ancestry(self.dir)
        revision = self.stage([name_correction("opencode-go.go", "Go (renamed)")],
                              preconditions=[{"kind": "plan_field", "plan_id": "missing.plan",
                                              "field": "verification.status", "value": None}])
        self.approve(revision)
        problems = R.activation_problems(revision, self.active, self.dir)
        self.assertTrue(any("required plan missing.plan is missing" in problem for problem in problems),
                        problems)

    def test_a_missing_field_cannot_satisfy_a_null_precondition(self):
        seed_approved_ancestry(self.dir)
        revision = self.stage([name_correction("opencode-go.go", "Go (renamed)")],
                              preconditions=[{"kind": "plan_field", "plan_id": "opencode-go.go",
                                              "field": "verification.nope", "value": None}])
        self.approve(revision)
        problems = R.activation_problems(revision, self.active, self.dir)
        self.assertTrue(any("does not exist" in problem for problem in problems), problems)

    def test_a_numeric_field_matches_its_numeric_requirement(self):
        seed_approved_ancestry(self.dir)
        revision = self.stage([name_correction("opencode-go.go", "Go (renamed)")],
                              preconditions=[{"kind": "plan_field", "plan_id": "opencode-go.go",
                                              "field": "price.amount", "value": 10.0}])
        self.approve(revision)
        problems = R.activation_problems(revision, self.active, self.dir)
        self.assertFalse(any("required plan state" in problem for problem in problems), problems)

    def test_a_padded_decision_precondition_is_still_enforced(self):
        seed_approved_ancestry(self.dir)
        predecessor = self.stage([self._retirement(),
                                  name_correction("opencode-go.go", "Go (renamed)")])
        key = "verification_changed:commandcode.provider"
        self.approve(predecessor, {key: "reject", "name_changed:opencode-go.go": "accept"})
        R.activate(self.dir, predecessor["revision_id"], by="fixture-owner")
        self.active = M.load_plan_catalogue(self.dir / "plans.json")
        dependent = self.stage([name_correction("anthropic.claude-max-5x", "Claude Max 5x (renamed)")],
                               requires=[predecessor["revision_id"]],
                               preconditions=[{"kind": "decision",
                                               "revision_id": predecessor["revision_id"], "key": key}])
        self.approve(dependent)
        stored = R.load_revision(self.dir, dependent["revision_id"])
        stored["preconditions"] = [{**stored["preconditions"][0],
                                    "revision_id": f" {predecessor['revision_id']} "}]
        (R.revisions_dir(self.dir) / f"{dependent['revision_id']}.json").write_text(
            json.dumps(stored, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        problems = R.activation_problems(stored, self.active, self.dir)
        self.assertTrue(any("was not accepted" in problem for problem in problems), problems)

    def _retirement(self):
        return {"plan_id": "commandcode.provider", "field": "verification_status",
                "value": "retired", "checked_at": "2026-12-01",
                "why": "the plan is no longer published",
                "evidence": {"source_id": "commandcode-pricing"}}


class CliHelpers(unittest.TestCase):
    def setUp(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "catalogue_maintain", ROOT / "scripts" / "catalogue-maintain.py")
        assert spec is not None and spec.loader is not None
        self.cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.cli)

    def test_state_values_keep_the_catalogue_type(self):
        self.assertEqual(self.cli.state_value("12.0"), 12.0)
        self.assertIs(self.cli.state_value("true"), True)
        self.assertEqual(self.cli.state_value("retired"), "retired")
        with self.assertRaises(ValueError):
            self.cli.state_value("[1]")

    def test_blank_require_tokens_are_refused(self):
        self.assertEqual(self.cli.require_tokens(["a,b"]), ["a", "b"])
        with self.assertRaisesRegex(ValueError, "blank"):
            self.cli.require_tokens([" "])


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

    def test_a_refresh_does_not_restore_a_stale_status(self):
        seed_approved_ancestry(self.dir)
        revision = self.stage([
            {"plan_id": "x-subscription.teams", "field": "verification_status", "value": "verified",
             "checked_at": "2026-12-02", "why": "vendor confirms the plan is live",
             "evidence": {"source_id": "x-subscription-pricing"}},
            {"plan_id": "x-subscription.teams", "field": "verification_status", "value": "provisional",
             "checked_at": "2026-12-03", "why": "date-only re-read keeps the old status in the diff",
             "evidence": {"source_id": "x-subscription-pricing"}},
        ])
        keys = [change["key"] for change in revision["diff"]["changes"]]
        self.assertIn("verification_refreshed:x-subscription.teams", keys)
        self.approve(revision, {change["key"]: "accept" for change in revision["diff"]["changes"]})
        R.activate(self.dir, revision["revision_id"], by="fixture-owner")
        final = M.load_plan_catalogue(self.dir / "plans.json")
        plan = next(p for p in final["plans"] if p["id"] == "x-subscription.teams")
        self.assertEqual(plan["verification"]["status"], "verified")
        self.assertEqual(plan["verification"]["checked_at"], "2026-12-03")

    def test_a_rejected_retirement_keeps_its_old_note(self):
        seed_approved_ancestry(self.dir)
        before = next(p for p in self.active["plans"] if p["id"] == "commandcode.provider")
        revision = self.stage([
            {"plan_id": "commandcode.provider", "field": "verification_status", "value": "retired",
             "checked_at": "2026-12-01", "why": "the plan is no longer published",
             "evidence": {"source_id": "commandcode-pricing"}},
            {"plan_id": "commandcode.provider", "field": "verification_note",
             "value": "Retired: this wording must not appear without the decision.",
             "why": "describe the retirement", "evidence": {"source_id": "commandcode-pricing"}},
        ])
        retirement = "verification_changed:commandcode.provider"
        note = "verification_note_changed:commandcode.provider"
        self.assertIn(note, [change["key"] for change in revision["diff"]["changes"]])
        approved = self.approve(revision, {retirement: "reject"})
        self.assertNotIn(note, approved["decisions"])
        R.activate(self.dir, revision["revision_id"], by="fixture-owner")
        final = M.load_plan_catalogue(self.dir / "plans.json")
        plan = next(p for p in final["plans"] if p["id"] == "commandcode.provider")
        self.assertEqual(plan["verification"]["status"], "verified")
        self.assertEqual(plan["verification"]["notes"], before["verification"]["notes"])

    def test_two_authored_additions_cannot_share_an_id(self):
        addition = {"provider_family": "demo", "name": "Demo", "kind": "subscription",
                    "billing_arrangement": "recurring_subscription",
                    "price": {"amount": 5.0, "currency": "USD", "period": "month"},
                    "verification": {"status": "verified"}}
        corrections = [{"add_plan": {"id": "demo.one", **addition}, "why": "first",
                        "evidence": {"source_id": "opencode-go-plan"}},
                       {"add_plan": {"id": "demo.one", **addition, "name": "Demo Two"}, "why": "second",
                        "evidence": {"source_id": "opencode-go-plan"}}]
        with self.assertRaisesRegex(ValueError, "more than once"):
            R.correction_report(self.active, corrections)

    def test_authored_windows_compare_in_loader_order(self):
        plan = max(self.active["plans"],
                   key=lambda p: len((p.get("entitlements") or {}).get("windows") or []))
        windows = list((plan.get("entitlements") or {}).get("windows") or [])
        self.assertGreaterEqual(len(windows), 2, "need a plan with at least two windows")
        correction = {"plan_id": plan["id"], "field": "windows", "value": list(reversed(windows)),
                      "why": "same windows in a different authored order",
                      "evidence": {"source_id": "anthropic-claude-pricing"}}
        report = R.correction_report(self.active, [correction])
        self.assertEqual([change for change in report["changes"] if change["action"] == "windows_changed"], [])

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

"""Permanent regression cover: a published feed must not cost a member their plan.

The failure this guards against is silent. When ``build_feed`` withheld retired
rows, a client with Live Updates enabled resolved its memberships against a feed
that no longer contained the plan a member was paying for. The account survived
and the recorded override survived, but the plan identity and the
catalogue-derived fee vanished from the fee summary and from the currency
totals, so the member's monthly total simply looked smaller with nothing to say
a subscription had been dropped.

Two kinds of assertion live here, deliberately separated:

* **Historical facts** are pinned to
  ``fixtures/catalogue/financial-2026-12-02.1/plans.json`` — a byte-identical
  copy of the approved catalogue (digest asserted below). They state what that
  revision retired and what each retired plan was worth, so a later catalogue
  revision cannot silently change the numbers they check, nor make them fail for
  an unrelated reason. A regression must be reported as a regression.
* **Current behaviour** is validated against the live ``catalogue/plans.json``,
  so a newer catalogue still has to satisfy every invariant: validation, limits,
  retention of whatever rows it retires, and unselectability of those rows.

If the live catalogue ever contains no retired plans, the current-behaviour
checks skip with a stated reason rather than passing vacuously.
"""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from wolfmark_ledger import membership as mem
from wolfmark_ledger import membership_api as api
from wolfmark_ledger import membership_live as live
from wolfmark_ledger import plans_feed

ROOT = Path(__file__).resolve().parents[1]
CATALOGUE = ROOT / "catalogue" / "plans.json"
FIXTURE = ROOT / "test" / "fixtures" / "catalogue" / "financial-2026-12-02.1" / "plans.json"
AT = "2026-12-04T00:00:00+00:00"

#: The approved revision these historical assertions describe, and its digest.
PINNED_VERSION = "2026-12-02.1"
PINNED_SHA256 = "867553567227451a48dfd3a53b63687e65eaf3d84c871036ecf1857baf36ca25"
PINNED_PLANS = 66

# The rows that revision retires. Named explicitly so this file states what it
# is protecting rather than discovering it at runtime.
RETIRED_PROVIDER = "commandcode.provider"
RETIRED_CLINE = "cline-pass.standard"

# What the pinned revision records for them.
PROVIDER_FEE = 15.0
PROVIDER_CURRENCY = "USD"
PROVIDER_NAME = "Provider"

# A third, healthy subscription so totals can be shown to be complete.
HEALTHY_GOAT = "commandcode.goat"
HEALTHY_CLAUDE = "anthropic.claude-max-5x"
TOTAL_WITH_PROVIDER = {"USD/month": 125.0}


def _read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _content_digest(path):
    """sha256 of the file's content, with line endings normalised to LF.

    A Windows checkout translates the stored LF endings to CRLF (``core.autocrlf``),
    which changes the byte digest while leaving the document identical. Pinning the
    raw-byte digest would fail on Windows for a reason that has nothing to do with
    the catalogue's content, so the comparison is made on normalised bytes.
    """
    raw = path.read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(raw).hexdigest()


def load_fixture():
    """The pinned 2026-12-02.1 catalogue. Historical facts come from here."""
    return _read(FIXTURE)


def load_live_catalogue():
    """The current catalogue. Structural and behavioural checks come from here."""
    return _read(CATALOGUE)


def feed_from(catalogue):
    doc, problems = plans_feed.build_feed(catalogue, generated_at=AT)
    assert not problems, problems
    return doc


def built_fixture_feed():
    return feed_from(load_fixture())


def built_live_feed():
    return feed_from(load_live_catalogue())


def validated(doc):
    """The feed as the client parses it, or a hard failure."""
    book, problems = live.validate_feed(json.loads(json.dumps(doc)))
    if problems or book is None:
        raise AssertionError(f"feed failed client validation: {problems}")
    return book


def override(amount, tag, currency="USD"):
    """A fee revision in the shape the product records, so a real fee is tested."""
    return {"id": f"r-{tag}", "amount": amount, "currency": currency,
            "period": "month", "billing_cycle": {"anchor_day": 1, "period": "month"},
            "effective_from": "2026-10-01T00:00:00Z", "effective_to": None,
            "reason": "legacy_pricing", "note": tag,
            "recorded_at": "2026-10-01T09:00:00Z"}


def family_of(plan_id, catalogue):
    """The row's own provider_family, which the feed schema makes mandatory."""
    row = next(p for p in catalogue["plans"] if p["id"] == plan_id)
    return row["provider_family"]


def account(plan_id, fee_overrides=None, *, catalogue=None):
    """A stored membership whose family is taken from the catalogue row.

    Deriving the family from the plan id would encode an assumption the product
    does not make: `provider_family` is a required feed field precisely because
    the id prefix is not authoritative.
    """
    record = {"id": f"a-{plan_id}", "family": family_of(plan_id, catalogue or load_fixture()),
              "plan_id": plan_id, "billing_arrangement": "subscription",
              "label": f"{plan_id} account"}
    if fee_overrides:
        record["fee_overrides"] = fee_overrides
    return record


def measure(catalogue, accounts):
    """(account payload, fee summary) for these accounts against this catalogue."""
    with tempfile.TemporaryDirectory() as tmp:
        store = Path(tmp) / "membership.json"
        store.write_text(json.dumps({"version": 1, "accounts": accounts}))
        cards = api.accounts_payload(path=store, catalogue=catalogue, at=AT)
        summary = api.fee_summary_payload(path=store, catalogue=catalogue, at=AT)
    return cards, summary


def retired_ids(catalogue):
    return {p["id"] for p in catalogue["plans"]
            if (p.get("verification") or {}).get("status") == "retired"}


class PinnedFixtureIsTheApprovedRevision(unittest.TestCase):
    """The pin itself: without this, every historical assertion below is unfounded."""

    def test_fixture_matches_the_approved_digest(self):
        digest = _content_digest(FIXTURE)
        self.assertEqual(digest, PINNED_SHA256,
                         "the pinned financial fixture is not the approved revision")

    def test_fixture_matches_the_approved_digest_as_stored(self):
        """On a checkout that does not rewrite line endings, the raw bytes match too."""
        if b"\r" in FIXTURE.read_bytes():
            self.skipTest("checkout uses CRLF; content digest above already covers it")
        self.assertEqual(hashlib.sha256(FIXTURE.read_bytes()).hexdigest(), PINNED_SHA256)

    def test_fixture_is_the_expected_revision(self):
        book = load_fixture()
        self.assertEqual(book["catalogue_version"], PINNED_VERSION)
        self.assertEqual(len(book["plans"]), PINNED_PLANS)

    def test_fixture_still_contains_the_rows_it_protects(self):
        retired = retired_ids(load_fixture())
        self.assertIn(RETIRED_PROVIDER, retired)
        self.assertIn(RETIRED_CLINE, retired)


class HistoricPlanIdentitySurvivesRefresh(unittest.TestCase):
    """1. Existing plan identity survives a feed refresh (pinned revision)."""

    def test_retired_plan_is_published(self):
        ids = {entry["id"] for entry in built_fixture_feed()["plans"]}
        self.assertIn(RETIRED_PROVIDER, ids)
        self.assertIn(RETIRED_CLINE, ids)

    def test_retired_plan_keeps_its_retired_status_in_the_feed(self):
        by_id = {entry["id"]: entry for entry in built_fixture_feed()["plans"]}
        for plan_id in (RETIRED_PROVIDER, RETIRED_CLINE):
            self.assertEqual(by_id[plan_id]["verification"]["status"], "retired")

    def test_existing_membership_keeps_its_plan_identity(self):
        cards, _ = measure(built_fixture_feed(), [account(RETIRED_PROVIDER)])
        card = cards["accounts"][0]
        self.assertEqual((card.get("plan") or {}).get("id"), RETIRED_PROVIDER)
        self.assertEqual((card.get("plan") or {}).get("name"), PROVIDER_NAME)

    def test_identity_is_identical_between_bundled_and_published(self):
        """The refresh must not change what the member's plan resolves to."""
        bundled, _ = measure(load_fixture(), [account(RETIRED_PROVIDER)])
        published, _ = measure(built_fixture_feed(), [account(RETIRED_PROVIDER)])
        self.assertEqual((bundled["accounts"][0].get("plan") or {}).get("id"),
                         (published["accounts"][0].get("plan") or {}).get("id"))


class HistoricFeesSurviveRefresh(unittest.TestCase):
    """2. Catalogue-derived and overridden fees survive (pinned revision)."""

    def test_catalogue_derived_fee_survives(self):
        cards, _ = measure(built_fixture_feed(), [account(RETIRED_PROVIDER)])
        fee = cards["accounts"][0].get("fee") or {}
        effective = fee.get("effective") or {}
        self.assertEqual(effective.get("amount"), PROVIDER_FEE)
        self.assertEqual(effective.get("currency"), PROVIDER_CURRENCY)
        self.assertEqual(fee.get("basis"), "catalogue")

    def test_overridden_fee_survives(self):
        accounts = [account(RETIRED_PROVIDER, [override(PROVIDER_FEE, "provider")])]
        cards, _ = measure(built_fixture_feed(), accounts)
        fee = cards["accounts"][0].get("fee") or {}
        self.assertEqual((fee.get("effective") or {}).get("amount"), PROVIDER_FEE)
        self.assertEqual((fee.get("effective") or {}).get("source"), "account_override")

    def test_overridden_fee_still_survives_when_it_differs_from_catalogue(self):
        """A member paying a legacy amount keeps that amount, not the catalogue one."""
        accounts = [account(RETIRED_PROVIDER, [override(12.5, "legacy")])]
        cards, _ = measure(built_fixture_feed(), accounts)
        self.assertEqual(((cards["accounts"][0].get("fee") or {}).get("effective")
                          or {}).get("amount"), 12.5)

    def test_fee_is_identical_between_bundled_and_published(self):
        for overrides in (None, [override(PROVIDER_FEE, "provider")]):
            accounts = [account(RETIRED_PROVIDER, overrides)]
            bundled, _ = measure(load_fixture(), accounts)
            published, _ = measure(built_fixture_feed(), accounts)
            self.assertEqual(
                (bundled["accounts"][0].get("fee") or {}).get("effective"),
                (published["accounts"][0].get("fee") or {}).get("effective"))


class HistoricSummariesAndEconomicsStayAccurate(unittest.TestCase):
    """3. Fee summaries and economics remain accurate (pinned revision)."""

    def test_fee_summary_lists_the_retired_plan(self):
        _, summary = measure(built_fixture_feed(), [account(RETIRED_PROVIDER)])
        plan_ids = {entry["plan_id"] for entry in summary["fees"]}
        self.assertIn(RETIRED_PROVIDER, plan_ids)

    def test_currency_totals_match_between_bundled_and_published(self):
        accounts = [account(RETIRED_PROVIDER), account(HEALTHY_GOAT),
                    account(HEALTHY_CLAUDE)]
        _, bundled = measure(load_fixture(), accounts)
        _, published = measure(built_fixture_feed(), accounts)
        self.assertEqual(bundled["totals_by_currency_period"],
                         published["totals_by_currency_period"])
        # And the total is not silently short by the retired subscription.
        self.assertEqual(published["totals_by_currency_period"], TOTAL_WITH_PROVIDER)

    def test_retired_plan_contributes_its_fee_to_the_total(self):
        _, summary = measure(built_fixture_feed(), [account(RETIRED_PROVIDER)])
        self.assertEqual(summary["totals_by_currency_period"],
                         {"USD/month": PROVIDER_FEE})

    def test_unpriced_retired_plan_adds_no_invented_fee(self):
        """Retention must not turn an unpriced plan into a priced one."""
        _, summary = measure(built_fixture_feed(), [account(RETIRED_CLINE)])
        self.assertEqual(summary["totals_by_currency_period"], {})

    def test_retired_plan_is_never_proposed_as_a_replacement(self):
        """A retired plan must not become advice to re-buy it.

        The saved plan is not exempt, so this checks the *candidate*: a member on
        a current plan whose provider reports a label naming only a retired plan
        gets no prompt.
        """
        book = validated(built_fixture_feed())
        for reported in ("Provider",):
            self.assertIsNone(
                mem.plan_reconfirmation(account(HEALTHY_GOAT), book, {"plan": reported}),
                f"a retired plan must not be proposed for {reported!r}")

    def test_a_current_plan_is_not_reconfirmed_towards_a_retired_plan(self):
        """Current -> retired: the retired row is resolvable but never suggested."""
        book = validated(built_fixture_feed())
        self.assertIsNone(
            mem.plan_reconfirmation(account(HEALTHY_GOAT), book, {"plan": "Provider"}),
            "a retired plan must never be proposed for a current plan")

    def test_retired_plan_can_be_reconfirmed_onto_a_current_tier(self):
        """Retired -> current: moving off a dead plan is a legitimate reconfirmation."""
        book = validated(built_fixture_feed())
        flag = mem.plan_reconfirmation(account(RETIRED_PROVIDER), book, {"plan": "Goat"})
        self.assertIsNotNone(flag, "a member on a retired plan may move to a live one")
        assert flag is not None
        self.assertTrue(flag["required"])
        self.assertEqual(flag["suggested_plan_id"], HEALTHY_GOAT)
        self.assertEqual(flag["saved_plan_id"], RETIRED_PROVIDER)

    def test_retired_plan_reported_unchanged_is_not_flagged(self):
        """Retired -> same retired: nothing changed, so no prompt."""
        book = validated(built_fixture_feed())
        self.assertIsNone(
            mem.plan_reconfirmation(account(RETIRED_PROVIDER), book, {"plan": PROVIDER_NAME}))

    def test_ambiguous_label_fallback_ignores_retired_candidates(self):
        """The no-single-candidate branch must not recognise a retired-only label.

        Uses a small synthetic family: two retired rows share the label
        "Legacy", so there is no exact match and more than one alias candidate —
        exactly the shape that reaches the fallback. In the real commandcode
        catalogue every such label also substring-matches the live "Pro" plan,
        which would mask the behaviour under test.
        """
        def row(plan_id, name, status):
            return {"id": plan_id, "provider_family": "demo", "name": name,
                    "price": {"amount": 5.0, "currency": "USD", "period": "month"},
                    "verification": {"status": status}}

        book = {"catalogue_version": "t-1", "plans": [
            row("demo.current", "Current", "verified"),
            row("demo.legacy-one", "Legacy One", "retired"),
            row("demo.legacy-two", "Legacy Two", "retired"),
        ], "sources": []}
        saved = {"id": "a", "family": "demo", "plan_id": "demo.current",
                 "billing_arrangement": "subscription"}

        # Confirm the fallback is what this case exercises, not an earlier return.
        proposal = mem.propose_plan({"plan": "Legacy"}, book, "demo") or {}
        self.assertIsNone(proposal.get("plan_id"), "the label must reach the fallback")
        self.assertEqual(proposal.get("confidence"), "none")

        # Only retired rows recognise "Legacy". Excluding them means no prompt.
        self.assertIsNone(
            mem.plan_reconfirmation(saved, book, {"plan": "Legacy"}),
            "a retired-only label must not prompt")

        # Control: the same shape with live rows still prompts, proving the branch
        # is exercised rather than skipped for an unrelated reason.
        live_only = {"catalogue_version": "t-1", "plans": [
            row("demo.current", "Current", "verified"),
            row("demo.other-one", "Other One", "verified"),
            row("demo.other-two", "Other Two", "verified"),
        ], "sources": []}
        other = {"id": "b", "family": "demo", "plan_id": "demo.current",
                 "billing_arrangement": "subscription"}
        control = mem.propose_plan({"plan": "Other"}, live_only, "demo") or {}
        self.assertIsNone(control.get("plan_id"))
        self.assertIsNotNone(
            mem.plan_reconfirmation(other, live_only, {"plan": "Other"}),
            "a live-only ambiguous label still reconfirms")

    def test_a_current_plan_is_still_reconfirmed_against_a_live_tier(self):
        """Current -> different current: the ordinary case still works."""
        book = validated(built_fixture_feed())
        flag = mem.plan_reconfirmation(account(HEALTHY_GOAT), book, {"plan": "Max 20x"})
        self.assertIsNotNone(flag, "a current plan reported under another tier must flag")
        assert flag is not None  # narrowed for the type checker; asserted above
        self.assertTrue(flag["required"])

    def test_economics_resolves_the_retired_plan(self):
        from wolfmark_ledger import economics
        resolved = economics._plan_for(account(RETIRED_PROVIDER),
                                       validated(built_fixture_feed()))
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.get("id"), RETIRED_PROVIDER)


class HistoricRetiredPlansCannotBeNewlySelected(unittest.TestCase):
    """4. Retired plans cannot be newly selected (pinned revision)."""

    def test_retired_plan_is_not_eligible_for_selection(self):
        book = validated(built_fixture_feed())
        rows = {entry["id"]: entry for entry in book["plans"]}
        for plan_id in (RETIRED_PROVIDER, RETIRED_CLINE):
            eligible, excluded = mem.selectable_plans(book, rows[plan_id]["provider_family"])
            self.assertFalse(any(p["id"] == plan_id for p in eligible),
                             f"{plan_id} is retired but offered for selection")
            self.assertTrue(any(p["id"] == plan_id for p in excluded))

    def test_eligibility_states_why_the_plan_is_excluded(self):
        book = validated(built_fixture_feed())
        _, excluded = mem.selectable_plans(book, "commandcode")
        row = next(p for p in excluded if p["id"] == RETIRED_PROVIDER)
        self.assertFalse(row["eligibility"]["eligible"])
        self.assertTrue(any("retired" in reason
                            for reason in row["eligibility"]["reasons"]))

    def test_publishing_the_row_does_not_make_it_selectable(self):
        """Retention and selectability are independent: prove the link."""
        book = validated(built_fixture_feed())
        self.assertIn(RETIRED_PROVIDER, mem.plan_index(book))
        eligible, _ = mem.selectable_plans(book, "commandcode")
        self.assertNotIn(RETIRED_PROVIDER, [p["id"] for p in eligible])

    def test_a_non_retired_plan_in_the_same_family_is_still_selectable(self):
        book = validated(built_fixture_feed())
        eligible, _ = mem.selectable_plans(book, "commandcode")
        self.assertIn(HEALTHY_GOAT, [p["id"] for p in eligible])


class CurrentCatalogueHoldsTheSameInvariants(unittest.TestCase):
    """5. The live catalogue still satisfies every invariant.

    These are the checks that must survive catalogue revisions. Nothing here
    asserts historical prices: it asserts structure and behaviour.
    """

    def test_generated_feed_passes_client_validation(self):
        doc = built_live_feed()
        book = validated(doc)
        self.assertEqual(len(book["plans"]), len(doc["plans"]))

    def test_feed_is_within_the_client_size_limit(self):
        encoded = json.dumps(built_live_feed()).encode()
        self.assertLessEqual(len(encoded), live.FEED_MAX_BYTES,
                             f"feed is {len(encoded)} bytes, client limit "
                             f"{live.FEED_MAX_BYTES}")

    def test_feed_is_within_the_plan_count_limit(self):
        self.assertLessEqual(len(built_live_feed()["plans"]), live.FEED_MAX_ITEMS)

    def test_every_catalogue_row_is_published(self):
        catalogue = load_live_catalogue()
        self.assertEqual(len(built_live_feed()["plans"]), len(catalogue["plans"]))

    def test_no_retired_row_the_catalogue_records_is_withheld(self):
        catalogue = load_live_catalogue()
        expected = retired_ids(catalogue)
        if not expected:
            self.skipTest("the live catalogue retires no plans; nothing to retain")
        published = {entry["id"] for entry in built_live_feed()["plans"]
                     if entry["verification"]["status"] == "retired"}
        self.assertEqual(published, expected,
                         "every retired catalogue row must be published")

    def test_retired_rows_in_the_live_catalogue_are_unselectable(self):
        book = validated(built_live_feed())
        expected = retired_ids(load_live_catalogue())
        if not expected:
            self.skipTest("the live catalogue retires no plans; nothing to check")
        rows = {entry["id"]: entry for entry in book["plans"]}
        for plan_id in expected:
            eligible, excluded = mem.selectable_plans(book, rows[plan_id]["provider_family"])
            self.assertNotIn(plan_id, [p["id"] for p in eligible],
                             f"{plan_id} is retired but offered for selection")
            self.assertIn(plan_id, [p["id"] for p in excluded])

    def test_over_limit_is_reported_not_silently_truncated(self):
        many = [{"id": f"p-{i:03d}", "provider_family": "demo",
                 "name": f"p {i}", "price": {"amount": 1.0, "currency": "USD",
                                             "period": "month"},
                 "verification": {"status": "verified"}} for i in range(205)]
        doc, problems = plans_feed.build_feed(
            {"catalogue_version": "t", "plans": many, "sources": []})
        self.assertEqual(len(doc["plans"]), live.FEED_MAX_ITEMS)
        self.assertTrue(any("feed limit" in p for p in problems))


if __name__ == "__main__":
    unittest.main()

"""Permanent regression cover: a published feed must not cost a member their plan.

The failure this guards against is silent. When ``build_feed`` withheld retired
rows, a client with Live Updates enabled resolved its memberships against a feed
that no longer contained the plan a member was paying for. The account survived
and the recorded override survived, but the plan identity and the
catalogue-derived fee vanished from the fee summary and from the currency
totals, so the member's monthly total simply looked smaller with nothing to say
a subscription had been dropped.

Each test below pins one link in that chain against the real 2026-12-02.1
catalogue, so a future change that reintroduces the filter fails here rather
than in someone's accounts.
"""
from __future__ import annotations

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
AT = "2026-12-04T00:00:00+00:00"

# The two rows the approved catalogue retires. Named explicitly so this file
# states what it is protecting rather than discovering it at runtime.
RETIRED_PROVIDER = "commandcode.provider"
RETIRED_CLINE = "cline-pass.standard"


def load_catalogue():
    return json.loads(CATALOGUE.read_text(encoding="utf-8-sig"))


def build_feed():
    doc, problems = plans_feed.build_feed(load_catalogue(), generated_at=AT)
    assert not problems, problems
    return doc


def validated_feed():
    """The published feed as the client parses it, or a hard failure."""
    doc = build_feed()
    book, problems = live.validate_feed(json.loads(json.dumps(doc)))
    if problems or book is None:
        raise AssertionError(f"published feed failed client validation: {problems}")
    return book


def override(amount, tag, currency="USD"):
    """A fee revision in the shape the product records, so a real fee is tested."""
    return {"id": f"r-{tag}", "amount": amount, "currency": currency,
            "period": "month", "billing_cycle": {"anchor_day": 1, "period": "month"},
            "effective_from": "2026-10-01T00:00:00Z", "effective_to": None,
            "reason": "legacy_pricing", "note": tag,
            "recorded_at": "2026-10-01T09:00:00Z"}


def account(plan_id, fee_overrides=None):
    record = {"id": f"a-{plan_id}", "family": plan_id.split(".")[0],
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


class PlanIdentitySurvivesRefresh(unittest.TestCase):
    """1. Existing plan identity survives a feed refresh."""

    def test_retired_plan_is_published(self):
        ids = {entry["id"] for entry in build_feed()["plans"]}
        self.assertIn(RETIRED_PROVIDER, ids)
        self.assertIn(RETIRED_CLINE, ids)

    def test_retired_plan_keeps_its_retired_status_in_the_feed(self):
        by_id = {entry["id"]: entry for entry in build_feed()["plans"]}
        for plan_id in (RETIRED_PROVIDER, RETIRED_CLINE):
            self.assertEqual(by_id[plan_id]["verification"]["status"], "retired")

    def test_existing_membership_keeps_its_plan_identity(self):
        cards, _ = measure(build_feed(), [account(RETIRED_PROVIDER)])
        card = cards["accounts"][0]
        self.assertEqual((card.get("plan") or {}).get("id"), RETIRED_PROVIDER)
        self.assertEqual((card.get("plan") or {}).get("name"), "Provider")

    def test_identity_is_identical_between_bundled_and_published(self):
        """The refresh must not change what the member's plan resolves to."""
        bundled, _ = measure(load_catalogue(), [account(RETIRED_PROVIDER)])
        published, _ = measure(build_feed(), [account(RETIRED_PROVIDER)])
        self.assertEqual((bundled["accounts"][0].get("plan") or {}).get("id"),
                         (published["accounts"][0].get("plan") or {}).get("id"))


class FeesSurviveRefresh(unittest.TestCase):
    """2. Catalogue-derived and overridden fees survive."""

    def test_catalogue_derived_fee_survives(self):
        cards, _ = measure(build_feed(), [account(RETIRED_PROVIDER)])
        effective = ((cards["accounts"][0].get("fee") or {}).get("effective")) or {}
        self.assertEqual(effective.get("amount"), 15.0)
        self.assertEqual(effective.get("currency"), "USD")
        self.assertEqual((cards["accounts"][0].get("fee") or {}).get("basis"),
                         "catalogue")

    def test_overridden_fee_survives(self):
        accounts = [account(RETIRED_PROVIDER, [override(15.0, "provider")])]
        cards, _ = measure(build_feed(), accounts)
        fee = cards["accounts"][0].get("fee") or {}
        self.assertEqual((fee.get("effective") or {}).get("amount"), 15.0)
        self.assertEqual((fee.get("effective") or {}).get("source"), "account_override")

    def test_overridden_fee_still_survives_when_it_differs_from_catalogue(self):
        """A member paying a legacy amount keeps that amount, not the new one."""
        accounts = [account(RETIRED_PROVIDER, [override(12.5, "legacy")])]
        cards, _ = measure(build_feed(), accounts)
        self.assertEqual(((cards["accounts"][0].get("fee") or {}).get("effective")
                          or {}).get("amount"), 12.5)

    def test_fee_is_identical_between_bundled_and_published(self):
        for overrides in (None, [override(15.0, "provider")]):
            accounts = [account(RETIRED_PROVIDER, overrides)]
            bundled, _ = measure(load_catalogue(), accounts)
            published, _ = measure(build_feed(), accounts)
            self.assertEqual(
                (bundled["accounts"][0].get("fee") or {}).get("effective"),
                (published["accounts"][0].get("fee") or {}).get("effective"))


class SummariesAndEconomicsStayAccurate(unittest.TestCase):
    """3. Fee summaries and economics remain accurate."""

    def test_fee_summary_lists_the_retired_plan(self):
        _, summary = measure(build_feed(), [account(RETIRED_PROVIDER)])
        plan_ids = {entry["plan_id"] for entry in summary["fees"]}
        self.assertIn(RETIRED_PROVIDER, plan_ids)

    def test_currency_totals_match_between_bundled_and_published(self):
        accounts = [account(RETIRED_PROVIDER), account("commandcode.goat"),
                    account("anthropic.claude-max-5x")]
        _, bundled = measure(load_catalogue(), accounts)
        _, published = measure(build_feed(), accounts)
        self.assertEqual(bundled["totals_by_currency_period"],
                         published["totals_by_currency_period"])
        # And the total is not silently short by the retired subscription.
        self.assertEqual(published["totals_by_currency_period"], {"USD/month": 125.0})

    def test_retired_plan_contributes_its_fee_to_the_total(self):
        _, summary = measure(build_feed(), [account(RETIRED_PROVIDER)])
        self.assertEqual(summary["totals_by_currency_period"], {"USD/month": 15.0})

    def test_unpriced_retired_plan_adds_no_invented_fee(self):
        """Retention must not turn an unpriced plan into a priced one."""
        _, summary = measure(build_feed(), [account(RETIRED_CLINE)])
        self.assertEqual(summary["totals_by_currency_period"], {})

    def test_economics_resolves_the_retired_plan(self):
        from wolfmark_ledger import economics
        book = validated_feed()
        resolved = economics._plan_for(account(RETIRED_PROVIDER), book)
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.get("id"), RETIRED_PROVIDER)


class RetiredPlansCannotBeNewlySelected(unittest.TestCase):
    """4. Retired plans cannot be newly selected."""

    def test_retired_plan_is_not_eligible_for_selection(self):
        book = validated_feed()
        for plan_id in (RETIRED_PROVIDER, RETIRED_CLINE):
            family = plan_id.split(".")[0]
            eligible, excluded = mem.selectable_plans(book, family)
            self.assertFalse(any(p["id"] == plan_id for p in eligible),
                             f"{plan_id} is retired but offered for selection")
            self.assertTrue(any(p["id"] == plan_id for p in excluded))

    def test_eligibility_states_why_the_plan_is_excluded(self):
        book = validated_feed()
        _, excluded = mem.selectable_plans(book, "commandcode")
        row = next(p for p in excluded if p["id"] == RETIRED_PROVIDER)
        self.assertFalse(row["eligibility"]["eligible"])
        self.assertTrue(any("retired" in reason
                            for reason in row["eligibility"]["reasons"]))

    def test_publishing_the_row_does_not_make_it_selectable(self):
        """Retention and selectability are independent: prove the link."""
        book = validated_feed()
        self.assertIn(RETIRED_PROVIDER, mem.plan_index(book))
        eligible, _ = mem.selectable_plans(book, "commandcode")
        self.assertNotIn(RETIRED_PROVIDER, [p["id"] for p in eligible])

    def test_a_non_retired_plan_in_the_same_family_is_still_selectable(self):
        book = validated_feed()
        eligible, _ = mem.selectable_plans(book, "commandcode")
        self.assertIn("commandcode.goat", [p["id"] for p in eligible])


class ValidationAndLimitsHold(unittest.TestCase):
    """5. Feed validation and size limits remain satisfied."""

    def test_generated_feed_passes_client_validation(self):
        book = validated_feed()
        self.assertEqual(len(book["plans"]), len(build_feed()["plans"]))

    def test_feed_is_within_the_client_size_limit(self):
        encoded = json.dumps(build_feed()).encode()
        limit = live.FEED_MAX_BYTES
        self.assertLessEqual(len(encoded), limit,
                             f"feed is {len(encoded)} bytes, client limit {limit}")

    def test_feed_is_within_the_plan_count_limit(self):
        doc = build_feed()
        self.assertLessEqual(len(doc["plans"]), live.FEED_MAX_ITEMS)

    def test_every_catalogue_row_is_published(self):
        raw = load_catalogue()
        self.assertEqual(len(build_feed()["plans"]), len(raw["plans"]))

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

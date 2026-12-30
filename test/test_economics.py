"""Subscription economics: fee normalisation, attribution and comparison.

Uses isolated SQLite fixtures and synthetic membership stores only. Prices
come from a fixture catalogue, so every expected value below is hand-derived:
Rate(2, 4, .5, 3) prices one million input tokens at exactly $2.00.
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from wolfmark_ledger import economics as E
from wolfmark_ledger import membership as M
from wolfmark_ledger import membership_store as mstore
from wolfmark_ledger import store
from wolfmark_ledger.pricing import Catalogue, Rate

NOW = datetime(2026, 10, 31, 12, tzinfo=timezone.utc).timestamp()


def plans_doc(*plans):
    return M.load_plan_catalogue({"catalogue_version": "test.1", "plans": list(plans)})


PLANS = plans_doc(
    {"id": "test.plus", "provider_family": "test", "name": "Test Plus",
     "price": {"amount": 20.0, "currency": "USD", "period": "month"}},
    {"id": "other.team", "provider_family": "other", "name": "Other Team",
     "price": {"amount": 240.0, "currency": "USD", "period": "year"}},
)


def account(aid, family, **kw):
    base = {"id": aid, "family": family, "label": aid,
            "route_slugs": [family], "credential_present": True,
            "billing_arrangement": "subscription",
            "plan_id": None, "fee_overrides": [], "manual_exhaustions": []}
    base.update(kw)
    return base


def override(amount, currency="USD", period="month", **kw):
    entry = {"id": f"r-{amount}-{period}", "amount": amount,
             "currency": currency, "period": period}
    entry.update(kw)
    return entry


class EconomicsCase(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.scratch.cleanup)
        self.dir = Path(self.scratch.name)
        self.events = self.dir / "usage.db"
        self.state = self.dir / "state.db"
        self.memberships = self.dir / "memberships.json"
        self.fx = self.dir / "fx-rates.json"
        self.profiles = self.dir / "billing-profiles.json"
        self.book = Catalogue({"test": {"m": Rate(2, 4, .5, 3)},
                               "other": {"m": Rate(2, 4, .5, 3)}},
                              "fixture", "test", "", "1")

    def create_events(self, rows=()):
        with closing(sqlite3.connect(self.events)) as conn:
            store._ensure_schema(conn)
            with conn:
                for index, row in enumerate(rows):
                    values = {"event_id": f"event-{index}", "ts": NOW - 1,
                              "model": "m", "provider": "test", "platform": "desktop",
                              "outcome": "ok", "recorded_at": NOW, **row}
                    columns = list(values)
                    conn.execute(f"INSERT INTO calls ({','.join(columns)}) VALUES "
                                 f"({','.join('?' for _ in columns)})", list(values.values()))

    def write_store(self, accounts):
        self.memberships.write_text(json.dumps({"version": 1, "accounts": accounts}))

    def report(self, **kwargs):
        return E.build_economics_report(
            now=kwargs.pop("now", NOW), event_db_path=self.events,
            state_db_path=self.state, membership_path=self.memberships,
            fx_file=self.fx, catalogue=self.book, plans=kwargs.pop("plans", PLANS),
            profiles_path=self.profiles, **kwargs)

    def anchor_coverage(self):
        self.create_events([{"event_id": "anchor", "ts": NOW - 170 * 86400,
                             "input_tokens": 10}])

    def windowed(self, monthly, result):
        # Window-allocated expenditure behind every same-window difference.
        return round(monthly * result["window_days"] / E.MEAN_MONTH_DAYS, 6)

    def assertHeadlineDifference(self, result, usage, monthly):
        # The backend sums per-account rounded differences while this
        # expectation windows the monthly total directly; the two paths can
        # straddle a 6dp rounding boundary depending on the window length,
        # so adjacent-grid-point equivalence is the contract (still four
        # orders of magnitude tighter than a cent). Row-level assertions
        # elsewhere pin the windowing maths exactly.
        expected = round(usage - self.windowed(monthly, result), 6)
        self.assertAlmostEqual(result["headline"]["difference_usd"], expected,
                               delta=2e-6)


class NormalisationTests(unittest.TestCase):
    def test_monthly_fee_counts_in_full(self):
        self.assertEqual(E.monthly_equivalent(20, "month"), 20.0)

    def test_annual_fee_contributes_one_twelfth(self):
        self.assertAlmostEqual(E.monthly_equivalent(240, "year"), 20.0)

    def test_quarterly_fee_contributes_one_third(self):
        self.assertAlmostEqual(E.monthly_equivalent(60, "quarter"), 20.0)

    def test_weekly_fee_uses_documented_annualised_factor(self):
        self.assertAlmostEqual(E.monthly_equivalent(5, "week"), 5 * 52 / 12)
        self.assertIn("52", E.monthly_factor_note())

    def test_unknown_period_is_not_zero(self):
        self.assertIsNone(E.monthly_equivalent(20, "fortnight"))
        self.assertIsNone(E.monthly_equivalent(20, None))

    def test_missing_amount_is_not_zero(self):
        self.assertIsNone(E.monthly_equivalent(None, "month"))
        self.assertIsNone(E.monthly_equivalent("20", "month"))
        self.assertIsNone(E.monthly_equivalent(True, "month"))


class RenewalTests(unittest.TestCase):
    def test_monthly_renewal_is_the_next_anchor_day(self):
        at = datetime(2026, 10, 15, 12, tzinfo=timezone.utc).timestamp()
        renewal = E.next_renewal(period="month", anchor_day=12, at=at)
        self.assertTrue(renewal["date_known"])
        self.assertEqual(renewal["date"], "2026-11-12T00:00:00Z")

    def test_monthly_anchor_clamps_to_month_length(self):
        at = datetime(2026, 2, 10, 12, tzinfo=timezone.utc).timestamp()
        renewal = E.next_renewal(period="month", anchor_day=31, at=at)
        self.assertEqual(renewal["date"], "2026-02-28T00:00:00Z")

    def test_annual_renewal_uses_the_anniversary_month(self):
        at = datetime(2026, 10, 31, 12, tzinfo=timezone.utc).timestamp()
        renewal = E.next_renewal(period="year", anchor_day=15,
                                 anniversary="2026-01-15T00:00:00Z", at=at)
        self.assertEqual(renewal["date"], "2027-01-15T00:00:00Z")

    def test_annual_renewal_without_anniversary_has_unknown_date(self):
        renewal = E.next_renewal(period="year", anchor_day=15, at=NOW)
        self.assertIsNone(renewal["date"])
        self.assertFalse(renewal["date_known"])

    def test_quarterly_renewal_steps_three_months(self):
        at = datetime(2026, 10, 31, 12, tzinfo=timezone.utc).timestamp()
        renewal = E.next_renewal(period="quarter", anchor_day=1,
                                 anniversary="2026-01-01T00:00:00Z", at=at)
        self.assertEqual(renewal["date"], "2027-01-01T00:00:00Z")

    def test_weekly_renewal_without_weekday_has_unknown_date(self):
        renewal = E.next_renewal(period="week", at=NOW)
        self.assertIsNone(renewal["date"])

    def test_weekly_renewal_uses_the_anniversary_weekday(self):
        # 2026-01-05 was a Monday; the next Monday after Sat 2026-10-31 is Nov 2.
        renewal = E.next_renewal(period="week", anniversary="2026-01-05T00:00:00Z", at=NOW)
        self.assertEqual(renewal["date"], "2026-11-02T00:00:00Z")

    def test_unsupported_period_has_unknown_date(self):
        renewal = E.next_renewal(period="fortnight", at=NOW)
        self.assertIsNone(renewal["date"])


class AttributionTests(unittest.TestCase):
    def test_exact_route_slug_attributes(self):
        mapping = E.attribute_routes([account("a", "test")], ["test"])
        self.assertEqual(mapping["by_account"]["a"]["basis"], "route")
        self.assertEqual(mapping["by_account"]["a"]["routes"],
                         [{"route": "test", "basis": "route"}])
        self.assertEqual(mapping["unattributed"], [])

    def test_route_claimed_twice_is_ambiguous_and_counted_once(self):
        first = account("a1", "test")
        second = account("a2", "test")
        mapping = E.attribute_routes([first, second], ["test"])
        self.assertEqual(mapping["by_account"], {})
        self.assertEqual(mapping["ambiguous"], {"test": ["a1", "a2"]})

    def test_unclaimed_route_in_multi_account_family_is_unattributed(self):
        first = account("a1", "test", route_slugs=["other-route"])
        second = account("a2", "test", route_slugs=["third-route"])
        mapping = E.attribute_routes([first, second], ["test"])
        self.assertEqual(mapping["by_account"], {})
        self.assertEqual(mapping["unattributed"], ["test"])

    def test_single_account_family_is_a_labelled_fallback(self):
        solo = account("solo", "test", route_slugs=["wire-variant"])
        mapping = E.attribute_routes([solo], ["test"])
        self.assertEqual(mapping["by_account"]["solo"]["basis"], "family")
        self.assertIn("only account", E.attribution_note("family"))

    def test_unknown_route_is_unattributed(self):
        mapping = E.attribute_routes([account("a", "test")], ["mystery"])
        self.assertEqual(mapping["by_account"], {})
        self.assertEqual(mapping["unattributed"], ["mystery"])

    def test_attribution_is_case_insensitive(self):
        mapping = E.attribute_routes([account("a", "test", route_slugs=["Test"])], ["TEST"])
        self.assertIn("a", mapping["by_account"])


class ComparisonTests(EconomicsCase):
    def test_happy_path_compares_fee_against_attributed_usage(self):
        self.anchor_coverage()
        self.write_store([account("a", "test", plan_id="test.plus")])
        self.create_events([{"ts": NOW - 100, "input_tokens": 1_000_000}])
        result = self.report(days=30, trend_months=0)
        headline = result["headline"]
        self.assertEqual(headline["status"], "ok")
        self.assertEqual(headline["fees_monthly_by_currency"],
                         [{"currency": "USD", "amount": 20.0}])
        self.assertEqual(headline["usage_usd"], 2.0)
        # Same-window comparison: $2 of usage against ~30 days of the $20 fee.
        expected = round(2.0 - self.windowed(20.0, result), 6)
        self.assertAlmostEqual(headline["difference_usd"], expected)
        self.assertGreater(headline["difference_usd"], -18.0)
        self.assertEqual(headline["difference_label"], "API value − usage spend − membership fees")
        row = result["accounts"][0]
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["monthly_equivalent"], {"amount": 20.0, "currency": "USD"})
        self.assertAlmostEqual(row["window_expenditure"]["amount"],
                               self.windowed(20.0, result))
        self.assertAlmostEqual(row["difference_usd"], expected)

    def test_window_allocation_scales_fees_to_the_reporting_window(self):
        self.assertAlmostEqual(E.allocate_to_window(20.0, E.MEAN_MONTH_DAYS), 20.0)
        self.assertAlmostEqual(E.allocate_to_window(20.0, E.MEAN_MONTH_DAYS / 2), 10.0)
        self.assertIsNone(E.allocate_to_window(None, 30.0))
        self.assertIsNone(E.allocate_to_window(20.0, None))
        self.assertIsNone(E.allocate_to_window(20.0, 0))
        self.assertIsNone(E.allocate_to_window(20.0, -5))
        self.assertIsNone(E.allocate_to_window(True, 30.0))

    def test_short_window_compares_days_of_fees_not_a_whole_month(self):
        self.anchor_coverage()
        self.write_store([account("a", "test", plan_id="test.plus")])
        self.create_events([{"ts": NOW - 100, "input_tokens": 1_000_000}])
        result = self.report(days=7, trend_months=0)
        # About a quarter of the $20 fee falls in a 7-day window; a whole
        # month of fees here would understate the comparison by ~$15.
        self.assertLess(result["window_days"], 8.0)
        expected = round(2.0 - self.windowed(20.0, result), 6)
        self.assertAlmostEqual(result["headline"]["difference_usd"], expected)
        self.assertGreater(result["headline"]["difference_usd"], -10.0)
        window_fees = result["headline"]["fees_window_by_currency"]
        self.assertEqual(len(window_fees), 1)
        self.assertAlmostEqual(window_fees[0]["amount"], self.windowed(20.0, result))
        # Monthly equivalents stay visible alongside the windowed figure.
        self.assertEqual(result["headline"]["fees_monthly_by_currency"],
                         [{"currency": "USD", "amount": 20.0}])

    def test_annual_fee_allocates_one_twelfth_but_renews_in_full(self):
        self.anchor_coverage()
        self.write_store([account("a", "other", plan_id="other.team",
                                  fee_overrides=[override(240, "USD", "year",
                                                          effective_from="2026-01-15T00:00:00Z")])])
        self.create_events([{"ts": NOW - 100, "provider": "other",
                             "input_tokens": 1_000_000}])
        result = self.report(days=30, trend_months=0)
        row = result["accounts"][0]
        self.assertAlmostEqual(row["monthly_equivalent"]["amount"], 20.0)
        self.assertEqual(row["renewal"]["amount"], 240.0)
        self.assertEqual(row["renewal"]["date"], "2027-01-15T00:00:00Z")
        self.assertAlmostEqual(row["difference_usd"],
                               round(2.0 - self.windowed(20.0, result), 6))

    def test_override_with_unknown_period_does_not_borrow_published_period(self):
        self.anchor_coverage()
        self.write_store([account("a", "test", plan_id="test.plus",
                                  fee_overrides=[override(40, "USD", None,
                                                          effective_from=NOW - 60 * 86400)])])
        self.create_events([{"ts": NOW - 100, "input_tokens": 1_000_000}])
        result = self.report(days=30, trend_months=0)
        row = result["accounts"][0]
        self.assertEqual(row["fee"]["amount"], 40)
        self.assertIsNone(row["fee"]["period"])
        self.assertIsNone(row["monthly_equivalent"]["amount"])
        self.assertIsNone(row["window_expenditure"]["amount"])
        self.assertEqual(row["status"], "unavailable")

    def test_window_split_keeps_unknown_override_period_unallocated(self):
        self.anchor_coverage()
        change = NOW - 15 * 86400
        self.write_store([account("a", "test", plan_id="test.plus",
                                  fee_overrides=[override(40, "USD", None,
                                                          effective_from=change)])])
        self.create_events([{"ts": NOW - 100, "input_tokens": 1_000_000}])
        result = self.report(days=30, trend_months=0)
        row = result["accounts"][0]
        self.assertIsNone(row["fee"]["period"])
        self.assertIsNone(row["monthly_equivalent"]["amount"])
        self.assertIsNone(row["window_expenditure"]["amount"])
        self.assertIsNone(row["difference_usd"])
        self.assertEqual(row["status"], "unavailable")

    def test_missing_fee_is_unavailable_not_zero(self):
        self.anchor_coverage()
        self.write_store([account("a", "test", plan_id="test.plus",
                                  fee_overrides=[],
                                  billing_arrangement="subscription")])
        bare = plans_doc({"id": "test.plus", "provider_family": "test",
                          "name": "Test Plus",
                          "price": {"amount": None, "currency": None, "period": "month"}})
        self.create_events([{"ts": NOW - 100, "input_tokens": 1_000_000}])
        result = self.report(days=30, trend_months=0, plans=bare)
        row = result["accounts"][0]
        self.assertEqual(row["status"], "unavailable")
        self.assertIsNone(row["monthly_equivalent"]["amount"])
        self.assertIsNone(row["difference_usd"])
        self.assertEqual(row["usage"]["list_usd"], 2.0)
        self.assertEqual(result["headline"]["status"], "unavailable")
        self.assertIsNone(result["headline"]["difference_usd"])

    def test_currency_group_does_not_report_zero_when_no_fee_is_known(self):
        self.anchor_coverage()
        bare_usd = plans_doc({"id": "test.plus", "provider_family": "test",
                              "name": "Test Plus",
                              "price": {"amount": None, "currency": "USD", "period": "month"}})
        self.write_store([account("a", "test", plan_id="test.plus")])
        self.create_events([{"ts": NOW - 100, "input_tokens": 1_000_000}])
        result = self.report(days=30, trend_months=0, plans=bare_usd)
        group = next(group for group in result["groups"] if group["currency"] == "USD")
        self.assertIsNone(group["monthly_fees"])
        self.assertEqual(group["fee_accounts"], 0)
        self.assertEqual(group["unknown_fee_accounts"], ["a"])
        monthly = next(row for row in result["headline"]["fees_monthly_by_currency"]
                       if row["currency"] == "USD")
        self.assertIsNone(monthly["amount"])

    def test_headline_compares_only_matched_accounts_when_a_fee_is_unknown(self):
        # One priced subscription plus one without a fee: the headline must
        # not present a complete-looking comparison over a silent subset.
        self.anchor_coverage()
        bare = plans_doc(
            {"id": "test.plus", "provider_family": "test", "name": "Test Plus",
             "price": {"amount": 20.0, "currency": "USD", "period": "month"}},
            {"id": "other.mystery", "provider_family": "other", "name": "Mystery",
             "price": {"amount": None, "currency": None, "period": "month"}})
        self.write_store([account("a", "test", plan_id="test.plus"),
                          account("b", "other", plan_id="other.mystery")])
        self.create_events([{"ts": NOW - 100, "input_tokens": 1_000_000},
                            {"ts": NOW - 90, "provider": "other",
                             "input_tokens": 1_000_000}])
        result = self.report(days=30, trend_months=0, plans=bare)
        headline = result["headline"]
        self.assertEqual(headline["status"], "partial")
        self.assertAlmostEqual(headline["difference_usd"], 2 - self.windowed(20, result), places=6)
        self.assertEqual(headline["comparison"]["value_usd"], 2)
        self.assertTrue(any("1 subscription(s) have no fee" in note
                            for note in headline["notes"]))
        # Observed usage is still reported; the comparison uses only the priced account.
        self.assertEqual(headline["usage_usd"], 4.0)

    def test_api_only_usage_cannot_manufacture_a_saving(self):
        self.anchor_coverage()
        self.write_store([account("a", "test", api_only=True,
                                  billing_arrangement="subscription",
                                  plan_id="test.plus")])
        self.create_events([{"ts": NOW - 100, "input_tokens": 10_000_000}])
        result = self.report(days=30, trend_months=0)
        self.assertEqual(result["accounts"], [])
        self.assertEqual(len(result["non_subscription_accounts"]), 1)
        other = result["non_subscription_accounts"][0]
        self.assertEqual(other["arrangement"], "api_only")
        self.assertEqual(other["usage"]["list_usd"], 20.0)
        self.assertIsNone(other["difference_usd"])
        self.assertEqual(result["headline"]["status"], "unavailable")

    def test_prepaid_and_unconfirmed_accounts_are_excluded(self):
        self.anchor_coverage()
        self.write_store([
            account("p", "test", billing_arrangement="prepaid"),
            account("u", "other", billing_arrangement="unconfirmed"),
        ])
        self.create_events([{"ts": NOW - 100, "input_tokens": 1_000_000},
                            {"ts": NOW - 90, "provider": "other",
                             "input_tokens": 1_000_000}])
        result = self.report(days=30, trend_months=0)
        self.assertEqual(result["accounts"], [])
        by_id = {r["account_id"]: r for r in result["non_subscription_accounts"]}
        self.assertEqual(by_id["p"]["usage"]["list_usd"], 2.0)
        self.assertIn("top-ups", by_id["p"]["explanation"])
        self.assertIn("not confirmed", by_id["u"]["explanation"])
        self.assertEqual(result["headline"]["status"], "unavailable")

    def test_usage_attributes_to_the_owning_account_only(self):
        self.anchor_coverage()
        self.write_store([
            account("a", "test", plan_id="test.plus"),
            account("b", "other", plan_id="other.team",
                    fee_overrides=[override(120, "USD", "year")]),
        ])
        self.create_events([{"ts": NOW - 100, "input_tokens": 1_000_000},
                            {"ts": NOW - 90, "provider": "other",
                             "input_tokens": 2_000_000}])
        result = self.report(days=30, trend_months=0)
        by_id = {r["account_id"]: r for r in result["accounts"]}
        self.assertEqual(by_id["a"]["usage"]["list_usd"], 2.0)
        self.assertEqual(by_id["b"]["usage"]["list_usd"], 4.0)
        self.assertAlmostEqual(by_id["a"]["difference_usd"],
                               round(2.0 - self.windowed(20.0, result), 6))
        # $120/yr is $10/mo against $4 of usage, both windowed.
        self.assertAlmostEqual(by_id["b"]["difference_usd"],
                               round(4.0 - self.windowed(10.0, result), 6))
        self.assertHeadlineDifference(result, 6.0, 30.0)
        coverage = result["coverage"]["attribution"]
        self.assertEqual(coverage["unattributed_tokens"], 0)
        self.assertEqual(coverage["ambiguous_tokens"], 0)

    def test_ambiguous_usage_is_counted_once_and_attributed_to_nobody(self):
        self.anchor_coverage()
        self.write_store([
            account("a1", "test", plan_id="test.plus"),
            account("a2", "test", plan_id="test.plus"),
        ])
        self.create_events([{"ts": NOW - 100, "input_tokens": 1_000_000}])
        result = self.report(days=30, trend_months=0)
        self.assertEqual(result["ambiguous"]["usage"]["tokens"], 1_000_000)
        self.assertEqual(result["ambiguous"]["usage"]["list_usd"], 2.0)
        for row in result["accounts"]:
            self.assertEqual(row["usage"]["tokens"], 0)
            self.assertAlmostEqual(row["difference_usd"],
                                   round(-self.windowed(20.0, result), 6))
        # Both fees stand, but the $2 of usage backs neither of them.
        self.assertHeadlineDifference(result, 0.0, 40.0)
        self.assertEqual(result["coverage"]["attribution"]["ambiguous_tokens"], 1_000_000)

    def test_mid_window_price_change_is_split_at_the_effective_date(self):
        self.anchor_coverage()
        change = NOW - 15 * 86400
        self.write_store([account("a", "test", fee_overrides=[
            override(20, "USD", "month", effective_from=NOW - 60 * 86400,
                     effective_to=change),
            override(40, "USD", "month", effective_from=change),
        ])])
        self.create_events([{"ts": NOW - 100, "input_tokens": 1_000_000}])
        result = self.report(days=30, trend_months=0)
        row = result["accounts"][0]
        self.assertEqual(row["status"], "ok")
        # The monthly figure stays the current run-rate; the window figure
        # blends each fee in force for its part.
        self.assertEqual(row["monthly_equivalent"], {"amount": 40.0, "currency": "USD"})
        since = datetime.fromisoformat(result["window"]["since"]).timestamp()
        until = datetime.fromisoformat(result["window"]["until"]).timestamp()
        wd = result["window_days"]
        expected = round(E.allocate_to_window(20.0, wd * (change - since) / (until - since))
                         + E.allocate_to_window(40.0, wd * (until - change) / (until - since)), 6)
        self.assertAlmostEqual(row["window_expenditure"]["amount"], expected)
        self.assertLess(self.windowed(20.0, result), row["window_expenditure"]["amount"])
        self.assertLess(row["window_expenditure"]["amount"], self.windowed(40.0, result))
        self.assertAlmostEqual(row["difference_usd"],
                               round(2.0 - row["window_expenditure_usd"], 6))
        self.assertTrue(any("in force then" in note for note in row["notes"]),
                        f"split explained: {row['notes']}")

    def test_mid_window_change_with_an_unpriced_part_is_unavailable(self):
        self.anchor_coverage()
        change = NOW - 15 * 86400
        self.write_store([account("a", "test", fee_overrides=[
            override(40, "USD", "month", effective_from=change),
        ])])
        self.create_events([{"ts": NOW - 100, "input_tokens": 1_000_000}])
        result = self.report(days=30, trend_months=0)
        row = result["accounts"][0]
        self.assertEqual(row["monthly_equivalent"]["amount"], 40.0)
        self.assertEqual(row["status"], "unavailable")
        self.assertIsNone(row["window_expenditure"]["amount"])
        self.assertIsNone(row["difference_usd"])
        self.assertTrue(any("no known fee" in note for note in row["notes"]),
                        f"gap explained: {row['notes']}")
        self.assertEqual(result["headline"]["status"], "unavailable")
        self.assertIsNone(result["headline"]["difference_usd"])

    def test_mid_window_currency_change_is_unavailable(self):
        self.anchor_coverage()
        change = NOW - 15 * 86400
        self.write_store([account("a", "test", fee_overrides=[
            override(20, "USD", "month", effective_from=NOW - 60 * 86400,
                     effective_to=change),
            override(40, "EUR", "month", effective_from=change),
        ])])
        self.create_events([{"ts": NOW - 100, "input_tokens": 1_000_000}])
        result = self.report(days=30, trend_months=0)
        row = result["accounts"][0]
        self.assertEqual(row["status"], "unavailable")
        self.assertIsNone(row["window_expenditure"]["amount"])
        self.assertIsNone(row["difference_usd"])
        self.assertTrue(any("currency changed" in note for note in row["notes"]),
                        f"gap explained: {row['notes']}")

    def test_split_conversion_cites_shared_fx_rate_once(self):
        self.anchor_coverage()
        change = NOW - 15 * 86400
        self.write_store([account("gbp", "test", fee_overrides=[
            override(3, "GBP", "month", effective_from=NOW - 60 * 86400,
                     effective_to=change),
            override(4, "GBP", "month", effective_from=change),
        ])])
        E.save_fx([{"currency": "GBP", "usd_per_unit": 1.25,
                    "as_of": "2026-10-31", "source": "Bank of England spot"}],
                  self.fx)
        self.create_events([{"ts": NOW - 100, "input_tokens": 1_000_000}])
        result = self.report(days=30, trend_months=0)
        row = result["accounts"][0]
        self.assertEqual(row["status"], "ok")
        cites = [n for n in row["notes"] if "Bank of England" in n]
        self.assertEqual(len(cites), 1, f"citation cited once: {row['notes']}")
        since = datetime.fromisoformat(result["window"]["since"]).timestamp()
        until = datetime.fromisoformat(result["window"]["until"]).timestamp()
        wd = result["window_days"]
        expected = round(E.allocate_to_window(3.75, wd * (change - since) / (until - since))
                         + E.allocate_to_window(5.0, wd * (until - change) / (until - since)), 6)
        self.assertAlmostEqual(row["window_expenditure_usd"], expected)

    def test_unattributed_usage_is_reported_separately(self):
        self.anchor_coverage()
        self.write_store([account("a", "test", plan_id="test.plus")])
        self.create_events([{"ts": NOW - 100, "input_tokens": 1_000_000},
                            {"ts": NOW - 90, "provider": "mystery", "model": "m",
                             "input_tokens": 500_000}])
        result = self.report(days=30, trend_months=0)
        self.assertEqual(result["unattributed"]["routes"], ["mystery"])
        self.assertEqual(result["unattributed"]["usage"]["tokens"], 500_000)
        self.assertEqual(result["accounts"][0]["usage"]["tokens"], 1_000_000)
        coverage = result["coverage"]["attribution"]
        self.assertEqual(coverage["attributed_tokens"]
                         + coverage["unattributed_tokens"]
                         + coverage["ambiguous_tokens"], 1_500_000)

    def test_zero_use_paid_with_unattributed_usage_is_theoretical(self):
        # F116 option 3: the zero is not proven when unattributed usage
        # exists that could belong to the account. Figures stand; the
        # definitive verdict is withheld.
        self.anchor_coverage()
        self.write_store([account("a", "test", plan_id="test.plus")])
        self.create_events([{"ts": NOW - 90, "provider": "mystery", "model": "m",
                             "input_tokens": 500_000}])
        result = self.report(days=30, trend_months=0)
        headline = result["headline"]
        self.assertEqual(headline["status"], "ok")
        self.assertLess(headline["difference_usd"], 0)
        self.assertTrue(headline["theoretical"])
        self.assertEqual(headline["verdict"], "theoretical")
        codes = [c["code"] for c in headline["note_codes"]]
        self.assertIn("econ_head_theoretical", codes)

    def test_zero_token_unattributed_call_is_still_a_coverage_gap(self):
        # A missing-usage call keeps one call with zero tokens; its usage
        # is unknown, so a paid zero-use account stays theoretical.
        self.anchor_coverage()
        self.write_store([account("a", "test", plan_id="test.plus")])
        self.create_events([{"ts": NOW - 90, "provider": "mystery", "model": "m",
                             "outcome": "missing_usage"}])
        result = self.report(days=30, trend_months=0)
        headline = result["headline"]
        self.assertEqual(headline["status"], "ok")
        self.assertEqual(headline["verdict"], "theoretical")

    def test_free_zero_use_account_does_not_force_theoretical(self):
        # A $0 free plan contributes no negative, so it must not trigger
        # the quiet-subscription qualifier. (The verdict here is still
        # theoretical, but via the unattributed-usage rule, not the free
        # account: the mystery usage could belong to the paid account.)
        plans = plans_doc(
            {"id": "test.free", "provider_family": "test", "name": "Test Free",
             "kind": "free",
             "price": {"amount": 0.0, "currency": "USD", "period": "month"}},
            {"id": "other.team", "provider_family": "other", "name": "Other Team",
             "price": {"amount": 240.0, "currency": "USD", "period": "year"}},
        )
        self.anchor_coverage()
        self.write_store([account("free", "test", plan_id="test.free"),
                          account("paid", "other", plan_id="other.team")])
        self.create_events([
            {"ts": NOW - 100, "provider": "other", "input_tokens": 1_000_000},
            {"ts": NOW - 90, "provider": "mystery", "model": "m",
             "input_tokens": 500_000},
        ])
        result = self.report(days=30, trend_months=0, plans=plans)
        headline = result["headline"]
        self.assertEqual(headline["status"], "ok")
        self.assertFalse(headline["theoretical"])
        self.assertTrue(headline["unattributed_gap"])
        self.assertEqual(headline["verdict"], "theoretical")
        codes = [c["code"] for c in headline["note_codes"]]
        self.assertIn("econ_head_unattributed", codes)
        self.assertNotIn("econ_head_theoretical", codes)

    def test_unattributed_usage_withholds_verdict_without_zero_use(self):
        # F116 audit: every paid account shows usage, but unattributed
        # usage leaves attributed value a lower bound. Figures stand;
        # the behind verdict is withheld.
        self.anchor_coverage()
        self.write_store([account("a", "test", plan_id="test.plus")])
        self.create_events([
            {"ts": NOW - 100, "input_tokens": 1_000_000},
            {"ts": NOW - 90, "provider": "mystery", "model": "m",
             "input_tokens": 500_000},
        ])
        result = self.report(days=30, trend_months=0)
        headline = result["headline"]
        self.assertEqual(headline["status"], "ok")
        self.assertLess(headline["difference_usd"], 0)
        self.assertFalse(headline["theoretical"])
        self.assertTrue(headline["unattributed_gap"])
        self.assertEqual(headline["verdict"], "theoretical")

    def test_zero_use_paid_with_full_attribution_stays_definitive(self):
        # F116: a zero nothing observed could belong to is a proven zero.
        self.anchor_coverage()
        self.write_store([account("a", "test", plan_id="test.plus")])
        self.create_events([])
        result = self.report(days=30, trend_months=0)
        headline = result["headline"]
        self.assertEqual(headline["status"], "ok")
        self.assertFalse(headline["theoretical"])
        self.assertEqual(headline["verdict"], "definitive")

    def test_unpriced_usage_marks_the_comparison_partial(self):
        self.anchor_coverage()
        self.write_store([account("a", "test", plan_id="test.plus")])
        self.create_events([{"ts": NOW - 100, "input_tokens": 1_000_000},
                            {"ts": NOW - 90, "model": "unknown-model",
                             "input_tokens": 1_000_000}])
        result = self.report(days=30, trend_months=0)
        row = result["accounts"][0]
        self.assertEqual(row["status"], "partial")
        self.assertEqual(row["usage"]["coverage"], 0.5)
        self.assertAlmostEqual(row["difference_usd"],
                               round(2.0 - self.windowed(20.0, result), 6))
        self.assertTrue(any("lower bound" in note for note in row["notes"]))
        self.assertTrue(any(note.startswith("Only 50.0%") for note in row["notes"]),
                        row["notes"])
        self.assertEqual(result["headline"]["status"], "partial")

    def test_unavailable_sibling_preserves_known_group_difference(self):
        self.anchor_coverage()
        plans = plans_doc(*[{"id": family + ".plus", "provider_family": family, "name": family,
                             "price": {"amount": 20, "currency": "USD", "period": "month"}}
                            for family in ("test", "other")])
        self.write_store([account("a", "test", plan_id="test.plus"),
                          account("b", "other", plan_id="other.plus")])
        self.create_events([{"ts": NOW-100, "input_tokens": 1000000},
                            {"ts": NOW-90, "provider": "other", "model": "missing", "input_tokens": 500}])
        result = self.report(days=30, trend_months=0, plans=plans)
        group = result["groups"][0]
        self.assertEqual(group["status"], "partial")
        self.assertAlmostEqual(group["difference_usd"], 2 - self.windowed(20, result), places=6)

    def test_single_unpriced_token_survives_rounded_coverage(self):
        self.anchor_coverage()
        self.write_store([account("a", "test", plan_id="test.plus")])
        self.create_events([{"ts": NOW - 100, "input_tokens": 3_000_000},
                            {"ts": NOW - 90, "model": "unknown-model",
                             "input_tokens": 1}])
        result = self.report(days=30, trend_months=0)
        row = result["accounts"][0]
        self.assertEqual(row["usage"]["coverage"], 1.0)
        self.assertEqual(row["usage"]["unpriced_tokens"], 1)
        self.assertEqual(row["status"], "partial")
        self.assertTrue(any("lower bound" in note for note in row["notes"]),
                        row["notes"])
        self.assertFalse(any("Only 100.0%" in note for note in row["notes"]),
                         row["notes"])
        self.assertEqual(result["headline"]["status"], "partial")

    def test_nearly_all_priced_selects_the_truthful_note(self):
        self.anchor_coverage()
        self.write_store([account("a", "test", plan_id="test.plus")])
        self.create_events([{"ts": NOW - 100, "input_tokens": 999_999},
                            {"ts": NOW - 90, "model": "unknown-model",
                             "input_tokens": 1}])
        result = self.report(days=30, trend_months=0)
        row = result["accounts"][0]
        self.assertEqual(row["usage"]["coverage"], 0.999999)
        self.assertEqual(row["status"], "partial")
        self.assertTrue(any("Nearly all attributed tokens are priced" in note
                            for note in row["notes"]), row["notes"])
        self.assertFalse(any("Only 100.0%" in note for note in row["notes"]),
                         row["notes"])

    def test_fully_unpriced_usage_is_unavailable(self):
        self.anchor_coverage()
        self.write_store([account("a", "test", plan_id="test.plus")])
        self.create_events([{"ts": NOW - 100, "model": "unknown-model",
                             "input_tokens": 1_000_000}])
        result = self.report(days=30, trend_months=0)
        row = result["accounts"][0]
        self.assertEqual(row["status"], "unavailable")
        self.assertIsNone(row["difference_usd"])
        self.assertIsNone(result["headline"]["difference_usd"])

    def test_partial_recording_window_marks_comparisons_partial(self):
        self.write_store([account("a", "test", plan_id="test.plus")])
        self.create_events([{"ts": NOW - 100, "input_tokens": 1_000_000}])
        result = self.report(days=30, trend_months=0)
        self.assertFalse(result["coverage"]["recording_covers_window"])
        self.assertEqual(result["accounts"][0]["status"], "partial")
        self.assertEqual(result["headline"]["status"], "partial")

    def test_retention_coverage_financials_and_oldest_trend_month_survive_pruning(self):
        day = 86_400
        expired = NOW - 400 * day
        retained = NOW - 170 * day
        self.write_store([account("a", "test", plan_id="test.plus")])
        self.create_events([
            {"event_id": "expired", "ts": expired, "recorded_at": expired,
             "input_tokens": 1_000_000},
            {"event_id": "retained", "ts": retained, "recorded_at": retained,
             "input_tokens": 1_000_000},
        ])

        before = self.report(days=365, trend_months=6)
        self.assertFalse(before["coverage"]["recording_covers_window"])
        self.assertNotEqual(before["coverage"]["recording_since"],
                            before["coverage"]["retained_since"])
        account_notes = " ".join(note for row in before["accounts"] for note in row["notes"])
        self.assertIn("Available usage history starts inside this window", account_notes)
        self.assertNotIn("Recording started inside this window", account_notes)
        cutoff_month = datetime.fromtimestamp(NOW - 180 * day, timezone.utc).strftime("%Y-%m")
        self.assertEqual([row["month"] for row in before["trend"]["months"]
                          if row["recording_partial"]], [cutoff_month])

        self.assertEqual(store.prune_existing(path=self.events, now=NOW), 1)
        after = self.report(days=365, trend_months=6)
        self.assertFalse(after["coverage"]["recording_covers_window"])
        self.assertEqual(after["coverage"]["retained_since"],
                         before["coverage"]["retained_since"])
        self.assertEqual(after["coverage"]["recording_since"],
                         before["coverage"]["recording_since"])
        for key in ("headline", "groups", "accounts", "non_subscription_accounts",
                    "unattributed", "ambiguous", "trend"):
            self.assertEqual(after[key], before[key], key)

    def test_unavailable_group_keeps_the_incomplete_history_explanation(self):
        self.write_store([account("a", "test", plan_id="test.plus")])
        self.create_events([{"ts": NOW - 100, "model": "unknown-model",
                             "input_tokens": 1_000_000}])
        result = self.report(days=30, trend_months=0)
        group = next(group for group in result["groups"] if group["currency"] == "USD")
        self.assertFalse(result["coverage"]["recording_covers_window"])
        self.assertIsNone(group["difference_usd"])
        self.assertEqual(group["status"], "unavailable")
        codes = [entry["code"] for entry in group["note_codes"]]
        self.assertIn("econ_group_missing", codes)
        self.assertIn("econ_group_insufficient_history", codes)
        self.assertTrue(any("Usage price evidence" in note for note in group["notes"]))
        self.assertTrue(any("Recording does not cover" in note for note in group["notes"]))

    def test_zero_observed_usage_with_full_coverage_is_a_real_zero(self):
        # The anchor is outside the window, so nothing is observed in it.
        self.anchor_coverage()
        self.write_store([account("a", "test", plan_id="test.plus")])
        result = self.report(days=30, trend_months=0)
        row = result["accounts"][0]
        self.assertEqual(row["usage"]["list_usd"], 0.0)
        self.assertAlmostEqual(row["difference_usd"],
                               round(-self.windowed(20.0, result), 6))
        self.assertEqual(row["status"], "ok")

    def test_family_basis_attribution_is_partial(self):
        self.anchor_coverage()
        self.write_store([account("solo", "test", plan_id="test.plus",
                                  route_slugs=["wire-variant"])])
        self.create_events([{"ts": NOW - 100, "input_tokens": 1_000_000}])
        result = self.report(days=30, trend_months=0)
        row = result["accounts"][0]
        self.assertEqual(row["attribution"]["basis"], "family")
        self.assertEqual(row["status"], "partial")
        self.assertAlmostEqual(row["difference_usd"],
                               round(2.0 - self.windowed(20.0, result), 6))

    def test_free_tier_zero_fee_is_real(self):
        self.anchor_coverage()
        free = plans_doc({"id": "test.free", "provider_family": "test",
                          "name": "Test Free", "kind": "free",
                          "price": {"amount": 0.0, "currency": "USD", "period": "month"}})
        self.write_store([account("a", "test", plan_id="test.free")])
        self.create_events([{"ts": NOW - 100, "input_tokens": 1_000_000}])
        result = self.report(days=30, trend_months=0, plans=free)
        row = result["accounts"][0]
        self.assertEqual(row["monthly_equivalent"], {"amount": 0.0, "currency": "USD"})
        self.assertEqual(row["difference_usd"], 2.0)
        self.assertEqual(row["status"], "ok")

    def test_corrupt_membership_store_raises(self):
        self.memberships.write_text("{not json")
        with self.assertRaises(mstore.StoreUnreadable):
            self.report(days=30, trend_months=0)


class CurrencyTests(EconomicsCase):
    def two_currency_store(self):
        self.anchor_coverage()
        self.write_store([
            account("usd", "test", plan_id="test.plus"),
            account("gbp", "other",
                    fee_overrides=[override(51, "GBP", "year",
                                            effective_from="2026-03-01T00:00:00Z")]),
        ])
        self.create_events([{"ts": NOW - 100, "input_tokens": 1_000_000},
                            {"ts": NOW - 90, "provider": "other",
                             "input_tokens": 500_000}])

    def test_aged_fx_rate_keeps_figures_but_withholds_verdict(self):
        # F117: a rate over 30 days old at the valuation date still
        # converts, but the comparison is indicative, not definitive.
        self.two_currency_store()
        E.save_fx([{"currency": "GBP", "usd_per_unit": 1.25,
                    "as_of": "2026-09-01", "source": "Bank of England spot"}],
                  self.fx)
        result = self.report(days=30, trend_months=0)
        groups = {g["currency"]: g for g in result["groups"]}
        self.assertTrue(groups["GBP"]["converted"])
        self.assertIsNotNone(groups["GBP"]["difference_usd"])
        self.assertTrue(groups["GBP"]["fx_aged"])
        self.assertEqual(groups["GBP"]["fx_age_days"], 60)
        self.assertFalse(groups["USD"]["fx_aged"])
        headline = result["headline"]
        self.assertTrue(headline["fx_aged"])
        self.assertEqual(headline["verdict"], "theoretical")

    def test_thirty_day_old_rate_is_the_oldest_definitive_rate(self):
        # F117 boundary: exactly 30 days old still supports a verdict.
        self.two_currency_store()
        E.save_fx([{"currency": "GBP", "usd_per_unit": 1.25,
                    "as_of": "2026-10-01", "source": "Bank of England spot"}],
                  self.fx)
        result = self.report(days=30, trend_months=0)
        groups = {g["currency"]: g for g in result["groups"]}
        self.assertEqual(groups["GBP"]["fx_age_days"], 30)
        self.assertFalse(groups["GBP"]["fx_aged"])
        self.assertEqual(result["headline"]["verdict"], "definitive")

    def test_thirty_one_day_old_rate_is_indicative(self):
        # F117 boundary: 31 days old withholds the definitive verdict.
        self.two_currency_store()
        E.save_fx([{"currency": "GBP", "usd_per_unit": 1.25,
                    "as_of": "2026-09-30", "source": "Bank of England spot"}],
                  self.fx)
        result = self.report(days=30, trend_months=0)
        groups = {g["currency"]: g for g in result["groups"]}
        self.assertEqual(groups["GBP"]["fx_age_days"], 31)
        self.assertTrue(groups["GBP"]["fx_aged"])
        self.assertEqual(result["headline"]["verdict"], "theoretical")

    def test_currencies_are_never_combined_without_fx(self):
        self.two_currency_store()
        result = self.report(days=30, trend_months=0)
        headline = result["headline"]
        self.assertEqual(headline["fees_monthly_by_currency"],
                         [{"currency": "GBP", "amount": 4.25},
                          {"currency": "USD", "amount": 20.0}])
        # The USD subscription compares; the GBP one cannot; the headline
        # refuses to invent a combined difference.
        by_id = {r["account_id"]: r for r in result["accounts"]}
        self.assertAlmostEqual(by_id["usd"]["difference_usd"],
                               round(2.0 - self.windowed(20.0, result), 6))
        self.assertIsNone(by_id["gbp"]["difference_usd"])
        self.assertEqual(by_id["gbp"]["status"], "unavailable")
        self.assertEqual(headline["difference_usd"], by_id["usd"]["difference_usd"])
        self.assertEqual(headline["status"], "partial")
        groups = {g["currency"]: g for g in result["groups"]}
        self.assertAlmostEqual(groups["USD"]["difference_usd"],
                               round(2.0 - self.windowed(20.0, result), 6))
        self.assertIsNone(groups["GBP"]["difference_usd"])
        self.assertEqual(groups["GBP"]["blockers"][0]["code"], "dated_fx_rate_missing")

    def test_currency_group_keeps_known_window_fee_subtotal_when_history_is_missing(self):
        self.anchor_coverage()
        plans = plans_doc(
            {"id": "test.plus", "provider_family": "test", "name": "Test Plus",
             "price": {"amount": 20.0, "currency": "USD", "period": "month"}},
            {"id": "other.unknown-history", "provider_family": "other", "name": "Other Plus",
             "price": {"amount": None, "currency": "USD", "period": "month"}},
        )
        missing_history = override(30, "USD", "month",
                                   effective_from=datetime.fromtimestamp(NOW - 10 * 86400,
                                                                         timezone.utc).isoformat())
        self.write_store([
            account("a", "test", plan_id="test.plus"),
            account("b", "other", plan_id="other.unknown-history",
                    fee_overrides=[missing_history]),
        ])
        self.create_events([
            {"ts": NOW - 100, "provider": "test", "input_tokens": 1_000_000},
            {"ts": NOW - 90, "provider": "other", "input_tokens": 1_000_000},
        ])
        result = self.report(days=30, trend_months=0, plans=plans)
        group = next(group for group in result["groups"] if group["currency"] == "USD")
        self.assertEqual(group["monthly_fees"], 50.0)
        self.assertEqual(group["fee_accounts"], 2)
        self.assertFalse(group["window_fee_complete"])
        self.assertEqual(group["window_fee_accounts"], 1)
        self.assertAlmostEqual(group["window_fees"], self.windowed(20.0, result))
        self.assertEqual(group["unallocated_window_accounts"], ["b"])
        blocker = next(item for item in group["blockers"] if item["account_id"] == "b")
        self.assertEqual(blocker["code"], "window_fee_history_missing")
        account_row = next(row for row in result["accounts"] if row["account_id"] == "b")
        self.assertIsNone(account_row["window_expenditure"]["amount"])

    def test_window_fee_gap_also_explains_incomplete_recording_history(self):
        plans = plans_doc(
            {"id": "test.plus", "provider_family": "test", "name": "Test Plus",
             "price": {"amount": 20.0, "currency": "USD", "period": "month"}},
            {"id": "other.unknown-history", "provider_family": "other", "name": "Other Plus",
             "price": {"amount": None, "currency": "USD", "period": "month"}},
        )
        missing_history = override(30, "USD", "month",
                                   effective_from=datetime.fromtimestamp(NOW - 10 * 86400,
                                                                         timezone.utc).isoformat())
        self.write_store([
            account("a", "test", plan_id="test.plus"),
            account("b", "other", plan_id="other.unknown-history",
                    fee_overrides=[missing_history]),
        ])
        self.create_events([
            {"ts": NOW - 100, "provider": "test", "input_tokens": 1_000_000},
            {"ts": NOW - 90, "provider": "other", "input_tokens": 1_000_000},
        ])

        result = self.report(days=30, trend_months=0, plans=plans)
        group = next(group for group in result["groups"] if group["currency"] == "USD")
        codes = [entry["code"] for entry in group["note_codes"]]
        self.assertFalse(result["coverage"]["recording_covers_window"])
        self.assertEqual(group["status"], "partial")
        self.assertIsNotNone(group["difference_usd"])
        self.assertIn("econ_group_window_history_missing", codes)
        self.assertIn("econ_group_insufficient_history", codes)
        self.assertTrue(any("historical fee evidence is missing" in note for note in group["notes"]))
        self.assertTrue(any("Recording does not cover" in note for note in group["notes"]))

    def test_explicit_fx_rate_enables_a_cited_conversion(self):
        self.two_currency_store()
        E.save_fx([{"currency": "GBP", "usd_per_unit": 1.25,
                    "as_of": "2026-10-31", "source": "Bank of England spot"}],
                  self.fx)
        result = self.report(days=30, trend_months=0)
        by_id = {r["account_id"]: r for r in result["accounts"]}
        # GBP 4.25/mo at 1.25 is $5.3125/mo against $1.00 of usage.
        self.assertAlmostEqual(by_id["gbp"]["monthly_equivalent_usd"], 5.3125)
        self.assertAlmostEqual(by_id["gbp"]["difference_usd"],
                               round(1.0 - self.windowed(5.3125, result), 6))
        self.assertTrue(any("Bank of England" in note for note in by_id["gbp"]["notes"]))
        headline = result["headline"]
        self.assertHeadlineDifference(result, 3.0, 25.3125)
        self.assertEqual(headline["status"], "ok")
        groups = {g["currency"]: g for g in result["groups"]}
        self.assertTrue(groups["GBP"]["converted"])

    def test_corrupt_fx_file_disables_conversion_without_hiding_the_report(self):
        self.two_currency_store()
        self.fx.write_text("{not json")
        result = self.report(days=30, trend_months=0)
        by_id = {r["account_id"]: r for r in result["accounts"]}
        self.assertIsNone(by_id["gbp"]["difference_usd"])
        self.assertAlmostEqual(by_id["usd"]["difference_usd"],
                               round(2.0 - self.windowed(20.0, result), 6))
        self.assertTrue(any("FX rates could not be read" in note
                            for note in result["headline"]["notes"]))


class FxStoreTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(self.scratch.cleanup)
        self.path = Path(self.scratch.name) / "fx-rates.json"

    def test_missing_file_is_no_rates(self):
        doc = E.load_fx(self.path)
        self.assertEqual(doc["rates"], [])
        self.assertEqual(doc["error"], "")

    def test_round_trip(self):
        E.save_fx([{"currency": "gbp", "usd_per_unit": 1.25,
                    "as_of": "2026-10-31", "source": "Example Bank"}], self.path)
        doc = E.load_fx(self.path)
        self.assertEqual(doc["rates"], [{"currency": "GBP", "usd_per_unit": 1.25,
                                         "as_of": "2026-10-31", "source": "Example Bank"}])

    def test_revision_is_stable_across_round_trip(self):
        rates = [{"currency": "gbp", "usd_per_unit": 1.25,
                  "as_of": "2026-10-31", "source": "Example Bank"}]
        saved = E.save_fx(rates, self.path)
        doc = E.load_fx(self.path)
        self.assertTrue(doc["loaded"])
        self.assertEqual(saved["rev"], doc["rev"])
        # Order- and case-insensitive: the same rates hash the same.
        self.assertEqual(E.fx_revision(list(reversed(saved["rates"]))), saved["rev"])

    def test_stale_revision_conflicts_instead_of_losing_rates(self):
        first = E.save_fx([{"currency": "GBP", "usd_per_unit": 1.25,
                            "as_of": "2026-10-31", "source": "Example Bank"}], self.path)
        with self.assertRaises(E.FxConflict):
            E.save_fx([{"currency": "EUR", "usd_per_unit": 1.10,
                        "as_of": "2026-10-31", "source": "Example Bank"}],
                      self.path, if_rev="stale-revision")
        # The loser's write never landed.
        doc = E.load_fx(self.path)
        self.assertEqual([r["currency"] for r in doc["rates"]], ["GBP"])
        # The fresh revision saves cleanly.
        updated = E.save_fx([{"currency": "EUR", "usd_per_unit": 1.10,
                              "as_of": "2026-10-31", "source": "Example Bank"}],
                            self.path, if_rev=first["rev"])
        self.assertEqual([r["currency"] for r in updated["rates"]], ["EUR"])

    def test_missing_revision_keeps_previous_behaviour(self):
        # Older Desktops send no revision: they keep last-writer-wins so a
        # version skew never blocks their saves; only a supplied stale
        # revision conflicts.
        E.save_fx([{"currency": "GBP", "usd_per_unit": 1.25,
                    "as_of": "2026-10-31", "source": "Example Bank"}], self.path)
        updated = E.save_fx([{"currency": "EUR", "usd_per_unit": 1.10,
                              "as_of": "2026-10-31", "source": "Example Bank"}], self.path)
        self.assertEqual([r["currency"] for r in updated["rates"]], ["EUR"])

    def test_first_save_needs_no_revision(self):
        saved = E.save_fx([{"currency": "GBP", "usd_per_unit": 1.25,
                            "as_of": "2026-10-31", "source": "Example Bank"}], self.path)
        self.assertTrue(saved["rev"])

    def test_validation_rejects_bad_rates(self):
        self.assertTrue(E.fx_validation_errors("nope"))
        self.assertTrue(E.fx_validation_errors([{"currency": "XX", "usd_per_unit": 1,
                                                 "as_of": "2026-10-31", "source": "x"}]))
        self.assertTrue(E.fx_validation_errors([{"currency": "GBP", "usd_per_unit": 0,
                                                 "as_of": "2026-10-31", "source": "x"}]))
        self.assertTrue(E.fx_validation_errors([{"currency": "GBP", "usd_per_unit": 1.2,
                                                 "as_of": "never", "source": "x"}]))
        self.assertTrue(E.fx_validation_errors([{"currency": "GBP", "usd_per_unit": 1.2,
                                                 "as_of": "2026-10-31", "source": ""}]))
        self.assertTrue(E.fx_validation_errors([
            {"currency": "GBP", "usd_per_unit": 1.2, "as_of": "2026-10-31", "source": "x"},
            {"currency": "GBP", "usd_per_unit": 1.3, "as_of": "2026-10-31", "source": "x"}]))
        with self.assertRaises(ValueError):
            E.save_fx([{"currency": "GBP", "usd_per_unit": -1,
                        "as_of": "2026-10-31", "source": "x"}], self.path)


class TrendTests(EconomicsCase):
    def test_months_pair_mid_month_fees_with_calendar_month_usage(self):
        self.anchor_coverage()
        self.write_store([account("a", "test", plan_id="test.plus")])
        october = datetime(2026, 10, 15, 12, tzinfo=timezone.utc).timestamp()
        september = datetime(2026, 9, 15, 12, tzinfo=timezone.utc).timestamp()
        self.create_events([{"ts": october, "input_tokens": 1_000_000},
                            {"ts": september, "input_tokens": 2_000_000}])
        result = self.report(days=30, trend_months=3)
        months = {m["month"]: m for m in result["trend"]["months"]}
        self.assertEqual(months["2026-10"]["usage_usd"], 2.0)
        self.assertEqual(months["2026-10"]["difference_usd"], -18.0)
        self.assertTrue(months["2026-10"]["in_progress"])
        self.assertEqual(months["2026-09"]["usage_usd"], 4.0)
        self.assertEqual(months["2026-09"]["difference_usd"], -16.0)
        self.assertFalse(months["2026-09"]["in_progress"])
        self.assertEqual(months["2026-09"]["fees_by_currency"],
                         [{"currency": "USD", "amount": 20.0}])

    def test_fee_change_mid_history_resolves_per_month(self):
        self.anchor_coverage()
        self.write_store([account(
            "a", "test", plan_id="test.plus",
            fee_overrides=[
                override(10, "USD", "month", effective_from="2026-09-01T00:00:00Z",
                         effective_to="2026-10-01T00:00:00Z", id="r-sep"),
                override(30, "USD", "month", effective_from="2026-10-01T00:00:00Z",
                         id="r-oct"),
            ])])
        self.create_events([])
        result = self.report(days=30, trend_months=2)
        months = {m["month"]: m for m in result["trend"]["months"]}
        self.assertEqual(months["2026-09"]["fees_by_currency"],
                         [{"currency": "USD", "amount": 10.0}])
        self.assertEqual(months["2026-10"]["fees_by_currency"],
                         [{"currency": "USD", "amount": 30.0}])

    def test_months_before_recording_are_excluded_not_zeroed(self):
        fresh = datetime(2026, 10, 15, 12, tzinfo=timezone.utc).timestamp()
        self.create_events([{"ts": fresh, "input_tokens": 1_000_000}])
        self.write_store([account("a", "test", plan_id="test.plus")])
        result = self.report(days=30, trend_months=6)
        months = {m["month"]: m for m in result["trend"]["months"]}
        self.assertNotIn("2026-09", months)
        self.assertIn("2026-10", months)
        self.assertGreaterEqual(result["trend"]["excluded_before_recording"], 1)

    def test_trend_attributes_routes_from_the_full_history(self):
        # A route used in September but silent since still backs September.
        self.anchor_coverage()
        self.write_store([account("a", "test", plan_id="test.plus")])
        september = datetime(2026, 9, 15, 12, tzinfo=timezone.utc).timestamp()
        self.create_events([{"ts": september, "input_tokens": 1_000_000}])
        result = self.report(days=7, trend_months=2)
        months = {m["month"]: m for m in result["trend"]["months"]}
        self.assertEqual(months["2026-09"]["usage_usd"], 2.0)
        self.assertEqual(months["2026-09"]["usage_calls"], 1)
        self.assertEqual(months["2026-09"]["difference_usd"], -18.0)
        self.assertEqual(result["trend"]["excluded_before_recording"], 0)

    def test_trend_withholds_difference_when_month_fully_unpriced(self):
        self.anchor_coverage()
        self.write_store([account("a", "test", plan_id="test.plus")])
        october = datetime(2026, 10, 15, 12, tzinfo=timezone.utc).timestamp()
        self.create_events([{"ts": october, "model": "unknown-model",
                             "input_tokens": 1_000_000}])
        result = self.report(days=30, trend_months=1)
        (entry,) = result["trend"]["months"]
        self.assertEqual(entry["month"], "2026-10")
        self.assertIsNone(entry["usage_usd"])
        self.assertIsNone(entry["difference_usd"])
        self.assertIsNone(entry["fees_usd"])
        self.assertIn("no published price", entry["difference_note"])
        self.assertTrue(entry["has_unpriced_usage"])

    def test_trend_labels_mixed_pricing_month_partial(self):
        self.anchor_coverage()
        self.write_store([account("a", "test", plan_id="test.plus")])
        october = datetime(2026, 10, 15, 12, tzinfo=timezone.utc).timestamp()
        self.create_events([{"ts": october, "input_tokens": 1_000_000},
                            {"ts": october, "model": "unknown-model",
                             "input_tokens": 1_000_000}])
        result = self.report(days=30, trend_months=1)
        (entry,) = result["trend"]["months"]
        self.assertEqual(entry["usage_usd"], 2.0)
        self.assertEqual(entry["usage_coverage"], 0.5)
        self.assertTrue(entry["partial"])
        self.assertEqual(entry["difference_usd"], -18.0)
        self.assertIn("lower bound", entry["difference_note"])

    def test_trend_reports_the_converted_fee_total_behind_the_bars(self):
        self.anchor_coverage()
        self.write_store([account("gbp", "test",
                                  fee_overrides=[override(51, "GBP", "year")])])
        october = datetime(2026, 10, 15, 12, tzinfo=timezone.utc).timestamp()
        self.create_events([{"ts": october, "input_tokens": 1_000_000}])
        E.save_fx([{"currency": "GBP", "usd_per_unit": 1.25,
                    "as_of": "2026-10-10", "source": "Example Bank"}], self.fx)
        result = self.report(days=30, trend_months=1)
        (entry,) = result["trend"]["months"]
        # GBP 4.25/mo at 1.25 converts to $5.3125/mo; the client must not
        # re-derive or re-sum this from per-currency amounts.
        self.assertAlmostEqual(entry["fees_usd"], 5.3125)
        self.assertAlmostEqual(entry["difference_usd"], 2.0 - 5.3125)

    def test_trend_applies_only_fx_rates_dated_in_the_month(self):
        self.anchor_coverage()
        self.write_store([account("gbp", "test",
                                  fee_overrides=[override(51, "GBP", "year")])])
        october = datetime(2026, 10, 15, 12, tzinfo=timezone.utc).timestamp()
        september = datetime(2026, 9, 15, 12, tzinfo=timezone.utc).timestamp()
        self.create_events([{"ts": october, "input_tokens": 1_000_000},
                            {"ts": september, "input_tokens": 1_000_000}])
        E.save_fx([{"currency": "GBP", "usd_per_unit": 1.25,
                    "as_of": "2026-10-10", "source": "Example Bank"}], self.fx)
        result = self.report(days=30, trend_months=2)
        months = {m["month"]: m for m in result["trend"]["months"]}
        self.assertIsNotNone(months["2026-10"]["difference_usd"])
        self.assertIsNone(months["2026-09"]["difference_usd"])
        self.assertIn("no FX rate dated in this month",
                      months["2026-09"]["difference_note"])

    def test_trend_disabled_returns_no_months(self):
        self.anchor_coverage()
        self.write_store([account("a", "test", plan_id="test.plus")])
        result = self.report(days=30, trend_months=0)
        self.assertEqual(result["trend"]["months"], [])


try:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from dashboard import plugin_api
    from unittest.mock import patch
except Exception:  # pragma: no cover - depends on the test interpreter
    FastAPI = None  # type: ignore
    TestClient = None  # type: ignore


@unittest.skipUnless(FastAPI is not None and TestClient is not None,
                     "FastAPI/httpx not installed in this interpreter")
class EconomicsApiTests(unittest.TestCase):
    def setUp(self) -> None:
        app = FastAPI()
        app.include_router(plugin_api.router, prefix="/api/plugins/spendsense")
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def test_summary_returns_report_shape(self):
        import time

        fixture = {"ok": True, "headline": {"status": "ok"}}
        before = time.time()
        with patch.object(plugin_api.economics, "build_economics_report",
                          return_value=fixture) as builder:
            response = self.client.get("/api/plugins/spendsense/economics/summary",
                                       params={"days": 30, "trend_months": 3})
        after = time.time()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["headline"]["status"], "ok")
        # The endpoint captures `now` once so the dedup key and the build
        # share one instant (no midnight skew between key and body).
        builder.assert_called_once()
        _, kwargs = builder.call_args
        self.assertEqual({k: kwargs[k] for k in ("days", "trend_months")},
                         {"days": 30, "trend_months": 3})
        self.assertGreaterEqual(kwargs["now"], before)
        self.assertLessEqual(kwargs["now"], after)

    def test_summary_failure_hides_exception_details(self):
        with patch.object(plugin_api.economics, "build_economics_report",
                          side_effect=RuntimeError("private sentinel")):
            response = self.client.get("/api/plugins/spendsense/economics/summary")
        self.assertEqual(response.status_code, 500)
        self.assertNotIn("private sentinel", response.text)

    def test_fx_conflict_maps_to_409(self):
        with patch.object(plugin_api.economics, "save_fx",
                          side_effect=plugin_api.economics.FxConflict("conflict: stale")):
            response = self.client.put("/api/plugins/spendsense/membership/fx",
                                       params={"if_rev": "stale"},
                                       json={"rates": []})
        self.assertEqual(response.status_code, 409)
        self.assertIn("conflict", response.text)

    def test_fx_directory_sync_failure_reports_a_published_but_uncertain_save(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "fx.json"
            rates = [{"currency": "GBP", "usd_per_unit": 1.25,
                      "as_of": "2026-10-31", "source": "Example Bank"}]
            with patch.object(plugin_api.economics, "fx_path", return_value=path), patch(
                "wolfmark_ledger.atomic_file.sync_parent_directory",
                side_effect=OSError("private directory error"),
            ):
                response = self.client.put("/api/plugins/spendsense/membership/fx", json={"rates": rates})
                saved = self.client.get("/api/plugins/spendsense/membership/fx")
            self.assertEqual(response.status_code, 503)
            self.assertIn("fx_write_uncertain", response.json()["detail"])
            self.assertNotIn("private directory error", response.text)
            self.assertEqual(saved.json()["rates"], rates)

    def test_fx_save_passes_if_rev_through(self):
        with patch.object(plugin_api.economics, "save_fx",
                          return_value={"rates": [], "rev": "new"}) as saver:
            response = self.client.put("/api/plugins/spendsense/membership/fx",
                                       params={"if_rev": "abc123"},
                                       json={"rates": []})
        self.assertEqual(response.status_code, 200)
        saver.assert_called_once_with([], if_rev="abc123")

    def test_summary_maps_store_errors(self):
        from wolfmark_ledger.membership import CatalogueError
        from wolfmark_ledger.membership_store import StoreUnreadable
        with patch.object(plugin_api.economics, "build_economics_report",
                          side_effect=StoreUnreadable("broken")):
            response = self.client.get("/api/plugins/spendsense/economics/summary")
        self.assertEqual(response.status_code, 503)
        with patch.object(plugin_api.economics, "build_economics_report",
                          side_effect=CatalogueError("bad catalogue")):
            response = self.client.get("/api/plugins/spendsense/economics/summary")
        self.assertEqual(response.status_code, 503)

    def test_fx_round_trip_through_the_api(self):
        doc = {"rates": [{"currency": "GBP", "usd_per_unit": 1.25,
                          "as_of": "2026-10-31", "source": "Example Bank"}],
               "loaded": True, "error": "", "path": "/tmp/fx.json"}
        with patch.object(plugin_api.economics, "load_fx", return_value=doc):
            response = self.client.get("/api/plugins/spendsense/membership/fx")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["rates"][0]["currency"], "GBP")
        with patch.object(plugin_api.economics, "save_fx",
                          return_value={"rates": doc["rates"], "path": "/tmp/fx.json"}) as saver:
            response = self.client.put("/api/plugins/spendsense/membership/fx",
                                       json={"rates": doc["rates"]})
        self.assertEqual(response.status_code, 200)
        saver.assert_called_once_with(doc["rates"], if_rev=None)

    def test_fx_save_rejects_invalid_rates(self):
        with patch.object(plugin_api.economics, "save_fx",
                          side_effect=ValueError("unsupported currency: XX")):
            response = self.client.put("/api/plugins/spendsense/membership/fx",
                                       json={"rates": [{"currency": "XX"}]})
        self.assertEqual(response.status_code, 422)


class CodesTests(EconomicsCase):
    """PR28: headline, group and attribution notes carry stable codes."""

    def test_headline_codes_align_with_notes(self):
        self.write_store([])
        result = self.report()
        headline = result["headline"]
        self.assertEqual(len(headline["note_codes"]), len(headline["notes"]))
        self.assertEqual(headline["note_codes"][0]["code"], "econ_head_no_fees")
        self.assertEqual(headline["notes"][0],
                         "No subscription has a known fee; declare fees in Memberships.")

    def test_group_codes_align_with_notes(self):
        self.write_store([account("s1", "test")])
        result = self.report()
        self.assertTrue(result["groups"])
        for group in result["groups"]:
            self.assertEqual(len(group["note_codes"]), len(group["notes"]))
            for entry in group["note_codes"]:
                self.assertEqual(set(entry), {"code", "params"})

    def test_attribution_notes_carry_codes(self):
        self.write_store([])
        result = self.report()
        self.assertEqual(result["unattributed"]["note_code"], "econ_unattributed")
        self.assertEqual(result["ambiguous"]["note_code"], "econ_ambiguous")


class EconomicsWindowScanTests(EconomicsCase):
    """Economics prices the current window once. The comparison window belongs
    to analytics, which still scans it when a caller asks for deltas."""

    def test_economics_skips_the_comparison_scan_and_keeps_usage(self):
        from unittest.mock import patch

        from wolfmark_ledger import analytics

        self.write_store([account("a", "test", plan_id="test.plus")])
        self.create_events([
            {"event_id": "anchor", "ts": NOW - 200 * 86400, "input_tokens": 10},
            {"event_id": "current", "ts": NOW - 2 * 86400, "input_tokens": 1_000_000},
            {"event_id": "previous", "ts": NOW - 40 * 86400, "input_tokens": 1_000_000},
        ])
        seen = []
        real = store.query_calls

        def wrapped(conn, *, since, until, now=None, accounts=None):
            seen.append((since, until))
            return real(conn, since=since, until=until, now=now, accounts=accounts)

        with patch.object(store, "query_calls", wrapped):
            result = self.report(days=30, trend_months=0)
        self.assertEqual(len(seen), 1, seen)
        self.assertEqual(result["headline"]["usage_usd"], 2.0)

        seen.clear()
        with patch.object(store, "query_calls", wrapped):
            full = analytics.build_analytics_report(
                self.events, state_db_path=self.state, now=NOW, catalogue=self.book,
                days=30, profiles_path=self.profiles)
            skipped = analytics.build_analytics_report(
                self.events, state_db_path=self.state, now=NOW, catalogue=self.book,
                days=30, profiles_path=self.profiles, include_previous=False)
        self.assertEqual(len(seen), 3)
        for key in ("totals", "by_route", "by_model", "pricing_coverage", "window", "recording"):
            self.assertEqual(skipped[key], full[key])
        self.assertGreater(full["previous"]["totals"]["calls"], 0)
        self.assertEqual(skipped["previous"]["totals"]["calls"], 0)


if __name__ == "__main__":
    unittest.main()

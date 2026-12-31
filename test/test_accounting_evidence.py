"""Offline evidence. Provider days and observed events have different scopes.

The CSV is a column allowlist from two Nous Hermes Agent API-credit exports.
Seven November rows are separate key groups from ONE snapshot. Do not add
overlapping downloads or turn aggregate rows into synthetic provider calls.
"""
import csv
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from wolfmark_ledger import aggregate, analytics, collector, db, forecast, provider_native, store
from wolfmark_ledger.pricing import Catalogue, _amount, price

DEEPSEEK = "deepseek/deepseek-v4.1-flash-1017"
QWEN = "qwen/qwen3.8-flash"
# Provider per-token strings. No inferred rate or assumed write premium.
RATES = {
    DEEPSEEK: {
        "prompt": "0.0000000300", "completion": "0.0000001200",
        "input_cache_read": "0.0000000006",
        "original": {"prompt": "0.0000001500", "completion": "0.0000006000",
                     "input_cache_read": "0.0000000030"},
    },
    QWEN: {"prompt": "0.0000001500", "completion": "0.0000004700",
           "input_cache_read": "0.0000000160", "input_cache_write": "0.0000002000"},
}

# Sanitised successful events in completion order. All have 6 fresh tokens.
# Read, write, output, reasoning subset. Normalised zero lacks a presence flag.
QWEN_EVENTS = (
    (67242, 0, 1, 1), (67242, 0, 1, 1), (0, 67242, 25505, 14371),
    (67242, 25925, 167, 126), (93167, 743, 174, 119), (93910, 237, 1390, 357),
    (94147, 1409, 842, 667), (95556, 1074, 1924, 1774), (100047, 0, 1211, 1085),
    (100047, 10642, 1868, 1709), (110689, 7371, 225, 14), (122592, 51, 1299, 1156),
    (122643, 1423, 65, 36), (124066, 2104, 4067, 4007), (126170, 14514, 1868, 1279),
    (140684, 2006, 315, 57),
)


def export(day, model):
    with Path(__file__).with_name("fixtures").joinpath("nous-provider-days.csv").open() as f:
        return [r for r in csv.DictReader(f) if r["date"] == day and r["model"] == model]


class AccountingEvidence(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.events = Path(tmp.name) / "usage.db"
        self.addCleanup(self._close_fixture_writer)
        self.state = Path(tmp.name) / "state.db"
        self.book = Catalogue({}, "fixture", "test", "2026-12-13", "1")
        provider_native.reset_for_tests()
        self.addCleanup(provider_native.reset_for_tests)
        for module, name, value in (
            (store, "event_db_path", self.events),
            (store, "default_db_path", self.state),
            (db, "default_db_path", self.state),
            (provider_native, "_resolver", lambda provider, **kw: RATES if provider == "nous" else {}),
        ):
            helper = patch.object(module, name, return_value=value)
            helper.start()
            self.addCleanup(helper.stop)

    def _close_fixture_writer(self):
        # Windows requires the cached writer to close before directory cleanup.
        if store._WRITER_PATH == str(self.events) and store._WRITER is not None:
            store._WRITER.close()
            store._WRITER = store._WRITER_PATH = store._WRITER_GENERATION = None

    def summary(self, **kwargs):
        return analytics.build_session_summary(
            self.events, state_db_path=self.state, session_id="fixture",
            catalogue=self.book, **kwargs)

    def monthly(self, **kwargs):
        budgets = [dict(id=metric, measurement=metric, scope="total", currency="USD",
                        amount=100, enabled=True, thresholds=[50, 80, 100], cycle_day=1,
                        timezone="UTC") for metric in ("api_equivalent", "actual_metered")]
        with patch.object(forecast.budgets, "load", return_value={"budgets": budgets, "dismissals": {}}):
            result = forecast.build_report(event_db_path=self.events, state_db_path=self.state,
                                           catalogue=self.book, **kwargs)
        return {row["measurement"]: row for row in result["statuses"]}

    def test_price_upper_defaulted_flags_follow_the_accumulated_branch(self):
        from wolfmark_ledger.pricing import Rate, Tier
        kw = dict(input_tokens=1000, output_tokens=10, cache_read_tokens=0,
                  cache_write_tokens=1000, calls=1)
        # Base card guesses the write price; the winning tier prices it, so the
        # accumulated upper amount is not guessed even though the base flag is.
        tier_priced = price(Rate(2.0, 4.0, 0.5, None, tiers=(
            Tier(100, 3.0, 5.0, 0.5, 6.0, inclusive=True),)), **kw)
        self.assertTrue(tier_priced.cache_write_defaulted)
        self.assertFalse(tier_priced.upper_cache_write_defaulted)
        # A tier that leaves the write price unset inherits the base card's
        # price, so the winning tier amount is not guessed either.
        tier_inherits = price(Rate(2.0, 4.0, 0.5, 3.0, tiers=(
            Tier(100, 3.0, 5.0, 0.5, None, inclusive=True),)), **kw)
        self.assertGreater(tier_inherits.usd_upper, tier_inherits.usd)
        self.assertFalse(tier_inherits.upper_cache_write_defaulted)

    def test_floor_guard_uses_the_accumulated_tier_branch(self):
        from types import SimpleNamespace

        from wolfmark_ledger.pricing import Rate, Tier
        now = 1797163200  # 13 December 2026 UTC
        cases = (
            ("tier prices the write", Rate(2.0, 4.0, 0.5, None, tiers=(
                Tier(100, 3.0, 5.0, 0.5, 6.0, inclusive=True),)), True),
            ("tier guesses the write", Rate(2.0, 4.0, 0.5, None, tiers=(
                Tier(100, 3.0, 5.0, 0.5, None, inclusive=True),)), False),
        )
        for label, rate, expected_floor in cases:
            with self.subTest(label=label):
                fake = SimpleNamespace(
                    input=2.0, output=4.0, cache_read=0.5, cache_write=None,
                    provider="fixture-x", model="fixture-tiered",
                    list_rate=lambda: rate, effective_rate=lambda: rate)

                def lookup(route, model, **kw):
                    return fake if model == "fixture-tiered" else None

                collector._post_api_request(
                    session_id="fixture", api_request_id="tiered", provider="fixture-x",
                    model="fixture-tiered", ended_at=now - 60, aux_task="",
                    usage=dict(input_tokens=1000, cache_read_tokens=0,
                               cache_write_tokens=1000, output_tokens=10))
                collector._post_api_request(
                    session_id="fixture", api_request_id="unknown", provider="fixture-x",
                    model="fixture-other", ended_at=now - 59, aux_task="",
                    usage=dict(input_tokens=500, cache_read_tokens=0, cache_write_tokens=0,
                               output_tokens=5))
                with patch.object(provider_native, "lookup", side_effect=lookup):
                    session = self.summary(now=now)
                self.assertEqual(session["valuation"]["api_equivalent_bound_reason"],
                                 "unpriced_tokens")
                self.assertEqual(session["valuation"]["api_equivalent_floor"], expected_floor)
                with closing(sqlite3.connect(self.events)) as conn, conn:
                    conn.execute("DELETE FROM calls")

    def test_missing_usage_call_counts_as_unpriced(self):
        now = 1797163200  # 13 December 2026 UTC
        collector._post_api_request(
            session_id="fixture", api_request_id="priced", provider="nous", model=DEEPSEEK,
            ended_at=now - 60, aux_task="",
            usage=dict(input_tokens=1000, cache_read_tokens=0, cache_write_tokens=0,
                       output_tokens=10))
        collector._post_api_request(
            session_id="fixture", api_request_id="missing", provider="nous", model=DEEPSEEK,
            ended_at=now - 59, aux_task="", usage=None)
        session = self.summary(now=now)
        self.assertEqual(session["totals"]["unpriced_calls"], 1)
        self.assertEqual(session["totals"]["unpriced_tokens"], 0)
        self.assertEqual(session["valuation"]["api_equivalent_basis"], "incomplete")
        self.assertFalse(session["valuation"]["api_equivalent_floor"])

    def test_priced_subtotal_is_a_floor_when_only_unpriced_usage_is_missing(self):
        now = 1797163200  # 13 December 2026 UTC
        collector._post_api_request(
            session_id="fixture", api_request_id="priced", provider="nous", model=DEEPSEEK,
            ended_at=now - 60, aux_task="",
            usage=dict(input_tokens=1000, cache_read_tokens=0, cache_write_tokens=0,
                       output_tokens=10))
        collector._post_api_request(
            session_id="fixture", api_request_id="unknown", provider="fixture-x",
            model="fixture-unknown", ended_at=now - 59, aux_task="",
            usage=dict(input_tokens=500, cache_read_tokens=0, cache_write_tokens=0,
                       output_tokens=5))
        session = self.summary(now=now)
        valuation = session["valuation"]
        self.assertEqual(valuation["api_equivalent_basis"], "incomplete")
        self.assertEqual(valuation["api_equivalent_bound_reason"], "unpriced_tokens")
        self.assertTrue(valuation["api_equivalent_floor"])
        self.assertEqual(valuation["api_equivalent_usd"], 0.000156)

    def test_unproven_native_read_keeps_a_lower_bound_savings_basis(self):
        from types import SimpleNamespace

        from wolfmark_ledger.pricing import Rate
        now = 1797163200  # 13 December 2026 UTC
        collector._post_api_request(
            session_id="fixture", api_request_id="native-main", provider="fixture-x",
            model="fixture-unknown", ended_at=now - 60, aux_task="",
            usage=dict(input_tokens=1000, cache_read_tokens=200, cache_write_tokens=0,
                       output_tokens=10))
        with closing(sqlite3.connect(self.events)) as conn, conn:
            conn.execute("UPDATE calls SET cache_read_reported=0, cache_write_reported=1")
        fake = SimpleNamespace(
            input=2.0, output=4.0, cache_read=0.5, cache_write=3.0,
            provider="fixture-x", model="fixture-unknown", list_rate=lambda: None,
            effective_rate=lambda: Rate(2.0, 4.0, 0.5, 3.0))
        with patch.object(provider_native, "lookup", return_value=fake):
            session = self.summary(now=now)
        self.assertEqual(session["valuation"]["read_benefit_usd"], 0.0)
        self.assertEqual(session["valuation"]["read_benefit_basis"], "lower_bound")

    def test_assumed_native_write_never_proves_headroom_or_burn(self):
        now = 1797163200  # 13 December 2026 UTC
        for i in range(4):
            collector._post_api_request(
                session_id="fixture", api_request_id=f"w{i}", provider="nous", model=DEEPSEEK,
                ended_at=now - 60 - i * 86400,
                usage=dict(input_tokens=1000, cache_read_tokens=1000, cache_write_tokens=300,
                           output_tokens=10))
        rate = RATES[DEEPSEEK]
        with patch.dict(rate, input_cache_write="0.0000002"), patch.dict(
                rate["original"], input_cache_write="0.0000004"), patch.object(
                store, "recording_info", return_value={"baseline_at": now - 30 * 86400}):
            statuses = self.monthly(now=now)
            for metric, expected in (("actual_metered", .000367), ("api_equivalent", .001116)):
                status = statuses[metric]
                self.assertEqual(status["spend"], expected)
                self.assertFalse(status["complete"])
                self.assertTrue(status["native_write_total_assumed"])
                self.assertEqual(status["level"], "unavailable")
                self.assertIsNone(status["forecast"]["burn_7"])
                self.assertEqual(status["forecast"]["samples"]["7"]["active_days"], 4)

    def test_recorded_model_ignores_zero_usage_auxiliary_rows(self):
        now = 1797163200  # 13 December 2026 UTC
        for i in range(2):
            collector._post_api_request(
                session_id="fixture", api_request_id=f"main-{i}", provider="nous", model=DEEPSEEK,
                ended_at=now - 60 + i, aux_task="",
                usage=dict(input_tokens=1000, cache_read_tokens=0, cache_write_tokens=0,
                           output_tokens=10))
        collector._post_auxiliary_call(
            session_id="fixture", api_request_id="aux-approval", provider="nous",
            model="minimax/minimax-m3.1-flash", ended_at=now - 59, aux_task="approval",
            error=True,
            usage=dict(input_tokens=0, cache_read_tokens=0, cache_write_tokens=0, output_tokens=0))
        session = self.summary(now=now)
        self.assertEqual(session["totals"]["calls"], 3)
        self.assertEqual((session["recorded_provider"], session["recorded_model"]),
                         ("nous", DEEPSEEK))
        auxiliary = self.summary(now=now, population="auxiliary")
        self.assertEqual(auxiliary["recorded_model"], "minimax/minimax-m3.1-flash")
        collector._post_api_request(
            session_id="fixture", api_request_id="main-other", provider="nous", model=QWEN,
            ended_at=now - 58, aux_task="",
            usage=dict(input_tokens=1000, cache_read_tokens=0, cache_write_tokens=0,
                       output_tokens=10))
        self.assertIsNone(self.summary(now=now)["recorded_model"])

    def test_recorded_model_uses_legacy_rows_without_usage_provenance(self):
        import sqlite3
        now = 1797163200  # 13 December 2026 UTC
        collector._post_api_request(
            session_id="fixture", api_request_id="legacy-main", provider="nous", model=DEEPSEEK,
            ended_at=now - 60,
            usage=dict(input_tokens=1000, cache_read_tokens=0, cache_write_tokens=0,
                       output_tokens=10))
        collector._post_auxiliary_call(
            session_id="fixture", api_request_id="legacy-aux", provider="nous",
            model="minimax/minimax-m3.1-flash", ended_at=now - 59, aux_task="title",
            usage=dict(input_tokens=100, cache_read_tokens=0, cache_write_tokens=0,
                       output_tokens=5))
        conn = sqlite3.connect(self.events)
        conn.execute("UPDATE calls SET usage_reported = NULL")
        conn.commit()
        conn.close()
        session = self.summary(now=now)
        self.assertEqual((session["recorded_provider"], session["recorded_model"]),
                         ("nous", DEEPSEEK))

    def test_provider_day_matches_effective_prices(self):
        rows = export("2026-11-25", DEEPSEEK)
        self.assertEqual(len(rows), 7)
        self.assertEqual(sum(int(r["requests"]) for r in rows), 381)
        native = provider_native.lookup("nous", DEEPSEEK)
        self.assertIsNotNone(native)
        total = Decimal(0)
        for r in rows:
            reads = int(r["cache_read_tokens"])
            self.assertEqual(int(r["cache_write_tokens"]), 0)
            fresh = int(r["input_tokens"]) - reads
            expected = (fresh * Decimal("0.03") + reads * Decimal("0.0006")
                        + int(r["output_tokens"]) * Decimal("0.12")) / 1_000_000
            self.assertEqual(expected, Decimal(r["debited_usd"]))
            priced = price(native.effective_rate(), input_tokens=fresh, cache_read_tokens=reads,
                           output_tokens=int(r["output_tokens"]), calls=int(r["requests"]))
            # The native expenditure path uses _amount before presentation rounding.
            amount, _ = _amount(native.effective_rate(), fresh, int(r["output_tokens"]), reads, 0)
            self.assertEqual(Decimal(str(amount)).quantize(Decimal("0.0000000001")), expected)
            self.assertEqual(Decimal(str(priced.usd)), expected.quantize(Decimal("0.000001")))
            total += expected
        self.assertEqual(total, Decimal("0.1388945244"))

    def test_replayed_qwen_events_match_native_tasks_without_filling_provider_gap(self):
        now = 1797076800  # 12 December 2026 UTC
        for i, (read, write, output, reasoning) in enumerate(QWEN_EVENTS):
            for _ in range(2):  # synthetic stable IDs exercise duplicate delivery
                hook = collector._post_auxiliary_call if i < 2 else collector._post_api_request
                usage = dict(input_tokens=6, cache_read_tokens=read, cache_write_tokens=write,
                             output_tokens=output, reasoning_tokens=reasoning)
                hook(session_id="fixture", api_request_id=f"event-{i}", provider="nous",
                     model=QWEN, ended_at=now - 60 + i, usage=usage,
                     **({"aux_task": "cache_warm"} if i < 2 else {}))
            if i == 12:
                prefix = self.summary(now=now)["totals"]
                self.assertEqual(prefix["calls"], 13)
                self.assertEqual(prefix["prompt_tokens"] + prefix["output_tokens"], 1_285_391)
        session = self.summary(now=now, route_kinds={"nous": "api"})
        self.assertEqual((session["recorded_provider"], session["recorded_model"]), ("nous", QWEN))
        self.assertEqual(session["valuation"]["billing"], ["charged"])
        # Public write rate as a total is a scenario, not the provider's daily debit.
        self.assertEqual(session["valuation"]["api_expenditure_usd"], 0.070603)
        self.assertEqual(session["valuation"]["read_benefit_usd"], 0.204409)
        self.assertTrue(session["valuation"]["native_write_total_assumed"])
        for key in ("api_expenditure_basis", "provider_effective_basis"):
            self.assertEqual(session["valuation"][key], "estimated")
        totals = session["totals"]
        self.assertEqual([totals[k] for k in ("calls", "input_tokens", "cache_read_tokens",
                                               "cache_write_tokens", "output_tokens", "reasoning_tokens")],
                         [16, 96, 1_525_444, 134_741, 40_922, 26_759])
        day, = export("2026-12-12", QWEN)
        self.assertEqual(day["debited_usd"], "0.150905498")
        for column, field, difference in (
            ("requests", "calls", 5),
            ("cache_read_tokens", "cache_read_tokens", 0),
            ("cache_write_tokens", "cache_write_tokens", 124_068),
            ("output_tokens", "output_tokens", 3_281),
        ):
            self.assertEqual(int(day[column]) - totals[field], difference)
        # Conditional reconstruction only. The 14 Dec controls show that Nous
        # input includes reads and excludes writes. The 12 Dec tariff and export
        # convention are not independently confirmed for that provider day.
        export_input = int(day["input_tokens"])
        self.assertEqual(export_input - (totals["input_tokens"] + totals["cache_read_tokens"]), 330_733)
        self.assertEqual(export_input + int(day["cache_write_tokens"]) - totals["prompt_tokens"], 454_801)
        rate = provider_native.lookup("nous", QWEN).effective_rate()

        def estimate(fresh, output, read, write):
            usd, _ = _amount(rate, fresh, output, read, write)
            return Decimal(str(usd)).quantize(Decimal("0.000000001"))

        recorded = estimate(totals["input_tokens"], totals["output_tokens"],
                            totals["cache_read_tokens"], totals["cache_write_tokens"])
        debit = Decimal(day["debited_usd"])
        reads = int(day["cache_read_tokens"])
        provider_scenario = estimate(export_input - reads, int(day["output_tokens"]),
                                     reads, int(day["cache_write_tokens"]))
        self.assertEqual(recorded, Decimal("0.070603044"))
        self.assertEqual(debit - recorded, Decimal("0.080302454"))  # Different populations
        self.assertEqual(provider_scenario, Decimal("0.146568664"))
        self.assertEqual(debit - provider_scenario, Decimal("0.004336834"))
        report = analytics.build_analytics_report(
            self.events, state_db_path=self.state, catalogue=self.book, days=2, now=now,
            profiles_path=self.events.parent / "profiles.json", provider="nous", model=QWEN)
        self.assertEqual(report["totals"]["tokens"], 1_701_203)
        self.assertEqual(report["totals"]["api_expenditure_usd"], 0.070603)
        self.assertTrue(report["billing"]["native_write_total_assumed"])
        self.assertEqual(report["totals"]["api_expenditure_basis"], "estimated")
        status = self.monthly(now=now)["actual_metered"]
        self.assertEqual(status["spend"], 0.070603)
        self.assertFalse(status["complete"])
        self.assertTrue(status["native_write_total_assumed"])
        self.assertIsNone(status["forecast"]["burn_7"])
        with patch.dict(RATES[QWEN], {"input_cache_write": None}):
            partial = self.summary(now=now)["valuation"]
            self.assertEqual(partial["api_expenditure_basis"], "incomplete")
            # Add 134,741 writes at $0.15/M to the supported subtotal.
            status = self.monthly(now=now)["actual_metered"]
            self.assertEqual(status["spend"], 0.063866)
            self.assertFalse(status["complete"])
            self.assertFalse(status["forecast"]["available"])
            self.assertEqual(partial["expenditure_tokens"], 1_701_203 - 134_741)
            self.assertEqual(partial["provider_effective_tokens"], 1_701_203 - 134_741)
            self.assertEqual(partial["api_expenditure_reason"], "write_rate_missing")
            self.assertEqual(partial["api_expenditure_usd"], 0.063866)
            self.assertEqual(partial["read_benefit_usd"], 0.204409)
        collector._post_auxiliary_call(session_id="fixture", api_request_id="timeout",
                                       aux_task="cache_warm", provider="nous", model=QWEN,
                                       error={"type": "APITimeoutError"})
        with closing(sqlite3.connect(self.events)) as conn:
            self.assertEqual(conn.execute(
                "SELECT provider,model,count(*),sum(usage_reported),sum(total_tokens) "
                "FROM calls GROUP BY provider,model").fetchall(), [("nous", QWEN, 17, 16, 1_701_203)])

    def test_synthetic_charged_and_included_views_use_one_store(self):
        # Exercise both arrangements on the same quantities. This is not a debit.
        collector._post_api_request(
            session_id="fixture", api_request_id="a", provider="nous", model=DEEPSEEK,
            usage=dict(input_tokens=50_000, cache_read_tokens=1_000_000,
                       cache_write_tokens=0, output_tokens=500))
        for arrangement, spend in (("metered", 0.00216), ("included", 0.0)):
            routes = {"nous": arrangement}
            session = self.summary(route_arrangements=routes)["valuation"]
            report = analytics.build_analytics_report(
                self.events, state_db_path=self.state, catalogue=self.book, days=2,
                profiles_path=self.events.parent / "profiles.json", route_arrangements=routes,
                provider="nous", model=DEEPSEEK)["totals"]
            self.assertEqual(session["billing"], ["charged" if arrangement == "metered" else "included"])
            self.assertEqual(session["api_expenditure_usd"], spend)
            self.assertEqual(report["api_expenditure_usd"], spend)
            self.assertEqual(session["api_equivalent_usd"], 0.0108)
            self.assertEqual(report["list_usd"], 0.0108)
            monthly = self.monthly(route_arrangements=routes)
            self.assertEqual(monthly["api_equivalent"]["spend"], session["api_equivalent_usd"])
            self.assertEqual(monthly["actual_metered"]["spend"], spend)

    def test_positive_debit_overrides_included_route_in_billing_totals(self):
        collector._post_api_request(
            session_id="fixture", api_request_id="paid", provider="nous", model=DEEPSEEK,
            debit_usd=0.25, usage=dict(input_tokens=1000, output_tokens=100))
        routes = {"nous": "included"}
        report = analytics.build_analytics_report(
            self.events, state_db_path=self.state, catalogue=self.book, days=2,
            profiles_path=self.events.parent / "profiles.json", route_arrangements=routes,
            route_kinds={"nous": "subscription_included"})
        self.assertEqual(report["totals"]["api_expenditure_usd"], 0.25)
        billing = report["billing"]
        self.assertEqual(billing["evidence"]["provider_reported"]["usd"], 0.25)
        self.assertEqual(billing["metered_usd"], 0.25)
        self.assertEqual(billing["credits_consumed_usd"], 0)

    def test_budget_keeps_debits_without_priceable_counters(self):
        now = 1797249600
        for outcome, tokens, debit in (("missing_usage", 0, 60), ("error", 0, 25), ("ok", 10, 15)):
            with patch.object(store.time, "time", return_value=now):
                self.assertTrue(store.record(dict(
                    event_id=outcome, session_id="fixture", ts=now - 60, provider="nous",
                    model=DEEPSEEK, outcome=outcome, input_tokens=tokens, total_tokens=tokens * 2,
                    usage_reported=outcome != "missing_usage", debit_usd=debit)))
        for routes in ({}, {"nous": "included"}):
            with self.subTest(routes=routes):
                monthly = self.monthly(now=now, route_arrangements=routes)
                actual = monthly["actual_metered"]
                self.assertEqual(actual["spend"], 100)
                self.assertEqual(actual["coverage"]["measured_calls"], 3)
                self.assertEqual(actual["level"], "exceeded")
                self.assertIsNone(monthly["api_equivalent"]["spend"])

    def test_write_control_scope(self):
        matches = aggregate._write_control_matches
        haiku = "anthropic/claude-haiku-5.5"
        now = 1797249600  # 14 December 2026 UTC
        self.assertTrue(matches("nous", QWEN, now, 20_000))
        self.assertFalse(matches("openrouter", QWEN, now, 20_000))
        self.assertFalse(matches("nous", QWEN, now - 2 * 86400, 20_000))
        self.assertFalse(matches("other", haiku, now, 20_000))
        for provider in ("nous", "openrouter"):
            self.assertTrue(matches(provider, haiku, now, 99_999))
            for size in (0, 100_000, 100_001):
                self.assertFalse(matches(provider, haiku, now, size))

    def test_controlled_write_estimates_are_not_receipts_or_proof_of_headroom(self):
        now = 1797249600
        for i in range(4):
            collector._post_api_request(
                session_id="fixture", api_request_id=f"control-{i}", provider="nous", model=QWEN,
                ended_at=now - 60 + i, usage=dict(input_tokens=6, cache_read_tokens=100,
                                                 cache_write_tokens=1000, output_tokens=10))
        report = analytics.build_analytics_report(
            self.events, state_db_path=self.state, catalogue=self.book, now=now,
            profiles_path=self.events.parent / "profiles.json", provider="nous", model=QWEN)
        billing = report["billing"]
        self.assertIsNone(billing["evidence"]["provider_reported"]["usd"])
        self.assertTrue(billing["native_write_total_tested"])
        self.assertFalse(billing["native_write_total_assumed"])
        self.assertEqual(report["totals"]["api_expenditure_basis"], "estimated")
        status = self.monthly(now=now)["actual_metered"]
        self.assertTrue(status["native_write_total_tested"])
        self.assertEqual(status["spend"], report["totals"]["api_expenditure_usd"])
        self.assertFalse(status["complete"])
        self.assertIsNone(status["forecast"]["burn_7"])
        collector._post_api_request(
            session_id="fixture", api_request_id="earlier", provider="nous", model=QWEN,
            ended_at=now - 2 * 86400, usage=dict(input_tokens=6, cache_read_tokens=100,
                                                cache_write_tokens=1000, output_tokens=10))
        mixed = self.summary(now=now)["valuation"]
        self.assertTrue(mixed["native_write_total_assumed"])
        self.assertTrue(mixed["native_write_total_tested"])
        self.assertEqual(mixed["api_expenditure_basis"], "estimated")

    def test_controlled_debits(self):
        # Sanitised Dev snapshots. The extended run includes a distinct child
        # session. Hook counters can be cumulative and are never multipliers.
        path = Path(__file__).with_name("fixtures") / "cache-billing-2026-12-14.json"
        controls = json.loads(path.read_text())
        now = 1797249600
        total = Decimal(0)
        self.assertEqual([sum(len(s["events"]) for s in arm["sessions"])
                          for arm in controls["arms"]], [3, 3, 3, 36])
        routes = {}
        for arm in controls["arms"]:
            model = arm["model"]
            routes.setdefault(arm["route"], {})[model] = dict(zip(controls["rate_columns"], (
                str(Decimal(v) / 1_000_000) for v in controls["rates_per_million"][model])))
        self.enterContext(patch.object(provider_native, "_resolver",
                                       return_value=lambda route, **kw: routes.get(route, {})))
        for arm in controls["arms"]:
            provider, model = arm["route"], arm["model"]
            with self.subTest(provider=provider, model=model):
                rate = provider_native.lookup(provider, model).effective_rate()
                run = Decimal(0)
                for session in arm["sessions"]:
                    scope = session["scope"]
                    amount = Decimal(0)
                    for i, event in enumerate(session["events"]):
                        usage = dict(zip(controls["columns"], event))
                        counter = usage.pop("api_call_count")
                        for _ in range(2):
                            collector._post_api_request(
                                session_id=scope, api_request_id=f"{scope}-{i}", ended_at=now - 60 + i,
                                provider=provider, model=model, api_call_count=counter, usage=usage)
                        fresh, read, write, output, reasoning, _ = event
                        self.assertLessEqual(reasoning, output)
                        amount += Decimal(str(_amount(rate, fresh, output, read, write)[0]))
                    amount = amount.quantize(Decimal("0.000000001"))
                    self.assertEqual(amount, Decimal(session["hermes_estimate_usd"]))
                    run += amount
                    summary = analytics.build_session_summary(
                        self.events, state_db_path=self.state, session_id=scope, now=now,
                        catalogue=self.book, route_arrangements={provider: "metered"})
                    self.assertEqual((summary["recorded_provider"], summary["recorded_model"]),
                                     (provider, model))
                    self.assertEqual(summary["totals"]["calls"], len(session["events"]))
                    for i, key in enumerate(controls["columns"][:-1]):
                        self.assertEqual(summary["totals"][key], sum(e[i] for e in session["events"]))
                    value = summary["valuation"]
                    self.assertEqual(value["api_expenditure_usd"], round(float(amount), 6))
                    self.assertEqual(value["api_expenditure_basis"], "estimated")
                    self.assertTrue(value["native_write_total_tested"])
                    self.assertFalse(value["native_write_total_assumed"])
                self.assertEqual(run, Decimal(arm["debited_usd"]))
                total += run
        self.assertEqual(total, Decimal("0.038163131"))
        arrangements = {route: "metered" for route in routes}
        report = analytics.build_analytics_report(
            self.events, state_db_path=self.state, catalogue=self.book, now=now,
            profiles_path=self.events.parent / "profiles.json", route_arrangements=arrangements)
        status = self.monthly(now=now, route_arrangements=arrangements)["actual_metered"]
        self.assertEqual(report["totals"]["calls"], 45)
        self.assertEqual(report["totals"]["api_expenditure_usd"], round(float(total), 6))
        self.assertEqual(status["spend"], report["totals"]["api_expenditure_usd"])
        self.assertFalse(status["complete"])

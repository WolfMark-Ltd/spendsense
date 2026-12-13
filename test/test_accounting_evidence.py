"""Offline evidence. Provider days and observed events have different scopes.

The CSV is a column allowlist from two Nous Hermes Agent API-credit exports.
Seven November rows are separate key groups from ONE snapshot. Do not add
overlapping downloads or turn aggregate rows into synthetic provider calls.
"""
import csv
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from wolfmark_ledger import analytics, collector, db, provider_native, store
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

    def summary(self, **kwargs):
        return analytics.build_session_summary(
            self.events, state_db_path=self.state, session_id="fixture",
            catalogue=self.book, **kwargs)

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
        now = time.time()
        for i, (read, write, output, reasoning) in enumerate(QWEN_EVENTS):
            for _ in range(2):  # synthetic stable IDs exercise duplicate delivery
                hook = collector._post_auxiliary_call if i < 2 else collector._post_api_request
                usage = dict(input_tokens=6, cache_read_tokens=read, cache_write_tokens=write,
                             output_tokens=output, reasoning_tokens=reasoning)
                hook(session_id="fixture", api_request_id=f"event-{i}", provider="nous",
                     model=QWEN, ended_at=now - 60 + i, usage=usage,
                     **({"aux_task": "cache_warm"} if i < 2 else {}))
            if i == 12:
                prefix = self.summary()["totals"]
                self.assertEqual(prefix["calls"], 13)
                self.assertEqual(prefix["prompt_tokens"] + prefix["output_tokens"], 1_285_391)
        totals = self.summary()["totals"]
        self.assertEqual([totals[k] for k in ("calls", "input_tokens", "cache_read_tokens",
                                               "cache_write_tokens", "output_tokens", "reasoning_tokens")],
                         [16, 96, 1_525_444, 134_741, 40_922, 26_759])
        day, = export("2026-12-12", QWEN)
        self.assertEqual(day["debited_usd"], "0.150905498")
        for column, field, difference in (
            ("requests", "calls", 5), ("input_tokens", "prompt_tokens", 195_992),
            ("cache_read_tokens", "cache_read_tokens", 0),
            ("cache_write_tokens", "cache_write_tokens", 124_068),
            ("output_tokens", "output_tokens", 3_281),
        ):
            self.assertEqual(int(day[column]) - totals[field], difference)
        report = analytics.build_analytics_report(
            self.events, state_db_path=self.state, catalogue=self.book, days=2,
            profiles_path=self.events.parent / "profiles.json", provider="nous", model=QWEN)
        self.assertEqual(report["totals"]["tokens"], 1_701_203)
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
            self.assertEqual(session["api_expenditure_usd"], spend)
            self.assertEqual(report["api_expenditure_usd"], spend)
            self.assertEqual(session["api_equivalent_usd"], 0.0108)
            self.assertEqual(report["list_usd"], 0.0108)

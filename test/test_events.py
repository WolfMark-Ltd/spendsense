"""Timestamped collector, period accounting and reconciliation tests."""

from __future__ import annotations

import os
from contextlib import closing
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from wolfmark_ledger import store
from wolfmark_ledger.aggregate import build_ledger_report
from wolfmark_ledger import collector

NOW = datetime(2026, 10, 29, 12, 0).astimezone().timestamp()


def _record(event_id: str, ts: float, *, provider: str = "commandcode",
            model: str = "deepseek/deepseek-v4.1-flash", input_tokens: int = 0,
            output_tokens: int = 0, cache_read: int = 0, cache_write: int = 0,
            aux_task: str = "", platform: str = "desktop", outcome: str = "ok") -> dict:
    return {
        "event_id": event_id,
        "ts": ts,
        "started_at": ts - 1,
        "ended_at": ts,
        "session_id": "s1",
        "task_id": "t1",
        "turn_id": "turn1",
        "platform": platform,
        "model": model,
        "provider": provider,
        "api_mode": "chat_completions",
        "aux_task": aux_task,
        "streaming": 0,
        "outcome": outcome,
        "api_call_count": 1,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
        "reasoning_tokens": 0,
        "prompt_tokens": input_tokens + cache_read + cache_write,
        "total_tokens": input_tokens + output_tokens + cache_read + cache_write,
        "error_type": "",
        "status_code": None,
        "recorded_at": time.time(),
    }


class EventLedgerCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.state_db = self.dir / "state.db"
        self.event_db = self.dir / "usage.db"
        conn = sqlite3.connect(self.state_db)
        conn.executescript(
            """
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY, source TEXT, title TEXT,
                started_at REAL, profile_name TEXT
            );
            CREATE TABLE session_model_usage (
                session_id TEXT NOT NULL, model TEXT NOT NULL,
                billing_provider TEXT NOT NULL DEFAULT '',
                billing_base_url TEXT NOT NULL DEFAULT '',
                billing_mode TEXT NOT NULL DEFAULT '',
                task TEXT NOT NULL DEFAULT '',
                api_call_count INTEGER NOT NULL DEFAULT 0,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                cache_write_tokens INTEGER NOT NULL DEFAULT 0,
                reasoning_tokens INTEGER NOT NULL DEFAULT 0,
                estimated_cost_usd REAL NOT NULL DEFAULT 0,
                actual_cost_usd REAL NOT NULL DEFAULT 0,
                cost_status TEXT, cost_source TEXT,
                first_seen REAL, last_seen REAL,
                PRIMARY KEY (session_id, model, billing_provider,
                             billing_base_url, billing_mode, task)
            );
            """
        )
        conn.execute("INSERT INTO sessions VALUES ('s1','desktop','main',?, 'default')",
                     (NOW - 20 * 86400,))
        conn.execute("INSERT INTO sessions VALUES ('s2','desktop','codex',?, 'default')",
                     (NOW - 2 * 86400,))
        conn.execute(
            "INSERT INTO session_model_usage VALUES "
            "('s1','deepseek/deepseek-v4.1-flash','commandcode','','chat_completions',"
            "'',10,1000000,0,0,0,0,0,0,'unknown','none',?,?)",
            (NOW - 20 * 86400, NOW - 10 * 86400),
        )
        conn.execute(
            "INSERT INTO session_model_usage VALUES "
            "('s2','gpt-6.1-sol','openai-codex','','codex_responses',"
            "'',1,0,0,0,0,0,0,0,'included','none',?,?)",
            (NOW - 2 * 86400, NOW - 86400),
        )
        conn.commit()
        conn.close()
        # Baseline is captured at install time in production; tests mirror that
        # so reconciliation compares events recorded after the baseline.
        store.bootstrap(self.state_db, self.event_db)

    def tearDown(self) -> None:
        if store._WRITER is not None:
            store._WRITER.close()
        store._WRITER = None
        store._WRITER_PATH = None
        self.tmp.cleanup()

    def put(self, record: dict) -> None:
        store.record(record, path=self.event_db, state_db_path=self.state_db)

    def report(self, days: int = 30):
        return build_ledger_report(days=days, now=NOW, state_db_path=self.state_db,
                                   event_db_path=self.event_db)

    def bump_state(self, delta: int) -> None:
        conn = sqlite3.connect(self.state_db)
        conn.execute(
            "UPDATE session_model_usage SET input_tokens = input_tokens + ? "
            "WHERE session_id='s1' AND billing_provider='commandcode'",
            (delta,),
        )
        conn.commit()
        conn.close()


class RollingWindowTests(EventLedgerCase):
    def test_period_prices_each_call_at_its_window_time(self):
        from wolfmark_ledger.aggregate import build_event_period
        from wolfmark_ledger.pricing import Catalogue, Rate
        peak=(None, 540, 1020, 0.30, 1.20, 0.006, None)
        book=Catalogue({"cc":{"m":Rate(0.15,0.60,0.003)}}, "f", "t", "", "1",
                       official={("cc","m"):(Rate(0.15,0.60,0.003),"2026-10-29",(peak,))})
        at=datetime(2026,10,29,12,tzinfo=timezone.utc).timestamp()
        self.put(_record("peak",at,provider="cc",model="m",input_tokens=1000000))
        result=build_event_period(self.event_db, days=2, catalogue=book, now=at+3600)
        self.assertAlmostEqual(result["totals"]["list_usd"],0.30)

    def test_period_uses_only_events_inside_the_window(self):
        self.put(_record("old", NOW - 10 * 86400, input_tokens=1000))
        self.put(_record("week", NOW - 2 * 86400, input_tokens=2000))
        self.put(_record("today", NOW - 3600, input_tokens=3000))

        today = self.report(1)
        week = self.report(7)
        month = self.report(30)

        self.assertEqual(today["totals"]["tokens"], 3000)
        self.assertEqual(week["totals"]["tokens"], 5000)
        self.assertEqual(month["totals"]["tokens"], 6000)
        # The cumulative baseline is separate and never added to the period.
        self.assertEqual(today["baseline"]["totals"]["tokens"], 1_000_000)
        self.assertNotEqual(today["totals"]["tokens"], today["baseline"]["totals"]["tokens"])

    def test_auxiliary_task_is_part_of_the_period(self):
        self.put(_record("aux", NOW - 1800, aux_task="compression", input_tokens=500))
        report = self.report(1)
        tasks = {row["name"]: row for row in report["by_task"]}
        self.assertEqual(tasks["compression"]["tokens"], 500)

    def test_window_starts_at_local_midnight(self):
        local = datetime.fromtimestamp(NOW).astimezone()
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
        self.put(_record("before", midnight.timestamp() - 1, input_tokens=100))
        self.put(_record("after", midnight.timestamp() + 1, input_tokens=200))
        report = build_ledger_report(days=1, now=NOW, state_db_path=self.state_db,
                                     event_db_path=self.event_db)
        self.assertEqual(report["totals"]["tokens"], 200)
        self.assertEqual(report["window"]["since"],
                         midnight.astimezone(timezone.utc).isoformat())


class DuplicateAndGapTests(EventLedgerCase):
    def _collector_call(self, payload: dict) -> None:
        with patch.object(store, "event_db_path", return_value=self.event_db), \
             patch.object(store, "default_db_path", return_value=self.state_db):
            collector._post_api_request(**payload)

    def test_duplicate_callback_records_once(self):
        payload = {
            "api_request_id": "req-1",
            "session_id": "s1",
            "platform": "desktop",
            "model": "deepseek/deepseek-v4.1-flash",
            "provider": "commandcode",
            "api_mode": "chat_completions",
            "api_call_count": 1,
            "started_at": NOW - 2,
            "ended_at": NOW - 1,
            "usage": {
                "input_tokens": 1200, "output_tokens": 100,
                "cache_read_tokens": 300, "cache_write_tokens": 0,
                "reasoning_tokens": 0, "prompt_tokens": 1500, "total_tokens": 1600,
            },
        }
        self._collector_call(payload)
        self._collector_call(payload)
        report = self.report(1)
        self.assertEqual(report["events"]["calls"], 1)
        self.assertEqual(report["totals"]["tokens"], 1600)

    def test_record_drops_rather_than_blocks_on_lock_contention(self):
        store._WRITE_LOCK.acquire()
        try:
            outcome: dict[str, bool] = {}

            def attempt() -> None:
                try:
                    self.put(_record("drop-1", NOW))
                except store.WriteContended:
                    outcome["dropped"] = True

            worker = threading.Thread(target=attempt)
            worker.start()
            worker.join(timeout=10)
            alive = worker.is_alive()
        finally:
            store._WRITE_LOCK.release()
        worker.join(timeout=10)
        self.assertFalse(alive, "record() blocked on a contended lock")
        self.assertTrue(outcome.get("dropped"), "contention must raise WriteContended")

    def test_record_fails_promptly_when_the_database_is_locked(self):
        blocker = sqlite3.connect(self.event_db)
        blocker.execute("BEGIN EXCLUSIVE")
        try:
            started = time.monotonic()
            with self.assertRaises(sqlite3.OperationalError):
                self.put(_record("busy-1", NOW))
            self.assertLess(time.monotonic() - started, 4,
                            "record() waited out the busy timeout on the hook path")
        finally:
            blocker.execute("ROLLBACK")
            blocker.close()

    def test_streaming_call_is_recorded_with_usage(self):
        self._collector_call({
            "api_request_id": "req-stream", "session_id": "s1", "platform": "desktop",
            "model": "deepseek/deepseek-v4.1-flash", "provider": "commandcode",
            "streaming": True, "first_chunk_at": NOW - 1.5,
            "started_at": NOW - 2, "ended_at": NOW - 1,
            "usage": {
                "input_tokens": 800, "output_tokens": 40,
                "cache_read_tokens": 0, "cache_write_tokens": 0,
                "reasoning_tokens": 0, "prompt_tokens": 800, "total_tokens": 840,
            },
        })
        report = self.report(1)
        self.assertEqual(report["events"]["streaming"], 1)
        self.assertEqual(report["events"]["calls"], 1)
        self.assertEqual(report["totals"]["tokens"], 840)

    def test_retry_error_then_success_upgrades_one_logical_call(self):
        with patch.object(store, "event_db_path", return_value=self.event_db), \
             patch.object(store, "default_db_path", return_value=self.state_db):
            collector._api_request_error(
                api_request_id="req-retry", session_id="s1", platform="desktop",
                model="deepseek/deepseek-v4.1-flash", provider="commandcode",
                started_at=NOW - 3, ended_at=NOW - 2, error_type="RateLimitError",
                status_code=429, retry_count=0, error={"type": "RateLimitError"},
            )
        self._collector_call({
            "api_request_id": "req-retry", "session_id": "s1", "platform": "desktop",
            "model": "deepseek/deepseek-v4.1-flash", "provider": "commandcode",
            "started_at": NOW - 2, "ended_at": NOW - 1,
            "usage": {
                "input_tokens": 900, "output_tokens": 100,
                "cache_read_tokens": 0, "cache_write_tokens": 0,
                "reasoning_tokens": 0, "prompt_tokens": 900, "total_tokens": 1000,
            },
        })
        report = self.report(1)
        self.assertEqual(report["events"]["calls"], 1)
        self.assertEqual(report["events"]["failures"], 0)
        self.assertEqual(report["totals"]["tokens"], 1000)

    def test_fallback_success_replaces_the_failed_route(self):
        with patch.object(store, "event_db_path", return_value=self.event_db), \
             patch.object(store, "default_db_path", return_value=self.state_db):
            collector._api_request_error(
                api_request_id="req-fallback", session_id="s1", platform="desktop",
                model="primary/model", provider="primary-route",
                started_at=NOW - 3, ended_at=NOW - 2, error_type="ConnectionError",
                status_code=502, error={"type": "ConnectionError"},
            )
        self._collector_call({
            "api_request_id": "req-fallback", "session_id": "s1", "platform": "desktop",
            "model": "deepseek/deepseek-v4.1-flash", "provider": "commandcode",
            "started_at": NOW - 2, "ended_at": NOW - 1,
            "usage": {
                "input_tokens": 1_000_000, "output_tokens": 0,
                "cache_read_tokens": 0, "cache_write_tokens": 0,
                "reasoning_tokens": 0, "prompt_tokens": 1_000_000, "total_tokens": 1_000_000,
            },
        })
        report = self.report(1)
        self.assertEqual(report["events"]["calls"], 1)
        self.assertEqual([row["name"] for row in report["by_route"]], ["commandcode"])
        self.assertAlmostEqual(report["by_route"][0]["list_usd"], 0.15, places=6)

    def test_missing_usage_and_error_are_gaps_not_zero_cost(self):
        self._collector_call({
            "api_request_id": "req-missing", "session_id": "s1", "platform": "desktop",
            "model": "deepseek/deepseek-v4.1-flash", "provider": "commandcode",
            "started_at": NOW - 2, "ended_at": NOW - 1, "usage": None,
        })
        with patch.object(store, "event_db_path", return_value=self.event_db), \
             patch.object(store, "default_db_path", return_value=self.state_db):
            collector._api_request_error(
                api_request_id="req-error", session_id="s1", platform="desktop",
                model="deepseek/deepseek-v4.1-flash", provider="commandcode",
                started_at=NOW - 2, ended_at=NOW - 1, error_type="TimeoutError",
                status_code=504, error={"type": "TimeoutError", "message": "timed out"},
            )
        report = self.report(1)
        self.assertEqual(report["events"]["calls"], 2)
        self.assertEqual(report["events"]["missing_usage"], 1)
        self.assertEqual(report["events"]["failures"], 1)
        self.assertEqual(report["totals"]["tokens"], 0)
        self.assertIsNone(report["totals"]["billed_usd"])
        self.assertIsNone(report["totals"]["basis_usd"])


class PerCallTierTests(EventLedgerCase):
    def test_tier_is_applied_per_call_not_to_the_average(self):
        # 300k prompt is above Grok's 200k tier; 100k is below. Combined average
        # is exactly 200k, so an average heuristic would miss the tier entirely.
        self.put(_record("above", NOW - 7200, provider="xai-oauth", model="grok-4.7",
                         input_tokens=300_000))
        self.put(_record("below", NOW - 3600, provider="xai-oauth", model="grok-4.7",
                         input_tokens=100_000))
        report = self.report(1)
        route = next(r for r in report["by_route"] if r["name"] == "xai-oauth")
        self.assertAlmostEqual(route["list_usd"], 1.4, places=6)
        self.assertAlmostEqual(route["list_usd_upper"], 1.4, places=6)
        self.assertEqual(route["tier_possible_tokens"], 300_000)
        self.assertEqual(report["tier_mode"], "per_call")


class BillingClassificationTests(EventLedgerCase):
    def test_unknown_route_is_not_confirmed_zero(self):
        self.put(_record("codex", NOW - 3600, provider="openai-codex",
                         model="gpt-6.1-sol", input_tokens=1_000_000))
        self.put(_record("cc", NOW - 1800, provider="commandcode",
                         model="deepseek/deepseek-v4.1-flash", input_tokens=1_000_000))
        report = self.report(1)
        routes = {r["name"]: r for r in report["by_route"]}
        self.assertEqual(routes["openai-codex"]["billed_usd"], 0.0)
        self.assertEqual(routes["openai-codex"]["billing_mix"]["included"], 1)
        self.assertIsNone(routes["commandcode"]["billed_usd"])
        self.assertIsNone(routes["commandcode"]["billing_mix"].get("included"))
        self.assertIsNone(report["totals"]["billed_usd"])
        self.assertFalse(report["totals"]["billed_complete"])

    def test_basis_modes_do_not_invent_a_per_call_actual(self):
        self.put(_record("codex", NOW - 3600, provider="openai-codex",
                         model="gpt-6.1-sol", input_tokens=1_000_000))
        self.put(_record("cc", NOW - 1800, provider="commandcode",
                         model="deepseek/deepseek-v4.1-flash", input_tokens=1_000_000))
        billed = build_ledger_report(days=1, basis="billed", now=NOW,
                                     state_db_path=self.state_db, event_db_path=self.event_db)
        listed = build_ledger_report(days=1, basis="list", now=NOW,
                                     state_db_path=self.state_db, event_db_path=self.event_db)
        self.assertIsNone(billed["totals"]["basis_usd"])
        self.assertFalse(billed["totals"]["basis_complete"])
        self.assertGreater(listed["totals"]["basis_usd"], 0)
        self.assertEqual(listed["totals"]["basis_usd"], listed["totals"]["list_usd"])

    def test_all_included_is_confirmed_zero(self):
        self.put(_record("codex", NOW - 3600, provider="openai-codex",
                         model="gpt-6.1-sol", input_tokens=1_000_000))
        report = self.report(1)
        self.assertEqual(report["totals"]["billed_usd"], 0.0)
        self.assertTrue(report["totals"]["billed_complete"])


class CollectorPrivacyTests(unittest.TestCase):
    def test_error_messages_are_not_saved_as_error_types(self):
        from wolfmark_ledger.collector import _base_record
        record = _base_record("main", {"error_type": "sensitive user content or credential"})
        self.assertEqual(record["error_type"], "other")
        self.assertNotIn("sensitive", str(record))
        self.assertEqual(_base_record("main", {"error_type": "RateLimitError"})["error_type"], "RateLimitError")


class ReconciliationTests(EventLedgerCase):
    def test_reconciliation_uses_state_growth_and_survives_restart(self):
        self.put(_record("one", NOW - 3600, input_tokens=1000))
        self.bump_state(1000)

        report = self.report(1)
        self.assertEqual(report["reconciliation"]["delta_tokens"], 1000)
        self.assertEqual(report["reconciliation"]["captured_tokens"], 1000)
        self.assertEqual(report["reconciliation"]["gap_tokens"], 0)
        self.assertEqual(report["reconciliation"]["status"], "ok")

        # Reopen the cached connection: a process restart must not lose rows or
        # the baseline.
        if store._WRITER is not None:
            store._WRITER.close()
        store._WRITER = None
        store._WRITER_PATH = None
        again = self.report(1)
        self.assertEqual(again["totals"]["tokens"], 1000)
        self.assertEqual(again["reconciliation"]["captured_tokens"], 1000)

    def test_reconciliation_reports_a_gap(self):
        self.put(_record("one", NOW - 3600, input_tokens=1000))
        self.bump_state(1200)
        report = self.report(1)
        self.assertEqual(report["reconciliation"]["delta_tokens"], 1200)
        self.assertEqual(report["reconciliation"]["captured_tokens"], 1000)
        self.assertEqual(report["reconciliation"]["gap_tokens"], 200)
        self.assertEqual(report["reconciliation"]["status"], "gap")


class StorePathTests(EventLedgerCase):
    def test_event_db_path_follows_hermes_home(self):
        with patch.dict(os.environ, {"HERMES_HOME": str(self.dir)}):
            self.assertTrue(str(store.event_db_path()).startswith(str(self.dir)))


class BaselineTests(EventLedgerCase):
    def test_no_events_means_empty_period_and_full_baseline(self):
        report = self.report(30)
        self.assertEqual(report["totals"]["tokens"], 0)
        self.assertEqual(report["totals"]["status"], "empty")
        self.assertEqual(report["baseline"]["totals"]["tokens"], 1_000_000)
        self.assertEqual(report["baseline"]["kind"], "cumulative_historical_estimate")
        self.assertEqual(report["baseline"]["tier_mode"], "average_estimate")


class MoaAdvisorTests(EventLedgerCase):
    """F129: per-slot MoA advisor spend is attributed, never dropped."""

    def _run_callbacks(self, calls):
        with patch.object(store, "event_db_path", return_value=self.event_db), \
             patch.object(store, "default_db_path", return_value=self.state_db):
            for callback, payload in calls:
                callback(**payload)

    def _run_callbacks_concurrently(self, calls):
        record_lock = threading.Lock()
        original_record = store.record

        def serialized_record(record, *args, **kwargs):
            with record_lock:
                return original_record(record, *args, **kwargs)

        with patch.object(store, "event_db_path", return_value=self.event_db), \
             patch.object(store, "default_db_path", return_value=self.state_db), \
             patch.object(store, "record", side_effect=serialized_record):
            with ThreadPoolExecutor(max_workers=len(calls)) as pool:
                futures = [pool.submit(callback, **payload) for callback, payload in calls]
                for future in futures:
                    future.result()

    def _auxiliary(self, request_id, task, model, provider, usage, **extra):
        return {
            "api_request_id": request_id,
            "session_id": "s1",
            "task_id": "t1",
            "turn_id": "turn1",
            "platform": "desktop",
            "model": model,
            "provider": provider,
            "aux_task": task,
            "api_call_count": 1,
            "started_at": NOW - 3,
            "ended_at": NOW - 2,
            "usage": usage,
            **extra,
        }

    def _rows(self):
        conn = sqlite3.connect(self.event_db)
        try:
            return conn.execute(
                "SELECT event_id, model, provider, total_tokens, outcome, streaming "
                "FROM calls ORDER BY event_id"
            ).fetchall()
        finally:
            conn.close()

    def _parent(self, **overrides):
        record = {
            "event_id": "api:req-1", "ts": NOW, "started_at": NOW - 1,
            "ended_at": NOW, "session_id": "s1", "task_id": "t1",
            "turn_id": "turn1", "platform": "desktop", "model": "agg-model",
            "provider": "openrouter", "call_class": "main",
        }
        record.update(overrides)
        return record

    def _refs(self):
        return [
            {"label": "advisor-a", "model": "deepseek/deepseek-v4.1-flash",
             "provider": "commandcode", "temperature": 0.2,
             "usage": {"input_tokens": 1000, "output_tokens": 200,
                       "cache_read_tokens": 0, "cache_write_tokens": 0,
                       "reasoning_tokens": 0},
             "cost_usd": 0.001, "cost_status": "estimated",
             "output": "SECRET ADVISOR TEXT MUST NEVER BE STORED"},
            {"label": "advisor-b", "model": "gpt-6.1-sol",
             "provider": "openai-codex",
             "usage": {"input_tokens": 500, "output_tokens": 100,
                       "cache_read_tokens": 0, "cache_write_tokens": 0,
                       "reasoning_tokens": 0}},
        ]

    def test_physical_moa_events_prevent_summary_double_count(self):
        advisor_a = self._refs()[0]
        advisor_b = self._refs()[1]
        aggregator_usage = {"input_tokens": 800, "output_tokens": 120}
        main = {
            "api_request_id": "main-moa-1", "session_id": "s1",
            "task_id": "t1", "turn_id": "turn1", "platform": "desktop",
            "model": "moa-preset", "provider": "moa", "api_call_count": 1,
            "started_at": NOW - 4, "ended_at": NOW - 1,
            "usage": aggregator_usage, "moa_references": self._refs(),
        }
        self._run_callbacks([
            (collector._post_auxiliary_call, self._auxiliary(
                "advisor-1", "moa_reference", advisor_a["model"],
                advisor_a["provider"], advisor_a["usage"])),
            (collector._post_auxiliary_call, self._auxiliary(
                "advisor-2", "moa_reference", advisor_b["model"],
                advisor_b["provider"], advisor_b["usage"])),
            (collector._post_auxiliary_call, self._auxiliary(
                "aggregator-1", "moa_aggregator", "agg-model", "openrouter",
                aggregator_usage)),
            (collector._post_api_request, main),
        ])

        rows = self._rows()
        self.assertEqual(len(rows), 3)
        self.assertEqual(sum(row[3] for row in rows), 2720)
        self.assertEqual({row[0] for row in rows}, {
            "aux:advisor-1", "aux:advisor-2", "aux:aggregator-1",
        })
        self.assertEqual({(row[1], row[2]) for row in rows}, {
            (advisor_a["model"], advisor_a["provider"]),
            (advisor_b["model"], advisor_b["provider"]),
            ("agg-model", "openrouter"),
        })
        report = self.report(1)
        self.assertEqual(report["events"]["calls"], 3)
        self.assertEqual(report["totals"]["tokens"], 2720)

        from wolfmark_ledger.aggregate import build_event_period
        from wolfmark_ledger.pricing import Catalogue, Rate
        book = Catalogue({
            "commandcode": {"deepseek/deepseek-v4.1-flash": Rate(1.0, 2.0)},
            "openai": {"gpt-6.1-sol": Rate(3.0, 4.0)},
            "openrouter": {"agg-model": Rate(5.0, 6.0)},
        }, "fixture", "test", "", "1")
        priced = build_event_period(self.event_db, days=1, catalogue=book, now=NOW)
        self.assertAlmostEqual(priced["totals"]["list_usd"], 0.00802, places=8)

    def test_auxiliary_retry_fallback_keeps_one_logical_slot_and_dedupes_delivery(self):
        fallback_usage = {
            "input_tokens": 1000, "output_tokens": 50,
            "cache_read_reported": 1, "cache_write_reported": 1,
        }
        aggregator_usage = {"input_tokens": 200, "output_tokens": 20}
        fallback_ref = {
            "label": "advisor-a", "model": "fallback-model",
            "provider": "fallback-route", "usage": fallback_usage,
            "cost_status": "estimated",
        }
        failed_attempt = self._auxiliary(
            "advisor-retry", "moa_reference", "primary-model", "primary-route", None,
            retry_count=0, error_type="RateLimitError", error={"type": "RateLimitError"},
        )
        fallback_attempt = self._auxiliary(
            "advisor-retry", "moa_reference", "fallback-model", "fallback-route",
            fallback_usage, retry_count=1, api_call_count=2,
        )
        aggregator = self._auxiliary(
            "aggregator-retry", "moa_aggregator", "agg-model", "openrouter",
            aggregator_usage,
        )
        main = {
            "api_request_id": "main-moa-retry", "session_id": "s1",
            "task_id": "t1", "turn_id": "turn1", "platform": "desktop",
            "model": "moa-preset", "provider": "moa", "api_call_count": 1,
            "started_at": NOW - 4, "ended_at": NOW - 1,
            "usage": aggregator_usage, "moa_references": [fallback_ref],
        }

        self._run_callbacks([
            (collector._post_auxiliary_call, failed_attempt),
            (collector._post_auxiliary_call, fallback_attempt),
            (collector._post_auxiliary_call, fallback_attempt),
            (collector._post_auxiliary_call, aggregator),
            (collector._post_api_request, main),
        ])

        rows = self._rows()
        self.assertEqual(len(rows), 2)
        advisor = next(row for row in rows if row[0] == "aux:advisor-retry")
        self.assertEqual((advisor[1], advisor[2], advisor[3], advisor[4]),
                         ("fallback-model", "fallback-route", 1050, "ok"))
        conn = sqlite3.connect(self.event_db)
        try:
            provenance = conn.execute(
                "SELECT api_call_count, call_class, cache_read_reported, "
                "cache_write_reported FROM calls WHERE event_id='aux:advisor-retry'"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(provenance, (2, "auxiliary", 1, 1))
        report = self.report(1)
        self.assertEqual(report["events"]["calls"], 2)
        self.assertEqual(report["totals"]["tokens"], 1270)

    def test_failed_auxiliary_attempts_keep_highest_count_without_inventing_usage(self):
        first = self._auxiliary(
            "failed-aux-retries", "moa_reference", "first-model", "first-provider", None,
            api_call_count=1, error={"type": "RateLimitError"},
            error_type="RateLimitError", status_code=429,
        )
        final = {
            **first,
            "model": "fallback-model",
            "provider": "fallback-provider",
            "api_call_count": 3,
            "error": {"type": "TimeoutError"},
            "error_type": "TimeoutError",
            "status_code": 504,
        }
        self._run_callbacks([
            (collector._post_auxiliary_call, first),
            (collector._post_auxiliary_call, final),
            (collector._post_auxiliary_call, final),
        ])

        self.assertEqual(self._rows(), [
            ("aux:failed-aux-retries", "fallback-model", "fallback-provider", 0, "error", 0),
        ])
        conn = sqlite3.connect(self.event_db)
        try:
            self.assertEqual(
                conn.execute(
                    "SELECT api_call_count, error_type, status_code, total_tokens FROM calls"
                ).fetchone(),
                (3, "TimeoutError", 504, 0),
            )
        finally:
            conn.close()

    def test_compression_auxiliary_event_counts_reported_usage_once(self):
        usage = {
            "input_tokens": 400, "output_tokens": 50,
            "cache_read_tokens": 0, "cache_write_tokens": 0,
            "cache_read_reported": 1, "cache_write_reported": 1,
        }
        call = self._auxiliary(
            "compression-1", "compression", "compression-model",
            "compression-route", usage,
        )
        self._run_callbacks([(collector._post_auxiliary_call, call)])

        self.assertEqual(self._rows(), [
            ("aux:compression-1", "compression-model", "compression-route",
             450, "ok", 0),
        ])
        conn = sqlite3.connect(self.event_db)
        try:
            provenance = conn.execute(
                "SELECT api_call_count, call_class, cache_read_reported, "
                "cache_write_reported FROM calls WHERE event_id='aux:compression-1'"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(provenance, (1, "auxiliary", 1, 1))
        report = self.report(1)
        self.assertEqual(report["events"]["calls"], 1)
        self.assertEqual(report["events"]["missing_usage"], 0)
        self.assertEqual(report["totals"]["tokens"], 450)

    def test_streaming_aggregator_usage_stays_on_parent_when_physical_usage_is_missing(self):
        usage = {"input_tokens": 900, "output_tokens": 150}
        auxiliary = self._auxiliary(
            "aggregator-stream", "moa_aggregator", "agg-model", "openrouter",
            None, streaming=True)
        main = {
            "api_request_id": "main-moa-stream", "session_id": "s1",
            "task_id": "t1", "turn_id": "turn1", "platform": "desktop",
            "model": "moa-preset", "provider": "moa", "api_call_count": 1,
            "started_at": NOW - 4, "ended_at": NOW - 1, "usage": usage,
        }
        self._run_callbacks([
            (collector._post_auxiliary_call, auxiliary),
            (collector._post_api_request, main),
        ])

        self.assertEqual(self._rows(), [
            ("aux:aggregator-stream", "agg-model", "openrouter", 0, "missing_usage", 1),
            ("main:main-moa-stream", "moa-preset", "moa", 1050, "ok", 0),
        ])
        conn = sqlite3.connect(self.event_db)
        try:
            physical_timing = conn.execute(
                "SELECT ts, started_at, ended_at FROM calls "
                "WHERE event_id='aux:aggregator-stream'"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(physical_timing, (NOW - 2, NOW - 3, NOW - 2))
        report = self.report(1)
        self.assertEqual(report["events"]["calls"], 2)
        self.assertEqual(report["events"]["missing_usage"], 1)
        self.assertEqual(report["totals"]["tokens"], 1050)

    def test_moa_parent_usage_survives_missing_aggregator_delivery(self):
        main = {
            "api_request_id": "moa-aggregator-not-delivered", "session_id": "s1",
            "task_id": "t1", "turn_id": "turn1", "platform": "desktop",
            "model": "moa-preset", "provider": "moa", "api_call_count": 1,
            "started_at": NOW - 4, "ended_at": NOW - 1,
            "usage": {"input_tokens": 300, "output_tokens": 50},
        }
        self._run_callbacks([(collector._post_api_request, main)])

        self.assertEqual(self._rows(), [
            ("main:moa-aggregator-not-delivered", "moa-preset", "moa", 350, "ok", 0),
        ])

    def test_overlapping_moa_calls_keep_unmatched_parent_usage(self):
        delivered_usage = {"input_tokens": 100, "output_tokens": 20}
        missing_usage = {"input_tokens": 200, "output_tokens": 30}
        auxiliary = self._auxiliary(
            "one-of-two-aggregators", "moa_aggregator", "agg-model", "openrouter",
            delivered_usage,
        )
        delivered_parent = {
            "api_request_id": "parent-with-callback", "session_id": "s1",
            "task_id": "t1", "turn_id": "turn1", "platform": "desktop",
            "model": "moa-preset", "provider": "moa", "api_call_count": 1,
            "started_at": NOW - 4, "ended_at": NOW - 1, "usage": delivered_usage,
        }
        missing_parent = {
            **delivered_parent,
            "api_request_id": "parent-without-callback",
            "usage": missing_usage,
        }
        self._run_callbacks([(collector._post_auxiliary_call, auxiliary)])
        self._run_callbacks_concurrently([
            (collector._post_api_request, delivered_parent),
            (collector._post_api_request, missing_parent),
        ])

        self.assertEqual(self._rows(), [
            ("aux:one-of-two-aggregators", "agg-model", "openrouter", 120, "ok", 0),
            ("main:parent-without-callback", "moa-preset", "moa", 230, "ok", 0),
        ])
        self.assertEqual(self.report(1)["totals"]["tokens"], 350)

    def test_concurrent_identical_parent_summaries_claim_physical_callback_once(self):
        usage = {"input_tokens": 100, "output_tokens": 20}
        auxiliary = self._auxiliary(
            "shared-identical-aggregator", "moa_aggregator", "agg-model", "openrouter", usage,
        )
        parents = [
            {
                "api_request_id": f"same-usage-parent-{index}", "session_id": "s1",
                "task_id": "t1", "turn_id": "turn1", "platform": "desktop",
                "model": "moa-preset", "provider": "moa", "api_call_count": 1,
                "started_at": NOW - 4, "ended_at": NOW - 1, "usage": usage,
            }
            for index in (1, 2)
        ]
        self._run_callbacks([(collector._post_auxiliary_call, auxiliary)])
        original_read = collector._read_turn_auxiliary_rows
        read_barrier = threading.Barrier(2)

        def read_same_success(parent, aux_task, *, moa_summaries=False):
            rows = original_read(parent, aux_task, moa_summaries=moa_summaries)
            if aux_task == "moa_aggregator" and rows and any(row.get("outcome") == "ok" for row in rows):
                read_barrier.wait(timeout=5)
            return rows

        with patch.object(collector, "_read_turn_auxiliary_rows", side_effect=read_same_success):
            self._run_callbacks_concurrently([
                (collector._post_api_request, parent) for parent in parents
            ])

        rows = self._rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(sum(row[3] for row in rows), 240)
        self.assertEqual(sum(row[0].startswith("main:") for row in rows), 1)
        conn = sqlite3.connect(self.event_db)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM auxiliary_call_matches").fetchone()[0], 1)
        finally:
            conn.close()

    def test_concurrent_parent_summaries_do_not_overwrite_a_claimed_gap(self):
        auxiliary = self._auxiliary(
            "shared-missing-aggregator", "moa_aggregator", "agg-model", "openrouter",
            None, streaming=True,
        )
        parents = [
            {
                "api_request_id": f"parent-gap-{tokens}", "session_id": "s1",
                "task_id": "t1", "turn_id": "turn1", "platform": "desktop",
                "model": "moa-preset", "provider": "moa", "api_call_count": 1,
                "started_at": NOW - 4, "ended_at": NOW - 1,
                "usage": {"input_tokens": tokens - 20, "output_tokens": 20},
            }
            for tokens in (120, 230)
        ]
        self._run_callbacks([(collector._post_auxiliary_call, auxiliary)])
        original_read = collector._read_turn_auxiliary_rows
        read_barrier = threading.Barrier(2)

        def read_same_missing_event(parent, aux_task, *, moa_summaries=False):
            rows = original_read(parent, aux_task, moa_summaries=moa_summaries)
            if (aux_task == "moa_aggregator" and rows is not None
                    and any(row.get("outcome") == "missing_usage" for row in rows)):
                read_barrier.wait(timeout=5)
            return rows

        with patch.object(collector, "_read_turn_auxiliary_rows", side_effect=read_same_missing_event):
            self._run_callbacks_concurrently([
                (collector._post_api_request, parent) for parent in parents
            ])

        rows = self._rows()
        self.assertEqual(sum(row[3] for row in rows), 350)
        self.assertEqual(len(rows), 3)
        self.assertEqual(
            {row[0]: (row[3], row[4]) for row in rows},
            {
                "aux:shared-missing-aggregator": (0, "missing_usage"),
                "main:parent-gap-120": (120, "ok"),
                "main:parent-gap-230": (230, "ok"),
            },
        )

    def test_repeated_aggregator_and_parent_delivery_is_idempotent(self):
        auxiliary = self._auxiliary(
            "aggregator-repeat", "moa_aggregator", "agg-model", "openrouter",
            None, streaming=True,
        )
        main = {
            "api_request_id": "parent-repeat", "session_id": "s1",
            "task_id": "t1", "turn_id": "turn1", "platform": "desktop",
            "model": "moa-preset", "provider": "moa", "api_call_count": 1,
            "started_at": NOW - 4, "ended_at": NOW - 1,
            "usage": {"input_tokens": 900, "output_tokens": 150},
        }
        self._run_callbacks([
            (collector._post_auxiliary_call, auxiliary),
            (collector._post_auxiliary_call, auxiliary),
            (collector._post_api_request, main),
            (collector._post_api_request, main),
        ])

        self.assertEqual(self._rows(), [
            ("aux:aggregator-repeat", "agg-model", "openrouter", 0, "missing_usage", 1),
            ("main:parent-repeat", "moa-preset", "moa", 1050, "ok", 0),
        ])
        self.assertEqual(self.report(1)["totals"]["tokens"], 1050)

    def test_concurrent_repeated_parent_delivery_is_idempotent(self):
        usage = {"input_tokens": 100, "output_tokens": 20}
        auxiliary = self._auxiliary(
            "aggregator-concurrent-repeat", "moa_aggregator",
            "agg-model", "openrouter", usage,
        )
        parent = {
            "api_request_id": "parent-concurrent-repeat", "session_id": "s1",
            "task_id": "t1", "turn_id": "turn1", "platform": "desktop",
            "model": "moa-preset", "provider": "moa", "api_call_count": 1,
            "started_at": NOW - 4, "ended_at": NOW - 1, "usage": usage,
        }
        self._run_callbacks([(collector._post_auxiliary_call, auxiliary)])
        original_read = collector._read_turn_auxiliary_rows
        read_barrier = threading.Barrier(2)

        def read_same_success(record, aux_task, *, moa_summaries=False):
            rows = original_read(record, aux_task, moa_summaries=moa_summaries)
            if aux_task == "moa_aggregator" and rows:
                read_barrier.wait(timeout=5)
            return rows

        with patch.object(collector, "_read_turn_auxiliary_rows", side_effect=read_same_success):
            self._run_callbacks_concurrently([
                (collector._post_api_request, parent),
                (collector._post_api_request, parent),
            ])

        self.assertEqual(self._rows(), [
            ("aux:aggregator-concurrent-repeat", "agg-model", "openrouter", 120, "ok", 0),
        ])
        self.assertEqual(self.report(1)["totals"]["tokens"], 120)

    def test_hosts_without_auxiliary_hooks_keep_summary_fallback(self):
        main = {
            "api_request_id": "legacy-moa", "session_id": "s1",
            "task_id": "t1", "turn_id": "turn1", "platform": "desktop",
            "model": "agg-model", "provider": "openrouter",
            "started_at": NOW - 2, "ended_at": NOW - 1,
            "usage": {"input_tokens": 800, "output_tokens": 120},
            "moa_references": self._refs(),
        }
        self._run_callbacks([(collector._post_api_request, main)])
        rows = self._rows()
        self.assertEqual(len(rows), 3)
        self.assertEqual(sum(row[3] for row in rows), 2720)

    def test_summary_fallback_is_per_slot_when_a_physical_callback_is_missing(self):
        advisor_a, _advisor_b = self._refs()
        main = {
            "api_request_id": "partial-moa", "session_id": "s1",
            "task_id": "t1", "turn_id": "turn1", "platform": "desktop",
            "model": "agg-model", "provider": "openrouter", "api_call_count": 1,
            "started_at": NOW - 4, "ended_at": NOW - 1,
            "usage": {"input_tokens": 800, "output_tokens": 120},
            "moa_references": self._refs(),
        }
        physical = self._auxiliary(
            "advisor-a-physical", "moa_reference", advisor_a["model"],
            advisor_a["provider"], None, streaming=True,
        )
        self._run_callbacks([
            (collector._post_auxiliary_call, physical),
            (collector._post_api_request, main),
        ])

        rows = self._rows()
        self.assertEqual(len(rows), 4)
        self.assertEqual(sum(row[3] for row in rows), 2720)
        self.assertEqual({row[0] for row in rows}, {
            "aux:advisor-a-physical", "main:partial-moa",
            "main:partial-moa:moa:0", "main:partial-moa:moa:1",
        })
        physical_row = next(row for row in rows if row[0] == "aux:advisor-a-physical")
        self.assertEqual((physical_row[3], physical_row[4], physical_row[5]), (0, "missing_usage", 1))

    def test_overlapping_advisor_callback_with_different_usage_keeps_parent_summary(self):
        physical_usage = {"input_tokens": 100, "output_tokens": 20}
        summary_usage = {"input_tokens": 200, "output_tokens": 30}
        physical = self._auxiliary(
            "advisor-from-sibling", "moa_reference", "advisor-model",
            "advisor-provider", physical_usage,
        )
        main = {
            "api_request_id": "advisor-concurrent-parent", "session_id": "s1",
            "task_id": "t1", "turn_id": "turn1", "platform": "desktop",
            "model": "aggregator-model", "provider": "openrouter", "api_call_count": 1,
            "started_at": NOW - 4, "ended_at": NOW - 1,
            "usage": {"input_tokens": 10, "output_tokens": 2},
            "moa_references": [{
                "model": "advisor-model", "provider": "advisor-provider",
                "usage": summary_usage,
            }],
        }
        self._run_callbacks([
            (collector._post_auxiliary_call, physical),
            (collector._post_api_request, main),
        ])

        self.assertEqual(self._rows(), [
            ("aux:advisor-from-sibling", "advisor-model", "advisor-provider", 120, "ok", 0),
            ("main:advisor-concurrent-parent", "aggregator-model", "openrouter", 12, "ok", 0),
            ("main:advisor-concurrent-parent:moa:0", "advisor-model", "advisor-provider", 230, "ok", 0),
        ])

    def test_unique_fallback_route_callback_reconciles_configured_advisor_summary(self):
        usage = {"input_tokens": 100, "output_tokens": 20}
        physical = self._auxiliary(
            "advisor-fallback-route", "moa_reference", "served-model", "served-provider", usage,
        )
        main = {
            "api_request_id": "advisor-fallback-parent", "session_id": "s1",
            "task_id": "t1", "turn_id": "turn1", "platform": "desktop",
            "model": "aggregator-model", "provider": "openrouter",
            "started_at": NOW - 4, "ended_at": NOW - 1,
            "usage": {"input_tokens": 10, "output_tokens": 2},
            "moa_references": [{
                "model": "configured-model", "provider": "configured-provider", "usage": usage,
            }],
        }
        self._run_callbacks([
            (collector._post_auxiliary_call, physical),
            (collector._post_api_request, main),
        ])

        rows = self._rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(sum(row[3] for row in rows), 132)
        self.assertIn(("aux:advisor-fallback-route", "served-model", "served-provider", 120, "ok", 0), rows)
        self.assertFalse(any(":moa:" in row[0] for row in rows))

    def test_ambiguous_fallback_route_usage_keeps_each_advisor_summary(self):
        usage = {"input_tokens": 100, "output_tokens": 20}
        physical = self._auxiliary(
            "advisor-ambiguous-fallback", "moa_reference", "served-model", "served-provider", usage,
        )
        main = {
            "api_request_id": "advisor-ambiguous-parent", "session_id": "s1",
            "task_id": "t1", "turn_id": "turn1", "platform": "desktop",
            "model": "aggregator-model", "provider": "openrouter",
            "started_at": NOW - 4, "ended_at": NOW - 1,
            "usage": {"input_tokens": 10, "output_tokens": 2},
            "moa_references": [
                {"model": "configured-a", "provider": "route-a", "usage": usage},
                {"model": "configured-b", "provider": "route-b", "usage": usage},
            ],
        }
        self._run_callbacks([
            (collector._post_auxiliary_call, physical),
            (collector._post_api_request, main),
        ])

        rows = self._rows()
        self.assertEqual(len(rows), 4)
        self.assertEqual(sum(row[3] for row in rows), 372)
        self.assertIn("main:advisor-ambiguous-parent:moa:0", {row[0] for row in rows})
        self.assertIn("main:advisor-ambiguous-parent:moa:1", {row[0] for row in rows})

    def test_unique_fallback_usage_matches_alongside_unrelated_physical_usage(self):
        usage = {"input_tokens": 100, "output_tokens": 20}
        physical_fallback = self._auxiliary(
            "advisor-fallback-with-competitor", "moa_reference",
            "served-model", "served-provider", usage,
        )
        physical_other = self._auxiliary(
            "advisor-other-physical-call", "moa_reference",
            "other-model", "other-provider", {"input_tokens": 50, "output_tokens": 10},
        )
        main = {
            "api_request_id": "advisor-fallback-competitor-parent", "session_id": "s1",
            "task_id": "t1", "turn_id": "turn1", "platform": "desktop",
            "model": "aggregator-model", "provider": "openrouter",
            "started_at": NOW - 4, "ended_at": NOW - 1,
            "usage": {"input_tokens": 10, "output_tokens": 2},
            "moa_references": [{
                "model": "configured-model", "provider": "configured-provider", "usage": usage,
            }],
        }
        self._run_callbacks([
            (collector._post_auxiliary_call, physical_fallback),
            (collector._post_auxiliary_call, physical_other),
            (collector._post_api_request, main),
        ])

        rows = self._rows()
        self.assertEqual(len(rows), 3)
        self.assertEqual(sum(row[3] for row in rows), 192)
        self.assertNotIn("main:advisor-fallback-competitor-parent:moa:0", {row[0] for row in rows})

    def test_ambiguous_fallback_callbacks_keep_advisor_summary(self):
        usage = {"input_tokens": 100, "output_tokens": 20}
        parent = {
            "api_request_id": "advisor-ambiguous-physical-parent", "session_id": "s1",
            "task_id": "t1", "turn_id": "turn1", "platform": "desktop",
            "model": "aggregator-model", "provider": "openrouter",
            "started_at": NOW - 4, "ended_at": NOW - 1,
            "usage": {"input_tokens": 10, "output_tokens": 2},
            "moa_references": [{
                "model": "configured-model", "provider": "configured-provider", "usage": usage,
            }],
        }
        physical = [
            self._auxiliary(
                "advisor-ambiguous-physical-a", "moa_reference", "served-a", "route-a", usage,
            ),
            self._auxiliary(
                "advisor-ambiguous-physical-b", "moa_reference", "served-b", "route-b", usage,
            ),
        ]
        self._run_callbacks([
            *((collector._post_auxiliary_call, item) for item in physical),
            (collector._post_api_request, parent),
        ])

        rows = self._rows()
        self.assertEqual(len(rows), 4)
        self.assertEqual(sum(row[3] for row in rows), 372)
        self.assertIn("main:advisor-ambiguous-physical-parent:moa:0", {row[0] for row in rows})

    def test_exact_advisor_match_preserves_known_cache_provenance(self):
        usage = {
            "input_tokens": 100, "output_tokens": 20,
            "cache_read_reported": 1, "cache_write_reported": 0,
        }
        physical = self._auxiliary(
            "advisor-cache-provenance", "moa_reference", "advisor-model", "advisor-provider",
            {"input_tokens": 100, "output_tokens": 20},
        )
        parent = {
            "api_request_id": "advisor-cache-provenance-parent", "session_id": "s1",
            "task_id": "t1", "turn_id": "turn1", "platform": "desktop",
            "model": "aggregator-model", "provider": "openrouter",
            "started_at": NOW - 4, "ended_at": NOW - 1,
            "usage": {"input_tokens": 10, "output_tokens": 2},
            "moa_references": [{
                "model": "advisor-model", "provider": "advisor-provider", "usage": usage,
            }],
        }
        self._run_callbacks([
            (collector._post_auxiliary_call, physical),
            (collector._post_api_request, parent),
        ])

        self.assertFalse(any(":moa:" in row[0] for row in self._rows()))
        conn = sqlite3.connect(self.event_db)
        try:
            self.assertEqual(
                conn.execute(
                    "SELECT cache_read_reported, cache_write_reported FROM calls "
                    "WHERE event_id='aux:advisor-cache-provenance'"
                ).fetchone(),
                (1, 0),
            )
        finally:
            conn.close()

    def test_conflicting_advisor_cache_provenance_counts_once_and_becomes_unknown(self):
        summary_usage = {
            "input_tokens": 100, "output_tokens": 20,
            "cache_read_reported": 1, "cache_write_reported": 0,
        }
        physical = self._auxiliary(
            "advisor-cache-conflict", "moa_reference", "advisor-model", "advisor-provider",
            {
                "input_tokens": 100, "output_tokens": 20,
                "cache_read_reported": 0, "cache_write_reported": 0,
            },
        )
        parent = {
            "api_request_id": "advisor-cache-conflict-parent", "session_id": "s1",
            "task_id": "t1", "turn_id": "turn1", "platform": "desktop",
            "model": "aggregator-model", "provider": "openrouter",
            "started_at": NOW - 4, "ended_at": NOW - 1,
            "usage": {"input_tokens": 10, "output_tokens": 2},
            "moa_references": [{
                "model": "advisor-model", "provider": "advisor-provider", "usage": summary_usage,
            }],
        }
        self._run_callbacks([
            (collector._post_auxiliary_call, physical),
            (collector._post_api_request, parent),
        ])

        rows = self._rows()
        self.assertNotIn("main:advisor-cache-conflict-parent:moa:0", {row[0] for row in rows})
        self.assertEqual(sum(row[3] for row in rows), 132)
        conn = sqlite3.connect(self.event_db)
        try:
            evidence = conn.execute(
                "SELECT cache_read_reported, cache_write_reported FROM calls "
                "WHERE event_id='aux:advisor-cache-conflict'"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(evidence, (None, 0))

    def test_match_reconciliation_retries_transient_failure_in_same_delivery(self):
        usage = {"input_tokens": 100, "output_tokens": 20}
        physical = self._auxiliary(
            "advisor-finalize-retry", "moa_reference", "advisor-model", "advisor-provider", usage,
        )
        parent = {
            "api_request_id": "advisor-finalize-retry-parent", "session_id": "s1",
            "task_id": "t1", "turn_id": "turn1", "platform": "desktop",
            "model": "aggregator-model", "provider": "openrouter",
            "started_at": NOW - 4, "ended_at": NOW - 1,
            "usage": {"input_tokens": 10, "output_tokens": 2},
            "moa_references": [{
                "model": "advisor-model", "provider": "advisor-provider", "usage": usage,
            }],
        }
        original_read = collector._read_turn_auxiliary_rows
        first_read = True

        def miss_first_reference_read(record, aux_task, *, moa_summaries=False):
            nonlocal first_read
            if aux_task == "moa_reference" and first_read:
                first_read = False
                return None
            return original_read(record, aux_task, moa_summaries=moa_summaries)

        self._run_callbacks([(collector._post_auxiliary_call, physical)])
        with patch.object(collector, "_read_turn_auxiliary_rows", side_effect=miss_first_reference_read):
            self._run_callbacks([(collector._post_api_request, parent)])
        original_reconcile = store.reconcile_auxiliary_match
        calls = 0

        def transient_reconciliation_failure(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls <= 12:
                raise store.WriteContended("simulated transient contention")
            return original_reconcile(*args, **kwargs)

        with patch.object(
                store, "reconcile_auxiliary_match", side_effect=transient_reconciliation_failure):
            self._run_callbacks([(collector._post_api_request, parent)])

        rows = self._rows()
        self.assertNotIn("main:advisor-finalize-retry-parent:moa:0", {row[0] for row in rows})
        self.assertEqual(sum(row[3] for row in rows), 132)
        self.assertEqual(calls, 13)

    def test_match_record_is_removed_with_retained_physical_usage(self):
        usage = {"input_tokens": 100, "output_tokens": 20}
        physical = self._auxiliary(
            "advisor-retention-match", "moa_reference", "advisor-model", "advisor-provider", usage,
        )
        parent = self._parent(
            event_id="api:advisor-retention-match", started_at=NOW - 4, ended_at=NOW - 1,
        )
        self._run_callbacks([
            (collector._post_auxiliary_call, physical),
            (collector._record_moa_advisors, {
                "parent": parent,
                "kwargs": {"moa_references": [{
                    "model": "advisor-model", "provider": "advisor-provider", "usage": usage,
                }]},
                "hook": "post_api_request",
            }),
        ])

        conn = sqlite3.connect(self.event_db)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM auxiliary_call_matches").fetchone()[0], 1)
            self.assertEqual(
                conn.execute("SELECT history_complete FROM retention_reconciliation WHERE id=1").fetchone()[0],
                1,
            )
        finally:
            conn.close()

        with patch.object(store, "event_db_path", return_value=self.event_db):
            self.assertEqual(store.prune_existing(now=time.time() + 181 * 86400), 1)
        conn = sqlite3.connect(self.event_db)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM auxiliary_call_matches").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0], 0)
        finally:
            conn.close()

    def test_concurrent_advisor_summaries_do_not_merge_missing_physical_usage(self):
        auxiliary = self._auxiliary(
            "shared-missing-advisor", "moa_reference", "advisor-model",
            "advisor-provider", None, streaming=True,
        )
        parents = [
            (
                collector._record_moa_advisors,
                {
                    "parent": self._parent(
                        event_id=f"advisor-parent-{tokens}",
                        started_at=NOW - 4, ended_at=NOW - 1, ts=NOW - 1,
                    ),
                    "kwargs": {"moa_references": [{
                        "model": "advisor-model", "provider": "advisor-provider",
                        "usage": {"input_tokens": tokens - 20, "output_tokens": 20},
                    }]},
                    "hook": "post_api_request",
                },
            )
            for tokens in (120, 230)
        ]
        self._run_callbacks([(collector._post_auxiliary_call, auxiliary)])
        original_read = collector._read_turn_auxiliary_rows
        read_barrier = threading.Barrier(2)

        def read_same_missing_event(parent, aux_task, *, moa_summaries=False):
            rows = original_read(parent, aux_task, moa_summaries=moa_summaries)
            if (aux_task == "moa_reference" and not moa_summaries and rows is not None
                    and any(row.get("outcome") == "missing_usage" for row in rows)):
                read_barrier.wait(timeout=5)
            return rows

        with patch.object(collector, "_read_turn_auxiliary_rows", side_effect=read_same_missing_event):
            self._run_callbacks_concurrently(parents)

        rows = self._rows()
        self.assertEqual(sum(row[3] for row in rows), 350)
        self.assertEqual(len(rows), 3)
        self.assertEqual(
            {row[0]: (row[3], row[4]) for row in rows},
            {
                "aux:shared-missing-advisor": (0, "missing_usage"),
                "advisor-parent-120:moa:0": (120, "ok"),
                "advisor-parent-230:moa:0": (230, "ok"),
            },
        )

    def test_missing_auxiliary_delivery_does_not_suppress_summary_attribution(self):
        main = {
            "api_request_id": "moa-no-aux-delivery", "session_id": "s1",
            "task_id": "t1", "turn_id": "turn1", "platform": "desktop",
            "model": "moa-preset", "provider": "moa", "api_call_count": 1,
            "started_at": NOW - 4, "ended_at": NOW - 1,
            "usage": {"input_tokens": 800, "output_tokens": 120},
            "moa_references": self._refs(),
        }
        registered = {}
        context = SimpleNamespace(
            register_hook=lambda name, handler: registered.__setitem__(name, handler),
        )
        with patch.object(collector.store, "bootstrap"), \
             patch.object(collector.store, "prune_existing", return_value=0):
            collector.install(context)
        self.assertEqual(set(registered), set(collector._HOOKS))

        # The auxiliary hook is registered, but Hermes did not deliver its callback.
        self._run_callbacks([(registered["post_api_request"], main)])

        rows = self._rows()
        self.assertEqual(len(rows), 3)
        self.assertEqual(sum(row[3] for row in rows), 2720)
        self.assertIn(("main:moa-no-aux-delivery", "moa-preset", "moa", 920, "ok", 0), rows)
        self.assertEqual({row[0] for row in rows}, {
            "main:moa-no-aux-delivery",
            "main:moa-no-aux-delivery:moa:0",
            "main:moa-no-aux-delivery:moa:1",
        })

    def test_late_unique_fallback_callback_reconciles_saved_advisor_summary(self):
        usage = {"input_tokens": 100, "output_tokens": 20}
        parent = {
            "api_request_id": "late-advisor-parent", "session_id": "s1",
            "task_id": "t1", "turn_id": "turn1", "platform": "desktop",
            "model": "agg-model", "provider": "openrouter",
            "started_at": NOW - 4, "ended_at": NOW - 1,
            "usage": {"input_tokens": 10, "output_tokens": 2},
            "moa_references": [{
                "model": "configured-model", "provider": "configured-provider", "usage": usage,
            }],
        }
        summary = collector._advisor_records(
            collector._base_record("main", parent), parent,
        )[0]
        with patch.object(collector, "_read_turn_auxiliary_rows", return_value=[]):
            self._run_callbacks([(collector._post_api_request, parent)])
        self.assertIn(
            ("main:late-advisor-parent:moa:0", "configured-model", "configured-provider", 120, "ok", 0),
            self._rows(),
        )

        physical = self._auxiliary(
            "late-advisor-fallback", "moa_reference", "served-model", "served-provider", usage,
        )
        self._run_callbacks([(collector._post_auxiliary_call, physical)])

        self.assertEqual(self._rows(), [
            ("aux:late-advisor-fallback", "served-model", "served-provider", 120, "ok", 0),
            ("main:late-advisor-parent", "agg-model", "openrouter", 12, "ok", 0),
        ])
        self.put(summary)
        self.assertEqual(self.report(1)["totals"]["tokens"], 132)
        conn = sqlite3.connect(self.event_db)
        try:
            self.assertEqual(
                conn.execute(
                    "SELECT summary_event_id, physical_event_id, aux_task "
                    "FROM auxiliary_call_matches"
                ).fetchall(),
                [("main:late-advisor-parent:moa:0", "aux:late-advisor-fallback", "moa_reference")],
            )
        finally:
            conn.close()

    def test_pending_aggregator_summaries_correlate_by_full_scope_concurrently(self):
        scopes = [
            ("s1", "t1", "turn1", "aggregator-session"),
            ("s2", "t1", "turn1", "aggregator-session-only"),
            ("s1", "t2", "turn1", "aggregator-task-only"),
            ("s1", "t1", "turn2", "aggregator-turn-only"),
            ("s2", "t2", "turn2", "aggregator-no-callback"),
        ]
        parents = []
        physical = []
        expected_matches = []
        usage = {"input_tokens": 100, "output_tokens": 20}
        for index, (session, task, turn, request_id) in enumerate(scopes, start=1):
            parent = {
                "api_request_id": f"main-{request_id}", "session_id": session,
                "task_id": task, "turn_id": turn, "platform": "desktop",
                "model": "moa-preset", "provider": "moa", "api_call_count": 1,
                "started_at": NOW - 4, "ended_at": NOW - 1, "usage": usage,
            }
            parents.append((collector._post_api_request, parent))
            if request_id != "aggregator-no-callback":
                callback = self._auxiliary(
                    request_id, "moa_aggregator", f"served-model-{index}",
                    f"served-provider-{index}", usage, session_id=session,
                    task_id=task, turn_id=turn,
                )
                physical.extend([
                    (collector._post_auxiliary_call, callback),
                    (collector._post_auxiliary_call, callback),
                ])
                expected_matches.append(
                    (f"main:main-{request_id}", f"aux:{request_id}", "moa_aggregator")
                )

        self._run_callbacks(parents)
        with patch.object(store, "event_db_path", return_value=self.event_db):
            for (_, parent), (_, _, _, request_id) in zip(parents, scopes):
                scoped = collector._read_turn_auxiliary_rows(
                    parent, "moa_aggregator", aggregator_summaries=True,
                )
                self.assertIsNotNone(scoped)
                self.assertEqual(
                    [row["event_id"] for row in scoped],
                    [f"main:main-{request_id}"],
                )
        self._run_callbacks_concurrently(physical)

        rows = self._rows()
        self.assertEqual(len(rows), len(scopes), rows)
        self.assertEqual(sum(row[3] for row in rows), 600)
        self.assertEqual(
            {row[0] for row in rows},
            {f"aux:{scopes[index][3]}" for index in range(len(scopes) - 1)}
            | {"main:main-aggregator-no-callback"},
            rows,
        )
        with patch.object(store, "event_db_path", return_value=self.event_db):
            for (_, parent), (_, _, _, request_id) in zip(parents, scopes):
                scoped = collector._read_turn_auxiliary_rows(parent, "moa_aggregator")
                self.assertIsNotNone(scoped)
                expected = [] if request_id == "aggregator-no-callback" else [f"aux:{request_id}"]
                self.assertEqual([row["event_id"] for row in scoped], expected)
        conn = sqlite3.connect(self.event_db)
        try:
            self.assertEqual(
                conn.execute(
                    "SELECT summary_event_id, physical_event_id, aux_task "
                    "FROM auxiliary_call_matches ORDER BY summary_event_id"
                ).fetchall(),
                sorted(expected_matches),
            )
        finally:
            conn.close()

    def test_missing_usage_parent_transfers_late_charge_in_both_orders(self):
        for n in range(2):
            parent = dict(api_request_id=f"parent-{n}", session_id="s1", task_id="t1",
                          turn_id=f"turn-{n}", model="moa-preset", provider="moa",
                          started_at=NOW-4, ended_at=NOW-1, debit_usd=.12)
            physical = self._auxiliary(f"physical-{n}", "moa_aggregator", "served", "provider",
                                       {"input_tokens": 100, "output_tokens": 20})
            physical["turn_id"] = parent["turn_id"]
            callbacks = [(collector._post_api_request, parent), (collector._post_auxiliary_call, physical)]
            self._run_callbacks(callbacks if n else callbacks[::-1])
            with closing(sqlite3.connect(self.event_db)) as conn:
                def charges():
                    return conn.execute("SELECT total_tokens, debit_usd FROM calls WHERE turn_id=?",
                                        (parent["turn_id"],)).fetchall()
                self.assertEqual(charges(), [(120, .12)])
                self._run_callbacks([(collector._post_api_request, dict(parent, debit_usd=.14))])
                self.assertEqual(charges(), [(120, .14)])

    def test_late_aggregator_usage_resolves_parent_missing_usage_once(self):
        parent = {
            "api_request_id": "late-aggregator-parent", "session_id": "s1",
            "task_id": "t1", "turn_id": "turn1", "platform": "desktop",
            "model": "moa-preset", "provider": "moa", "api_call_count": 1,
            "started_at": NOW - 4, "ended_at": NOW - 1,
        }
        self._run_callbacks([(collector._post_api_request, parent)])
        self.assertEqual(self._rows(), [
            ("main:late-aggregator-parent", "moa-preset", "moa", 0, "missing_usage", 0),
        ])

        physical = self._auxiliary(
            "late-aggregator-usage", "moa_aggregator", "served-model", "served-provider",
            {"input_tokens": 100, "output_tokens": 20},
        )
        self._run_callbacks([(collector._post_auxiliary_call, physical)])

        self.assertEqual(self._rows(), [
            ("aux:late-aggregator-usage", "served-model", "served-provider", 120, "ok", 0),
        ])
        report = self.report(1)
        self.assertEqual(report["totals"]["tokens"], 120)
        self.assertEqual(report["events"]["missing_usage"], 0)
        self.put({**collector._base_record("main", parent), "outcome": "missing_usage"})
        self.assertEqual(self._rows(), [
            ("aux:late-aggregator-usage", "served-model", "served-provider", 120, "ok", 0),
        ])

    def _run_callback_before_parent_persist_race(self, task, lookup_failure):
        suffix = f"{task}-{lookup_failure or 'none'}"
        request_id = f"race-parent-{suffix}"
        physical_id = f"aux:race-physical-{suffix}"
        summary_id = f"main:{request_id}:moa:0" if task == "moa_reference" else f"main:{request_id}"
        usage = {"input_tokens": 100, "output_tokens": 20}
        scope = {"session_id": f"session-{suffix}", "task_id": f"task-{suffix}", "turn_id": f"turn-{suffix}"}
        physical = self._auxiliary(
            f"race-physical-{suffix}", task, "served-model", "served-provider", usage,
            **scope,
        )
        parent = {
            "api_request_id": request_id, **scope, "platform": "desktop",
            "model": "moa-preset" if task == "moa_aggregator" else "parent-model",
            "provider": "moa" if task == "moa_aggregator" else "openrouter",
            "api_call_count": 1, "started_at": NOW - 4, "ended_at": NOW - 1,
        }
        if task == "moa_aggregator":
            parent["usage"] = usage
        else:
            parent["usage"] = {"input_tokens": 10, "output_tokens": 2}
            parent["moa_references"] = [{
                "label": "advisor", "model": "served-model", "provider": "served-provider",
                "usage": usage,
            }]

        parent_read_complete = threading.Event()
        callback_search_complete = threading.Event()
        barrier_failures = []
        parent_read_count = 0
        callback_search_count = 0
        original_read = collector._read_turn_auxiliary_rows

        def ordered_read(record, aux_task, *, moa_summaries=False, aggregator_summaries=False):
            nonlocal parent_read_count, callback_search_count
            rows = original_read(
                record, aux_task,
                moa_summaries=moa_summaries,
                aggregator_summaries=aggregator_summaries,
            )
            event_id = str(record.get("event_id") or "")
            if event_id == f"main:{request_id}" and aux_task == task:
                parent_read_count += 1
                if parent_read_count == 1:
                    parent_read_complete.set()
                    if not callback_search_complete.wait(timeout=5):
                        barrier_failures.append("physical callback did not finish its summary search")
                    if lookup_failure == "parent_initial":
                        return None
                elif lookup_failure == "parent_recheck" and parent_read_count == 2:
                    return None
                return rows

            if (event_id == physical_id and aux_task == task
                    and (moa_summaries or aggregator_summaries)):
                callback_search_count += 1
                if callback_search_count == 1:
                    callback_search_complete.set()
                    if lookup_failure == "callback_summary":
                        return None
                elif lookup_failure == "saved_summary" and callback_search_count == 2:
                    if not any(row.get("event_id") == summary_id for row in rows):
                        barrier_failures.append("post-persist lookup ran before its summary was saved")
                    return None
            return rows

        record_lock = threading.Lock()
        original_record = store.record

        def serialized_record(record, *args, **kwargs):
            with record_lock:
                return original_record(record, *args, **kwargs)

        with patch.object(store, "event_db_path", return_value=self.event_db), \
             patch.object(store, "default_db_path", return_value=self.state_db), \
             patch.object(store, "record", side_effect=serialized_record), \
             patch.object(collector, "_read_turn_auxiliary_rows", side_effect=ordered_read):
            with ThreadPoolExecutor(max_workers=2) as pool:
                parent_future = pool.submit(collector._post_api_request, **parent)
                self.assertTrue(parent_read_complete.wait(timeout=5))
                callback_future = pool.submit(collector._post_auxiliary_call, **physical)
                callback_future.result(timeout=5)
                parent_future.result(timeout=5)

        self.assertEqual(barrier_failures, [])
        self.assertGreaterEqual(callback_search_count, 1)
        if lookup_failure == "saved_summary":
            self.assertGreaterEqual(callback_search_count, 3)
        rows = {
            row[0]: row for row in self._rows()
            if suffix in row[0]
        }
        expected_ids = {physical_id}
        expected_total = 120
        if task == "moa_reference":
            expected_ids.add(f"main:{request_id}")
            expected_total += 12
        self.assertEqual(set(rows), expected_ids, rows)
        self.assertEqual(sum(row[3] for row in rows.values()), expected_total, rows)

        conn = sqlite3.connect(self.event_db)
        try:
            matches = conn.execute(
                "SELECT summary_event_id, physical_event_id, aux_task "
                "FROM auxiliary_call_matches WHERE summary_event_id=?",
                (summary_id,),
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(matches, [(summary_id, physical_id, task)])

    def test_callback_before_parent_persist_race_is_reconciled_without_replay(self):
        for task in ("moa_reference", "moa_aggregator"):
            with self.subTest(task=task):
                self._run_callback_before_parent_persist_race(task, None)

    def test_callback_before_parent_persist_race_recovers_transient_lookups(self):
        for task in ("moa_reference", "moa_aggregator"):
            for lookup_failure in (
                "parent_initial", "callback_summary", "parent_recheck", "saved_summary",
            ):
                with self.subTest(task=task, lookup_failure=lookup_failure):
                    self._run_callback_before_parent_persist_race(task, lookup_failure)

    def test_changed_parent_usage_reopens_a_provisional_physical_match(self):
        usage = {"input_tokens": 100, "output_tokens": 20}
        parent = {
            "api_request_id": "changed-parent-usage", "session_id": "s1",
            "task_id": "t1", "turn_id": "turn1", "platform": "desktop",
            "model": "agg-model", "provider": "openrouter",
            "started_at": NOW - 4, "ended_at": NOW - 1,
            "moa_references": [{
                "model": "configured-model", "provider": "configured-provider", "usage": usage,
            }],
        }
        summary = collector._advisor_records(collector._base_record("main", parent), parent)[0]
        physical = self._auxiliary(
            "changed-usage-physical", "moa_reference", "served-model", "served-provider", usage,
        )
        self._run_callbacks([(collector._post_auxiliary_call, physical)])
        self.assertTrue(store.reconcile_auxiliary_match(
            "aux:changed-usage-physical", summary, "moa_reference", path=self.event_db,
        ))

        changed = {
            **summary,
            "input_tokens": 110,
            "prompt_tokens": 110,
            "total_tokens": 130,
        }
        self.put(changed)

        self.assertEqual(self._rows(), [
            ("aux:changed-usage-physical", "served-model", "served-provider", 120, "ok", 0),
            ("main:changed-parent-usage:moa:0", "configured-model", "configured-provider", 130, "ok", 0),
        ])
        conn = sqlite3.connect(self.event_db)
        try:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM auxiliary_call_matches"
            ).fetchone()[0], 0)
        finally:
            conn.close()

    def test_missing_turn_scope_keeps_parent_summary_attribution(self):
        main = {
            "api_request_id": "moa-no-turn-scope", "platform": "desktop",
            "model": "agg-model", "provider": "openrouter",
            "started_at": NOW - 4, "ended_at": NOW - 1,
            "usage": {"input_tokens": 800, "output_tokens": 120},
            "moa_references": self._refs(),
        }
        self._run_callbacks([(collector._post_api_request, main)])

        rows = self._rows()
        self.assertEqual(len(rows), 3)
        self.assertEqual(sum(row[3] for row in rows), 2720)

    def test_auxiliary_correlation_does_not_cross_turns(self):
        usage = {"input_tokens": 100, "output_tokens": 20}
        physical = self._auxiliary(
            "advisor-prior-turn", "moa_reference", "advisor-model", "advisor-provider",
            usage, turn_id="turn1",
        )
        parent = {
            "api_request_id": "advisor-next-turn", "session_id": "s1",
            "task_id": "t1", "turn_id": "turn2", "platform": "desktop",
            "model": "aggregator-model", "provider": "openrouter",
            "started_at": NOW - 4, "ended_at": NOW - 1,
            "usage": {"input_tokens": 10, "output_tokens": 2},
            "moa_references": [{
                "model": "advisor-model", "provider": "advisor-provider", "usage": usage,
            }],
        }
        self._run_callbacks([(collector._post_auxiliary_call, physical)])
        with patch.object(store, "event_db_path", return_value=self.event_db):
            self.assertEqual(collector._read_turn_auxiliary_rows(parent, "moa_reference"), [])
        self._run_callbacks([(collector._post_api_request, parent)])

        rows = self._rows()
        self.assertIn(
            ("main:advisor-next-turn:moa:0", "advisor-model", "advisor-provider", 120, "ok", 0),
            rows,
        )

    def test_pre_parent_physical_event_claims_at_most_one_advisor_summary(self):
        usage = {"input_tokens": 100, "output_tokens": 20}
        physical = self._auxiliary(
            "advisor-pre-parent", "moa_reference", "advisor-model", "advisor-provider",
            usage, started_at=NOW - 12, ended_at=NOW - 10,
        )
        parent = {
            "api_request_id": "advisor-pre-parent-call", "session_id": "s1",
            "task_id": "t1", "turn_id": "turn1", "platform": "desktop",
            "model": "aggregator-model", "provider": "openrouter",
            "started_at": NOW - 4, "ended_at": NOW - 1,
            "usage": {"input_tokens": 10, "output_tokens": 2},
            "moa_references": [
                {"model": "advisor-model", "provider": "advisor-provider", "usage": usage},
                {"model": "advisor-model", "provider": "advisor-provider", "usage": usage},
            ],
        }
        self._run_callbacks([
            (collector._post_auxiliary_call, physical),
            (collector._post_api_request, parent),
        ])

        rows = self._rows()
        self.assertEqual(len(rows), 3)
        self.assertEqual(sum(row[3] for row in rows), 252)
        self.assertEqual(sum(":moa:" in row[0] for row in rows), 1)
        self.assertIn(
            ("aux:advisor-pre-parent", "advisor-model", "advisor-provider", 120, "ok", 0),
            rows,
        )

    def test_failed_aggregator_attempt_does_not_consume_parent_usage(self):
        failed = self._auxiliary(
            "aggregator-failed", "moa_aggregator", "agg-model", "openrouter", None,
            error={"type": "RateLimitError"}, error_type="RateLimitError",
        )
        main = {
            "api_request_id": "moa-fallback-success", "session_id": "s1",
            "task_id": "t1", "turn_id": "turn1", "platform": "desktop",
            "model": "moa-preset", "provider": "moa", "api_call_count": 1,
            "started_at": NOW - 4, "ended_at": NOW - 1,
            "usage": {"input_tokens": 300, "output_tokens": 50},
        }
        self._run_callbacks([
            (collector._post_auxiliary_call, failed),
            (collector._post_api_request, main),
        ])

        rows = self._rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(sum(row[3] for row in rows), 350)
        self.assertIn(("main:moa-fallback-success", "moa-preset", "moa", 350, "ok", 0), rows)
        self.assertIn(("aux:aggregator-failed", "agg-model", "openrouter", 0, "error", 0), rows)

    def test_retry_success_reconciles_parent_error_when_aggregator_matches(self):
        usage = {"input_tokens": 100, "output_tokens": 20}
        error = {
            "api_request_id": "moa-parent-retry", "session_id": "s1",
            "task_id": "t1", "turn_id": "turn1", "platform": "desktop",
            "model": "moa-preset", "provider": "moa", "api_call_count": 1,
            "started_at": NOW - 4, "ended_at": NOW - 1,
        }
        physical = self._auxiliary(
            "moa-parent-retry-physical", "moa_aggregator", "agg-model", "openrouter", usage,
        )
        success = {**error, "usage": usage}
        self._run_callbacks([
            (collector._api_request_error, error),
            (collector._post_auxiliary_call, physical),
            (collector._post_api_request, success),
        ])

        self.assertEqual(self._rows(), [
            ("aux:moa-parent-retry-physical", "agg-model", "openrouter", 120, "ok", 0),
        ])

    def test_parent_replay_after_transient_lookup_keeps_usage_once(self):
        auxiliary = self._auxiliary(
            "aggregator-transient-read", "moa_aggregator", "agg-model", "openrouter",
            None, streaming=True,
        )
        main = {
            "api_request_id": "parent-transient-read", "session_id": "s1",
            "task_id": "t1", "turn_id": "turn1", "platform": "desktop",
            "model": "moa-preset", "provider": "moa", "api_call_count": 1,
            "started_at": NOW - 4, "ended_at": NOW - 1,
            "usage": {"input_tokens": 100, "output_tokens": 20},
        }
        self._run_callbacks([(collector._post_auxiliary_call, auxiliary)])
        original_read = collector._read_turn_auxiliary_rows
        lookup_unavailable = True

        def fail_first_aggregator_read(parent, aux_task, *, moa_summaries=False):
            nonlocal lookup_unavailable
            if aux_task == "moa_aggregator" and lookup_unavailable:
                lookup_unavailable = False
                return None
            return original_read(parent, aux_task, moa_summaries=moa_summaries)

        with patch.object(collector, "_read_turn_auxiliary_rows", side_effect=fail_first_aggregator_read):
            self._run_callbacks([(collector._post_api_request, main)])
        self._run_callbacks([(collector._post_api_request, main)])

        self.assertEqual(self._rows(), [
            ("aux:aggregator-transient-read", "agg-model", "openrouter", 0, "missing_usage", 1),
            ("main:parent-transient-read", "moa-preset", "moa", 120, "ok", 0),
        ])
        self.assertEqual(self.report(1)["totals"]["tokens"], 120)

    def test_interleaved_auxiliary_callbacks_correlate_by_session_task_and_turn(self):
        scopes = [
            ("s1", "t1", "turn1", "aggregator-session"),
            ("s2", "t1", "turn1", "aggregator-task"),
            ("s1", "t2", "turn1", "aggregator-turn"),
            ("s1", "t1", "turn2", "aggregator-turn-only"),
        ]
        auxiliary = []
        parents = []
        expected = {}
        for index, (session, task, turn, request_id) in enumerate(scopes, start=1):
            usage = {"input_tokens": index * 100, "output_tokens": index * 10}
            auxiliary.append((collector._post_auxiliary_call, self._auxiliary(
                request_id, "moa_aggregator", f"aggregator-model-{index}",
                f"aggregator-provider-{index}", usage, session_id=session,
                task_id=task, turn_id=turn,
            )))
            parents.append((collector._post_api_request, {
                "api_request_id": f"main-{index}", "session_id": session,
                "task_id": task, "turn_id": turn, "platform": "desktop",
                "model": "moa-preset", "provider": "moa", "api_call_count": 1,
                "started_at": NOW - 4, "ended_at": NOW - 1,
                "usage": usage,
            }))
            expected[f"aux:{request_id}"] = index * 110

        self._run_callbacks_concurrently(auxiliary)
        with patch.object(store, "event_db_path", return_value=self.event_db):
            for (_, parent), (_, _, _, request_id) in zip(parents, scopes):
                scoped = collector._read_turn_auxiliary_rows(parent, "moa_aggregator")
                self.assertIsNotNone(scoped)
                self.assertEqual(
                    [row["event_id"] for row in scoped],
                    [f"aux:{request_id}"],
                )
        self._run_callbacks_concurrently(list(reversed(parents)))

        rows = self._rows()
        self.assertEqual(len(rows), 4, rows)
        self.assertEqual({row[0]: row[3] for row in rows}, expected)
        self.assertEqual({(row[1], row[2]) for row in rows}, {
            (f"aggregator-model-{index}", f"aggregator-provider-{index}")
            for index in range(1, 5)
        })
        conn = sqlite3.connect(self.event_db)
        try:
            self.assertEqual(
                conn.execute(
                    "SELECT summary_event_id, physical_event_id "
                    "FROM auxiliary_call_matches ORDER BY summary_event_id"
                ).fetchall(),
                [
                    (f"main:main-{index}", f"aux:aggregator-{name}")
                    for index, name in (
                        (1, "session"), (2, "task"), (3, "turn"), (4, "turn-only")
                    )
                ],
            )
        finally:
            conn.close()

    def test_repeated_parent_delivery_keeps_summary_rows_idempotent(self):
        main = {
            "api_request_id": "moa-repeat", "session_id": "s1",
            "task_id": "t1", "turn_id": "turn1", "platform": "desktop",
            "model": "agg-model", "provider": "openrouter", "api_call_count": 1,
            "started_at": NOW - 4, "ended_at": NOW - 1,
            "usage": {"input_tokens": 800, "output_tokens": 120},
            "moa_references": self._refs(),
        }
        self._run_callbacks([
            (collector._post_api_request, main),
            (collector._post_api_request, main),
        ])

        rows = self._rows()
        self.assertEqual(len(rows), 3)
        self.assertEqual(sum(row[3] for row in rows), 2720)

    def test_advisor_slots_become_priced_rows(self):
        rows = collector._advisor_records(self._parent(), {"moa_references": self._refs()})
        self.assertEqual(len(rows), 2)
        first, second = rows
        self.assertEqual(first["event_id"], "api:req-1:moa:0")
        self.assertEqual(second["event_id"], "api:req-1:moa:1")
        self.assertEqual((first["provider"], first["model"]),
                         ("commandcode", "deepseek/deepseek-v4.1-flash"))
        self.assertEqual(first["input_tokens"], 1000)
        self.assertEqual(first["output_tokens"], 200)
        self.assertEqual(first["total_tokens"], 1200)
        self.assertEqual(first["outcome"], "ok")
        self.assertEqual(first["call_class"], "main")
        self.assertEqual(first["session_id"], "s1")
        self.assertEqual(first["turn_id"], "turn1")
        self.assertNotIn("SECRET ADVISOR TEXT", str(rows))

    def test_empty_route_or_zero_tokens_are_skipped(self):
        refs = [
            {"label": "no-route", "model": "", "provider": "",
             "usage": {"input_tokens": 10, "output_tokens": 0,
                       "cache_read_tokens": 0, "cache_write_tokens": 0,
                       "reasoning_tokens": 0}},
            {"label": "no-spend", "model": "m", "provider": "p",
             "usage": {"input_tokens": 0, "output_tokens": 0,
                       "cache_read_tokens": 0, "cache_write_tokens": 0,
                       "reasoning_tokens": 0}},
            "not-a-dict",
        ]
        rows = collector._advisor_records(self._parent(), {"moa_references": refs})
        self.assertEqual(rows, [])

    def test_missing_references_means_no_rows(self):
        self.assertEqual(collector._advisor_records(self._parent(), {}), [])
        self.assertEqual(collector._advisor_records(self._parent(), {"moa_references": None}), [])

    def test_advisor_rows_persist_with_slot_routes(self):
        parent = self._parent()
        rows = collector._advisor_records(parent, {"moa_references": self._refs()})
        for row in rows:
            self.put(row)
        conn = sqlite3.connect(self.event_db)
        try:
            found = conn.execute(
                "SELECT event_id, model, provider, total_tokens FROM calls ORDER BY event_id"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual([(r[0], r[1], r[2], r[3]) for r in found], [
            ("api:req-1:moa:0", "deepseek/deepseek-v4.1-flash", "commandcode", 1200),
            ("api:req-1:moa:1", "gpt-6.1-sol", "openai-codex", 600),
        ])

    def test_advisor_spend_prices_at_advisor_rates_in_reports(self):
        from wolfmark_ledger.aggregate import build_event_period
        from wolfmark_ledger.pricing import Catalogue, Rate
        book = Catalogue({"agg": {"big": Rate(10.0, 20.0, 1.0)},
                          "adv": {"small": Rate(1.0, 2.0, 0.1)}}, "f", "t", "", "1")
        at = NOW - 3600
        self.put(_record("turn-1", at, provider="agg", model="big", input_tokens=1_000_000))
        self.put(_record("turn-1:moa:0", at, provider="adv", model="small",
                         input_tokens=1_000_000))
        result = build_event_period(self.event_db, days=2, catalogue=book, now=NOW)
        models = {(r["provider"], r["model"]): r for r in result["by_model"]}
        agg, adv = models[("agg", "big")], models[("adv", "small")]
        # Advisor tokens stay on the advisor route: nothing is folded into
        # the aggregator, and each side prices at its own card.
        self.assertEqual(agg["tokens"], 1_000_000)
        self.assertEqual(adv["tokens"], 1_000_000)
        self.assertAlmostEqual(agg["list_usd"], 10.0)
        self.assertAlmostEqual(adv["list_usd"], 1.0)


class ResponseModelTests(unittest.TestCase):
    """F130: the served model is recorded as provenance; pricing is unchanged."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.db = str(self.dir / "usage.db")
        self.addCleanup(self._reset_writer)

    def _reset_writer(self):
        try:
            if store._WRITER is not None:
                store._WRITER.close()
        except Exception:
            pass
        store._WRITER = None
        store._WRITER_PATH = None

    def test_base_record_carries_response_model(self):
        record = collector._base_record("main", {"model": "requested", "response_model": "served-1"})
        self.assertEqual(record["model"], "requested")
        self.assertEqual(record["response_model"], "served-1")
        record = collector._base_record("main", {"model": "requested"})
        self.assertIsNone(record["response_model"])

    def test_response_model_round_trips_and_updates_on_retry(self):
        record = _record("e1", NOW, input_tokens=100)
        record["response_model"] = "served-1"
        store.record(record, path=self.db)
        conn = sqlite3.connect(self.db)
        try:
            value = conn.execute(
                "SELECT response_model FROM calls WHERE event_id='e1'").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(value, "served-1")
        # The retry UPDATE path: an error stub first, then the successful
        # attempt with the same id and a different served model.
        failed = _record("e2", NOW, input_tokens=0)
        failed["outcome"] = "error"
        failed["response_model"] = None
        store.record(failed, path=self.db)
        retry = _record("e2", NOW, input_tokens=100)
        retry["response_model"] = "served-2"
        store.record(retry, path=self.db)
        conn = sqlite3.connect(self.db)
        try:
            row = conn.execute(
                "SELECT outcome, total_tokens, response_model FROM calls"
                " WHERE event_id='e2'").fetchone()
        finally:
            conn.close()
        self.assertEqual((row[0], row[1], row[2]), ("ok", 100, "served-2"))

    def test_pre_column_stores_migrate_additively(self):
        # A store written before the column existed: full old schema, one row.
        store.bootstrap(path=self.db)
        conn = sqlite3.connect(self.db)
        conn.execute("ALTER TABLE calls DROP COLUMN response_model")
        # Fresh timestamp: WP36 retention prunes rows past 180 days on the
        # next write, and this test is about migration, not retention.
        fresh = time.time() - 100
        conn.execute("INSERT INTO calls (event_id, ts, outcome, recorded_at)"
                     " VALUES ('old', ?, 'ok', ?)", (fresh, fresh))
        conn.commit()
        cols_before = {row[1] for row in conn.execute("PRAGMA table_info(calls)")}
        conn.close()
        self.assertNotIn("response_model", cols_before)
        self._reset_writer()
        store.record(_record("new", NOW, input_tokens=10), path=self.db)
        conn = sqlite3.connect(self.db)
        try:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(calls)")}
            old = conn.execute(
                "SELECT response_model FROM calls WHERE event_id='old'").fetchone()[0]
        finally:
            conn.close()
        self.assertIn("response_model", cols)
        self.assertIsNone(old, "pre-migration rows read NULL, never a guessed model")


if __name__ == "__main__":
    unittest.main()

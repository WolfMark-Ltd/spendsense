"""Timestamped collector, period accounting and reconciliation tests."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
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

    def test_streaming_aggregator_usage_updates_its_physical_event(self):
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
            ("aux:aggregator-stream", "agg-model", "openrouter", 1050, "ok", 1),
        ])
        conn = sqlite3.connect(self.event_db)
        try:
            physical_timing = conn.execute(
                "SELECT ts, started_at, ended_at FROM calls"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(physical_timing, (NOW - 2, NOW - 3, NOW - 2))
        report = self.report(1)
        self.assertEqual(report["events"]["calls"], 1)
        self.assertEqual(report["events"]["missing_usage"], 0)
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
        self.assertEqual(len(rows), 2)
        self.assertEqual({row[3] for row in rows}, {120, 230})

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
            ("aux:aggregator-repeat", "agg-model", "openrouter", 1050, "ok", 1),
        ])
        self.assertEqual(self.report(1)["totals"]["tokens"], 1050)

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
        advisor_a, advisor_b = self._refs()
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
        self.assertEqual(len(rows), 3)
        self.assertEqual(sum(row[3] for row in rows), 2720)
        self.assertEqual({row[0] for row in rows}, {
            "aux:advisor-a-physical", "main:partial-moa", "main:partial-moa:moa:1",
        })
        physical_row = next(row for row in rows if row[0] == "aux:advisor-a-physical")
        self.assertEqual((physical_row[3], physical_row[4], physical_row[5]), (1200, "ok", 1))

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

    def test_concurrent_advisor_summaries_do_not_overwrite_a_claimed_gap(self):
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
        self.assertEqual(len(rows), 2)
        self.assertEqual({row[3] for row in rows}, {120, 230})

    def test_missing_auxiliary_delivery_does_not_suppress_summary_attribution(self):
        main = {
            "api_request_id": "moa-no-aux-delivery", "session_id": "s1",
            "task_id": "t1", "turn_id": "turn1", "platform": "desktop",
            "model": "moa-preset", "provider": "moa", "api_call_count": 1,
            "started_at": NOW - 4, "ended_at": NOW - 1,
            "usage": {"input_tokens": 800, "output_tokens": 120},
            "moa_references": self._refs(),
        }
        self._run_callbacks([(collector._post_api_request, main)])

        rows = self._rows()
        self.assertEqual(len(rows), 3)
        self.assertEqual(sum(row[3] for row in rows), 2720)
        self.assertIn(("main:moa-no-aux-delivery", "moa-preset", "moa", 920, "ok", 0), rows)
        self.assertEqual({row[0] for row in rows}, {
            "main:moa-no-aux-delivery",
            "main:moa-no-aux-delivery:moa:0",
            "main:moa-no-aux-delivery:moa:1",
        })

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

    def test_interleaved_auxiliary_callbacks_correlate_by_session_task_and_turn(self):
        scopes = [
            ("s1", "t1", "turn1", "aggregator-session"),
            ("s2", "t1", "turn1", "aggregator-task"),
            ("s1", "t2", "turn1", "aggregator-turn"),
        ]
        auxiliary = []
        parents = []
        expected = {}
        for index, (session, task, turn, request_id) in enumerate(scopes, start=1):
            usage = {"input_tokens": index * 100, "output_tokens": index * 10}
            auxiliary.append((collector._post_auxiliary_call, self._auxiliary(
                request_id, "moa_aggregator", f"aggregator-model-{index}",
                f"aggregator-provider-{index}", None, session_id=session,
                task_id=task, turn_id=turn, streaming=True,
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
        self._run_callbacks_concurrently(list(reversed(parents)))

        rows = self._rows()
        self.assertEqual(len(rows), 3)
        self.assertEqual({row[0]: row[3] for row in rows}, expected)
        self.assertEqual({(row[1], row[2]) for row in rows}, {
            (f"aggregator-model-{index}", f"aggregator-provider-{index}")
            for index in range(1, 4)
        })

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

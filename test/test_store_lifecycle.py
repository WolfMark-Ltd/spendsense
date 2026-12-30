"""Usage-store lifecycle: erasure, time-based retention and file permissions.

WP36/F122/F123. The captured ledger can be erased in-product with an exact
confirmation; retention is enforced by time (not only by insert count); and
the store files stay owner-only on POSIX.
"""
from __future__ import annotations

import os
import sqlite3
import stat
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from wolfmark_ledger import store


def _record(event_id: str, ts: float, tokens: int = 100) -> dict:
    return {
        "event_id": event_id, "ts": ts, "started_at": ts - 1, "ended_at": ts,
        "session_id": "s1", "task_id": "t1", "turn_id": "turn1",
        "platform": "desktop", "model": "m", "provider": "p",
        "api_mode": "chat_completions", "aux_task": "", "streaming": 0,
        "outcome": "ok", "api_call_count": 1, "input_tokens": tokens,
        "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0,
        "reasoning_tokens": 0, "prompt_tokens": tokens, "total_tokens": tokens,
        "error_type": "", "status_code": None, "recorded_at": time.time(),
    }


class StoreLifecycleCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "usage.db"
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self._reset_writer)

    def _reset_writer(self) -> None:
        try:
            if store._WRITER is not None:
                store._WRITER.close()
        except Exception:
            pass
        store._WRITER = None
        store._WRITER_PATH = None
        store._INSERTS_SINCE_PRUNE = 0

    def _calls(self) -> int:
        conn = sqlite3.connect(self.db)
        try:
            return int(conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0])
        finally:
            conn.close()


class EraseTests(StoreLifecycleCase):
    def test_erase_removes_db_sidecars_and_baseline(self) -> None:
        now = time.time()
        store.record(_record("e1", now), path=self.db)
        store.record(_record("e2", now), path=self.db)
        self.assertTrue(self.db.exists())
        result = store.erase_ledger(path=self.db)
        self.assertEqual(result["calls_deleted"], 2)
        self.assertIn("usage.db", result["removed"])
        self.assertFalse(self.db.exists())
        leftovers = [p.name for p in self.dir.iterdir()
                      if p.name.startswith("usage.db")]
        # Only the generation marker survives, by design: it tells other
        # processes holding the old file open to reopen on their next write.
        self.assertEqual(leftovers, ["usage.db.generation"],
                         "no WAL/SHM/journal residue may survive")

    def test_erase_is_idempotent_on_a_missing_store(self) -> None:
        result = store.erase_ledger(path=self.db)
        self.assertEqual(result, {"calls_deleted": 0, "removed": []})

    def test_store_works_again_after_erasure(self) -> None:
        now = time.time()
        state = self.dir / "state.db"
        conn = sqlite3.connect(state)
        conn.execute("CREATE TABLE session_model_usage (input_tokens INTEGER, output_tokens INTEGER,"
                     " cache_read_tokens INTEGER, cache_write_tokens INTEGER, task TEXT)")
        conn.execute("INSERT INTO session_model_usage VALUES (10, 5, 0, 0, '')")
        conn.commit()
        conn.close()
        store.record(_record("e1", now), path=self.db)
        store.erase_ledger(path=self.db)
        store.record(_record("e2", now), path=self.db, state_db_path=state)
        self.assertEqual(self._calls(), 1)
        conn = store.connect_reader(self.db)
        self.assertIsNotNone(conn)
        assert conn is not None
        try:
            base = conn.execute("SELECT * FROM baseline WHERE id=1").fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(base, "the baseline is recaptured after erasure")

    def test_erase_never_touches_neighbouring_files(self) -> None:
        now = time.time()
        store.record(_record("e1", now), path=self.db)
        keeper = self.dir / "memberships.json"
        keeper.write_text("{}")
        store.erase_ledger(path=self.db)
        self.assertTrue(keeper.exists())

    def test_erase_removes_match_rows_and_recreates_an_empty_match_table(self) -> None:
        now = time.time()
        physical = _record("aux:erase-match", now, tokens=120)
        physical.update(
            model="served-model", provider="served-provider", aux_task="moa_aggregator",
            input_tokens=100, output_tokens=20, prompt_tokens=100, total_tokens=120,
        )
        summary = _record("main:erase-match", now, tokens=120)
        summary.update(
            model="moa-preset", provider="moa", input_tokens=100,
            output_tokens=20, prompt_tokens=100, total_tokens=120,
        )
        store.record(physical, path=self.db)
        self.assertTrue(store.reconcile_auxiliary_match(
            physical["event_id"], summary, "moa_aggregator", path=self.db,
        ))
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM auxiliary_call_matches"
            ).fetchone()[0], 1)

        result = store.erase_ledger(path=self.db)
        self.assertEqual(result["calls_deleted"], 1)
        self.assertFalse(self.db.exists())

        store.record(_record("after-erase", now), path=self.db)
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM auxiliary_call_matches"
            ).fetchone()[0], 0)
            self.assertEqual(
                [row[0] for row in conn.execute("SELECT event_id FROM calls")],
                ["after-erase"],
            )

    def test_auxiliary_match_preserves_saved_summary_billing_evidence(self) -> None:
        now = time.time()
        physical = _record("aux:billing-match", now, tokens=120)
        physical.update(
            model="served-model", provider="served-provider", aux_task="moa_aggregator",
            input_tokens=100, output_tokens=20, prompt_tokens=100, total_tokens=120,
        )
        summary = _record("main:billing-match", now, tokens=120)
        summary.update(
            model="moa-preset", provider="moa", input_tokens=100,
            output_tokens=20, prompt_tokens=100, total_tokens=120,
            funding="credits", debit_usd=0.12,
        )
        store.record(physical, path=self.db)
        store.record(summary, path=self.db)
        summary_argument = dict(summary)
        summary_argument.pop("funding")
        summary_argument.pop("debit_usd")

        self.assertTrue(store.reconcile_auxiliary_match(
            physical["event_id"], summary_argument, "moa_aggregator", path=self.db,
        ))

        with closing(sqlite3.connect(self.db)) as conn:
            rows = conn.execute(
                "SELECT event_id, funding, debit_usd, total_tokens FROM calls"
            ).fetchall()
        self.assertEqual(rows, [(physical["event_id"], "credits", 0.12, 120)])

    def test_successful_duplicate_merges_only_billing(self):
        row = _record("main:late", time.time())
        store.record(row, path=self.db)
        for evidence, expected in (
            ({"funding": "included", "debit_usd": 0}, ("included", 0)),
            ({}, ("included", 0)),
            ({"funding": "payg", "debit_usd": .12}, ("payg", .12)),
            ({"debit_usd": 0}, ("payg", .12)),
        ):
            self.assertFalse(store.record(dict(row, total_tokens=200, **evidence), path=self.db))
            with closing(sqlite3.connect(self.db)) as conn:
                result = conn.execute("SELECT total_tokens, funding, debit_usd FROM calls").fetchall()
            self.assertEqual(result, [(100, *expected)])

    def test_matched_zero_keeps_physical_debit_even_when_late(self):
        for late in (False, True):
            physical = dict(_record(f"aux:{late}", time.time()), aux_task="moa_aggregator")
            charged = dict(physical, funding="payg", debit_usd=.12)
            summary = dict(_record(f"main:{late}", time.time()), funding="included", debit_usd=0)
            store.record(physical if late else charged, path=self.db)
            self.assertTrue(store.reconcile_auxiliary_match(
                physical["event_id"], summary, "moa_aggregator", path=self.db))
            if late:
                store.record(charged, path=self.db)
            store.record(summary, path=self.db)
            with closing(sqlite3.connect(self.db)) as conn:
                self.assertEqual(conn.execute("SELECT funding, debit_usd FROM calls WHERE event_id=?",
                                             (physical["event_id"],)).fetchone(), ("payg", .12))
            store.record(_record(summary["event_id"], time.time(), 110), path=self.db)
            with closing(sqlite3.connect(self.db)) as conn:
                self.assertEqual(dict(conn.execute("SELECT event_id, debit_usd FROM calls WHERE event_id IN (?,?)",
                                                  (physical["event_id"], summary["event_id"]))),
                                 {physical["event_id"]: .12, summary["event_id"]: 0})

    def test_reopened_match_restores_prior_billing_and_keeps_one_debit(self) -> None:
        now = time.time()
        physical = _record("aux:reopen", now, tokens=100)
        physical.update(model="served-model", provider="served-provider",
                        aux_task="moa_aggregator", debit_usd=0.05)
        summary = _record("main:reopen", now, tokens=100)
        summary.update(model="moa-preset", provider="moa",
                       funding="payg", debit_usd=0.12)
        store.record(physical, path=self.db)
        self.assertTrue(store.reconcile_auxiliary_match(
            physical["event_id"], summary, "moa_aggregator", path=self.db))
        with closing(sqlite3.connect(self.db)) as conn:
            row = conn.execute("SELECT funding, debit_usd FROM calls").fetchone()
        self.assertEqual(row, ("payg", 0.12))

        corrected = _record("main:reopen", now, tokens=110)
        corrected.update(model="moa-preset", provider="moa")
        self.assertTrue(store.record(corrected, path=self.db))

        with closing(sqlite3.connect(self.db)) as conn:
            rows = dict(conn.execute(
                "SELECT event_id, debit_usd FROM calls").fetchall())
            total = conn.execute(
                "SELECT SUM(debit_usd) FROM calls").fetchone()[0]
        # The physical row's independent $0.05 is restored, the transferred
        # $0.12 moves to the corrected summary, and nothing is double counted.
        self.assertEqual(rows[physical["event_id"]], 0.05)
        self.assertEqual(rows[summary["event_id"]], 0.12)
        self.assertAlmostEqual(total, 0.17)

    def test_matched_fallback_merges_late_billing_evidence(self) -> None:
        now = time.time()
        physical = _record("aux:late-billing", now, tokens=100)
        physical.update(model="served-model", provider="served-provider",
                        aux_task="moa_aggregator")
        summary = _record("main:late-billing", now, tokens=100)
        summary.update(model="moa-preset", provider="moa")
        store.record(physical, path=self.db)
        self.assertTrue(store.reconcile_auxiliary_match(
            physical["event_id"], summary, "moa_aggregator", path=self.db))

        repeated = dict(summary, funding="payg", debit_usd=0.12)
        self.assertFalse(store.record(repeated, path=self.db))
        with closing(sqlite3.connect(self.db)) as conn:
            row = conn.execute(
                "SELECT funding, debit_usd FROM calls WHERE event_id=?",
                (physical["event_id"],)).fetchone()
        self.assertEqual(row, ("payg", 0.12))

        corrected = _record("main:late-billing", now, tokens=110)
        corrected.update(model="moa-preset", provider="moa")
        self.assertTrue(store.record(corrected, path=self.db))
        with closing(sqlite3.connect(self.db)) as conn:
            rows = dict(conn.execute(
                "SELECT event_id, debit_usd FROM calls").fetchall())
            total = conn.execute(
                "SELECT SUM(debit_usd) FROM calls").fetchone()[0]
        self.assertIsNone(rows[physical["event_id"]])
        self.assertEqual(rows[summary["event_id"]], 0.12)
        self.assertAlmostEqual(total, 0.12)

    def test_second_summary_claiming_a_matched_physical_returns_false(self) -> None:
        now = time.time()
        physical = _record("aux:owned", now, tokens=100)
        physical.update(model="served-model", provider="served-provider",
                        aux_task="moa_aggregator")
        first = _record("main:first", now, tokens=100)
        first.update(model="moa-preset", provider="moa")
        second = _record("main:second", now, tokens=100)
        second.update(model="moa-preset", provider="moa")
        store.record(physical, path=self.db)
        self.assertTrue(store.reconcile_auxiliary_match(
            physical["event_id"], first, "moa_aggregator", path=self.db))
        self.assertFalse(store.reconcile_auxiliary_match(
            physical["event_id"], second, "moa_aggregator", path=self.db))
        with closing(sqlite3.connect(self.db)) as conn:
            owner = conn.execute(
                "SELECT summary_event_id FROM auxiliary_call_matches "
                "WHERE physical_event_id=?", (physical["event_id"],)).fetchone()
        self.assertEqual(owner, (first["event_id"],))

    def test_repeated_match_refreshes_transfer_metadata_before_reopen(self) -> None:
        now = time.time()
        physical = _record("aux:repeat", now, tokens=100)
        physical.update(model="served-model", provider="served-provider",
                        aux_task="moa_aggregator")
        summary = _record("main:repeat", now, tokens=100)
        summary.update(model="moa-preset", provider="moa")
        store.record(physical, path=self.db)
        self.assertTrue(store.reconcile_auxiliary_match(
            physical["event_id"], summary, "moa_aggregator", path=self.db))
        repeated = dict(summary, funding="payg", debit_usd=0.12)
        self.assertTrue(store.reconcile_auxiliary_match(
            physical["event_id"], repeated, "moa_aggregator", path=self.db))

        corrected = _record("main:repeat", now, tokens=110)
        corrected.update(model="moa-preset", provider="moa",
                         funding="payg", debit_usd=0.12)
        self.assertTrue(store.record(corrected, path=self.db))

        with closing(sqlite3.connect(self.db)) as conn:
            rows = dict(conn.execute(
                "SELECT event_id, debit_usd FROM calls").fetchall())
            total = conn.execute(
                "SELECT SUM(debit_usd) FROM calls").fetchone()[0]
        self.assertIsNone(rows[physical["event_id"]])
        self.assertEqual(rows[summary["event_id"]], 0.12)
        self.assertAlmostEqual(total, 0.12)

    def test_auxiliary_match_current_summary_billing_precedes_saved_summary(self) -> None:
        now = time.time()
        physical = _record("aux:billing-precedence", now, tokens=120)
        physical.update(
            model="served-model", provider="served-provider", aux_task="moa_aggregator",
            input_tokens=100, output_tokens=20, prompt_tokens=100, total_tokens=120,
        )
        summary = _record("main:billing-precedence", now, tokens=120)
        summary.update(
            model="moa-preset", provider="moa", input_tokens=100,
            output_tokens=20, prompt_tokens=100, total_tokens=120,
            funding="credits", debit_usd=0.12,
        )
        store.record(physical, path=self.db)
        store.record(summary, path=self.db)
        current_summary = dict(summary, funding="payg", debit_usd=0.34)

        self.assertTrue(store.reconcile_auxiliary_match(
            physical["event_id"], current_summary, "moa_aggregator", path=self.db,
        ))

        with closing(sqlite3.connect(self.db)) as conn:
            row = conn.execute(
                "SELECT funding, debit_usd FROM calls WHERE event_id=?",
                (physical["event_id"],),
            ).fetchone()
        self.assertEqual(row, ("payg", 0.34))

    @unittest.skipIf(os.name == "nt", "symlink creation needs privilege on Windows")
    def test_symlinked_store_erasure_fails_closed(self) -> None:
        target = self.dir / "actual.db"
        target.touch()
        self.db.symlink_to(target)
        self.assertTrue(store.record(_record("e1", time.time()), path=self.db))
        with self.assertRaises(OSError):
            store.erase_ledger(path=self.db)
        self.assertTrue(self.db.is_symlink())
        conn = sqlite3.connect(target)
        try:
            self.assertEqual(conn.execute("SELECT count(*) FROM calls").fetchone()[0], 1)
        finally:
            conn.close()

    @unittest.skipIf(os.name == "nt", "symlink creation needs privilege on Windows")
    def test_symlinked_legacy_store_blocks_erasure(self) -> None:
        current_dir = self.dir / "plugin-data" / store.PLUGIN_NAME
        legacy_dir = self.dir / "plugin-data" / store.LEGACY_PLUGIN_NAME
        current_dir.mkdir(parents=True)
        legacy_dir.mkdir(parents=True)
        current = current_dir / "usage.db"
        self.assertTrue(store.record(_record("current-row", time.time()), path=current))
        generation = store._read_generation(current)
        legacy_target = self.dir / "legacy-target.db"
        legacy_target.touch()
        legacy = legacy_dir / "usage.db"
        legacy.symlink_to(legacy_target)
        self.assertTrue(store.record(_record("legacy-row", time.time()), path=legacy))
        with self.assertRaises(OSError):
            store.erase_ledger(path=current)
        self.assertTrue(current.is_file())
        self.assertFalse(current.is_symlink())
        self.assertEqual(store._read_generation(current), generation)
        self.assertTrue(legacy.is_symlink())
        for path, event_id in ((current, "current-row"), (legacy_target, "legacy-row")):
            conn = sqlite3.connect(path)
            try:
                self.assertEqual(
                    [row[0] for row in conn.execute("SELECT event_id FROM calls")],
                    [event_id],
                )
            finally:
                conn.close()

class RetentionTests(StoreLifecycleCase):
    def test_prune_existing_removes_expired_rows_without_recreating_baseline(self) -> None:
        now = 2_000_000_000.0
        state = self.dir / "missing-state.db"
        store.bootstrap(state_db_path=state, path=self.db)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executemany(
                "INSERT INTO calls (event_id, ts, outcome, recorded_at) VALUES (?, ?, ?, ?)",
                [
                    ("expired", now - 181 * 86_400, "ok", now - 181 * 86_400),
                    ("boundary", now - 180 * 86_400, "ok", now - 180 * 86_400),
                    ("recent", now - 10, "ok", now - 10),
                ],
            )
        self.assertEqual(store.prune_existing(path=self.db, now=now, max_seconds=1), 1)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            ids = [row[0] for row in conn.execute("SELECT event_id FROM calls ORDER BY event_id")]
            baseline = conn.execute("SELECT 1 FROM baseline WHERE id=1").fetchone()
            history_complete = conn.execute(
                "SELECT history_complete FROM retention_reconciliation WHERE id=1"
            ).fetchone()[0]
        self.assertEqual(ids, ["boundary", "recent"])
        self.assertIsNone(baseline)
        self.assertEqual(history_complete, 0)

    def test_prune_existing_does_not_create_or_migrate_missing_store(self) -> None:
        self.assertEqual(store.prune_existing(path=self.db), 0)
        self.assertFalse(self.db.exists())

    def test_read_queries_hide_expired_rows_without_mutating_the_store(self) -> None:
        now = 2_000_000_000.0
        store.bootstrap(state_db_path=self.dir / "missing-state.db", path=self.db)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executemany(
                "INSERT INTO calls (event_id, ts, outcome, recorded_at) VALUES (?, ?, ?, ?)",
                [
                    ("expired", now - 181 * 86_400, "ok", now - 181 * 86_400),
                    ("recent", now - 10, "ok", now - 10),
                ],
            )
        conn = store.connect_reader(self.db)
        assert conn is not None
        try:
            rows = store.query_calls(conn, since=now - 365 * 86_400, until=now, now=now)
            info = store.recording_info(conn, now=now)
            stored_count = conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual([row["event_id"] for row in rows], ["recent"])
        self.assertEqual(info["calls"], 1)
        self.assertEqual(stored_count, 2)

    def test_prune_existing_skips_a_busy_writer_and_retries(self) -> None:
        now = 2_000_000_000.0
        store.bootstrap(state_db_path=self.dir / "missing-state.db", path=self.db)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO calls (event_id, ts, outcome, recorded_at) VALUES (?, ?, ?, ?)",
                ("expired", now - 181 * 86_400, "ok", now - 181 * 86_400),
            )
        blocker = sqlite3.connect(self.db, timeout=0)
        blocker.execute("BEGIN IMMEDIATE")
        try:
            self.assertEqual(store.prune_existing(path=self.db, now=now, max_seconds=1), 0)
        finally:
            blocker.rollback()
            blocker.close()
        self.assertEqual(store.prune_existing(path=self.db, now=now, max_seconds=1), 1)

    def test_prune_existing_skips_while_local_erasure_lock_is_held(self) -> None:
        now = 2_000_000_000.0
        store.bootstrap(state_db_path=self.dir / "missing-state.db", path=self.db)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO calls (event_id, ts, outcome, recorded_at) VALUES (?, ?, ?, ?)",
                ("expired", now - 181 * 86_400, "ok", now - 181 * 86_400),
            )
        self.assertTrue(store._WRITE_LOCK.acquire(blocking=False))
        try:
            self.assertEqual(store.prune_existing(path=self.db, now=now, max_seconds=1), 0)
        finally:
            store._WRITE_LOCK.release()
        self.assertEqual(store.prune_existing(path=self.db, now=now, max_seconds=1), 1)

    def test_prune_existing_fences_a_generation_change_while_opening_store(self) -> None:
        now = 2_000_000_000.0
        store.bootstrap(state_db_path=self.dir / "missing-state.db", path=self.db)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(
                "INSERT INTO calls (event_id, ts, outcome, recorded_at) VALUES (?, ?, ?, ?)",
                ("expired", now - 181 * 86_400, "ok", now - 181 * 86_400),
            )
        generation = store._read_generation(self.db)
        with patch.object(store, "_read_generation", side_effect=[generation, generation + 1]):
            self.assertEqual(store.prune_existing(path=self.db, now=now, max_seconds=1), 0)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0], 1)

    def test_prune_existing_is_profile_scoped_and_batches_large_expiry(self) -> None:
        now = 2_000_000_000.0
        first = self.db
        second = self.dir / "profile-b" / "usage.db"
        for path in (first, second):
            store.bootstrap(state_db_path=self.dir / "missing-state.db", path=path)
        expired = [
            (f"expired-{i}", now - 181 * 86_400, "ok", now - 181 * 86_400)
            for i in range(2_500)
        ]
        with closing(sqlite3.connect(first)) as conn, conn:
            conn.executemany(
                "INSERT INTO calls (event_id, ts, outcome, recorded_at) VALUES (?, ?, ?, ?)",
                expired,
            )
        with closing(sqlite3.connect(second)) as conn, conn:
            conn.execute(
                "INSERT INTO calls (event_id, ts, outcome, recorded_at) VALUES (?, ?, ?, ?)",
                ("other-profile", now - 181 * 86_400, "ok", now - 181 * 86_400),
            )
        with patch.object(store, "time") as maintenance_clock:
            maintenance_clock.monotonic.return_value = 0.0
            maintenance_clock.time.return_value = now
            self.assertEqual(
                store.prune_existing(
                    path=first, now=now, batch_size=250, max_seconds=2
                ),
                2_500,
            )
        with closing(sqlite3.connect(first)) as conn, conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0], 0)
        with closing(sqlite3.connect(second)) as conn, conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM calls").fetchone()[0], 1)

    def test_one_new_call_prunes_rows_past_retention(self) -> None:
        # F122: no 500-insert wait. Rows that aged past retention while the
        # install was idle are pruned by the very next write.
        now = time.time()
        old = now - (store.RETENTION_DAYS + 10) * 86_400
        store.bootstrap(path=self.db)
        conn = sqlite3.connect(self.db)
        conn.execute(
            "INSERT INTO calls (event_id, ts, outcome, recorded_at) VALUES (?, ?, ?, ?)",
            ("old", old, "ok", old))
        conn.commit()
        conn.close()
        self.assertEqual(self._calls(), 1)
        store.record(_record("new", now), path=self.db)
        conn = sqlite3.connect(self.db)
        try:
            ids = [row[0] for row in conn.execute("SELECT event_id FROM calls").fetchall()]
        finally:
            conn.close()
        self.assertEqual(ids, ["new"])

    def test_fresh_rows_survive_a_new_insert(self) -> None:
        now = time.time()
        store.record(_record("recent", now - 3600), path=self.db)
        store.record(_record("new", now), path=self.db)
        self.assertEqual(self._calls(), 2)


class CrossProcessTests(StoreLifecycleCase):
    """Erasure must be visible to processes holding the old file open."""

    def test_generation_mismatch_reopens_the_writer(self) -> None:
        store.record(_record("e1", time.time()), path=self.db)
        first = store.connect_writer(path=self.db)
        store._write_generation(self.db, store._read_generation(self.db) + 1)
        second = store.connect_writer(path=self.db)
        self.assertIsNot(first, second,
                         "a bumped generation must drop the cached handle")

    def test_failed_marker_replacement_preserves_the_previous_generation(self) -> None:
        store._write_generation(self.db, 12)
        marker = store._generation_path(self.db)
        with patch("wolfmark_ledger.atomic_file.os.replace", side_effect=OSError("fixture")):
            with self.assertRaises(OSError):
                store._write_generation(self.db, 13)
        self.assertEqual(marker.read_text(), "12")
        self.assertEqual(list(marker.parent.glob("*.tmp")), [])

    @unittest.skipIf(os.name == "nt", "Windows locks open files, so erasure there "
                                             "reports EraseBusy instead of unlinking")
    def test_writer_in_another_process_survives_erasure(self) -> None:
        import multiprocessing as mp

        ctx = mp.get_context("spawn")
        ready = ctx.Event()
        go = ctx.Event()
        db = str(self.db)
        store.record(_record("e1", time.time()), path=self.db)
        worker = ctx.Process(target=_hold_and_record_after_erase,
                             args=(db, ready, go))
        worker.start()
        try:
            self.assertTrue(ready.wait(timeout=30), "worker did not open the store")
            result = store.erase_ledger(path=self.db)
            self.assertEqual(result["calls_deleted"], 1)
            go.set()
            worker.join(timeout=30)
            self.assertEqual(worker.exitcode, 0, "worker must record without error")
        finally:
            if worker.is_alive():
                worker.terminate()
            worker.join(timeout=10)
        conn = sqlite3.connect(self.db)
        try:
            ids = [row[0] for row in conn.execute("SELECT event_id FROM calls").fetchall()]
        finally:
            conn.close()
        self.assertEqual(ids, ["worker-row"],
                         "the post-erase write must land in the new file, not an unlinked inode")


class MatchTableCompatibilityTests(StoreLifecycleCase):
    def test_upgrade_adds_match_table_without_changing_legacy_calls(self) -> None:
        now = time.time()
        store.bootstrap(path=self.db)
        store.record(_record("legacy-row", now), path=self.db)
        self._reset_writer()

        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("DROP TRIGGER IF EXISTS calls_auxiliary_match_cleanup")
            conn.execute("DROP TRIGGER IF EXISTS calls_retention_reconciliation")
            conn.execute("DROP INDEX IF EXISTS calls_moa_scope")
            conn.execute("DROP TABLE auxiliary_call_matches")
            self.assertEqual(conn.execute(
                "SELECT total_tokens FROM calls WHERE event_id='legacy-row'"
            ).fetchone()[0], 100)

        store.record(_record("upgraded-row", now), path=self.db)
        with closing(sqlite3.connect(self.db)) as conn:
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )}
            self.assertIn("auxiliary_call_matches", tables)
            objects = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE name IN "
                "('calls_moa_scope', 'calls_auxiliary_match_cleanup')"
            )}
            self.assertEqual(objects, {"calls_moa_scope", "calls_auxiliary_match_cleanup"})
            self.assertEqual(
                {row[0] for row in conn.execute("SELECT event_id FROM calls")},
                {"legacy-row", "upgraded-row"},
            )

    def test_rollback_writer_can_prune_calls_and_triggers_clean_match_rows(self) -> None:
        now = time.time()
        physical = _record("aux:rollback-match", now, tokens=120)
        physical.update(
            model="served-model", provider="served-provider", aux_task="moa_aggregator",
            input_tokens=100, output_tokens=20, prompt_tokens=100, total_tokens=120,
        )
        summary = _record("main:rollback-match", now, tokens=120)
        summary.update(
            model="moa-preset", provider="moa", input_tokens=100,
            output_tokens=20, prompt_tokens=100, total_tokens=120,
        )
        store.record(physical, path=self.db)
        self.assertTrue(store.reconcile_auxiliary_match(
            physical["event_id"], summary, "moa_aggregator", path=self.db,
        ))
        self._reset_writer()

        with closing(sqlite3.connect(self.db)) as rollback_writer, rollback_writer:
            self.assertEqual(rollback_writer.execute(
                "SELECT total_tokens FROM calls WHERE event_id=?",
                (physical["event_id"],),
            ).fetchone()[0], 120)
            retention_now = now + (store.RETENTION_DAYS + 1) * 86_400
            retention_cutoff = retention_now - store.RETENTION_DAYS * 86_400
            removed = rollback_writer.execute(
                "DELETE FROM calls WHERE ts < ?",
                (retention_cutoff,),
            )
            self.assertEqual(removed.rowcount, 1)
            self.assertEqual(rollback_writer.execute(
                "SELECT COUNT(*) FROM auxiliary_call_matches"
            ).fetchone()[0], 0)
            rollback_writer.execute(
                "INSERT INTO calls (event_id, ts, outcome, recorded_at) "
                "VALUES ('rollback-row', ?, 'ok', ?)",
                (now, now),
            )

        store.record(_record("after-rollback", now), path=self.db)
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM auxiliary_call_matches"
            ).fetchone()[0], 0)
            self.assertEqual(
                {row[0] for row in conn.execute("SELECT event_id FROM calls")},
                {"rollback-row", "after-rollback"},
            )


def _hold_and_record_after_erase(db: str, ready, go) -> None:
    """Worker: open the writer, wait out an erasure elsewhere, then record."""
    import time as _time

    from wolfmark_ledger import store as worker_store

    worker_store._WRITER = None
    worker_store._WRITER_PATH = None
    worker_store._WRITER_GENERATION = None
    worker_store.connect_writer(path=db)
    ready.set()
    if not go.wait(timeout=30):
        raise SystemExit("erase signal never arrived")
    worker_store.record({
        "event_id": "worker-row", "ts": _time.time(), "outcome": "ok",
        "input_tokens": 10, "output_tokens": 0, "cache_read_tokens": 0,
        "cache_write_tokens": 0, "reasoning_tokens": 0, "prompt_tokens": 10,
        "total_tokens": 10,
    }, path=db)


@unittest.skipIf(os.name == "nt", "POSIX permission bits only")
class PermissionTests(StoreLifecycleCase):
    def test_store_files_and_dir_are_owner_only(self) -> None:
        store.record(_record("e1", time.time()), path=self.db)
        mode = stat.S_IMODE(os.stat(self.db).st_mode)
        self.assertEqual(oct(mode), "0o600", f"usage.db must be 0600, got {oct(mode)}")
        dir_mode = stat.S_IMODE(os.stat(self.dir).st_mode)
        self.assertEqual(oct(dir_mode), "0o700", f"store dir must be 0700, got {oct(dir_mode)}")

    def test_legacy_world_readable_store_is_healed(self) -> None:
        store.record(_record("e1", time.time()), path=self.db)
        os.chmod(self.db, 0o644)
        store.record(_record("e2", time.time()), path=self.db)
        mode = stat.S_IMODE(os.stat(self.db).st_mode)
        self.assertEqual(oct(mode), "0o600", f"a 0644 store must heal to 0600, got {oct(mode)}")


if __name__ == "__main__":
    unittest.main()

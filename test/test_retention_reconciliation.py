import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from wolfmark_ledger import store


class RetentionReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "usage.db"
        self.state = Path(self.tmp.name) / "state.db"
        self.baseline = 2_000_000_000.0
        with closing(sqlite3.connect(self.db)) as conn:
            store._ensure_schema(conn)
            conn.execute("INSERT INTO baseline VALUES (1, ?, 0, 0, 0)", (self.baseline,))
            conn.commit()
        with closing(sqlite3.connect(self.state)) as conn:
            conn.execute("CREATE TABLE session_model_usage "
                         "(input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER, cache_write_tokens INTEGER)")
            conn.execute("INSERT INTO session_model_usage VALUES (100, 0, 0, 0)")
            conn.commit()

    def add_call(self, event_id, ts, recorded_at, tokens=100):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("INSERT INTO calls (event_id, ts, recorded_at, outcome, total_tokens) "
                         "VALUES (?, ?, ?, 'ok', ?)", (event_id, ts, recorded_at, tokens))
            conn.commit()

    def recon(self, now=None):
        conn = store.connect_reader(self.db)
        try:
            return store.reconciliation(conn, self.state, now=now)
        finally:
            conn.close()

    def test_legacy_recording_start_survives_schema_upgrade_and_pruning(self):
        day = 86_400
        now = self.baseline
        original_since = now - 400 * day
        recent = now - 170 * day
        legacy = Path(self.tmp.name) / "legacy.db"
        with closing(sqlite3.connect(legacy)) as conn:
            conn.executescript(store._SCHEMA)
            conn.execute("CREATE TABLE retention_reconciliation "
                         "(id INTEGER PRIMARY KEY CHECK(id=1), history_complete INTEGER NOT NULL)")
            conn.execute("INSERT INTO retention_reconciliation VALUES (1, 1)")
            conn.executemany(
                "INSERT INTO calls (event_id, ts, recorded_at, outcome) VALUES (?, ?, ?, 'ok')",
                [("original", original_since, original_since), ("recent", recent, recent)],
            )
            conn.commit()

        old_reader = store.connect_reader(legacy)
        assert old_reader is not None
        try:
            before_upgrade = store.recording_info(old_reader, now=now)
        finally:
            old_reader.close()
        self.assertEqual(before_upgrade["since"], original_since)
        self.assertEqual(before_upgrade["retained_since"], now - 180 * day)

        with closing(sqlite3.connect(legacy)) as conn:
            store._ensure_schema(conn)
            conn.commit()
        self.assertEqual(store.prune_existing(path=legacy, now=now), 1)

        reader = store.connect_reader(legacy)
        assert reader is not None
        try:
            after_prune = store.recording_info(reader, now=now)
        finally:
            reader.close()
        self.assertEqual(after_prune["since"], original_since)
        self.assertEqual(after_prune["retained_since"], before_upgrade["retained_since"])
        self.assertEqual(after_prune["calls"], 1)

    def test_recording_start_changes_only_when_the_earliest_timestamp_changes(self):
        self.add_call("first", self.baseline - 100, self.baseline - 100)
        self.add_call("later", self.baseline + 100, self.baseline + 100)

        def recorded_since():
            reader = store.connect_reader(self.db)
            assert reader is not None
            try:
                return store.recording_info(reader, now=self.baseline + 200)["since"]
            finally:
                reader.close()

        self.assertEqual(recorded_since(), self.baseline - 100)
        self.add_call("earlier", self.baseline - 200, self.baseline - 200)
        self.assertEqual(recorded_since(), self.baseline - 200)
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("UPDATE calls SET ts=? WHERE event_id='earlier'",
                         (self.baseline - 50,))
            conn.commit()
        self.assertEqual(recorded_since(), self.baseline - 100)

    def test_unpruned_usage_reconciles_and_keeps_gap_detection(self):
        self.add_call("recent", self.baseline, self.baseline)
        self.assertEqual(self.recon(now=self.baseline + 1)["status"], "ok")
        with closing(sqlite3.connect(self.state)) as conn:
            conn.execute("UPDATE session_model_usage SET input_tokens=150")
            conn.commit()
        self.assertEqual(self.recon(now=self.baseline + 1)["gap_tokens"], 50)
        self.assertEqual(self.recon(now=self.baseline + 1)["status"], "gap")

    def test_old_writer_delete_marks_late_recorded_call(self):
        self.add_call("late", self.baseline - 181 * 86400, self.baseline - 2)
        with closing(sqlite3.connect(self.db)) as old_writer:
            old_writer.execute("DELETE FROM calls WHERE ts < ?", (self.baseline - 180 * 86400,))
            old_writer.commit()
        result = self.recon(now=self.baseline + 1)
        self.assertEqual(result["status"], "retention_limited")
        self.assertIsNone(result["delta_tokens"])
        self.assertIsNone(result["gap_tokens"])
        self.assertIsNone(result["captured_ratio"])
        self.assertEqual(result["captured_tokens"], 0)

    def test_delete_and_marker_rollback_together(self):
        self.add_call("late", self.baseline - 181 * 86400, self.baseline)
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("DELETE FROM calls WHERE event_id='late'")
            conn.rollback()
        self.assertEqual(self.recon(now=self.baseline - 2 * 86400)["status"], "ok")

    def test_write_pruning_boundary_changes_status_only_when_row_is_removed(self):
        self.add_call("boundary", self.baseline, self.baseline)
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(store.prune(conn, now=self.baseline + 180 * 86400), 0)
            self.assertEqual(self.recon(now=self.baseline + 180 * 86400)["status"], "ok")
            self.assertEqual(store.prune(conn, now=self.baseline + 180 * 86400 + 1), 1)
        self.assertEqual(self.recon(now=self.baseline + 180 * 86400 + 1)["status"],
                         "retention_limited")

    def test_recording_prunes_late_event_and_fences_reconciliation(self):
        self.add_call("old", self.baseline - 181 * 86400, self.baseline - 2)
        new = {"event_id": "new", "ts": self.baseline, "recorded_at": self.baseline,
               "outcome": "ok", "total_tokens": 100}
        try:
            with patch("wolfmark_ledger.store.time.time", return_value=self.baseline):
                store.record(new, path=self.db, state_db_path=self.state)
        finally:
            if store._WRITER is not None:
                store._WRITER.close()
                store._WRITER = store._WRITER_PATH = store._WRITER_GENERATION = None
        result = self.recon(now=self.baseline + 1)
        self.assertEqual(result["status"], "retention_limited")
        self.assertIsNone(result["gap_tokens"])

    def test_idle_pruning_preserves_retention_limited_reconciliation(self):
        self.add_call("late", self.baseline - 181 * 86400, self.baseline - 1, 100)
        self.add_call("recent", self.baseline + 1, self.baseline + 1, 100)
        with closing(sqlite3.connect(self.state)) as conn:
            conn.execute("UPDATE session_model_usage SET input_tokens=200")
            conn.commit()

        self.assertEqual(self.recon(now=self.baseline - 2 * 86400)["status"], "ok")
        self.assertEqual(
            store.prune_existing(path=self.db, now=self.baseline + 180 * 86400), 1
        )
        result = self.recon(now=self.baseline + 180 * 86400)
        self.assertEqual(result["status"], "retention_limited")
        self.assertEqual(result["captured_tokens"], 100)
        self.assertIsNone(result["delta_tokens"])
        self.assertIsNone(result["gap_tokens"])
        self.assertIsNone(result["captured_ratio"])

    def test_reconciliation_uses_one_snapshot_during_concurrent_pruning(self):
        moment = self.baseline + 181 * 86400
        self.add_call("expired", self.baseline, self.baseline + 1, 100)
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")

        flag_read = threading.Event()
        release_read = threading.Event()
        connect_reader = store.connect_reader

        class PausingReader:
            def __init__(self, conn):
                self.conn = conn

            @property
            def in_transaction(self):
                return self.conn.in_transaction

            def execute(self, sql, parameters=()):
                cursor = self.conn.execute(sql, parameters)
                if "SELECT history_complete" in sql:
                    flag_read.set()
                    if not release_read.wait(timeout=5):
                        raise TimeoutError("reconciliation read was not released")
                return cursor

            def __getattr__(self, name):
                return getattr(self.conn, name)

        outcomes = []
        failures = []

        def reconcile():
            reader = PausingReader(connect_reader(self.db))
            try:
                outcomes.append(store.reconciliation(reader, self.state, now=moment))
            except BaseException as exc:
                failures.append(exc)
            finally:
                reader.close()

        worker = threading.Thread(target=reconcile)
        worker.start()
        try:
            self.assertTrue(flag_read.wait(timeout=5))
            self.assertEqual(store.prune_existing(path=self.db, now=moment), 1)
        finally:
            release_read.set()
            worker.join(timeout=5)

        self.assertFalse(worker.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(len(outcomes), 1)
        self.assertEqual(outcomes[0]["status"], "retention_limited")
        self.assertIsNone(outcomes[0]["delta_tokens"])
        self.assertIsNone(outcomes[0]["gap_tokens"])

    def test_pending_expiry_is_retention_limited_before_idle_pruning(self):
        self.add_call("expired", self.baseline, self.baseline + 1, 100)
        moment = self.baseline + 181 * 86400
        result = self.recon(now=moment)
        self.assertEqual(result["status"], "retention_limited")
        self.assertEqual(result["captured_tokens"], 0)
        self.assertIsNone(result["delta_tokens"])
        self.assertIsNone(result["gap_tokens"])

    def test_marker_install_failure_leaves_legacy_schema_and_rows_intact(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("DROP TRIGGER calls_retention_reconciliation")
            conn.execute("DROP TABLE retention_reconciliation")
            conn.commit()
            conn.set_authorizer(lambda action, *_args: sqlite3.SQLITE_DENY
                                if action == sqlite3.SQLITE_CREATE_TRIGGER else sqlite3.SQLITE_OK)
            with self.assertRaises(sqlite3.DatabaseError):
                store._ensure_schema(conn)
            conn.set_authorizer(None)
            self.assertFalse(conn.execute("SELECT 1 FROM sqlite_master WHERE name='retention_reconciliation'").fetchone())
            self.assertTrue(conn.execute("SELECT 1 FROM baseline WHERE id=1").fetchone())

    def test_concurrent_schema_initialization_fails_fast_and_can_retry(self):
        with closing(sqlite3.connect(self.db, timeout=0)) as first, \
             closing(sqlite3.connect(self.db, timeout=0)) as second:
            first.execute("BEGIN IMMEDIATE")
            with self.assertRaises(sqlite3.OperationalError):
                store._ensure_schema(second)
            first.rollback()
            store._ensure_schema(second)
            self.assertTrue(second.execute("SELECT 1 FROM baseline WHERE id=1").fetchone())
        self.assertEqual(self.recon(now=self.baseline + 1)["status"], "gap")

    def test_failed_schema_initialization_closes_writer_connection(self):
        conn = Mock()
        with patch.object(store.sqlite3, "connect", return_value=conn), \
             patch.object(store, "_ensure_schema", side_effect=sqlite3.OperationalError("busy")):
            with self.assertRaises(sqlite3.OperationalError):
                store.connect_writer(self.db)
        conn.close.assert_called_once_with()

    def test_pre_baseline_delete_does_not_change_reconciliation(self):
        self.add_call("old", self.baseline - 181 * 86400, self.baseline - 2.1, 10)
        self.add_call("current", self.baseline, self.baseline)
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("DELETE FROM calls WHERE event_id='old'")
            conn.commit()
        self.assertEqual(self.recon(now=self.baseline + 1)["status"], "ok")

    def test_missing_trigger_or_legacy_table_fails_closed(self):
        self.add_call("recent", self.baseline, self.baseline)
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("DROP TRIGGER calls_retention_reconciliation")
            conn.commit()
        self.assertEqual(self.recon(now=self.baseline + 1)["status"], "retention_limited")
        with closing(sqlite3.connect(self.db)) as conn:
            store._ensure_schema(conn)
        self.assertEqual(self.recon(now=self.baseline + 1)["status"], "retention_limited")
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("DROP TRIGGER calls_retention_reconciliation")
            conn.execute("DROP TABLE retention_reconciliation")
            conn.commit()
        self.assertEqual(self.recon(now=self.baseline + 1)["status"], "retention_limited")
        with closing(sqlite3.connect(self.db)) as conn:
            store._ensure_schema(conn)
        self.assertEqual(self.recon(now=self.baseline + 1)["status"], "retention_limited")

    def test_delete_without_baseline_is_conservatively_recorded(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("DELETE FROM baseline")
            conn.execute("INSERT INTO calls (event_id, ts, recorded_at, outcome) VALUES ('a', 1, 1, 'ok')")
            conn.execute("DELETE FROM calls WHERE event_id='a'")
            conn.execute("INSERT INTO baseline VALUES (1, ?, 0, 0, 0)", (self.baseline,))
            conn.commit()
        self.assertEqual(self.recon(now=self.baseline + 1)["status"], "retention_limited")

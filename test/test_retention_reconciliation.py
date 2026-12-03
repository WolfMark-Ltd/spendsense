import sqlite3
import tempfile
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

    def test_unpruned_usage_reconciles_and_keeps_gap_detection(self):
        self.add_call("recent", self.baseline, self.baseline)
        self.assertEqual(self.recon()["status"], "ok")
        with closing(sqlite3.connect(self.state)) as conn:
            conn.execute("UPDATE session_model_usage SET input_tokens=150")
            conn.commit()
        self.assertEqual(self.recon()["gap_tokens"], 50)
        self.assertEqual(self.recon()["status"], "gap")

    def test_old_writer_delete_marks_late_recorded_call(self):
        self.add_call("late", self.baseline - 181 * 86400, self.baseline - 2)
        with closing(sqlite3.connect(self.db)) as old_writer:
            old_writer.execute("DELETE FROM calls WHERE ts < ?", (self.baseline - 180 * 86400,))
            old_writer.commit()
        result = self.recon()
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
        self.assertEqual(self.recon()["status"], "ok")

    def test_write_pruning_boundary_changes_status_only_when_row_is_removed(self):
        self.add_call("boundary", self.baseline, self.baseline)
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(store.prune(conn, now=self.baseline + 180 * 86400), 0)
            self.assertEqual(self.recon()["status"], "ok")
            self.assertEqual(store.prune(conn, now=self.baseline + 180 * 86400 + 1), 1)
        self.assertEqual(self.recon()["status"], "retention_limited")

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
        result = self.recon()
        self.assertEqual(result["status"], "retention_limited")
        self.assertIsNone(result["gap_tokens"])

    def test_idle_pruning_preserves_retention_limited_reconciliation(self):
        self.add_call("late", self.baseline - 181 * 86400, self.baseline - 1, 100)
        self.add_call("recent", self.baseline + 1, self.baseline + 1, 100)
        with closing(sqlite3.connect(self.state)) as conn:
            conn.execute("UPDATE session_model_usage SET input_tokens=200")
            conn.commit()

        self.assertEqual(self.recon()["status"], "ok")
        self.assertEqual(
            store.prune_existing(path=self.db, now=self.baseline + 180 * 86400), 1
        )
        result = self.recon()
        self.assertEqual(result["status"], "retention_limited")
        self.assertEqual(result["captured_tokens"], 100)
        self.assertIsNone(result["delta_tokens"])
        self.assertIsNone(result["gap_tokens"])
        self.assertIsNone(result["captured_ratio"])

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
        self.assertEqual(self.recon()["status"], "gap")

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
        self.assertEqual(self.recon()["status"], "ok")

    def test_missing_trigger_or_legacy_table_fails_closed(self):
        self.add_call("recent", self.baseline, self.baseline)
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("DROP TRIGGER calls_retention_reconciliation")
            conn.commit()
        self.assertEqual(self.recon()["status"], "retention_limited")
        with closing(sqlite3.connect(self.db)) as conn:
            store._ensure_schema(conn)
        self.assertEqual(self.recon()["status"], "retention_limited")
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("DROP TRIGGER calls_retention_reconciliation")
            conn.execute("DROP TABLE retention_reconciliation")
            conn.commit()
        self.assertEqual(self.recon()["status"], "retention_limited")
        with closing(sqlite3.connect(self.db)) as conn:
            store._ensure_schema(conn)
        self.assertEqual(self.recon()["status"], "retention_limited")

    def test_delete_without_baseline_is_conservatively_recorded(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("DELETE FROM baseline")
            conn.execute("INSERT INTO calls (event_id, ts, recorded_at, outcome) VALUES ('a', 1, 1, 'ok')")
            conn.execute("DELETE FROM calls WHERE event_id='a'")
            conn.execute("INSERT INTO baseline VALUES (1, ?, 0, 0, 0)", (self.baseline,))
            conn.commit()
        self.assertEqual(self.recon()["status"], "retention_limited")

"""Project association keeps the same per-call accounting as Usage."""
import sqlite3
import time
from contextlib import closing
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wolfmark_ledger import collector, store
from wolfmark_ledger.analytics import build_analytics_report, _project_identity, _project_sessions
from wolfmark_ledger.pricing import Catalogue, Rate


class ProjectTests(unittest.TestCase):
    def test_expired_project_rows_stay_out_before_and_after_maintenance(self):
        with tempfile.TemporaryDirectory() as directory:
            events = Path(directory) / "usage.db"
            now = time.time()
            with closing(sqlite3.connect(events)) as conn, conn:
                store._ensure_schema(conn)
                conn.execute("INSERT INTO baseline VALUES (1, ?, 0, 0, 0)", (now - 10 * 86400,))
                conn.executemany(
                    "INSERT INTO calls (event_id, ts, session_id, model, provider, outcome, "
                    "recorded_at, input_tokens, total_tokens, project_path, project_kind) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        ("expired", now - 181 * 86400, "old", "m", "test", "ok",
                         now - 181 * 86400, 50, 50, "/private/expired", "repository"),
                        ("recent", now - 10 * 86400, "active", "m", "test", "ok",
                         now - 10 * 86400, 25, 25, "/work/active", "repository"),
                    ],
                )
            state = Path(directory) / "missing-state.db"
            book = Catalogue({"test": {"m": Rate(2, 4, .5, 3)}}, "fixture", "test", "", "1")
            kwargs = dict(event_db_path=events, state_db_path=state, now=now, days=365,
                          catalogue=book, include_previous=False)
            ordinary_before = build_analytics_report(**kwargs)
            projects_before = build_analytics_report(project_data=True, **kwargs)
            self.assertEqual(ordinary_before["totals"]["calls"], 1)
            self.assertEqual(ordinary_before["totals"], projects_before["totals"])
            self.assertEqual([row["path"] for row in projects_before["projects"]], ["/work/active"])

            self.assertEqual(store.prune_existing(path=events, now=now), 1)
            ordinary_after = build_analytics_report(**kwargs)
            projects_after = build_analytics_report(project_data=True, **kwargs)
            self.assertEqual(ordinary_after["totals"], ordinary_before["totals"])
            self.assertEqual(projects_after["totals"], projects_before["totals"])
            self.assertEqual([row["path"] for row in projects_after["projects"]], ["/work/active"])

    def test_snapshot_session_fallback_and_unattributed_reconcile(self):
        with tempfile.TemporaryDirectory() as directory:
            events, state = Path(directory) / 'calls.db', Path(directory) / 'state.db'
            with closing(sqlite3.connect(state)) as conn, conn:
                conn.execute('CREATE TABLE sessions (id TEXT, parent_session_id TEXT, model_config TEXT, cwd TEXT, git_repo_root TEXT)')
                conn.execute('INSERT INTO sessions VALUES (?, NULL, NULL, ?, ?)', ('s1', '/new/work', '/new'))
            with closing(sqlite3.connect(events)) as conn, conn:
                store._ensure_schema(conn)
                for index, sid, path, kind in [(1, 's1', '/old', 'repository'), (2, 's1', None, None), (3, '', None, None)]:
                    conn.execute('INSERT INTO calls (event_id,ts,session_id,model,provider,outcome,recorded_at,input_tokens,total_tokens,project_path,project_kind) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                        (str(index), 100000, sid, 'm', 'test', 'ok', 100000, 1000, 1000, path, kind))
            book = Catalogue({'test': {'m': Rate(2, 4, .5, 3)}}, 'fixture', 'test', '', '1')
            kwargs = dict(state_db_path=state, now=100001, days=1, catalogue=book, include_previous=False)
            ordinary = build_analytics_report(events, **kwargs)
            report = build_analytics_report(events, project_data=True, **kwargs)
            self.assertEqual(report['totals'], ordinary['totals'])
            self.assertEqual(sum(row['calls'] for row in report['projects']), 3)
            self.assertEqual({row['path'] for row in report['projects']}, {'/old', '/new', ''})
            old = next(row for row in report['projects'] if row['path'] == '/old')
            self.assertEqual(old['sources'], {'snapshot': 1})
            selected = build_analytics_report(events, project_data=True, project_ids={old['id']}, **kwargs)
            self.assertEqual(selected['totals']['calls'], 1)
            self.assertEqual(selected['totals']['list_usd'], old['list_usd'])
            self.assertEqual(selected['project_months'][0]['calls'], 1)
            pair = {row['id'] for row in report['projects'] if row['id'] != 'unattributed'}
            two = build_analytics_report(events, project_data=True, project_ids=pair, **kwargs)
            self.assertEqual(two['totals']['calls'], 2)
            missing = build_analytics_report(events, project_data=True, project_ids={'unattributed'}, **kwargs)
            self.assertEqual(missing['totals']['calls'], 1)
            self.assertEqual(missing['projects'][0]['kind'], 'unattributed')

    def test_collector_persists_snapshot_and_later_workspace_change_does_not_rewrite_it(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.db'
            events = Path(directory) / 'usage.db'
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute('CREATE TABLE sessions (id TEXT, cwd TEXT, git_repo_root TEXT)')
                conn.execute('INSERT INTO sessions VALUES (?, ?, ?)', ('s', '/before', '/before'))
            with patch('wolfmark_ledger.db.default_db_path', return_value=path):
                record = collector._base_record('main', {'session_id':'s', 'api_request_id':'1', 'usage':{'input_tokens': 25}})
                record['outcome'] = 'ok'
                store.record(record, path=events, state_db_path=path)
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute("UPDATE sessions SET cwd='/after', git_repo_root='/after'")
            with closing(sqlite3.connect(events)) as conn, conn:
                self.assertEqual(conn.execute('SELECT project_path, project_kind, input_tokens FROM calls').fetchone(), ('/before','repository',25))
            store._WRITER.close()
            store._WRITER = store._WRITER_PATH = store._WRITER_GENERATION = None

    def test_distinct_paths_preserve_whitespace_and_selection_requires_project_data(self):
        first = _project_identity({'project_path':'/work/demo', 'project_kind':'repository'}, {})
        second = _project_identity({'project_path':'/work/demo ', 'project_kind':'repository'}, {})
        self.assertNotEqual(first[0], second[0])
        self.assertEqual(second[1], '/work/demo ')
        self.assertEqual(_project_identity({'project_path':'   ', 'project_kind':'directory'}, {})[0], 'unattributed')
        with self.assertRaises(ValueError):
            build_analytics_report(project_ids={first[0]})

    def test_endpoint_validates_selection_and_passes_exact_ids(self):
        from fastapi import HTTPException
        from dashboard import plugin_api
        with patch.object(plugin_api.members, 'route_arrangements_payload', return_value={}), \
             patch.object(plugin_api.members, 'route_kinds_payload', return_value={}), \
             patch.object(plugin_api, 'build_analytics_report', return_value={'ok': True}) as build:
            project = 'a' * 64
            self.assertEqual(plugin_api.projects(days=30, selected=project + ',unattributed'), {'ok': True})
            self.assertEqual(build.call_args.kwargs['project_ids'], {project, 'unattributed'})
            with self.assertRaises(HTTPException) as failure:
                plugin_api.projects(days=30, selected='invalid')
            self.assertEqual(failure.exception.status_code, 422)

    def test_callback_snapshot_is_optional_and_read_only(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.db'
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute('CREATE TABLE sessions (id TEXT, cwd TEXT, git_repo_root TEXT)')
                conn.execute('INSERT INTO sessions VALUES (?, ?, ?)', ('s', '/work/sub', '/work '))
            with patch('wolfmark_ledger.db.default_db_path', return_value=path):
                self.assertEqual(collector._project_snapshot('s'), ('/work ', 'repository'))
                self.assertEqual(_project_sessions(path)['s'], ('/work ', 'repository'))
                self.assertEqual(collector._project_snapshot('missing'), (None, None))

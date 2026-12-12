"""Recorded workspace and endpoint data stay raw in analytics and safe in digest Markdown.

Desktop Markdown and CSV exports are exercised in digest.test.mjs.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from wolfmark_ledger import collector, store
from wolfmark_ledger.analytics import build_analytics_report
from wolfmark_ledger.digest import build_digest
from wolfmark_ledger.membership import load_plan_catalogue
from wolfmark_ledger.pricing import Catalogue

CONTROLS = "".join(chr(code) for code in (*range(32), 127, *range(0x80, 0xA0)))
PLANS = load_plan_catalogue({
    "catalogue_version": "test.1",
    "plans": [{
        "id": "test.plus", "provider_family": "test", "name": "Test Plus",
        "price": {"amount": 20.0, "currency": "USD", "period": "month"},
        "entitlements": {"windows": [{
            "id": "monthly-credit", "label": "Monthly credit", "kind": "billing_cycle",
            "limit": "credit_value_usd", "amount": 100.0, "currency": "USD",
            "scope": "account"}]},
    }],
})


def _visible(code: int) -> str:
    return "\\x%02x" % code


def _raw_controls(text: str) -> list[str]:
    """C0, DEL and C1. Newline is the assembled file's line break."""
    return ["%02x" % ord(char) for char in text if char != "\n" and (
        ord(char) < 32 or 0x7F <= ord(char) <= 0x9F)]


class ProjectReportTerminalInjectionTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.dir = Path(self.scratch.name)
        self.events = self.dir / "usage.db"
        self.state = self.dir / "state.db"
        self.memberships = self.dir / "memberships.json"
        self.profiles = self.dir / "billing-profiles.json"
        self.addCleanup(self._close_writer)

    def _close_writer(self):
        writer = getattr(store, "_WRITER", None)
        if writer is not None:
            writer.close()
        store._WRITER = store._WRITER_PATH = store._WRITER_GENERATION = None

    def _record(self, session_id: str, **kwargs):
        with patch("wolfmark_ledger.db.default_db_path", return_value=self.state), \
             patch.object(store, "event_db_path", return_value=self.events):
            collector._post_api_request(
                session_id=session_id, api_request_id=session_id,
                usage={"input_tokens": 10, "output_tokens": 5}, **kwargs)

    def test_digest_escapes_controls_from_workspace_and_endpoint(self):
        snap = f"/snap/real{CONTROLS}evil"
        live = f"/live/real{CONTROLS}evil"
        model = f"demo{CONTROLS}name"
        provider = f"route{CONTROLS}id"
        with closing(sqlite3.connect(self.state)) as conn, conn:
            conn.execute("CREATE TABLE sessions (id TEXT, cwd TEXT, git_repo_root TEXT)")
            conn.execute("INSERT INTO sessions VALUES (?, ?, ?)", ("snap", "/other", snap))
        # No session row yet: this call stores an empty project snapshot.
        self._record("live", model=model, provider=provider)
        with closing(sqlite3.connect(self.state)) as conn, conn:
            conn.execute("INSERT INTO sessions VALUES (?, ?, ?)", ("live", live, None))
        # The snapshot is taken from the session at completion and stored on the call.
        self._record("snap", model=model, provider=provider)
        self._close_writer()

        now = time.time() + 5
        book = Catalogue({}, "fixture", "test", "", "1")
        report = build_analytics_report(
            self.events, state_db_path=self.state, now=now, days=30, catalogue=book,
            include_previous=False, project_data=True)
        payload = json.loads(json.dumps(report))
        paths = {row["path"] for row in payload["projects"]}
        self.assertEqual(paths, {snap, live})
        self.assertEqual(payload["by_model"][0]["model"], model)
        self.assertEqual(payload["by_model"][0]["provider"], provider)

        digest = build_digest(
            now=now, days=30, lang="en", event_db_path=self.events,
            state_db_path=self.state, membership_path=self.memberships, plans=PLANS,
            profiles_path=self.profiles, catalogue=book)
        text = digest["markdown"]
        for marker in ("demo", "name", "route", "id", "/snap/real", "/live/real", "evil"):
            self.assertIn(marker, text)
        self.assertEqual(_raw_controls(text), [])
        for char in CONTROLS:
            self.assertIn(_visible(ord(char)), text)

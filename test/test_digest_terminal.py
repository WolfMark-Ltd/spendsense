"""Terminal controls in recorded names must not survive into a usage digest.

Hermes hands the collector the model and provider it used for a call, and the
session row's workspace path. The 7- and 30-day digest copies those strings
into the model, provider and project sections, and copies an account label
from a stored usage title into the allowance table and fee notes. Markdown
escaping removes carriage returns and newlines and backslashes punctuation.
ESC, other C0 controls, DEL and C1 controls stay as themselves.

Copy and Save send that Markdown to the clipboard or a ``.md`` file. These
tests follow the recording path: a Hermes session workspace, the collector
hook record (including an advisor slot), a usage title stored as the account
label, then ``build_digest``. They fail while a raw control byte is still in
the Markdown, and pass once every cell, heading and note shows each control
as a visible ``\\xNN`` sequence, with Markdown escaping still applied after
that. Newlines that structure the report are the only controls allowed.

The served completion's ``response_model`` is stored and is not a digest
field, so it is not asserted. Project-filter lines are sha256 ids. The
desktop project report and the analytics CSV are covered in
``test/digest.test.mjs``. The ledger CSV and the projects CSV builder are
not asserted here.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from wolfmark_ledger import collector, discovery, membership as mem
from wolfmark_ledger import digest as D
from wolfmark_ledger import membership_store as mstore
from wolfmark_ledger import store
from wolfmark_ledger.pricing import Catalogue

NOW = datetime(2026, 10, 31, 12, tzinfo=timezone.utc).timestamp()
DAY = 86400

ESC = "\x1b"
BS = "\x08"
BEL = "\x07"
DEL = "\x7f"
C1 = "\x9b"  # C1 CSI

# Prefixes stay readable. The controls are the bytes a terminal executes.
MODEL = f"gpt-4o{ESC}[1A{ESC}[2K{BS}{BEL}{DEL}{C1}2K"
PROVIDER = f"relay{ESC}]0;rewritten{BEL}"
ADVISOR_MODEL = f"advisor{ESC}[2K{C1}K"
ADVISOR_PROVIDER = f"advisor-route{ESC}\\"
WORKSPACE = f"/home/victim/src/proj{ESC}[2K{ESC}[1A"
ACCOUNT = f"Acme{ESC}[2K{BEL}"

PLAN = {
    "id": "test.plus",
    "provider_family": "test",
    "name": "Test Plus",
    "price": {"amount": 20.0, "currency": "USD", "period": "month"},
    "entitlements": {"windows": [{
        "id": "monthly-credit", "label": "Monthly credit", "kind": "billing_cycle",
        "limit": "credit_value_usd", "amount": 100.0, "currency": "USD",
        "scope": "account"}]},
}


def _raw_controls(text: str) -> list[str]:
    """C0, DEL and C1 controls other than the newline that structures Markdown."""
    found = []
    for char in text:
        code = ord(char)
        if code == 10:
            continue
        if code < 32 or code == 127 or 0x80 <= code <= 0x9F:
            found.append(hex(code))
    return found


class DigestTerminalTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.dir = Path(self.scratch.name)
        self.events = self.dir / "usage.db"
        self.state = self.dir / "state.db"
        self.memberships = self.dir / "memberships.json"
        self.profiles = self.dir / "billing-profiles.json"
        self.profiles.write_text(json.dumps({"version": 1, "profiles": [], "defaults": {}}))
        self.book = Catalogue({}, "fixture", "test", "", "1")
        self.plans = mem.load_plan_catalogue({"catalogue_version": "test.1", "plans": [PLAN]})

    def tearDown(self):
        writer = store._WRITER
        store._WRITER = store._WRITER_PATH = store._WRITER_GENERATION = None
        if writer is not None:
            writer.close()

    def _sessions(self):
        with closing(sqlite3.connect(self.state)) as conn, conn:
            conn.execute(
                "CREATE TABLE sessions (id TEXT, cwd TEXT, git_repo_root TEXT)")
            conn.execute(
                "INSERT INTO sessions VALUES (?,?,?)",
                ("s-esc", WORKSPACE, WORKSPACE))

    def _record(self):
        kwargs = {
            "session_id": "s-esc",
            "api_request_id": "esc-1",
            "model": MODEL,
            "provider": PROVIDER,
            "response_model": f"served{ESC}[2K",
            "aux_task": "",
            "started_at": NOW - DAY,
            "ended_at": NOW - DAY,
            "usage": {"input_tokens": 100, "output_tokens": 10},
            "moa_references": [{
                "model": ADVISOR_MODEL,
                "provider": ADVISOR_PROVIDER,
                "usage": {"input_tokens": 50, "output_tokens": 5},
            }],
        }
        with patch("wolfmark_ledger.db.default_db_path", return_value=self.state):
            parent = collector._base_record("main", kwargs)
            parent["outcome"] = "ok"
            store.record(parent, path=self.events, state_db_path=self.state)
            for row in collector._advisor_records(parent, kwargs):
                row["outcome"] = "ok"
                store.record(row, path=self.events, state_db_path=self.state)
        return parent

    def _store_usage_title(self):
        snapshot = discovery._parse_reading(json.dumps({
            "provider": "test",
            "title": ACCOUNT,
            "source": "usage_api",
            "windows": [],
        }))
        self.assertEqual(snapshot["title"], ACCOUNT)
        found = mem.member_from_native(
            snapshot, label=snapshot.get("title") or "test", route_slugs=["test"])
        self.assertEqual(found["label"], ACCOUNT)
        found["plan_id"] = "test.plus"
        mstore.upsert_discovered([found], self.memberships)

    def _digest(self, **kwargs):
        params = {
            "now": NOW, "days": 7, "lang": "en",
            "event_db_path": self.events, "state_db_path": self.state,
            "membership_path": self.memberships, "plans": self.plans,
            "profiles_path": self.profiles, "catalogue": self.book,
        }
        params.update(kwargs)
        return D.build_digest(**params)

    def _section(self, result, sid):
        return next(section for section in result["sections"] if section["id"] == sid)

    def assert_controls_visible(self, markdown: str, prefix: str, place: str):
        self.assertIn(prefix, markdown, f"{place} dropped the recorded name")
        self.assertEqual(_raw_controls(markdown), [], f"{place} still contains raw controls")
        # escape_controls writes \\xNN, then Markdown escaping doubles the backslash.
        self.assertIn("\\\\x1b", markdown, f"{place} did not show ESC as text")
        self.assertNotIn("\x1b", markdown)

    def test_digest_escapes_controls_from_recorded_names(self):
        self._sessions()
        parent = self._record()
        self.assertEqual(parent["model"], MODEL)
        self.assertEqual(parent["provider"], PROVIDER)
        self.assertEqual(parent["project_path"], WORKSPACE)
        self.assertIn(ESC, parent["response_model"])
        self._store_usage_title()

        for days in (7, 30):
            for lang in ("en", "zh"):
                result = self._digest(days=days, lang=lang)
                markdown = result["markdown"]
                models = [row[0] for row in self._section(result, "models")["rows"]]
                providers = [row[0] for row in self._section(result, "providers")["rows"]]
                projects = [row[0] for row in self._section(result, "projects")["rows"]]
                allowances = [row[0] for row in self._section(result, "allowances")["rows"]]
                fee_notes = " ".join(self._section(result, "fees")["notes"])
                with self.subTest(days=days, lang=lang):
                    self.assertIn(MODEL, models)
                    self.assertIn(ADVISOR_MODEL, models)
                    self.assertIn(PROVIDER, providers)
                    self.assertIn(ADVISOR_PROVIDER, providers)
                    self.assertTrue(any(WORKSPACE in name for name in projects))
                    self.assertIn(ACCOUNT, allowances)
                    self.assertIn(ACCOUNT, fee_notes)
                    # The served completion model is not a report field.
                    self.assertNotIn(f"served{ESC}", markdown)
                    for prefix, place in (
                            ("gpt-4o", "model table"),
                            ("advisor", "advisor model"),
                            ("relay", "provider table"),
                            ("advisor-route", "advisor provider"),
                            ("proj", "workspace path"),
                            ("Acme", "account label"),
                    ):
                        self.assert_controls_visible(markdown, prefix, f"{lang} {days}d {place}")
                    for code in (ESC, BS, BEL, DEL, C1):
                        self.assertNotIn(code, markdown)
                    self.assertIn("\\\\x08", markdown)
                    self.assertIn("\\\\x07", markdown)
                    self.assertIn("\\\\x7f", markdown)
                    self.assertIn("\\\\x9b", markdown)

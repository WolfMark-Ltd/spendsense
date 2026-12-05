"""Bare web and email addresses in recorded names must stay literal text.

GitHub-flavored Markdown autolinks ``http://``, ``https://``, ``www.`` and
email addresses when they sit at the start of a line, after whitespace, or
after ``*``, ``_``, ``~`` or ``(``. The usage digest writes model ids,
provider ids, workspace paths and account labels into table cells and notes
after punctuation escaping that leaves those addresses intact. Copy and Save
on the reports page send that Markdown to the clipboard or a ``.md`` file.

These tests follow the recording path: a Hermes session workspace, the
collector hook record, a provider usage title stored as the account label,
then ``build_digest``. They fail while those addresses are still autolinkable
and pass once every cell, note and line breaks the scheme colon, the ``www.``
prefix and the at-sign without dropping the original text.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch

from cmarkgfm import github_flavored_markdown_to_html
from wolfmark_ledger import collector, discovery, membership as mem
from wolfmark_ledger import digest as D
from wolfmark_ledger import membership_store as mstore
from wolfmark_ledger import store
from wolfmark_ledger.pricing import Catalogue, Rate

NOW = datetime(2026, 10, 31, 12, tzinfo=timezone.utc).timestamp()
DAY = 86400

MODEL_URL = "https://model.example/phish"
PROVIDER_URL = "http://provider.example/bill"
MODEL_EMAIL = "owner@model.example"
MODEL_WWW = "www.model.example"
ACCOUNT_URL = "https://account.example/phish"
WORKSPACE_WWW = "/home/victim/src/www.workspace.example"
WORKSPACE_EMAIL = "/home/victim/notes/owner@workspace.example"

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


def _visible(markdown: str) -> str:
    return markdown.replace("\\", "").replace("<!-- -->", "")


class _RenderedHtml(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tags: list[str] = []
        self.text: list[str] = []

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)

    def handle_data(self, data):
        self.text.append(data)


class DigestAutolinkTests(unittest.TestCase):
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
                ("s-www", WORKSPACE_WWW, WORKSPACE_WWW))
            conn.execute(
                "INSERT INTO sessions VALUES (?,?,?)",
                ("s-mail", WORKSPACE_EMAIL, None))

    def _record(self, *, session_id, model, provider, request_id, advisors=None):
        kwargs = {
            "session_id": session_id,
            "api_request_id": request_id,
            "model": model,
            "provider": provider,
            "aux_task": "",
            "started_at": NOW - DAY,
            "ended_at": NOW - DAY,
            "usage": {"input_tokens": 100, "output_tokens": 10},
        }
        if advisors:
            kwargs["moa_references"] = advisors
        with patch("wolfmark_ledger.db.default_db_path", return_value=self.state):
            parent = collector._base_record("main", kwargs)
            parent["outcome"] = "ok" if parent["total_tokens"] > 0 else "missing_usage"
            store.record(parent, path=self.events, state_db_path=self.state)
            for row in collector._advisor_records(parent, kwargs):
                row["outcome"] = "ok"
                store.record(row, path=self.events, state_db_path=self.state)
        return parent

    def _store_usage_title(self, title=ACCOUNT_URL):
        """Same label assignment discovery uses for a Hermes usage reading."""
        snapshot = discovery._parse_reading(json.dumps({
            "provider": "test",
            "title": title,
            "source": "usage_api",
            "windows": [],
        }))
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot["title"], title)
        found = mem.member_from_native(
            snapshot, label=snapshot.get("title") or "test", route_slugs=["test"])
        self.assertEqual(found["label"], title)
        # The owner can confirm a plan later. Discovery already stored the
        # provider title, and confirming a plan does not replace that label.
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

    def assert_literal_address(self, markdown, address, place):
        self.assertNotIn(address, markdown, f"{place} still autolinks {address}")
        self.assertNotRegex(markdown, r"https?://")
        self.assertNotRegex(markdown, r"(?<!\\)www\.")
        if "@" in address:
            self.assertIn("@<!-- -->", markdown)
        self.assertIn(address, _visible(markdown),
                      f"{place} dropped {address} instead of keeping it as text")

    def test_digest_breaks_autolinks_from_recorded_names(self):
        self._sessions()
        www_parent = self._record(
            session_id="s-www", model=MODEL_URL, provider=PROVIDER_URL,
            request_id="www",
            advisors=[{
                "model": MODEL_WWW,
                "provider": PROVIDER_URL,
                "usage": {"input_tokens": 50, "output_tokens": 5},
            }])
        self.assertEqual(www_parent["project_path"], WORKSPACE_WWW)
        self.assertEqual(www_parent["model"], MODEL_URL)
        self.assertEqual(www_parent["provider"], PROVIDER_URL)
        mail_parent = self._record(
            session_id="s-mail", model=MODEL_EMAIL, provider=PROVIDER_URL,
            request_id="mail")
        self.assertEqual(mail_parent["project_path"], WORKSPACE_EMAIL)
        self.assertEqual(mail_parent["project_kind"], "directory")
        self._store_usage_title()

        result = self._digest()
        markdown = result["markdown"]
        models = [row[0] for row in self._section(result, "models")["rows"]]
        providers = [row[0] for row in self._section(result, "providers")["rows"]]
        projects = [row[0] for row in self._section(result, "projects")["rows"]]
        allowances = [row[0] for row in self._section(result, "allowances")["rows"]]
        fee_notes = " ".join(self._section(result, "fees")["notes"])

        # Structured sections keep the recorded text for the in-app preview.
        # The exported Markdown is what Copy and Save send to a viewer.
        self.assertIn(MODEL_URL, models)
        self.assertIn(MODEL_EMAIL, models)
        self.assertIn(MODEL_WWW, models)
        self.assertIn(PROVIDER_URL, providers)
        self.assertTrue(any(WORKSPACE_WWW in name for name in projects))
        self.assertTrue(any(WORKSPACE_EMAIL in name for name in projects))
        self.assertIn(ACCOUNT_URL, allowances)
        self.assertIn(ACCOUNT_URL, fee_notes)

        for address, place in (
                (MODEL_URL, "model table"),
                (MODEL_EMAIL, "model table"),
                (MODEL_WWW, "advisor model table"),
                (PROVIDER_URL, "provider table"),
                (WORKSPACE_WWW, "workspace path"),
                (WORKSPACE_EMAIL, "workspace email path"),
                (ACCOUNT_URL, "account label"),
        ):
            self.assert_literal_address(markdown, address, place)

        # Chinese fee notes put the account label at the start of the line,
        # which is an autolink boundary even without a preceding word.
        zh = self._digest(lang="zh")["markdown"]
        self.assert_literal_address(zh, ACCOUNT_URL, "chinese fee note")
        self.assert_literal_address(zh, MODEL_URL, "chinese model table")
        self.assert_literal_address(zh, MODEL_EMAIL, "chinese model table")
        self.assert_literal_address(zh, PROVIDER_URL, "chinese provider table")
        self.assert_literal_address(zh, WORKSPACE_WWW, "chinese workspace path")
        self.assert_literal_address(zh, WORKSPACE_EMAIL, "chinese workspace path")

    def test_chinese_fee_note_starting_with_at_survives_gfm_block_rendering(self):
        self._sessions()
        self._record(
            session_id="s-www", model=MODEL_URL, provider=PROVIDER_URL,
            request_id="www",
            advisors=[{
                "model": MODEL_WWW,
                "provider": PROVIDER_URL,
                "usage": {"input_tokens": 50, "output_tokens": 5},
            }])
        self._record(
            session_id="s-mail", model=MODEL_EMAIL, provider=PROVIDER_URL,
            request_id="mail")
        label = "@a.b <img src=//example.test/pixel>"
        self._store_usage_title(title=label)

        markdown = self._digest(lang="zh")["markdown"]
        self.assertIn("> @<!-- -->a.b", markdown)
        rendered = _RenderedHtml()
        rendered.feed(github_flavored_markdown_to_html(markdown))

        self.assertIn(label, "".join(rendered.text))
        self.assertNotIn("img", rendered.tags)
        self.assertNotIn("a", rendered.tags)

    def test_unicode_scheme_lookalikes_match_ascii_javascript_rules(self):
        value = "http\u017f://model.example/phish"
        markdown = D._escape(value)
        self.assertEqual(markdown, value)

        rendered = _RenderedHtml()
        rendered.feed(github_flavored_markdown_to_html(markdown))
        self.assertIn(value, "".join(rendered.text))
        self.assertNotIn("a", rendered.tags)

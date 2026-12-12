"""Project and usage reports must not carry terminal controls into Copy or Save.

A workspace path is recorded from the Hermes session, and a custom endpoint's
model id and provider are recorded from the completion hook. Projects and the
usage digest then put those strings into Markdown that Copy and Save write
unchanged, and the projects CSV and model explorer CSV write the same strings.
C0 and C1 controls, including ESC, are still raw bytes. These tests fail while
that is true and pass once every such character is written as a visible
``\\xNN`` escape (the same form as ``terminal_text.escape_controls``) after
project-name and model-display formatting. Newline stays the line break of the
assembled file. The Desktop ledger CSV is not covered.
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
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

ROOT = Path(__file__).resolve().parent.parent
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

    def test_copy_save_and_csv_escape_controls_from_workspace_and_endpoint(self):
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
        rendered = self._render_desktop(payload)
        texts = {
            "digest markdown": digest["markdown"],
            "project markdown": rendered["markdown"],
            "projects csv": rendered["projectsCsv"],
            "explorer csv": rendered["explorerCsv"],
        }
        for label, text in texts.items():
            with self.subTest(export=label):
                if label == "projects csv":
                    self.assertIn("/snap/real", text)
                    self.assertIn("/live/real", text)
                    self.assertIn("evil", text)
                elif label == "explorer csv":
                    self.assertIn("demo", text)
                    self.assertIn("name", text)
                    self.assertIn("route", text)
                    self.assertIn("id", text)
                else:
                    folded = text.lower() if label == "project markdown" else text
                    self.assertIn("demo", folded)
                    self.assertIn("name", text)
                    self.assertIn("route", text)
                    self.assertIn("id", text)
                    self.assertIn("/snap/real", text)
                    self.assertIn("/live/real", text)
                    self.assertIn("evil", text)
                self.assertEqual(_raw_controls(text), [], label)
                missing = [_visible(ord(char)) for char in CONTROLS if _visible(ord(char)) not in text]
                self.assertEqual(missing, [], label)

    def _render_desktop(self, payload: dict) -> dict[str, str]:
        payload_path = self.dir / "payload.json"
        script_path = self.dir / "render.mjs"
        payload_path.write_text(json.dumps(payload), encoding="utf-8")
        script_path.write_text(_RENDER_JS, encoding="utf-8")
        completed = subprocess.run(
            ["node", str(script_path), str(payload_path), str(ROOT / "desktop" / "plugin.js")],
            cwd=ROOT, capture_output=True, text=True, timeout=30)
        if completed.returncode != 0:
            raise AssertionError(completed.stderr or completed.stdout)
        return json.loads(completed.stdout)


_RENDER_JS = r"""
import { readFileSync, writeFileSync } from 'node:fs'
import { dirname } from 'node:path'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'

const src = readFileSync(process.argv[3], 'utf8')
const stub = `
const atom = v => { let s = v; return { get: () => s, set: n => { s = n }, listen: () => () => {} } }
const gatewayActivationEpoch = () => 1
const computed = (stores, cb) => {
  const list = Array.isArray(stores) ? stores : [stores]
  return { get: () => cb(...list.map(s => s.get())), listen: () => () => {} }
}
const noop = () => null
const Badge = noop, Button = noop, Codicon = noop, SegmentedControl = noop, Tip = noop
const cn = (...a) => a.filter(Boolean).join(' ')
const host = { state: { focusedSessionId: { get: () => null, listen: () => () => {} }, focusedStoredSessionId: { get: () => null, listen: () => () => {} }, profile: { get: () => '' }, focusedSessionProfile: { get: () => '' } }, notify() {}, navigate() {}, request: async () => null }
const useEffect = noop, useState = v => [v, noop]
const useRef = initial => ({ current: initial })
const queryClient = { fetchQuery: async q => q.queryFn(), getQueryData: () => null }
const usePluginI18n = noop, useQuery = noop, useValue = noop
const jsx = noop, jsxs = noop
`
const body = src
  .replace(/import \{[\s\S]*?\} from '@hermes\/plugin-sdk'\n/, stub)
  .replace(/import \{[^}]*\} from 'react'\n/, '')
  .replace(/import \{ jsx, jsxs \} from 'react\/jsx-runtime'\n/, '')
  + '\nexport const __terminalProbe = { downloadProjectsCsv, projectName }\n'
const dir = dirname(process.argv[2])
const file = join(dir, 'plugin.mjs')
writeFileSync(file, body)
const loaded = await import(pathToFileURL(file).href)
const S = loaded.__test
const probe = loaded.__terminalProbe
const data = JSON.parse(readFileSync(process.argv[2], 'utf8'))
const en = S.I18N.en
const t = (key, ...args) => {
  const value = en[key]
  return typeof value === 'function' ? value(...args) : value
}
const report = S.projectReport(data, 30, t)
const captured = []
// Blob URLs are stubs. Run their cleanup immediately.
globalThis.setTimeout = callback => callback()
globalThis.Blob = class Blob { constructor(parts) { captured.push(parts.map(part => String(part)).join('')) } }
globalThis.URL = { createObjectURL() { return 'blob:project-report' }, revokeObjectURL() {} }
globalThis.document = {
  createElement() { return { click() {}, remove() {} } },
  body: { appendChild() {} }
}
probe.downloadProjectsCsv(data, t)
if (captured.length !== 1) throw new Error('projects CSV was not built')
const explorer = S.analyticsExplorerCsv(data.by_model || [])
process.stdout.write(JSON.stringify({
  markdown: report.markdown,
  projectsCsv: captured[0],
  explorerCsv: explorer
}))
"""

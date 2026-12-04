"""Native usage readings must be rejected once they pass a fixed bound.

``hermes usage --json`` prints a normalised document. Provider responses can
place an unbounded string in that document: Codex ``plan_type`` becomes
``plan``, OpenRouter ``limit_reset`` becomes a window ``detail``, and
Anthropic ``extra_usage.currency`` becomes a ``details`` entry (Hermes
0.23.5, ``agent/account_usage.py`` and ``hermes_cli/subcommands/usage.py``).
The dashboard reads that document through ``discovery.native_snapshot``,
which captures the child process's entire standard output.

These tests drive a real child process that performs those copies, then call
the same helpers the membership, discovery and allowance-weather routes call.
They fail while an oversized reading is parsed, cached, stored or copied
into the response. A reading inside the bound still comes through.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import tracemalloc
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from wolfmark_ledger import discovery
from wolfmark_ledger import allowance_weather
from wolfmark_ledger import membership as mem
from wolfmark_ledger import membership_api as api
from wolfmark_ledger import membership_store as store
from wolfmark_ledger.news import FEED_MAX_BYTES

# The news and plans feeds already stop at this size. Usage stdout must too.
STDOUT_MAX_BYTES = FEED_MAX_BYTES
# Built-in fetchers emit at most four windows. The dashboard copy must not
# grow with whatever the document contains.
MAX_WINDOWS = 16
# A plan name, window label or detail is a short display string.
MAX_TEXT = 1024

# Peak Python allocations allowed while reading one probe. A cap that stops
# at STDOUT_MAX_BYTES stays under this. Reading the whole stream does not.
PEAK_BYTES = STDOUT_MAX_BYTES + 512 * 1024
# Large enough that retaining it, not merely touching the cap, exceeds PEAK_BYTES.
OVERSIZE_TEXT = 2 * 1024 * 1024


_HERMES = r"""#!/usr/bin/env python3
# Stand-in for `hermes usage --json` at Hermes 0.23.5.
# The copies match agent/account_usage.py and hermes_cli/subcommands/usage.py:
# the raw body is parsed, then only the normalised document is printed.
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _title_case_slug(value):
    cleaned = str(value or "").strip()
    return cleaned.replace("_", " ").replace("-", " ").title() if cleaned else None


def _document(provider, source, windows, details, plan=None):
    return {
        "provider": provider,
        "source": source,
        "title": "Account limits",
        "plan": plan,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "windows": windows,
        "details": details,
        "unavailable_reason": None,
    }


def _from_openrouter(payload):
    credits = payload.get("credits") or {}
    key_data = payload.get("key") or {}
    balance = float(credits.get("total_credits") or 0.0) - float(credits.get("total_usage") or 0.0)
    details = [f"Credits balance: ${max(0.0, balance):.2f}"]
    windows = []
    limit, limit_remaining = key_data.get("limit"), key_data.get("limit_remaining")
    limit_reset = str(key_data.get("limit_reset") or "").strip()
    if (_is_num(limit) and float(limit) > 0 and _is_num(limit_remaining)
            and 0 <= float(limit_remaining) <= float(limit)):
        limit_value, remaining_value = float(limit), float(limit_remaining)
        detail_parts = [
            f"${remaining_value:.2f} of ${limit_value:.2f} remaining",
            *([f"resets {limit_reset}"] if limit_reset else []),
        ]
        windows.append({
            "label": "API key quota",
            "used_percent": ((limit_value - remaining_value) / limit_value) * 100,
            "resets_at": None,
            "detail": " \u2022 ".join(detail_parts),
        })
    return _document("openrouter", "credits_api", windows, details)


def _from_codex(payload):
    return _document(
        "openai-codex", "usage_api", [], [],
        plan=_title_case_slug(payload.get("plan_type")),
    )


def _from_anthropic(payload):
    extra = payload.get("extra_usage") or {}
    details = []
    used_credits, monthly_limit = extra.get("used_credits"), extra.get("monthly_limit")
    if extra.get("is_enabled") and _is_num(used_credits) and _is_num(monthly_limit):
        details.append(
            f"Extra usage: {used_credits:.2f} / {monthly_limit:.2f} "
            f"{extra.get('currency') or 'USD'}"
        )
    return _document("anthropic", "oauth_usage_api", [], details)


def _from_document(payload):
    windows = []
    for window in payload.get("windows") or []:
        windows.append({
            "label": window.get("label"),
            "used_percent": window.get("used_percent"),
            "resets_at": window.get("resets_at"),
            "detail": window.get("detail"),
        })
    return _document(
        str(payload.get("provider") or "openrouter"),
        str(payload.get("source") or "usage_api"),
        windows,
        [str(item) for item in (payload.get("details") or [])],
        plan=payload.get("plan"),
    )


builders = {
    "openrouter": _from_openrouter,
    "codex": _from_codex,
    "anthropic": _from_anthropic,
    "document": _from_document,
}
payload = json.loads(Path(os.environ["USAGE_BODY"]).read_text(encoding="utf-8"))
text = json.dumps(builders[os.environ["USAGE_KIND"]](payload), indent=2)
sys.stdout.write(text)
sys.stdout.flush()
if os.environ.get("USAGE_HOLD") == "1":
    time.sleep(30)
"""


class UsageStdoutBoundTest(unittest.TestCase):
    def setUp(self) -> None:
        discovery._CACHE.clear()
        discovery._SUPPORT_CACHE.clear()
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(discovery._CACHE.clear)
        self.addCleanup(discovery._SUPPORT_CACHE.clear)
        root = Path(self.tmp.name)
        self.home = root / "hermes"
        self.home.mkdir()
        self.store = root / "memberships.json"
        self.data = root / "data"
        self.data.mkdir()
        self.profiles = root / "billing-profiles.json"
        self.events = root / "missing-events.db"
        self.body = root / "body.json"
        self.script = root / "hermes.py"
        self.script.write_text(_HERMES)
        self._real_run_usage = discovery._run_usage
        self._env_keys = ("USAGE_BODY", "USAGE_KIND", "USAGE_HOLD")

    def tearDown(self) -> None:
        for key in self._env_keys:
            os.environ.pop(key, None)

    def _body(self, payload: dict, kind: str, *, hold: bool = False) -> None:
        self.body.write_text(json.dumps(payload), encoding="utf-8")
        os.environ["USAGE_BODY"] = str(self.body)
        os.environ["USAGE_KIND"] = kind
        if hold:
            os.environ["USAGE_HOLD"] = "1"
        else:
            os.environ.pop("USAGE_HOLD", None)

    def _probe(self, provider: str, *, timeout: float = discovery.PROBE_TIMEOUT):
        with mock.patch.object(discovery, "_hermes_binary", return_value=str(self.script)), \
             mock.patch.object(discovery, "_run_usage", side_effect=self._run_fake_hermes):
            return discovery.native_snapshot(provider, home=self.home, timeout=timeout,
                                              cache_seconds=discovery.CACHE_SECONDS)

    def _run_fake_hermes(self, argv, *, timeout, env):
        return self._real_run_usage([sys.executable, str(self.script), *argv[1:]],
                                    timeout=timeout, env=env)

    def _seed(self, family: str) -> None:
        account = mem.member_from_native({"provider": family, "plan": None})
        store.save_account(account, self.store)

    def _accounts(self):
        with mock.patch.object(discovery, "_hermes_binary", return_value=str(self.script)), \
             mock.patch.object(discovery, "_run_usage", side_effect=self._run_fake_hermes):
            return api.accounts_payload(native=True, path=self.store, home=self.home,
                                        data_dir=self.data)

    def _discover(self):
        (self.home / "auth.json").write_text(json.dumps({
            "credential_pool": {os.environ["USAGE_KIND"] if os.environ["USAGE_KIND"] != "document"
                                else "openrouter": [{"label": "device"}]}
        }))
        # document-mode readings are for the family named in the document.
        kind = os.environ["USAGE_KIND"]
        if kind == "document":
            family = json.loads(self.body.read_text())["provider"]
            (self.home / "auth.json").write_text(json.dumps({
                "credential_pool": {family: [{"label": "device"}]}
            }))
        with mock.patch.object(discovery, "_hermes_binary", return_value=str(self.script)), \
             mock.patch.object(discovery, "_run_usage", side_effect=self._run_fake_hermes):
            return api.discover_payload(include_native=True, path=self.store, home=self.home,
                                        data_dir=self.data)

    def _weather(self):
        with mock.patch.object(discovery, "_hermes_binary", return_value=str(self.script)), \
             mock.patch.object(discovery, "_run_usage", side_effect=self._run_fake_hermes):
            return allowance_weather.build_weather_report(
                native=True, membership_path=self.store, home=self.home,
                event_db_path=self.events, profiles_path=self.profiles, data_dir=self.data)

    def _cached(self) -> str:
        return json.dumps([value for _stamp, value in discovery._CACHE.values()])

    def test_a_short_openrouter_reading_is_kept(self) -> None:
        self._body({
            "credits": {"total_credits": 10, "total_usage": 1},
            "key": {"limit": 10, "limit_remaining": 4, "limit_reset": "daily"},
        }, "openrouter")
        result = self._probe("openrouter")
        self.assertEqual(result["state"], "ok")
        detail = result["snapshot"]["windows"][0]["detail"]
        self.assertIn("resets daily", detail)
        self.assertLess(len(detail), MAX_TEXT)

    def test_an_oversize_stream_is_stopped_before_the_probe_timeout(self) -> None:
        # The child prints a document larger than the cap and then holds the
        # pipe open. The probe has to stop that process. Waiting out the
        # probe timeout, or retaining the tail, keeps the reading.
        reset = "q" * OVERSIZE_TEXT
        self._body({
            "credits": {"total_credits": 10, "total_usage": 1},
            "key": {"limit": 10, "limit_remaining": 4, "limit_reset": reset},
        }, "openrouter", hold=True)
        tracemalloc.start()
        started = time.monotonic()
        try:
            result = self._probe("openrouter", timeout=5)
            elapsed = time.monotonic() - started
            _current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertLess(elapsed, 2.0)
        self.assertLess(peak, PEAK_BYTES)
        self.assertNotEqual(result["state"], "ok")
        self.assertIsNone(result["snapshot"])
        self.assertNotIn("q" * (MAX_TEXT + 1), self._cached())

    def test_a_completed_oversize_document_is_not_retained(self) -> None:
        reset = "q" * OVERSIZE_TEXT
        self._body({
            "credits": {"total_credits": 10, "total_usage": 1},
            "key": {"limit": 10, "limit_remaining": 4, "limit_reset": reset},
        }, "openrouter")
        tracemalloc.start()
        try:
            result = self._probe("openrouter")
            _current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertLess(peak, PEAK_BYTES)
        self.assertNotEqual(result["state"], "ok")
        self.assertIsNone(result["snapshot"])
        self.assertNotIn("q" * (MAX_TEXT + 1), self._cached())

    def test_membership_accounts_drop_an_oversize_detail(self) -> None:
        # GET /membership/accounts?native=true
        self._seed("openrouter")
        self._body({
            "credits": {"total_credits": 10, "total_usage": 1},
            "key": {"limit": 10, "limit_remaining": 4, "limit_reset": "q" * (MAX_TEXT + 1)},
        }, "openrouter")
        payload = self._accounts()
        rendered = json.dumps(payload)
        self.assertNotIn("q" * (MAX_TEXT + 1), rendered)
        self.assertNotIn("q" * (MAX_TEXT + 1), self._cached())
        for card in payload["accounts"]:
            for window in (card.get("quota") or {}).get("windows") or []:
                self.assertLessEqual(len(str(window.get("detail") or "")), MAX_TEXT)
                self.assertLessEqual(len(str(window.get("label") or "")), MAX_TEXT)

    def test_discovery_does_not_store_an_oversize_plan(self) -> None:
        # POST /membership/discover?native=true writes the discovered account.
        # The plan string must not land in the store or the response.
        plan = "x" * (MAX_TEXT + 1)
        self._body({"plan_type": plan, "rate_limit": {}}, "codex")
        (self.home / "auth.json").write_text(json.dumps({
            "credential_pool": {"openai-codex": [{"label": "device"}]}
        }))
        payload = self._discover()
        self.assertIsInstance(payload, dict)
        stored = self.store.read_text(encoding="utf-8") if self.store.exists() else ""
        self.assertNotIn("x" * MAX_TEXT, stored.lower())
        self.assertNotIn("x" * MAX_TEXT, self._cached().lower())
        if payload is not None:
            rendered = json.dumps(payload).lower()
            self.assertNotIn("x" * MAX_TEXT, rendered)
            for card in payload.get("accounts") or []:
                self.assertLessEqual(len(str(card.get("plan_hint") or "")), MAX_TEXT)
                self.assertLessEqual(len(str(card.get("label") or "")), MAX_TEXT)

    def test_an_oversize_currency_detail_is_removed_but_reading_is_kept(self) -> None:
        currency = "c" * (MAX_TEXT + 1)
        self._body({
            "extra_usage": {"is_enabled": True, "used_credits": 1.0,
                            "monthly_limit": 5.0, "currency": currency},
        }, "anthropic")
        result = self._probe("anthropic")
        self.assertEqual(result["state"], "ok")
        self.assertIsNotNone(result["snapshot"])
        self.assertEqual(result["snapshot"]["details"], [])
        self.assertNotIn("c" * (MAX_TEXT + 1), self._cached())

    def test_allowance_weather_drops_an_oversize_window_label(self) -> None:
        # GET /allowance/weather?native=true
        self._seed("openrouter")
        label = "L" * (MAX_TEXT + 1)
        self._body({
            "provider": "openrouter",
            "windows": [{"label": label, "used_percent": 10, "resets_at": None, "detail": "short"}],
            "details": [],
        }, "document")
        report = self._weather()
        rendered = json.dumps(report)
        self.assertNotIn(label, rendered)
        self.assertNotIn(label, self._cached())
        for account in report["accounts"]:
            for window in account["windows"]:
                self.assertLessEqual(len(str(window.get("label") or "")), MAX_TEXT)

    def test_the_dashboard_copy_bounds_the_window_count(self) -> None:
        self._seed("openrouter")
        windows = [
            {"label": f"Window {index}", "used_percent": 1, "resets_at": None, "detail": "ok"}
            for index in range(MAX_WINDOWS + 8)
        ]
        self._body({"provider": "openrouter", "windows": windows, "details": []}, "document")
        payload = self._accounts()
        copied = [
            window for card in payload["accounts"]
            for window in (card.get("quota") or {}).get("windows") or []
            if str(window.get("label") or "").startswith("Window ")
        ]
        self.assertLessEqual(len(copied), MAX_WINDOWS)
        cached = self._cached()
        self.assertLessEqual(cached.count("Window "), MAX_WINDOWS)

    def test_a_timed_out_child_is_reaped_and_its_reader_joins(self) -> None:
        script = Path(self.tmp.name) / "slow-usage.py"
        script.write_text("import sys, time\nsys.stdout.write('{')\nsys.stdout.flush()\ntime.sleep(30)\n")
        with self.assertRaises(subprocess.TimeoutExpired):
            discovery._run_usage([sys.executable, str(script)], timeout=0.25, env=dict(os.environ))
        self.assertFalse(any(thread.name == "hermes-usage-read" and thread.is_alive()
                             for thread in threading.enumerate()))

    def test_a_descendant_holding_stdout_is_killed_after_the_timeout(self) -> None:
        root = Path(self.tmp.name)
        script = root / "spawn-usage.py"
        marker = root / "descendant-survived"
        child_code = (
            "import sys, time; from pathlib import Path; time.sleep(0.7); "
            "Path(sys.argv[1]).write_text('survived'); time.sleep(30)"
        )
        script.write_text(
            "import subprocess, sys, time\n"
            "time.sleep(0.1)\n"
            f"subprocess.Popen([sys.executable, '-c', {child_code!r}, {str(marker)!r}])\n"
            "print('ready', flush=True)\n"
        )
        with self.assertRaises(subprocess.TimeoutExpired):
            discovery._run_usage([sys.executable, str(script)], timeout=0.35, env=dict(os.environ))
        self.assertFalse(any(thread.name == "hermes-usage-read" and thread.is_alive()
                             for thread in threading.enumerate()))
        time.sleep(0.45)
        self.assertFalse(marker.exists(), "the descendant must not outlive its usage probe")

    def test_a_descendant_is_killed_after_a_successful_probe(self) -> None:
        root = Path(self.tmp.name)
        script = root / "spawn-successful-usage.py"
        marker = root / "successful-descendant-survived"
        child_code = (
            "import sys, time; from pathlib import Path; time.sleep(0.3); "
            "Path(sys.argv[1]).write_text('survived')"
        )
        script.write_text(
            "import subprocess, sys, time\n"
            "time.sleep(0.1)\n"
            f"subprocess.Popen([sys.executable, '-c', {child_code!r}, {str(marker)!r}], "
            "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "sys.stdout.write('{\"provider\": \"openrouter\"}')\n"
        )
        completed = discovery._run_usage([sys.executable, str(script)], timeout=2,
                                         env=dict(os.environ))
        self.assertEqual(completed.stdout, '{"provider": "openrouter"}')
        time.sleep(0.45)
        self.assertFalse(marker.exists(), "a successful probe must not leave a helper process")

    def test_malformed_top_level_windows_are_an_error_not_an_empty_reading(self) -> None:
        completed = subprocess.CompletedProcess(
            ["hermes"], 0, json.dumps({"windows": {"label": "not a list"}, "details": []}), ""
        )
        with mock.patch.object(discovery, "_hermes_binary", return_value="/usr/bin/hermes"), \
             mock.patch.object(discovery, "usage_support", return_value="supported"), \
             mock.patch.object(discovery, "_run_usage", return_value=completed):
            result = discovery.native_snapshot("openrouter", home=self.home, cache_seconds=0)
        self.assertEqual(result["state"], "error")
        self.assertIsNone(result["snapshot"])

    def test_non_string_provider_metadata_cannot_become_an_account_identity(self) -> None:
        completed = subprocess.CompletedProcess(
            ["hermes"], 0, json.dumps({
                "provider": {"nested": "not a provider"},
                "source": ["not a source"],
                "title": {"nested": "not a label"},
                "plan": ["not a plan"],
                "identity": {"nested": "not an identity"},
                "fetched_at": "2026-12-03T12:00:00+00:00",
                "windows": [{"label": "Daily", "used_percent": 40}],
                "details": [],
            }), ""
        )
        with mock.patch.object(discovery, "_hermes_binary", return_value="/usr/bin/hermes"), \
             mock.patch.object(discovery, "usage_support", return_value="supported"), \
             mock.patch.object(discovery, "_run_usage", return_value=completed):
            result = discovery.native_snapshot("openrouter", home=self.home, cache_seconds=0)
        self.assertEqual(result["state"], "ok")
        snapshot = result["snapshot"]
        self.assertEqual(snapshot["provider"], "openrouter")
        self.assertEqual(snapshot["windows"][0]["used_percent"], 40)
        self.assertIsNone(snapshot["identity"])
        self.assertIsNone(snapshot["source"])
        self.assertIsNone(snapshot["title"])
        self.assertIsNone(snapshot["plan"])
        account = mem.member_from_native(snapshot, label=snapshot.get("title") or "openrouter",
                                         route_slugs=["openrouter"])
        self.assertEqual(account["id"], "openrouter:default")
        self.assertEqual(account["identity"], None)
        self.assertNotIn("not an identity", json.dumps(account))

    def test_malformed_nested_windows_do_not_hide_a_valid_neighbour(self) -> None:
        completed = subprocess.CompletedProcess(
            ["hermes"], 0,
            json.dumps({
                "provider": "openrouter",
                "source": "credits_api",
                "fetched_at": "2026-12-03T12:00:00+00:00",
                "windows": [
                    {"label": {"nested": "x" * (MAX_TEXT + 1)}, "used_percent": 90,
                     "detail": ["y" * (MAX_TEXT + 1)], "reset_at": {"nested": "z" * (MAX_TEXT + 1)}},
                    {"label": "Daily", "used_percent": 40, "detail": "normal", "resets_at": None},
                ],
                "details": [{"nested": "q" * (MAX_TEXT + 1)}, "safe detail"],
            }),
            "",
        )
        with mock.patch.object(discovery, "_hermes_binary", return_value="/usr/bin/hermes"), \
             mock.patch.object(discovery, "usage_support", return_value="supported"), \
             mock.patch.object(discovery, "_run_usage", return_value=completed):
            result = discovery.native_snapshot("openrouter", home=self.home, cache_seconds=0)
        self.assertEqual(result["state"], "ok")
        self.assertEqual(result["snapshot"]["windows"], [
            {"label": "Daily", "used_percent": 40, "detail": "normal", "resets_at": None,
             "reset_at": None}
        ])
        self.assertEqual(result["snapshot"]["details"], ["safe detail"])

    def test_membership_never_stringifies_nested_fields_or_unknown_percentages(self) -> None:
        snapshot = {
            "source": {"provider": "bad"},
            "plan": ["bad"],
            "fetched_at": "2026-12-03T12:00:00+00:00",
            "windows": [
                {"label": {"nested": "x" * (MAX_TEXT + 1)}, "used_percent": 75,
                 "detail": ["y" * (MAX_TEXT + 1)], "reset_at": {"nested": "z" * (MAX_TEXT + 1)},
                 "scope": {"nested": "bad"}},
                {"label": "Bool", "used_percent": True},
                {"label": "NaN", "used_percent": float("nan")},
                {"label": "Zero", "used_percent": 0},
            ],
            "details": [{"nested": "q" * (MAX_TEXT + 1)}, "safe detail"],
        }
        view = mem.native_usage(snapshot, at="2026-12-03T12:00:01+00:00")
        self.assertEqual(view["state"], "live")
        self.assertEqual([window["label"] for window in view["windows"]], ["Window", "Bool", "NaN", "Zero"])
        self.assertEqual([window["used_percent"] for window in view["windows"]], [75.0, None, None, 0.0])
        self.assertEqual(view["details"], ["safe detail"])
        self.assertIsNone(view["source"])
        self.assertIsNone(view["plan_hint"])
        self.assertNotIn("nested", json.dumps(view))
        self.assertNotIn("x" * (MAX_TEXT + 1), json.dumps(view))
        self.assertFalse(mem.account_exhausted(view))

        unverified = mem.native_usage(
            {**snapshot, "identity": {"nested": "bad"}},
            membership={"identity": "account-1"},
            at="2026-12-03T12:00:01+00:00",
        )
        self.assertEqual(unverified["state"], "identity_unverified")
        self.assertIsNone(unverified["identity"])
        self.assertEqual(unverified["windows"], [])


if __name__ == "__main__":
    unittest.main()

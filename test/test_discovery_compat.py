"""Host-generation compatibility for provider discovery (WP59).

Three generations, one contract:

* old host — no credential-slot metadata API at all;
* released host — Hermes modules exist (some secret-bearing) but the new
  metadata names are absent;
* patched host — the proposed ``configured_credential_slot_counts``,
  ``supports_account_usage`` and native-pricing pair exist.

Old and released hosts must degrade identically: no families invented, saved
accounts preserved, usage probes still runnable where the family is known,
news unqualified on configuration — and credential files or secret-bearing
objects are never touched. Only the patched host reports native families.
"""
from __future__ import annotations

import importlib
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import ModuleType
from unittest import mock

from wolfmark_ledger import discovery
from wolfmark_ledger import membership_api as api
from wolfmark_ledger import membership_store as store
from wolfmark_ledger import provider_native
from wolfmark_ledger import membership as M


def _native_payload(provider="openai-codex", plan="Plus", used=24.0):
    return {
        "provider": provider,
        "source": "usage_api",
        "title": "Account limits",
        "plan": plan,
        "fetched_at": "2026-10-30T04:02:05+00:00",
        "windows": [
            {"label": "Session", "used_percent": 0.0, "resets_at": "2026-10-30T05:18:25+00:00", "detail": None},
            {"label": "Weekly", "used_percent": used, "resets_at": "2026-11-04T14:16:38+00:00", "detail": None},
        ],
        "details": ["You have 1 reset banked"],
        "unavailable_reason": None,
    }


class HostGenerations(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "hermes-home"
        self.home.mkdir()
        self.store = Path(self.tmp.name) / "memberships.json"
        store.save_account(M.member_from_native(_native_payload()), self.store)
        self.before = self.store.read_bytes()
        self.catalogue = api.load_plans()
        discovery._CACHE.clear()
        discovery._SUPPORT_CACHE.clear()
        discovery._CLI_CACHE.clear()
        provider_native.reset_for_tests()
        self.addCleanup(discovery._CACHE.clear)
        self.addCleanup(discovery._SUPPORT_CACHE.clear)
        self.addCleanup(discovery._CLI_CACHE.clear)
        self.addCleanup(provider_native.reset_for_tests)
        home = self.home
        active = mock.patch.object(discovery, "hermes_home", return_value=home)
        active.start()
        self.addCleanup(active.stop)
        native_home = mock.patch.object(provider_native, "hermes_home", return_value=home)
        native_home.start()
        self.addCleanup(native_home.stop)

    def _old_host(self):
        """No Hermes metadata API: the import itself fails."""
        return mock.patch.dict(sys.modules, {
            "hermes_cli": ModuleType("hermes_cli"),
            "hermes_cli.auth": ModuleType("hermes_cli.auth"),
            "agent": ModuleType("agent"),
            "agent.account_usage": ModuleType("agent.account_usage"),
            "hermes_cli.models_pricing": ModuleType("hermes_cli.models_pricing"),
        })

    def _released_host(self):
        """Secret-bearing modules exist, but none of the new names do."""
        auth = ModuleType("hermes_cli.auth")
        auth.read_credential_pool = mock.Mock(
            return_value={"credential_pool": {"x": [{"access_token": "MUST-NOT-READ"}]}})
        return mock.patch.dict(sys.modules, {
            "hermes_cli": ModuleType("hermes_cli"),
            "hermes_cli.auth": auth,
            "agent": ModuleType("agent"),
            "agent.account_usage": ModuleType("agent.account_usage"),
            "hermes_cli.models_pricing": ModuleType("hermes_cli.models_pricing"),
        }), auth

    def _patched_host(self, counts):
        auth = ModuleType("hermes_cli.auth")
        auth.configured_credential_slot_counts = mock.Mock(return_value=dict(counts))
        usage = ModuleType("agent.account_usage")
        usage.supports_account_usage = lambda slug: slug in counts
        pricing = ModuleType("hermes_cli.models_pricing")
        pricing.supports_native_pricing = lambda slug: False
        pricing.get_native_model_pricing = mock.Mock(return_value={})
        return mock.patch.dict(sys.modules, {
            "hermes_cli": ModuleType("hermes_cli"),
            "hermes_cli.auth": auth,
            "agent": ModuleType("agent"),
            "agent.account_usage": usage,
            "hermes_cli.models_pricing": pricing,
        })

    def _plant_secrets(self):
        (self.home / "auth.json").write_text(json.dumps({"credential_pool": {
            "openai-codex": [{"label": "device", "access_token": "SECRET-PLANT-1"}],
        }}))

    def test_old_host_degrades_without_families_or_guesses(self):
        self._plant_secrets()
        with self._old_host(), \
                mock.patch.object(discovery, "_hermes_binary", return_value=None):
            found = discovery.discover(self.catalogue, include_native=False, home=self.home)
        self.assertEqual(found["native_inventory"], "unavailable")
        self.assertEqual(found["accounts"], [])
        self.assertEqual(found["slots"], {})
        self.assertEqual(found["catalogued_without_credential"], [])
        self.assertTrue(any("unavailable" in note for note in found["notes"]))
        self.assertNotIn("SECRET-PLANT-1", json.dumps(found))

    def test_released_host_never_touches_secrets(self):
        self._plant_secrets()
        patcher, auth = self._released_host()
        with patcher, \
                mock.patch.object(discovery, "_hermes_binary", return_value=None):
            found = discovery.discover(self.catalogue, include_native=False, home=self.home)
            payload = api.discover_payload(path=self.store, catalogue=self.catalogue,
                                           home=self.home)
        auth.read_credential_pool.assert_not_called()
        self.assertEqual(found["native_inventory"], "unavailable")
        self.assertEqual(payload["native_inventory"], "unavailable")
        self.assertEqual(payload["discovered"], 0)
        self.assertEqual(len(payload["accounts"]), 1)
        self.assertEqual(self.store.read_bytes(), self.before)
        blob = json.dumps({"found": found, "payload": payload}, default=str)
        self.assertNotIn("SECRET-PLANT-1", blob)
        self.assertNotIn("MUST-NOT-READ", blob)

    def test_patched_host_reports_exact_families(self):
        with self._patched_host({"openai-codex": 1, "custom:office": 2}):
            found = discovery.discover(self.catalogue, include_native=False, home=self.home)
        self.assertEqual(found["native_inventory"], "ok")
        self.assertEqual({a["family"] for a in found["accounts"]},
                         {"openai-codex", "custom:office"})
        self.assertEqual(found["slots"]["custom:office"]["slots"], 2)

    def test_usage_probes_run_without_an_inventory(self):
        body = json.dumps({"provider": "openai-codex", "windows": []})

        def fake(*args, **kwargs):
            return subprocess.CompletedProcess(args[0], 0, body, "")

        with self._old_host(), \
                mock.patch.object(discovery, "_hermes_binary", return_value="/usr/bin/hermes"), \
                mock.patch.object(discovery, "_run_usage", side_effect=fake) as run:
            self.assertEqual(discovery.usage_support("openai-codex"), "unknown")
            results = discovery.probe_providers(["openai-codex"], home=self.home)
        run.assert_called_once()
        self.assertEqual(results["openai-codex"]["state"], "ok")

    def test_native_pricing_absent_means_unpriced_not_zero(self):
        with self._old_host():
            self.assertIsNone(provider_native.lookup("nous", "m"))
            self.assertNotIn((self.home, "nous"), provider_native._missing_provider)

    def test_news_unqualifies_configuration_without_an_inventory(self):
        news = importlib.import_module("wolfmark_ledger.news")
        self._plant_secrets()
        with self._old_host(), \
                mock.patch.object(discovery, "_hermes_binary", return_value=None):
            self.assertEqual(news.configured_tokens(self.home), set())

    def test_cli_fallback_parses_headers_and_ignores_entries(self):
        out = ("openai-codex (2 credentials):\n"
               "  #1  device-label       api_key id=a5a0b0 priority=0\n"
               "  #2  other-label        api_key id=b7c1d2 priority=1\n"
               "\n"
               "custom:office (1 credentials):\n"
               "  #1  secretish-label    oauth id=zzz priority=0\n"
               "\n")
        completed = subprocess.CompletedProcess([], 0, out, "")
        with self._old_host(), \
                mock.patch.object(discovery, "_hermes_binary",
                                  return_value="/usr/bin/hermes"), \
                mock.patch.object(discovery, "_run_usage",
                                  return_value=completed) as run:
            found = discovery.discover(self.catalogue, include_native=False, home=self.home)
        run.assert_called_once()
        self.assertEqual(found["native_inventory"], "ok")
        self.assertEqual({a["family"] for a in found["accounts"]},
                         {"openai-codex", "custom:office"})
        self.assertEqual(found["slots"]["openai-codex"]["slots"], 2)
        blob = json.dumps(found)
        self.assertNotIn("device-label", blob)
        self.assertNotIn("a5a0b0", blob)
        self.assertNotIn("secretish-label", blob)

    def test_cli_fallback_fails_closed_on_unparseable_output(self):
        for body, code in (("totally unexpected prose\n", 0),
                           ("openai-codex (2 credentials):\n", 1)):
            completed = subprocess.CompletedProcess([], code, body, "")
            with self._old_host(), \
                    mock.patch.object(discovery, "_hermes_binary",
                                      return_value="/usr/bin/hermes"), \
                    mock.patch.object(discovery, "_run_usage", return_value=completed):
                with self.assertRaises(discovery.CredentialInventoryUnavailable):
                    discovery.credential_slots(self.home)
            discovery._CLI_CACHE.clear()

    def test_cli_fallback_empty_output_means_verified_empty(self):
        completed = subprocess.CompletedProcess([], 0, "", "")
        with self._old_host(), \
                mock.patch.object(discovery, "_hermes_binary",
                                  return_value="/usr/bin/hermes"), \
                mock.patch.object(discovery, "_run_usage", return_value=completed):
            self.assertEqual(discovery.credential_slots(self.home), {})

    def test_degraded_discovery_still_probes_saved_families(self):
        body = json.dumps({"provider": "openai-codex", "windows": []})
        completed = subprocess.CompletedProcess([], 0, body, "")
        with self._old_host(), \
                mock.patch.object(discovery, "_hermes_binary",
                                  return_value="/usr/bin/hermes"), \
                mock.patch.object(discovery, "_run_usage",
                                  return_value=completed) as run:
            payload = api.discover_payload(include_native=True, path=self.store,
                                           catalogue=self.catalogue, home=self.home)
        # One CLI inventory attempt (unparseable usage JSON is not a slot
        # listing, so it fails closed) plus one saved-family usage probe.
        self.assertEqual(run.call_count, 2)
        self.assertEqual(payload["native_inventory"], "unavailable")
        self.assertEqual(len(payload["accounts"]), 1)

    def test_slow_inventory_shrinks_the_probe_budget(self):
        with self._old_host(), \
                mock.patch.object(discovery, "_slot_counts",
                                  return_value={"openai-codex": 1}), \
                mock.patch.object(discovery.time, "monotonic",
                                  side_effect=[100.0, 105.0]), \
                mock.patch.object(discovery, "probe_providers", side_effect=lambda providers, **kw: (
                    {p: {"state": "unsupported", "snapshot": None, "reason": "x"}
                     for p in providers})) as probes:
            discovery.discover(self.catalogue, include_native=True, home=self.home)
        _, kwargs = probes.call_args
        self.assertEqual(kwargs["budget_seconds"], 7.0)

    def test_exhausted_inventory_leaves_no_probe_budget(self):
        with self._old_host(), \
                mock.patch.object(discovery, "_slot_counts",
                                  return_value={"openai-codex": 1}), \
                mock.patch.object(discovery.time, "monotonic",
                                  side_effect=[100.0, 120.0]), \
                mock.patch.object(discovery, "probe_providers", side_effect=lambda providers, **kw: (
                    {p: {"state": "unsupported", "snapshot": None, "reason": "x"}
                     for p in providers})) as probes:
            discovery.discover(self.catalogue, include_native=True, home=self.home)
        _, kwargs = probes.call_args
        self.assertEqual(kwargs["budget_seconds"], 0.0)

    def test_slow_inventory_failure_shrinks_saved_probe_budget(self):
        def slow_fail(home):
            time.sleep(0.3)
            raise discovery.CredentialInventoryUnavailable

        with self._old_host(), \
                mock.patch.object(discovery, "_slot_counts", side_effect=slow_fail), \
                mock.patch.object(discovery, "probe_providers",
                                  return_value={}) as probes:
            payload = api.discover_payload(include_native=True, path=self.store,
                                           catalogue=self.catalogue, home=self.home)
        _, kwargs = probes.call_args
        # Elapsed time is deducted (never the full default), floored at zero.
        self.assertLess(kwargs["budget_seconds"], 12.0)
        self.assertGreaterEqual(kwargs["budget_seconds"], 0.0)
        self.assertEqual(payload["native_inventory"], "unavailable")
        self.assertEqual(len(payload["accounts"]), 1)

    def test_exhausted_request_budget_reports_without_probing(self):
        def slow_fail(home):
            time.sleep(0.1)
            raise discovery.CredentialInventoryUnavailable

        with self._old_host(), \
                mock.patch.object(discovery, "_slot_counts", side_effect=slow_fail), \
                mock.patch.object(discovery, "PROBE_BUDGET_SECONDS", 0.05), \
                mock.patch.object(discovery, "_hermes_binary",
                                  return_value="/usr/bin/hermes"), \
                mock.patch.object(discovery, "_run_usage") as run:
            payload = api.discover_payload(include_native=True, path=self.store,
                                           catalogue=self.catalogue, home=self.home)
        run.assert_not_called()
        self.assertEqual(payload["native_inventory"], "unavailable")
        self.assertEqual(len(payload["accounts"]), 1)
        self.assertTrue(any("unavailable" in note for note in payload["notes"]))

    def test_cli_duplicate_headers_never_certify(self):
        out = ("openai-codex (1 credentials):\n"
               "openai-codex (2 credentials):\n")
        completed = subprocess.CompletedProcess([], 0, out, "")
        with self._old_host(), \
                mock.patch.object(discovery, "_hermes_binary",
                                  return_value="/usr/bin/hermes"), \
                mock.patch.object(discovery, "_run_usage", return_value=completed):
            with self.assertRaises(discovery.CredentialInventoryUnavailable):
                discovery.credential_slots(self.home)

    def test_malformed_counts_raise_instead_of_certifying_absence(self):
        for bad in ({"openai": None}, {"openai": "2"}, {"openai": True},
                    {"openai": 2.0}, {123: 1}):
            with self.subTest(bad=bad), self._old_host(), \
                    mock.patch.object(discovery, "_slot_counts", return_value=bad):
                with self.assertRaises(discovery.CredentialInventoryUnavailable):
                    discovery.credential_slots(self.home)

    def test_genuine_zero_counts_stay_supported(self):
        with self._old_host(), \
                mock.patch.object(discovery, "_slot_counts",
                                  return_value={"openai": 0, "x": 1}):
            slots = discovery.credential_slots(self.home)
        self.assertEqual(slots, {"x": {"slots": 1, "route_slugs": ["x"]}})

    def test_cli_notices_do_not_disturb_headers(self):
        out = ("openai-codex (1 credentials):\n"
               "  #1  device  api_key id=abc priority=0\n"
               "External CLI logins (Codex CLI, Claude Code) are not adopted.\n")
        completed = subprocess.CompletedProcess([], 0, out, "")
        with self._old_host(), \
                mock.patch.object(discovery, "_hermes_binary",
                                  return_value="/usr/bin/hermes"), \
                mock.patch.object(discovery, "_run_usage", return_value=completed):
            slots = discovery.credential_slots(self.home)
        self.assertEqual(slots, {"openai-codex": {"slots": 1, "route_slugs": ["openai-codex"]}})

    def test_cli_malformed_headers_fail_closed(self):
        bodies = [
            # Singular count noun: a format this build does not know.
            "openai-codex (1 credentials):\nblah (1 credential):\n",
            # Non-numeric and negative counts.
            "openai-codex (two credentials):\n",
            "openai-codex (-1 credentials):\n",
            # Empty provider slug.
            "   (2 credentials):\n",
        ]
        for body in bodies:
            completed = subprocess.CompletedProcess([], 0, body, "")
            with self.subTest(body=body), self._old_host(), \
                    mock.patch.object(discovery, "_hermes_binary",
                                      return_value="/usr/bin/hermes"), \
                    mock.patch.object(discovery, "_run_usage", return_value=completed):
                with self.assertRaises(discovery.CredentialInventoryUnavailable):
                    discovery.credential_slots(self.home)
            discovery._CLI_CACHE.clear()

    def test_explicit_home_never_inherits_active_verdict(self):
        other = Path(self.tmp.name) / "other-home"
        other.mkdir()
        auth = ModuleType("hermes_cli.auth")
        auth.configured_credential_slot_counts = mock.Mock(return_value={"x": 1})
        usage = ModuleType("agent.account_usage")
        usage.supports_account_usage = lambda slug: False
        modules = {"hermes_cli": ModuleType("hermes_cli"), "hermes_cli.auth": auth,
                   "agent": ModuleType("agent"), "agent.account_usage": usage}
        def fake_home(h=None):
            return Path(h) if h is not None else self.home

        with mock.patch.dict(sys.modules, modules), \
                mock.patch.object(discovery, "hermes_home", side_effect=fake_home):
            self.assertEqual(discovery.usage_support("x"), "unsupported")
            self.assertEqual(discovery.usage_support("x", home=other), "unknown")
            self.assertEqual(discovery.usage_support("x", home=self.home), "unsupported")


if __name__ == "__main__":
    unittest.main()

"""Host-generation compatibility for provider discovery (WP59).

Three generations, one contract:

* old host — no credential-slot metadata API at all;
* released host — Hermes modules exist (some secret-bearing) but the new
  metadata names are absent;
* patched host — the proposed ``configured_credential_slot_counts``,
  ``supports_account_usage`` and native-pricing pair exist.

Released hosts provide positive evidence only. Only the patched metadata
API can establish absence.
"""
from __future__ import annotations

import importlib
import json
import logging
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
        provider_native.reset_for_tests()
        self.addCleanup(discovery._CACHE.clear)
        self.addCleanup(discovery._SUPPORT_CACHE.clear)
        self.addCleanup(provider_native.reset_for_tests)
        home = self.home
        constants = ModuleType("hermes_constants")
        constants.get_hermes_home = lambda: home
        modules = mock.patch.dict(sys.modules, {"hermes_constants": constants})
        modules.start()
        self.addCleanup(modules.stop)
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
        pool = ModuleType("agent.credential_pool")
        pool.calls = []
        pool.accesses = []

        class OpaqueRows(list):
            def forbidden(self, *args):
                pool.accesses.append("credential row accessed")
                raise AssertionError("only len(rows) is allowed")

            __iter__ = __getitem__ = __repr__ = __str__ = copy = pop = forbidden

        pool.rows = {
            "openai-codex": OpaqueRows([
                {"id": "a", "access_token": "MUST-NOT-READ"},
                {"id": "b", "refresh_token": "MUST-NOT-READ"},
            ]),
            "anthropic": [],
        }

        def read_credential_pool(provider_id: str | None = None) -> dict | list:
            pool.calls.append(provider_id)
            if provider_id is None:
                return pool.rows
            return pool.rows.get(provider_id, [])

        pool.read_credential_pool = read_credential_pool
        usage = ModuleType("agent.account_usage")
        usage.fetch_account_usage = mock.Mock(return_value=object())
        return mock.patch.dict(sys.modules, {
            "hermes_cli": ModuleType("hermes_cli"),
            "hermes_cli.auth": ModuleType("hermes_cli.auth"),
            "agent": ModuleType("agent"),
            "agent.credential_pool": pool,
            "agent.account_usage": usage,
            "hermes_cli.models_pricing": ModuleType("hermes_cli.models_pricing"),
        }), pool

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
        with self._old_host():
            found = discovery.discover(self.catalogue, include_native=False, home=self.home)
        self.assertEqual(found["native_inventory"], "unavailable")
        self.assertEqual(found["accounts"], [])
        self.assertEqual(found["slots"], {})
        self.assertEqual(found["catalogued_without_credential"], [])
        self.assertTrue(any("unavailable" in note for note in found["notes"]))
        self.assertNotIn("SECRET-PLANT-1", json.dumps(found))

    def test_released_host_never_touches_secrets(self):
        self._plant_secrets()
        patcher, pool = self._released_host()
        with patcher, self.assertLogs(level=logging.DEBUG) as logs:
            # Keep assertLogs valid even when discovery is completely silent.
            logging.getLogger(__name__).debug("starting fallback discovery")
            found = discovery.discover(self.catalogue, include_native=False, home=self.home)
            payload = api.discover_payload(path=self.store, catalogue=self.catalogue,
                                           home=self.home)
        self.assertEqual(pool.calls, [None, None])
        self.assertEqual(pool.accesses, [])
        self.assertNotIn("MUST-NOT-READ", "\n".join(logs.output))
        for result in (found, payload):
            self.assertEqual(result["native_inventory"], "ok")
            self.assertFalse(result["complete"])
            self.assertEqual(result["catalogued_without_credential"], [])
            self.assertEqual(result["slots"], {"openai-codex": {
                "slots": 2, "route_slugs": ["openai-codex"]}})
        self.assertEqual(payload["discovered"], 1)
        self.assertEqual(len(payload["accounts"]), 1)
        self.assertNotIn(b"MUST-NOT-READ", self.store.read_bytes())
        blob = json.dumps({"found": found, "payload": payload}, default=str)
        self.assertNotIn("SECRET-PLANT-1", blob)
        self.assertNotIn("MUST-NOT-READ", blob)

    def test_partial_inventory_still_probes_missing_saved_family(self):
        patcher, pool = self._released_host()
        pool.rows = {}
        with patcher, mock.patch.object(discovery, "_hermes_binary", return_value="hermes"), \
                mock.patch.object(discovery, "_run_usage", return_value=subprocess.CompletedProcess(
                    [], 0, json.dumps(_native_payload()), "")) as run:
            api.discover_payload(include_native=True, path=self.store,
                                 catalogue=self.catalogue, home=self.home)
            run.assert_called_once()
            fetch = sys.modules["agent.account_usage"].fetch_account_usage
            fetch.assert_not_called()
            self.assertEqual(discovery.usage_support("openai-codex"), "supported")
            fetch.assert_called_once_with("openai-codex", read_only=True)

    def test_pool_failure_is_static_and_foreign_home_refused(self):
        patcher, pool = self._released_host()
        with patcher:
            with self.assertRaises(discovery.CredentialInventoryUnavailable):
                discovery.credential_slots(self.home / "other")
            self.assertEqual(pool.calls, [])
            for bad in (None, [], {"x": "SECRET"}, {"x": {}}, {1: []}, {" ": [{}]}):
                pool.rows = bad
                with self.assertRaises(discovery.CredentialInventoryUnavailable) as error:
                    discovery.credential_slots()
                self.assertEqual(str(error.exception), "Hermes account discovery is unavailable")
                self.assertIsNone(error.exception.__context__)

    def test_bad_metadata_does_not_fall_through_to_pool(self):
        released, pool = self._released_host()
        with released, self._patched_host({"x": True}):
            found = discovery.discover(self.catalogue, include_native=False)
        self.assertEqual(pool.calls, [])
        self.assertFalse(found["complete"])
        self.assertEqual(found["native_inventory"], "unavailable")
        self.assertEqual(found["catalogued_without_credential"], [])

    def test_patched_host_reports_exact_families(self):
        released, pool = self._released_host()
        with released, self._patched_host({"openai-codex": 1, "custom:office": 2}):
            found = discovery.discover(self.catalogue, include_native=False, home=self.home)
        self.assertEqual(pool.calls, [])
        self.assertTrue(found["complete"])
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
        with self._old_host():
            self.assertEqual(news.configured_tokens(self.home), set())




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
        # Exactly one subprocess: the saved-family usage probe. Inventory
        # performs no subprocess of its own (no CLI fallback by design).
        self.assertEqual(run.call_count, 1)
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

    def test_store_lock_wait_comes_out_of_probe_budget(self):
        real_load = store.load_with_seats

        def slow_load(*args, **kwargs):
            time.sleep(0.2)
            return real_load(*args, **kwargs)

        with self._old_host(), \
                mock.patch.object(discovery, "_slot_counts",
                                  side_effect=discovery.CredentialInventoryUnavailable), \
                mock.patch.object(discovery, "PROBE_BUDGET_SECONDS", 0.5), \
                mock.patch.object(store, "load_with_seats", side_effect=slow_load), \
                mock.patch.object(discovery, "probe_providers",
                                  return_value={}) as probes:
            api.discover_payload(include_native=True, path=self.store,
                                 catalogue=self.catalogue, home=self.home)
        _, kwargs = probes.call_args
        self.assertLess(kwargs["budget_seconds"], 0.45)
        self.assertGreaterEqual(kwargs["budget_seconds"], 0.0)


    def test_malformed_counts_raise_instead_of_certifying_absence(self):
        for bad in ({"openai": None}, {"openai": "2"}, {"openai": True},
                    {"openai": 2.0}, {"openai": -1}, {123: 1}):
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

"""Nous Portal readings (#248): public facade only, never parsed, never zero.

The bounded view (``nous_route=False``, stored token, no refresh) returns
rendered lines and a usage-window flag. These tests pin the contract:
lines travel verbatim as display details, no figure is ever derived from
them, a missing/expired/failed read is unknown rather than zero, and a
usage-window (large-model gauge) reading can never exhaust the account.
"""
from __future__ import annotations

import time
import unittest
from unittest import mock

from wolfmark_ledger import discovery, membership as mem, nous_portal
from wolfmark_ledger import membership_api as api
from wolfmark_ledger import membership_store as store

CREDITS_LINES = [
    "📈 Nous credits",
    "Provider: nous (Free)",
    "Subscription credits: $0.00",
    "Top-up credits: $4.63",
    "Total usable: $4.63",
    "Renews: 2027-01-15T01:36:53.000Z",
]

WINDOW_LINES = [
    "📈 Nous credits",
    "Monthly large-model usage is used up. Past this, large models use your credits.",
    "Status: included usage paused. See Billing in the Portal. Until then, Hermes uses your credits.",
    "Top-up credits: $4.63",
]


def fake_view(lines, is_window=False):
    def view(*, markdown=False, timeout=10.0, credits_state=None, nous_route=True):
        assert nous_route is False, "SpendSense must use the bounded, no-refresh view"
        return list(lines), is_window
    return view


class NousReadingTest(unittest.TestCase):
    def setUp(self) -> None:
        nous_portal.reset_for_tests()
        discovery._CACHE.clear()

    def tearDown(self) -> None:
        nous_portal.reset_for_tests()
        discovery._CACHE.clear()

    def _reading(self, lines, is_window=False, **kwargs):
        with mock.patch.object(nous_portal, "_view", fake_view(lines, is_window)):
            return nous_portal.reading(**kwargs)

    def test_signed_in_credits_layout_reads_verbatim(self) -> None:
        result = self._reading(CREDITS_LINES, at=1_800_000_000.0)
        self.assertEqual(result["state"], "ok")
        snap = result["snapshot"]
        self.assertEqual(snap["provider"], "nous")
        self.assertEqual(snap["source"], "portal")
        self.assertEqual(snap["details"], CREDITS_LINES)
        self.assertEqual(snap["windows"], [])
        self.assertFalse(snap["usage_window"])
        self.assertIsNone(snap["identity"])
        self.assertIn("2027", snap["fetched_at"])  # stamped at read time, below

    def test_no_figure_is_parsed_from_rendered_lines(self) -> None:
        snap = self._reading(CREDITS_LINES)["snapshot"]
        # The three balances stay three distinct provider lines; nothing in
        # the snapshot turns any of them into a SpendSense figure.
        self.assertEqual(snap["windows"], [])
        self.assertFalse(any(isinstance(v, (int, float)) and not isinstance(v, bool)
                             for k, v in snap.items() if k != "fetched_at"))

    def test_signed_out_is_unavailable_never_zero(self) -> None:
        # Expired sign-in and a failed portal read fail open to the same
        # empty answer upstream; both must read as unknown.
        result = self._reading([])
        self.assertEqual(result["state"], "unavailable")
        self.assertIsNone(result["snapshot"])

    def test_facade_failure_is_unavailable(self) -> None:
        def boom(**kwargs):
            raise RuntimeError("portal down")
        with mock.patch.object(nous_portal, "_view", boom):
            result = nous_portal.reading()
        self.assertEqual(result["state"], "unavailable")
        self.assertIsNone(result["snapshot"])

    def test_missing_facade_is_unsupported(self) -> None:
        with mock.patch.object(nous_portal, "_view", None), \
             mock.patch.object(nous_portal, "_view_failed", True):
            result = nous_portal.reading()
        self.assertEqual(result["state"], "unsupported")

    def test_foreign_profile_is_never_read(self) -> None:
        # The bounded view reads the active profile's Portal account; a
        # reading for another home would name the wrong account.
        import tempfile
        from pathlib import Path
        called = []
        def view(**kwargs):
            called.append(kwargs)
            return CREDITS_LINES, False
        with mock.patch.object(nous_portal, "_view", view):
            result = nous_portal.reading(home=Path(tempfile.mkdtemp()))
        self.assertEqual(result["state"], "unavailable")
        self.assertEqual(called, [])

    def test_lines_are_bounded(self) -> None:
        many = ["x" * (mem.NATIVE_MAX_TEXT + 10)] + [f"line {i}" for i in range(40)]
        snap = self._reading(many)["snapshot"]
        self.assertLessEqual(len(snap["details"]), mem.NATIVE_MAX_DETAILS)
        self.assertTrue(all(len(d) <= mem.NATIVE_MAX_TEXT for d in snap["details"]))


class NousNativeViewTest(unittest.TestCase):
    """The reading through membership.native_usage / quota_view."""

    def setUp(self) -> None:
        nous_portal.reset_for_tests()

    def tearDown(self) -> None:
        nous_portal.reset_for_tests()

    def _snapshot(self, lines, is_window=False, at=None):
        with mock.patch.object(nous_portal, "_view", fake_view(lines, is_window)):
            return nous_portal.reading(at=at)["snapshot"]

    def test_fresh_reading_is_live_with_details(self) -> None:
        snap = self._snapshot(CREDITS_LINES)
        view = mem.native_usage(snap, {"family": "nous", "identity": None},
                                at=time.time())
        self.assertEqual(view["state"], "live")
        self.assertEqual(view["details"], CREDITS_LINES)
        quota = mem.quota_view({"family": "nous", "manual_exhaustions": []}, view)
        self.assertEqual(quota["provider_details"], CREDITS_LINES)
        self.assertEqual(quota["provider_state"], "live")
        self.assertFalse(quota["account_exhausted"])

    def test_stale_reading_shows_stale_not_current(self) -> None:
        old = time.time() - mem.NATIVE_STALE_SECONDS - 60
        snap = self._snapshot(CREDITS_LINES, at=old)
        view = mem.native_usage(snap, {"family": "nous", "identity": None})
        self.assertEqual(view["state"], "stale")

    def test_anonymous_reading_is_not_attributed_to_a_named_account(self) -> None:
        # Multiple Portal accounts: the bounded view cannot say which one
        # it read, so a named account must not adopt the reading.
        snap = self._snapshot(CREDITS_LINES)
        view = mem.native_usage(snap, {"family": "nous", "identity": "other@example.com"})
        self.assertEqual(view["state"], "identity_unverified")
        self.assertEqual(view["details"], [])

    def test_usage_window_pause_and_gauge_stay_states(self) -> None:
        snap = self._snapshot(WINDOW_LINES, is_window=True)
        view = mem.native_usage(snap, {"family": "nous", "identity": None},
                                at=time.time())
        self.assertEqual(view["state"], "live")
        self.assertTrue(view["usage_window"])
        quota = mem.quota_view({"family": "nous", "manual_exhaustions": []}, view)
        self.assertTrue(quota["provider_usage_window"])
        # The large-model gauge and the pause are provider lines, not
        # figures: no window exists to exhaust the account with.
        self.assertFalse(quota["account_exhausted"])
        self.assertEqual(quota["model_exhausted"], [])
        self.assertIn(WINDOW_LINES[1], quota["provider_details"])
        self.assertIn(WINDOW_LINES[2], quota["provider_details"])


class NousProbeTest(unittest.TestCase):
    """discovery.native_snapshot routes nous to the facade, not the CLI."""

    def setUp(self) -> None:
        nous_portal.reset_for_tests()
        discovery._CACHE.clear()

    def tearDown(self) -> None:
        nous_portal.reset_for_tests()
        discovery._CACHE.clear()

    def test_nous_probe_never_shells_out(self) -> None:
        with mock.patch.object(nous_portal, "_view", fake_view(CREDITS_LINES)), \
             mock.patch.object(discovery, "_run_usage",
                               side_effect=AssertionError("CLI probe used for nous")) as run:
            result = discovery.native_snapshot("nous", cache_seconds=0)
        self.assertEqual(result["state"], "ok")
        run.assert_not_called()

    def test_nous_probe_unavailable_when_signed_out(self) -> None:
        with mock.patch.object(nous_portal, "_view", fake_view([])):
            result = discovery.native_snapshot("nous", cache_seconds=0)
        self.assertEqual(result["state"], "unavailable")
        self.assertIsNone(result["snapshot"])

    def test_a_sign_out_is_not_hidden_by_the_probe_cache(self) -> None:
        # An explicit read after sign-out (or a same-profile account
        # switch) must not hand back the previous account's balance.
        views = [fake_view(CREDITS_LINES), fake_view([])]
        with mock.patch.object(nous_portal, "_view", side_effect=lambda **kw: views.pop(0)(**kw)):
            first = discovery.native_snapshot("nous")
            second = discovery.native_snapshot("nous")
        self.assertEqual(first["state"], "ok")
        self.assertEqual(second["state"], "unavailable")
        self.assertIsNone(second["snapshot"])

    def test_an_exhausted_budget_never_reaches_the_portal(self) -> None:
        called = []
        def view(**kwargs):
            called.append(kwargs)
            return CREDITS_LINES, False
        with mock.patch.object(nous_portal, "_view", view):
            results = discovery.probe_providers(["nous"], budget_seconds=0)
        self.assertEqual(results["nous"]["state"], "unavailable")
        self.assertIn("budget exhausted", results["nous"]["reason"])
        self.assertEqual(called, [])


class NousCardSeparationTest(unittest.TestCase):
    """The Portal reading is profile-level: never a membership card's."""

    def setUp(self) -> None:
        nous_portal.reset_for_tests()
        discovery._CACHE.clear()
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        from pathlib import Path
        self.store_path = Path(self.tmp.name) / "memberships.json"
        self.catalogue = api.load_plans()

    def tearDown(self) -> None:
        nous_portal.reset_for_tests()
        discovery._CACHE.clear()

    def _snapshot(self):
        with mock.patch.object(nous_portal, "_view", fake_view(CREDITS_LINES)):
            return nous_portal.reading()["snapshot"]

    def test_the_portal_balance_stays_off_an_api_key_card(self) -> None:
        account = {
            "id": "nous:default", "family": "nous", "label": "API key",
            "api_only": True, "route_slugs": ["nous"], "credential_present": True,
            "identity": None, "fee_overrides": [], "manual_exhaustions": [],
            "advanced": {"model_mapping": {}, "rate_override": {}},
        }
        store.save_account(account, self.store_path)
        payload = api.accounts_payload(path=self.store_path, catalogue=self.catalogue,
                                       native_snapshots={"nous": self._snapshot()})
        card = payload["accounts"][0]
        self.assertEqual(card["effective_arrangement"], "api_only")
        self.assertEqual(card["quota"]["provider_details"], [],
                         "the Portal balance is not the API key's reading")
        self.assertEqual(card["native_state"], "absent")
        portal = payload["nous_portal"]
        self.assertEqual(portal["state"], "live")
        self.assertEqual(portal["details"], CREDITS_LINES)

    def test_a_sign_out_transition_through_the_membership_api(self) -> None:
        account = {
            "id": "nous:default", "family": "nous", "label": "API key",
            "api_only": True, "route_slugs": ["nous"], "credential_present": True,
            "identity": None, "fee_overrides": [], "manual_exhaustions": [],
            "advanced": {"model_mapping": {}, "rate_override": {}},
        }
        store.save_account(account, self.store_path)
        views = [fake_view(CREDITS_LINES), fake_view([])]
        with mock.patch.object(nous_portal, "_view", side_effect=lambda **kw: views.pop(0)(**kw)):
            first = api.accounts_payload(native=True, path=self.store_path,
                                         catalogue=self.catalogue)
            second = api.accounts_payload(native=True, path=self.store_path,
                                          catalogue=self.catalogue)
        self.assertEqual(first["nous_portal"]["state"], "live")
        self.assertIsNone(second["nous_portal"],
                          "after sign-out the previous balance must not survive")

    def test_usage_window_marker_without_attribution(self) -> None:
        with mock.patch.object(nous_portal, "_view", fake_view(WINDOW_LINES, True)):
            snapshot = nous_portal.reading()["snapshot"]
        account = {
            "id": "nous:default", "family": "nous", "label": "API key",
            "api_only": True, "route_slugs": ["nous"], "credential_present": True,
            "identity": None, "fee_overrides": [], "manual_exhaustions": [],
            "advanced": {"model_mapping": {}, "rate_override": {}},
        }
        card = api.account_card(account, self.catalogue, snapshot)
        self.assertTrue(card["quota"]["provider_usage_window"])
        self.assertEqual(card["quota"]["provider_details"], [])


if __name__ == "__main__":
    unittest.main()

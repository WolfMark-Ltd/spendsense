"""Backend slice: membership store, discovery and the composition payload.

These tests exercise the wired path, not the design model: a discovered account
is persisted, an owner's plan and fee survive a re-discovery, native Hermes
readings prefill quota, and a manual mark is created, shown and cleared through
the same functions the HTTP routes call.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import ModuleType
from unittest import mock

from wolfmark_ledger import discovery, membership as M
from wolfmark_ledger import membership_api as api
from wolfmark_ledger import membership_store as store

ROOT = Path(__file__).resolve().parents[1]


def native_payload(provider="openai-codex", plan="Plus", used=24.0):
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


class HermesInventoryBoundary(unittest.TestCase):
    def test_calls_only_the_active_profile_metadata_api(self):
        auth = ModuleType("hermes_cli.auth")
        auth.configured_credential_slot_counts = mock.Mock(return_value={"custom:office": 2})
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(sys.modules, {"hermes_cli.auth": auth}):
            active = Path(tmp) / "active"
            with mock.patch.dict(sys.modules, {"hermes_constants": mock.Mock(get_hermes_home=lambda: active)}):
                self.assertEqual(discovery.credential_slots(active)["custom:office"]["slots"], 2)
                with self.assertRaises(discovery.CredentialInventoryUnavailable):
                    discovery.credential_slots(Path(tmp) / "other")
        auth.configured_credential_slot_counts.assert_called_once_with()

    def test_missing_metadata_api_and_verified_empty_inventory_are_distinct(self):
        auth = ModuleType("hermes_cli.auth")
        with mock.patch.dict(sys.modules, {"hermes_cli.auth": auth, "agent.credential_pool": None,
                                           "hermes_constants": mock.Mock(get_hermes_home=Path.cwd)}):
            with self.assertRaises(discovery.CredentialInventoryUnavailable):
                discovery.credential_slots()
            auth.configured_credential_slot_counts = lambda: {}
            self.assertEqual(discovery.credential_slots(), {})


class TempStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.store = self.dir / "memberships.json"
        self.home = self.dir / "hermes"
        self.home.mkdir()
        self.counts = {
            "openai-codex": 1, "commandcode": 1, "commandcode-chat": 1,
            "commandcode-claude": 1, "photon": 1,
        }
        slots = mock.patch.object(discovery, "_slot_counts", side_effect=lambda home: self.counts)
        slots.start()
        self.addCleanup(slots.stop)
        self.catalogue = api.load_plans()

    def tearDown(self):
        self.tmp.cleanup()


class SavePayloadContract(TempStore):
    """The GET → PUT round trip the Memberships UI performs on every edit.

    The card echoes back the stored ``rev``; ``save_payload`` must accept that
    revision, rotate it, and never persist a client-supplied value. A record
    with no revision — one written outside the store API, as the early UAT
    seed did — must fail closed with ``MembershipConflict`` rather than being
    silently adopted.
    """

    def _seeded_id(self):
        account = M.member_from_native(native_payload())
        return store.save_account(account, self.store)["account"]["id"]

    def _card(self, account_id):
        cards = api.accounts_payload(path=self.store, catalogue=self.catalogue)["accounts"]
        return next(card for card in cards if card["id"] == account_id)

    def test_put_round_trip_succeeds_with_the_revision_from_get(self):
        account_id = self._seeded_id()
        card = self._card(account_id)
        self.assertTrue(card.get("rev"))
        result = api.save_payload(account_id, {**card, "billing_arrangement": "prepaid"},
                                  path=self.store)
        self.assertTrue(result["ok"])
        stored = store.accounts_by_id(self.store)[account_id]
        self.assertEqual(stored["billing_arrangement"], "prepaid")
        self.assertNotEqual(stored["rev"], card["rev"])

    def test_put_without_a_revision_conflicts_on_existing_records(self):
        account_id = self._seeded_id()
        card = self._card(account_id)
        body = {key: value for key, value in card.items() if key != "rev"}
        with self.assertRaises(store.MembershipConflict):
            api.save_payload(account_id, {**body, "billing_arrangement": "prepaid"},
                             path=self.store)
        self.assertNotEqual(store.accounts_by_id(self.store)[account_id].get("billing_arrangement"),
                            "prepaid")

    def test_put_with_a_stale_revision_conflicts_and_keeps_the_first_write(self):
        account_id = self._seeded_id()
        first = self._card(account_id)
        api.save_payload(account_id, {**first, "label": "first write"}, path=self.store)
        with self.assertRaises(store.MembershipConflict):
            api.save_payload(account_id, {**first, "label": "stale write"}, path=self.store)
        self.assertEqual(store.accounts_by_id(self.store)[account_id]["label"], "first write")

    def test_put_never_persists_a_client_supplied_revision(self):
        account_id = self._seeded_id()
        card = self._card(account_id)
        result = api.save_payload(account_id, {**card, "rev": "forged-by-client"},
                                  if_rev=card["rev"], path=self.store)
        self.assertTrue(result["ok"])
        self.assertNotEqual(result["account"]["rev"], "forged-by-client")
        self.assertEqual(store.accounts_by_id(self.store)[account_id]["rev"],
                         result["account"]["rev"])

    def test_put_for_unknown_ids_refuses_to_create(self):
        ghost = {**M.member_from_native(native_payload()), "id": "ghost:default"}
        with self.assertRaises(KeyError):
            api.save_payload("ghost:default", {**ghost, "rev": "whatever"},
                             path=self.store)

    def test_records_written_outside_the_store_api_have_no_revision_to_send(self):
        # Mirrors the early UAT seed, which wrote memberships.json directly and
        # bypassed ``save_account``: the card carries no rev, so the PUT the UI
        # builds from it must fail closed instead of adopting the record.
        self.store.write_text(json.dumps({"version": 1, "accounts": [
            {**M.member_from_native(native_payload()), "rev": None}]}))
        stored = store.accounts_by_id(self.store)
        account_id = next(iter(stored))
        self.assertFalse(stored[account_id].get("rev"))
        card = self._card(account_id)
        self.assertFalse(card.get("rev"))
        with self.assertRaises(store.MembershipConflict):
            api.save_payload(account_id, {**card, "billing_arrangement": "prepaid"},
                             path=self.store)

    def test_exhaustion_marks_on_unversioned_records_conflict(self):
        self.store.write_text(json.dumps({"version": 1, "accounts": [
            M.member_from_native(native_payload())]}))
        account_id = next(iter(store.accounts_by_id(self.store)))
        with self.assertRaises(store.MembershipConflict):
            api.declare_payload(account_id, {"scope_id": "account", "scope_kind": "account"},
                                path=self.store)


class StoreContract(TempStore):
    def test_editing_an_existing_membership_requires_a_revision(self):
        account = M.member_from_native(native_payload())
        saved = store.save_account(account, self.store)
        with self.assertRaises(store.MembershipConflict):
            store.save_account(account, self.store)
        with self.assertRaises(store.MembershipConflict):
            store.save_account({**account, "label": "x"}, self.store, if_rev="stale")
        ok = store.save_account({**account, "label": "x"}, self.store, if_rev=saved["account"]["rev"])
        self.assertEqual(ok["account"]["label"], "x")

    def test_saving_an_existing_membership_keeps_its_position(self):
        first = M.member_from_native(native_payload("openai-codex"))
        second = M.member_from_native(native_payload("commandcode"))
        saved_first = store.save_account(first, self.store)
        store.save_account(second, self.store)
        store.save_account({**first, "label": "renamed"},
                           self.store, if_rev=saved_first["account"]["rev"])
        ids = [account["id"] for account in store.load_store(self.store)["accounts"]]
        self.assertEqual(ids, [first["id"], second["id"]])

    def test_fee_summary_uses_memberships_by_currency_and_period(self):
        goat = {**M.member_from_native(native_payload("commandcode")),
                "plan_id": "commandcode.goat"}
        plus = {**M.member_from_native(native_payload("openai-codex")),
                "plan_id": "openai-codex.chatgpt-plus"}
        store.save_account(goat, self.store)
        store.save_account(plus, self.store)
        summary = api.fee_summary_payload(path=self.store, catalogue=self.catalogue,
                                          at="2026-10-30T12:00:00Z")
        self.assertEqual(summary["totals_by_currency_period"], {"USD/month": 30.0})
        self.assertEqual(len(summary["fees"]), 2)
        self.assertEqual({item["basis"] for item in summary["fees"]}, {"catalogue"})
        self.assertTrue(all(isinstance(item["allowances"], list) for item in summary["fees"]))
        self.assertTrue(all(item["published"]["plan_id"] == item["plan_id"] for item in summary["fees"]))

    def test_corrupt_membership_store_fails_closed_for_fee_summary(self):
        self.store.write_text('{"version":1,"accounts":null}')
        with self.assertRaises(store.StoreUnreadable):
            api.fee_summary_payload(path=self.store, catalogue=self.catalogue)

    def test_user_plan_stays_account_scoped_and_survives_catalogue_updates(self):
        account = M.member_from_native(native_payload("openai-codex"))
        custom_id = f"custom:{account['id']}"
        custom = {
            "id": custom_id, "name": "Workday plan",
            "price": {"amount": 14, "currency": "USD", "period": "month"},
            "billing_cycle": {"anchor_day": 7, "period": "month"},
            "allowances": [{"id": "session", "label": "Five-hour window",
                            "kind": "rolling", "duration_minutes": 300,
                            "scope": "account"}],
            "model_restrictions": ["provider/model-a"],
            "effective_from": "2026-10-01", "effective_to": None,
        }
        document = {**account, "plan_id": custom_id, "custom_plan": custom}
        store.save_account(document, self.store)
        card = api.accounts_payload(path=self.store, catalogue=self.catalogue,
                                    at="2026-10-30T12:00:00Z")["accounts"][0]
        self.assertEqual(card["plan"]["source"], "user_defined")
        self.assertEqual(card["plan"]["name"], "Workday plan")
        self.assertEqual(card["fee"]["basis"], "custom")
        self.assertEqual(card["fee"]["effective"]["amount"], 14)
        self.assertEqual(card["quota"]["windows"][0]["id"], "session")
        self.assertEqual(card["plan"]["model_restrictions"], ["provider/model-a"])
        self.assertTrue(any(p["id"] == custom_id for p in card["plan_choices"]))

    def test_custom_plan_rejects_secret_or_cross_account_fields(self):
        account = M.member_from_native(native_payload("openai-codex"))
        custom_id = f"custom:{account['id']}"
        invalid = {**account, "plan_id": custom_id,
                   "custom_plan": {"id": custom_id, "name": "Bad", "api_key": "never"}}
        with self.assertRaises(ValueError) as ctx:
            store.save_account(invalid, self.store)
        self.assertIn("unknown custom plan fields", str(ctx.exception))

    def test_unknown_fields_are_rejected_rather_than_stored(self):
        account = {**M.member_from_native(native_payload()), "secrets": "nope"}
        with self.assertRaises(ValueError) as ctx:
            store.save_account(account, self.store)
        self.assertIn("unknown fields", str(ctx.exception))
        self.assertFalse(self.store.exists())

    def test_two_accounts_saved_concurrently_do_not_lose_each_other(self):
        a = M.member_from_native(native_payload("openai-codex"))
        b = M.member_from_native(native_payload("anthropic", plan="Pro"))
        results: list[Exception] = []

        def save(account):
            try:
                store.save_account(account, self.store)
            except Exception as exc:  # pragma: no cover - surfaced below
                results.append(exc)

        threads = [threading.Thread(target=save, args=(acc,)) for acc in (a, b)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results, [])
        self.assertEqual(len(store.load_store(self.store)["accounts"]), 2)

    def test_a_corrupt_store_reports_the_error_instead_of_claiming_empty(self):
        self.store.write_text("{not json")
        data = store.load_store(self.store)
        self.assertFalse(data["loaded"])
        self.assertIn("unreadable", data["error"])


class BillingArrangementContract(TempStore):
    def test_legacy_subscription_api_only_round_trip_preserves_details(self):
        account = {**M.member_from_native(native_payload()),
                   "plan_id": "openai-codex.chatgpt-plus",
                   "fee_overrides": [{"id": "legacy", "amount": 17, "currency": "GBP",
                                      "period": "year", "reason": "legacy_pricing"}]}
        saved = store.save_account(account, self.store)["account"]
        before = api.accounts_payload(path=self.store, catalogue=self.catalogue)["accounts"][0]
        self.assertEqual(before["effective_arrangement"], "subscription")
        self.assertEqual(before["fee"]["effective"]["amount"], 17)
        changed = api.save_payload(saved["id"], {**before, "api_only": True}, path=self.store)
        card = api.accounts_payload(path=self.store, catalogue=self.catalogue)["accounts"][0]
        self.assertEqual(card["effective_arrangement"], "api_only")
        self.assertEqual(card["fee"]["basis"], "api_only")
        self.assertIsNone(card["fee"]["effective"]["amount"])
        self.assertEqual(api.fee_summary_payload(path=self.store, catalogue=self.catalogue)["fees"], [])
        self.assertEqual(card["plan_id"], account["plan_id"])
        self.assertEqual(card["fee_overrides"], account["fee_overrides"])
        rediscovered = {**account, "plan_id": None, "fee_overrides": []}
        store.upsert_discovered([rediscovered], self.store)
        card = api.accounts_payload(path=self.store, catalogue=self.catalogue)["accounts"][0]
        self.assertTrue(card["api_only"])
        self.assertEqual(card["fee_overrides"], account["fee_overrides"])
        api.save_payload(saved["id"], {**card, "api_only": False}, path=self.store)
        restored = api.accounts_payload(path=self.store, catalogue=self.catalogue)["accounts"][0]
        self.assertEqual(restored["effective_arrangement"], "subscription")
        self.assertEqual(restored["fee"]["effective"]["amount"], 17)
        self.assertEqual(restored["fee"]["effective"]["period"], "year")
        self.assertEqual(restored["fee"]["effective"]["currency"], "GBP")

    def test_prepaid_unconfirmed_and_invalid_values(self):
        account = M.member_from_native(native_payload())
        self.assertEqual(M.billing_arrangement(account), "unconfirmed")
        self.assertEqual(M.billing_arrangement({**account, "migrated_from": {"kind": "prepaid"}}), "prepaid")
        saved = store.save_account({**account, "billing_arrangement": "prepaid"}, self.store)["account"]
        self.assertEqual(api.accounts_payload(path=self.store, catalogue=self.catalogue)["accounts"][0]["effective_arrangement"], "prepaid")
        card = api.accounts_payload(path=self.store, catalogue=self.catalogue)["accounts"][0]
        api.save_payload(saved["id"], {**card, "billing_arrangement": "unconfirmed", "plan_id": "openai-codex.chatgpt-plus"}, path=self.store)
        card = api.accounts_payload(path=self.store, catalogue=self.catalogue)["accounts"][0]
        self.assertIsNone(card["fee"]["effective"]["amount"])
        saved = store.load_store(self.store)["accounts"][0]
        for field, value in (("api_only", "yes"), ("billing_arrangement", "invalid")):
            with self.assertRaises(ValueError):
                store.save_account({**saved, field: value}, self.store, if_rev=saved["rev"])

    def test_nous_oauth_account_offers_current_tiers_and_preserves_old_selection(self):
        account = M.member_from_native(native_payload("nous"))
        card = api.account_card(account, self.catalogue)
        choices = {p["id"]: p for p in card["plan_choices"]}
        self.assertEqual({key: choices[key]["price"]["amount"] for key in
                          ("nous.free", "nous.plus", "nous.super", "nous.ultra")},
                         {"nous.free": 0, "nous.plus": 20, "nous.super": 100, "nous.ultra": 200})
        self.assertIn("nous.portal", choices)
        self.assertFalse(choices["nous.plus"]["access"]["provider_api"])
        self.assertIn("API-key", choices["nous.plus"]["notes"])
        old = {**account, "plan_id": "nous.portal", "fee_overrides": [
            {"id": "old-price", "amount": 15, "currency": "GBP", "period": "month", "reason": "legacy_pricing"}]}
        saved = store.save_account(old, self.store)["account"]
        selected = api.accounts_payload(path=self.store, catalogue=self.catalogue)["accounts"][0]
        self.assertEqual(selected["plan_id"], "nous.portal")
        self.assertEqual(selected["fee"]["effective"]["amount"], 15)
        api.save_payload(saved["id"], {**selected, "plan_id": "nous.plus"}, path=self.store)
        changed = api.accounts_payload(path=self.store, catalogue=self.catalogue)["accounts"][0]
        self.assertEqual(changed["fee"]["effective"]["amount"], 15)
        self.assertEqual(changed["fee"]["effective"]["currency"], "GBP")

    def test_alias_routes_offer_existing_copilot_and_xai_plans_without_merging_accounts(self):
        self.counts = {"copilot": 1, "copilot-acp": 1, "xai": 1, "xai-oauth": 1}
        result = discovery.discover(self.catalogue, include_native=False, home=self.home)
        self.assertEqual({a["family"] for a in result["accounts"]}, {"copilot", "copilot-acp", "xai", "xai-oauth"})
        for account in result["accounts"]:
            card = api.account_card(account, self.catalogue)
            choices = {p["id"] for p in card["plan_choices"]}
            expected = "github-copilot.pro" if account["family"].startswith("copilot") else "xai-oauth.supergrok"
            self.assertIn(expected, choices)
            self.assertGreater(account["catalogue_plans"], 0)


class NativeProbeContract(TempStore):
    """Why an account has no reading is data the pane must not have to guess.

    A stored read made no provider call; a native read that Hermes cannot serve
    and one that failed are different answers, and neither is zero usage. The
    card carries the probe state and public reason so the pane can say which,
    and the probe never becomes a stored field when the card is posted back.
    """

    def _seed(self):
        account = {**M.member_from_native(native_payload()), "family": "openai-codex",
                   "id": "openai-codex:default"}
        store.save_account(account, self.store)
        return account

    def _probe(self, state, reason=""):
        return mock.patch.object(discovery, "probe_providers",
                                 return_value={"openai-codex": {"state": state,
                                                                "snapshot": native_payload() if state == "ok" else None,
                                                                "reason": reason}})

    def test_a_stored_read_makes_no_claim_about_the_provider(self):
        self._seed()
        card = api.accounts_payload(path=self.store, catalogue=self.catalogue)["accounts"][0]
        self.assertIsNone(card["native_probe"],
                          "no provider read was made, so there is no probe to report")
        self.assertEqual(card["quota"]["provider_state"], "absent")

    def test_a_successful_provider_read_is_reported_as_ok(self):
        self._seed()
        with self._probe("ok"):
            card = api.accounts_payload(native=True, path=self.store, home=self.home,
                                        catalogue=self.catalogue)["accounts"][0]
        self.assertEqual(card["native_probe"]["state"], "ok")
        # The fixture is dated, so the reading may already be stale; what
        # matters is that it is a real provider reading, not an absence.
        self.assertIn(card["quota"]["provider_state"], {"live", "stale"})
        self.assertTrue(card["quota"]["windows"])

    def test_a_route_hermes_cannot_read_is_unsupported_not_a_failure(self):
        self._seed()
        with self._probe("unsupported", "the hermes CLI is not on PATH"):
            card = api.accounts_payload(native=True, path=self.store, home=self.home,
                                        catalogue=self.catalogue)["accounts"][0]
        self.assertEqual(card["native_probe"]["state"], "unsupported")
        self.assertIn("PATH", card["native_probe"]["reason"])
        # No snapshot, so the quota view stays absent rather than reading zero.
        self.assertEqual(card["quota"]["provider_state"], "absent")
        self.assertEqual(card["quota"]["windows"], [])

    def test_a_failed_read_is_reported_as_an_error_with_its_reason(self):
        self._seed()
        with self._probe("error", "usage read failed: TimeoutExpired"):
            card = api.accounts_payload(native=True, path=self.store, home=self.home,
                                        catalogue=self.catalogue)["accounts"][0]
        self.assertEqual(card["native_probe"]["state"], "error")
        self.assertIn("TimeoutExpired", card["native_probe"]["reason"])

    def test_discovery_carries_the_probe_to_the_cards_it_returns(self):
        """Discover returns cards too: a failed read must not become silence."""
        # No provider read means no probe outcome to report — and no `hermes`
        # subprocess in the test process.
        out = discovery.discover(self.catalogue, include_native=False, home=self.home)
        self.assertEqual(out["probes"], {}, "a stored discovery claims no probe")
        def probe(providers, *, home=None, budget_seconds=10.0):
            return {p: {"state": "unsupported", "snapshot": None,
                        "reason": "the hermes CLI is not on PATH"} for p in providers}

        with mock.patch.object(discovery, "probe_providers", side_effect=probe):
            payload = api.discover_payload(include_native=True, path=self.store, home=self.home,
                                           catalogue=self.catalogue)
        cards = {card["family"]: card for card in payload["accounts"]}
        self.assertEqual(cards["openai-codex"]["native_probe"]["state"], "unsupported")
        self.assertIn("PATH", cards["openai-codex"]["native_probe"]["reason"])

    def test_a_caller_that_already_probed_can_pass_the_outcomes_in(self):
        self._seed()
        card = api.accounts_payload(native=True, path=self.store, home=self.home,
                                    catalogue=self.catalogue,
                                    native_snapshots={},
                                    native_probes={"openai-codex": {"state": "error",
                                                                    "reason": "usage read failed: TimeoutExpired"}}
                                    )["accounts"][0]
        self.assertEqual(card["native_probe"]["state"], "error")
        self.assertIn("TimeoutExpired", card["native_probe"]["reason"])

    def test_the_probe_is_never_persisted_when_a_card_is_posted_back(self):
        account = self._seed()
        with self._probe("error", "usage read failed: TimeoutExpired"):
            card = api.accounts_payload(native=True, path=self.store, home=self.home,
                                        catalogue=self.catalogue)["accounts"][0]
        self.assertEqual(card["native_probe"]["state"], "error")
        saved = api.save_payload(account["id"], {**card, "plan_id": "openai-codex.chatgpt-plus"},
                                 path=self.store)
        self.assertEqual(saved["account"]["plan_id"], "openai-codex.chatgpt-plus")
        stored = json.loads(Path(self.store).read_text())
        blob = json.dumps(stored)
        self.assertNotIn("native_probe", blob,
                         "a probe describes one request and must never be stored")
        self.assertNotIn("TimeoutExpired", blob)


class DiscoveryContract(TempStore):
    def test_aliases_collapse_and_connectors_are_not_providers(self):
        slots = discovery.credential_slots(self.home)
        self.assertEqual(set(slots), {"openai-codex", "commandcode", "commandcode-anthropic"})
        self.assertEqual(sorted(slots["commandcode"]["route_slugs"]), ["commandcode", "commandcode-chat"])
        self.assertNotIn("photon", slots)

    def test_emptied_pool_entries_are_not_configured_providers(self):
        # F138: a route left behind with zero slots (logout/removal residue,
        # which `hermes auth list` no longer shows) must not count as a
        # configured family — otherwise For You shows that provider's
        # updates although nothing is configured in this profile.
        # Malformed values (non-int counts) raise instead: see
        # test_discovery_compat malformed-count coverage.
        self.counts = {"openai-codex": 1, "copilot": 0}
        slots = discovery.credential_slots(self.home)
        self.assertEqual(set(slots), {"openai-codex"})
        self.assertEqual(slots["openai-codex"]["slots"], 1)

    def test_custom_routes_keep_exact_slot_counts(self):
        self.counts = {"custom:office": 3, "custom:studio": 1}
        found = discovery.discover(self.catalogue, include_native=False, home=self.home)
        self.assertEqual(found["slots"], {
            "custom:office": {"slots": 3, "route_slugs": ["custom:office"]},
            "custom:studio": {"slots": 1, "route_slugs": ["custom:studio"]},
        })
        self.assertEqual([account["family"] for account in found["accounts"]],
                         ["custom:office", "custom:studio"])

    def test_unavailable_inventory_does_not_touch_saved_accounts(self):
        # Degraded, not failed: no native families, saved accounts intact,
        # and the payload says the inventory (not the families) is missing.
        store.save_account(M.member_from_native(native_payload()), self.store)
        before = self.store.read_bytes()
        with mock.patch.object(discovery, "_slot_counts",
                               side_effect=discovery.CredentialInventoryUnavailable):
            payload = api.discover_payload(path=self.store, catalogue=self.catalogue,
                                           home=self.home)
        self.assertEqual(self.store.read_bytes(), before)
        self.assertEqual(payload["native_inventory"], "unavailable")
        self.assertEqual(payload["discovered"], 0)
        self.assertEqual(payload["catalogued_without_credential"], [])
        self.assertTrue(any("unavailable" in note for note in payload["notes"]))
        self.assertEqual(len(payload["accounts"]), 1)

    def test_slot_only_accounts_are_marked_without_a_usage_source(self):
        found = discovery.discover(self.catalogue, include_native=False, home=self.home)
        block = next(a for a in found["accounts"] if a["family"] == "commandcode")
        self.assertEqual(block["usage_source"], "none")
        self.assertIsNone(block["plan_hint"])
        self.assertGreater(block["catalogue_plans"], 0)

    def test_native_snapshot_normalises_resets_at(self):
        proc = mock.Mock(returncode=0, stdout=json.dumps(native_payload()), stderr="")
        with mock.patch.object(discovery, "_hermes_binary", return_value="/usr/bin/hermes"), \
             mock.patch.object(discovery, "_run_usage", return_value=proc):
            probe = discovery.native_snapshot("openai-codex", home=self.home, cache_seconds=0)
        self.assertEqual(probe["state"], "ok")
        self.assertEqual(probe["snapshot"]["windows"][1]["reset_at"], "2026-11-04T14:16:38+00:00")

    def test_a_provider_without_usage_is_a_state_not_an_error(self):
        proc = mock.Mock(returncode=1, stdout="", stderr="")
        with mock.patch.object(discovery, "_hermes_binary", return_value="/usr/bin/hermes"), \
             mock.patch.object(discovery, "_run_usage", return_value=proc):
            probe = discovery.native_snapshot("commandcode", home=self.home, cache_seconds=0)
        self.assertEqual(probe["state"], "unavailable")
        self.assertIsNone(probe["snapshot"])

    def test_a_missing_cli_is_unsupported_not_unavailable(self):
        with mock.patch.object(discovery, "_hermes_binary", return_value=None):
            probe = discovery.native_snapshot("openai-codex", home=self.home, cache_seconds=0)
        self.assertEqual(probe["state"], "unsupported")


class PrefillContract(TempStore):
    def _discover_with_native(self):
        proc = mock.Mock(returncode=0, stdout=json.dumps(native_payload()), stderr="")

        def fake_run(cmd, **kwargs):
            return proc if "openai-codex" in cmd else mock.Mock(returncode=1, stdout="", stderr="")

        with mock.patch.object(discovery, "_hermes_binary", return_value="/usr/bin/hermes"), \
             mock.patch.object(discovery, "_run_usage", side_effect=fake_run):
            return api.discover_payload(include_native=True, path=self.store, home=self.home,
                                        catalogue=self.catalogue)

    def test_codex_prefill_supplies_plan_hint_and_percentage_windows(self):
        payload = self._discover_with_native()
        codex = next(a for a in payload["accounts"] if a["family"] == "openai-codex")
        self.assertEqual(codex["plan_hint"], "Plus")
        self.assertEqual(codex["usage_source"], "usage_api")
        self.assertIsNone(codex["plan_id"], "a proposal must not auto-select a catalogue plan")
        self.assertEqual(codex["plan_proposal"]["confidence"], "alias")
        self.assertTrue(codex["plan_proposal"]["requires_confirmation"])
        labels = {w["id"]: w for w in codex["quota"]["windows"]}
        self.assertEqual(labels["weekly"]["used_percent"], 24.0)
        self.assertEqual(labels["weekly"]["basis"], ["provider_reported"])
        # No plan chosen yet, so there is no fee basis to show — never $0.00.
        self.assertEqual(codex["fee"]["basis"], "no_plan")

    def test_discovery_probes_each_provider_once_per_request(self):
        calls = []

        def counting_probe(providers, *, home=None, budget_seconds=10.0):
            providers = list(providers)
            calls.append(providers)
            return {p: {"state": "ok", "snapshot": native_payload(), "reason": ""}
                    for p in providers}

        with mock.patch.object(discovery, "probe_providers", side_effect=counting_probe):
            payload = api.discover_payload(include_native=True, path=self.store, home=self.home,
                                           catalogue=self.catalogue)
        self.assertEqual(len(calls), 1, calls)
        codex = next(a for a in payload["accounts"] if a["family"] == "openai-codex")
        self.assertTrue(codex["quota"]["windows"], "native quota rows are preserved")

    def test_saved_family_absent_from_credentials_is_not_probed_again(self):
        ghost = {**M.member_from_native(native_payload()), "family": "ghostfam", "id": "ghostfam:default"}
        store.save_account(ghost, self.store)
        calls = []

        def counting_probe(providers, *, home=None, budget_seconds=10.0):
            providers = list(providers)
            calls.append(providers)
            return {p: {"state": "ok", "snapshot": native_payload(), "reason": ""}
                    for p in providers}

        with mock.patch.object(discovery, "probe_providers", side_effect=counting_probe):
            payload = api.discover_payload(include_native=True, path=self.store, home=self.home,
                                           catalogue=self.catalogue)
        self.assertEqual(len(calls), 1, calls)
        self.assertNotIn("ghostfam", calls[0])
        self.assertIn("ghostfam", {a["family"] for a in payload["accounts"]})

    def test_rediscovery_flags_a_changed_provider_plan_without_applying_it(self):
        payload = self._discover_with_native()
        codex = next(a for a in payload["accounts"] if a["family"] == "openai-codex")
        api.save_payload(codex["id"], {**codex, "plan_id": "openai-codex.chatgpt-plus"}, path=self.store)
        discovery._CACHE.clear()  # the 60s usage cache would replay the Plus snapshot
        proc = mock.Mock(returncode=0, stdout=json.dumps(native_payload(plan="Pro")), stderr="")

        def fake_run(cmd, **kwargs):
            return proc if "openai-codex" in cmd else mock.Mock(returncode=1, stdout="", stderr="")

        with mock.patch.object(discovery, "_hermes_binary", return_value="/usr/bin/hermes"), \
             mock.patch.object(discovery, "_run_usage", side_effect=fake_run):
            again = api.discover_payload(include_native=True, path=self.store, home=self.home,
                                         catalogue=self.catalogue)
        codex2 = next(a for a in again["accounts"] if a["family"] == "openai-codex")
        self.assertEqual(codex2["plan_id"], "openai-codex.chatgpt-plus", "never auto-apply a new plan")
        flag = codex2["plan_reconfirmation"]
        self.assertTrue(flag["required"])
        self.assertIsNone(flag["suggested_plan_id"], "tiered Pro label names no single plan")
        self.assertEqual(flag["reported_label"], "Pro")

    def test_plan_guidance_ignores_a_snapshot_belonging_to_another_account(self):
        account = {"id": "openai-codex:second", "family": "openai-codex",
                   "identity": "codex:acct_2:user_9",
                   "plan_id": "openai-codex.chatgpt-plus"}
        foreign = {**native_payload(plan="Pro"), "identity": "codex:acct_1:user_9"}
        card = api.account_card(account, self.catalogue, foreign)
        self.assertEqual(card["native_state"], "identity_mismatch")
        self.assertIsNone(card["plan_reconfirmation"],
                          "one family snapshot must not reflag the other account's plan")
        self.assertIsNone(card["plan_proposal"])

    def test_prefill_does_not_change_the_fee_until_the_plan_is_confirmed(self):
        payload = self._discover_with_native()
        codex = next(a for a in payload["accounts"] if a["family"] == "openai-codex")
        self.assertIsNone(codex["fee"]["effective"]["amount"])

    def test_rediscovery_preserves_the_owner_choice_and_override(self):
        payload = self._discover_with_native()
        codex = next(a for a in payload["accounts"] if a["family"] == "openai-codex")
        chosen = {**codex,
                  "plan_id": "openai-codex.chatgpt-plus",
                  "fee_overrides": [{"id": "o1", "amount": 17.0, "currency": "GBP", "period": "month",
                                     "reason": "discount", "effective_from": "2026-01-01T00:00:00Z",
                                     "recorded_at": "2026-10-30T00:00:00Z"}]}
        api.save_payload(chosen["id"], chosen, path=self.store)
        again = self._discover_with_native()
        codex2 = next(a for a in again["accounts"] if a["family"] == "openai-codex")
        self.assertEqual(codex2["plan_id"], "openai-codex.chatgpt-plus")
        self.assertEqual(len(codex2["fee_overrides"]), 1)
        self.assertEqual(codex2["fee"]["basis"], "declared")
        self.assertFalse(codex2["fee"]["currency_comparable"])


class ManualQuotaContract(TempStore):
    def _persist(self):
        payload = api.discover_payload(include_native=False, path=self.store, home=self.home,
                                       catalogue=self.catalogue)
        block = next(a for a in payload["accounts"] if a["family"] == "commandcode")
        saved = api.save_payload(block["id"], {**block, "plan_id": "commandcode.goat"}, path=self.store)
        return saved["account"]

    def test_declare_and_clear_keep_the_audit_trail(self):
        account = self._persist()
        declared = api.declare_payload(account["id"], {"scope_id": "weekly", "label": "Weekly",
                                                       "note": "hit the wall"}, path=self.store)
        entry_id = declared["entry"]["id"]
        payload = api.accounts_payload(path=self.store, catalogue=self.catalogue)
        card = next(a for a in payload["accounts"] if a["family"] == "commandcode")
        weekly = next(w for w in card["quota"]["windows"] if w["id"] == "weekly")
        self.assertEqual(weekly["state"], "manual")
        self.assertEqual(weekly["used_percent"], 100.0)
        self.assertEqual(weekly["used_percent_from"], "manual")
        self.assertIn("manual", weekly["basis"])

        api.clear_payload(account["id"], entry_id, path=self.store)
        payload = api.accounts_payload(path=self.store, catalogue=self.catalogue)
        card = next(a for a in payload["accounts"] if a["family"] == "commandcode")
        self.assertFalse(card["quota"]["account_exhausted"])
        history = card["manual_exhaustions"][0]
        self.assertEqual(history["state"], "cleared")
        self.assertEqual(history["history"][0]["action"], "cleared")

    def test_a_model_scoped_mark_never_marks_the_account_exhausted(self):
        account = self._persist()
        api.declare_payload(account["id"], {"scope_kind": "model", "scope_id": "opus",
                                            "label": "Opus week"}, path=self.store)
        payload = api.accounts_payload(path=self.store, catalogue=self.catalogue)
        card = next(a for a in payload["accounts"] if a["family"] == "commandcode")
        self.assertFalse(card["quota"]["account_exhausted"])
        self.assertEqual(len(card["quota"]["model_exhausted"]), 1)

    def test_a_discovered_account_can_be_saved_again(self):
        # Discovery writes catalogue_plans and usage_source; the validator must
        # accept them or every later write on that account 422s.
        account = self._persist()
        self.assertIn("usage_source", account)
        self.assertIn("catalogue_plans", account)
        api.declare_payload(account["id"], {"scope_id": "account", "scope_kind": "account"}, path=self.store)

    def test_an_account_wide_mark_counts_as_exhausted(self):
        account = self._persist()
        api.declare_payload(account["id"],
                            {"scope_id": "account", "scope_kind": "account", "label": "Account"},
                            path=self.store)
        payload = api.accounts_payload(path=self.store, catalogue=self.catalogue)
        card = next(a for a in payload["accounts"] if a["family"] == "commandcode")
        self.assertTrue(card["quota"]["account_exhausted"])
        row = next(w for w in card["quota"]["windows"] if w["id"] == "account")
        self.assertEqual(row["scope"], "account")
        self.assertEqual(row["used_percent_from"], "manual")

    def test_an_unknown_usage_source_is_rejected(self):
        account = self._persist()
        with self.assertRaises(ValueError) as ctx:
            store.save_account({**account, "usage_source": "probably"}, self.store,
                               if_rev=account.get("rev"))
        self.assertIn("usage_source", str(ctx.exception))

    def test_declaring_on_an_unknown_account_is_a_lookup_miss(self):
        with self.assertRaises(KeyError):
            api.declare_payload("nobody:default", {"scope_id": "weekly"}, path=self.store)

    def test_a_passed_reset_instant_clears_the_mark_on_read(self):
        account = self._persist()
        api.declare_payload(account["id"], {"scope_id": "weekly", "reset_at": "2020-01-01T00:00:00Z"},
                            path=self.store)
        payload = api.accounts_payload(path=self.store, catalogue=self.catalogue)
        card = next(a for a in payload["accounts"] if a["family"] == "commandcode")
        self.assertFalse(card["quota"]["account_exhausted"])
        weekly = next(w for w in card["quota"]["windows"] if w["id"] == "weekly")
        self.assertEqual(weekly["state"], "no_data")


class PlansEndpointContract(TempStore):
    def test_totals_match_the_catalogue_and_every_source_resolves(self):
        payload = api.plans_payload()
        totals = payload["totals"]
        self.assertEqual(totals["plans"], len(payload_family_plans(payload)))
        self.assertEqual(totals["verified"] + totals["provisional"] + totals["retired"]
                         + totals["placeholders"], totals["plans"])
        sources = {s["id"] for s in payload["sources"]}
        for family in payload["families"]:
            for plan in family["plans"]:
                self.assertIn(plan["verification"]["source_id"], sources)

    def test_retired_plans_split_by_priced_status(self):
        # Priced retired plans get their own bucket; unpriced retired plans
        # stay in placeholders ("without a published fee"). Catalogue
        # 2026-12-02.1 activates this shape with commandcode.provider:
        # 52 verified + 0 provisional + 1 retired + 13 placeholders = 66.
        def plan(pid, family, amount, status):
            return {"plan_id": pid, "provider_family": family,
                    "price": {"amount": amount, "currency": "USD", "period": "month"},
                    "verification": {"status": status, "source_id": "fixture"}}
        book = {"catalogue_version": "fixture", "generated_at": "2026-12-03T00:00:00Z",
                "sources": [{"id": "fixture"}], "plans": [
                    plan("a.v", "a", 10, "verified"),
                    plan("b.r", "b", 20, "retired"),
                    plan("c.r", "c", None, "retired"),
                    plan("d.p", "d", None, "verified"),
                ]}
        totals = api.plans_payload(catalogue=book)["totals"]
        self.assertEqual(totals["plans"], 4)
        self.assertEqual(totals["verified"], 1)
        self.assertEqual(totals["provisional"], 0)
        self.assertEqual(totals["retired"], 1)
        self.assertEqual(totals["placeholders"], 2)
        self.assertEqual(totals["verified"] + totals["provisional"] + totals["retired"]
                         + totals["placeholders"], totals["plans"])

    def test_served_vocabulary_matches_the_model(self):
        # The pane renders its selects from this list; a drift here is a 422 on
        # save, so it is pinned on both sides of the boundary.
        payload = api.plans_payload()
        self.assertEqual(payload["vocabulary"]["override_reasons"], list(M.OVERRIDE_REASONS))
        self.assertEqual(payload["vocabulary"]["currencies"], list(M.CURRENCIES))
        self.assertEqual(payload["vocabulary"]["periods"], list(M.PERIODS))

    def test_commandcode_plans_are_verified_with_credit_windows(self):
        payload = api.plans_payload()
        cc = next(f for f in payload["families"] if f["family"] == "commandcode")
        verified = [p for p in cc["plans"] if p["verification"]["status"] == "verified"]
        self.assertGreaterEqual(len(verified), 7)
        goat = next(p for p in cc["plans"] if p["id"] == "commandcode.goat")
        self.assertEqual(goat["price"]["amount"], 10.0)
        windows = {w["id"]: w for w in goat["entitlements"]["windows"]}
        self.assertEqual(windows["weekly"]["amount"], 50.0)
        self.assertEqual(windows["weekly"]["limit"], "credit_value_usd")
        self.assertEqual(windows["monthly-credit"]["amount"], 100.0)
        self.assertEqual(windows["monthly-credit"]["kind"], "billing_cycle")
        self.assertTrue(goat["access"]["provider_api"])

    def test_custom_plan_rejects_malformed_allowances_and_dates(self):
        account = M.member_from_native(native_payload("openai-codex"))
        custom_id = f"custom:{account['id']}"
        for plan in (
            {"id": custom_id, "name": "Bad", "allowances": None},
            {"id": custom_id, "name": "Bad", "allowances": [{"label": "x", "kind": "mystery"}]},
            {"id": custom_id, "name": "Bad", "effective_from": "not-a-date"},
            {"id": custom_id, "name": "Bad", "model_restrictions": "model-a"},
        ):
            with self.subTest(plan=plan), self.assertRaises(ValueError):
                store.save_account({**account, "plan_id": custom_id, "custom_plan": plan}, self.store)


class IdentityCardContract(TempStore):
    """F119 at the card level: an anonymous reading is not a named account's."""

    def _card_for(self, account, snapshot):
        store.save_account(account, self.store)
        cards = api.accounts_payload(path=self.store, catalogue=self.catalogue,
                                     native_snapshots={"openai-codex": snapshot})["accounts"]
        return next(card for card in cards if card["id"] == account["id"])

    def test_anonymous_snapshot_on_a_named_account_is_unverified(self):
        named = {**M.member_from_native(native_payload()), "family": "openai-codex",
                 "id": "openai-codex:work", "identity": "codex:acct_9:user_1",
                 "identity_source": "native"}
        card = self._card_for(named, dict(native_payload(), identity=None))
        self.assertEqual(card["native_state"], "identity_unverified")
        self.assertEqual(card["quota"]["provider_state"], "identity_unverified")
        self.assertFalse(any("provider_reported" in (w.get("basis") or [])
                             for w in card["quota"]["windows"]),
                         "an unattributed reading must not render on a named card")
        # An unattributed plan label must not drive plan guidance either.
        self.assertIsNone(card["plan_reconfirmation"])
        self.assertIsNone((card["plan_proposal"] or {}).get("plan_id"))

    def test_anonymous_snapshot_on_the_default_slot_still_applies(self):
        account = {**M.member_from_native(native_payload()), "family": "openai-codex",
                   "id": "openai-codex:default"}
        card = self._card_for(account, dict(native_payload(), identity=None))
        # The fixture is dated, so the reading may already be stale; what
        # matters is that the default slot still shows its reading.
        self.assertIn(card["native_state"], {"live", "stale"})
        self.assertTrue(card["quota"]["windows"])


class NonFiniteWriteContract(TempStore):
    """F120 at the store boundary: a non-finite fee is rejected, data untouched."""

    def test_nan_fee_override_is_rejected_and_leaves_the_store_untouched(self):
        account = M.member_from_native(native_payload())
        store.save_account(account, self.store)
        before = Path(self.store).read_bytes()
        card = api.accounts_payload(path=self.store, catalogue=self.catalogue)["accounts"][0]
        bad = {**card, "fee_overrides": [{"id": "r1", "amount": float("nan"),
                                          "currency": "USD", "period": "month",
                                          "reason": "other",
                                          "effective_from": "2026-11-01T00:00:00Z"}]}
        with self.assertRaises(ValueError):
            api.save_payload(card["id"], bad, path=self.store)
        self.assertEqual(Path(self.store).read_bytes(), before,
                         "a rejected write must not touch the owner's data")
        self.assertEqual(store.accounts_by_id(self.store)[card["id"]]["fee_overrides"], [])


def payload_family_plans(payload):
    return [plan for family in payload["families"] for plan in family["plans"]]


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import copy
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from wolfmark_ledger import economics, membership, membership_api, membership_store, store
from wolfmark_ledger.pricing import Catalogue, Rate

try:
    from dashboard import plugin_api
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
except ImportError:
    FastAPI = None


AT = "2026-11-10T12:00:00Z"
SHARED_FROM = "2026-09-01T00:00:00Z"


def account(account_id: str, family: str, route_slugs: list[str], *, plan_id: str | None = None,
            arrangement: str = "subscription", identity: str | None = None,
            fee_overrides: list[dict] | None = None) -> dict:
    return {
        "id": account_id, "family": family, "label": account_id,
        "identity": identity, "route_slugs": route_slugs,
        "credential_present": True, "billing_arrangement": arrangement,
        "api_only": False, "plan_id": plan_id,
        "fee_overrides": list(fee_overrides or []), "manual_exhaustions": [],
    }


class EntitlementStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.path = self.directory / "memberships.json"
        self.book = membership_api.load_plans()

    def save(self, row: dict) -> dict:
        return membership_store.save_account(row, self.path)["account"]

    def card(self, account_id: str, *, at: str = AT) -> dict:
        payload = membership_api.accounts_payload(
            path=self.path, catalogue=self.book, data_dir=self.directory, at=at)
        return next(row for row in payload["accounts"] if row["id"] == account_id)

    def arrange(self, account_id: str, arrangement: str, owner_id: str | None = None,
                *, at: str = AT) -> dict:
        current = self.card(account_id, at=at)
        return membership_store.set_account_arrangement(
            account_id, arrangement, if_rev=current["rev"],
            if_route_rev=current["route_entitlement_rev"], owner_account_id=owner_id,
            path=self.path, catalogue=self.book, at=at)

    def test_one_paid_entitlement_serves_multiple_routes_and_fee_is_counted_once(self):
        owner = self.save(account("commandcode:default", "commandcode", ["commandcode"],
                                  plan_id="commandcode.pro", identity="cc-account"))
        anthropic = self.save(account("anthropic:default", "anthropic", ["anthropic"],
                                      plan_id="anthropic.claude-pro", identity="anthropic-account"))
        openai = self.save(account("openai-codex:default", "openai-codex", ["openai-codex"],
                                  plan_id="openai-codex.chatgpt-plus", identity="openai-account"))

        self.arrange(anthropic["id"], "included", owner["id"], at=SHARED_FROM)
        self.arrange(openai["id"], "included", owner["id"], at=SHARED_FROM)

        payload = membership_api.accounts_payload(
            path=self.path, catalogue=self.book, data_dir=self.directory, at=AT)
        cards = {row["id"]: row for row in payload["accounts"]}
        self.assertEqual(cards[anthropic["id"]]["effective_arrangement"], "included")
        self.assertEqual(cards[openai["id"]]["effective_arrangement"], "included")
        self.assertEqual(cards[anthropic["id"]]["entitlement_owner_id"], owner["id"])
        self.assertEqual(cards[openai["id"]]["entitlement_owner_id"], owner["id"])
        self.assertEqual(cards[anthropic["id"]]["fee"]["effective"]["amount"], None)
        self.assertEqual(cards[openai["id"]]["fee"]["effective"]["amount"], None)

        fees = membership_api.fee_summary_payload(
            path=self.path, catalogue=self.book, data_dir=self.directory, at=AT)
        self.assertEqual([entry["account_id"] for entry in fees["fees"]], [owner["id"]])
        self.assertEqual(fees["totals_by_currency_period"], {"USD/month": 20.0})
        self.assertEqual(payload["entitlement_store"]["version"], membership_store.ENTITLEMENT_STORE_VERSION)

    def test_two_independent_paid_accounts_keep_two_fees(self):
        first = self.save(account("commandcode:personal", "commandcode", ["commandcode-personal"],
                                  plan_id="commandcode.pro", identity="personal"))
        second = self.save(account("commandcode:work", "commandcode", ["commandcode-work"],
                                   plan_id="commandcode.pro", identity="work"))
        fees = membership_api.fee_summary_payload(
            path=self.path, catalogue=self.book, data_dir=self.directory, at=AT)
        self.assertEqual({entry["account_id"] for entry in fees["fees"]}, {first["id"], second["id"]})
        self.assertEqual(fees["totals_by_currency_period"], {"USD/month": 40.0})

    def test_declared_recurring_fee_can_confirm_planless_owner(self):
        owner = self.save(account(
            "commandcode:declared", "commandcode", ["commandcode-declared"],
            identity="declared", fee_overrides=[{"id": "fee", "amount": 18,
                "currency": "GBP", "period": "month"}]))
        source = self.save(account("anthropic:source", "anthropic", ["anthropic-source"],
                                   plan_id="anthropic.claude-pro", identity="source"))
        self.arrange(source["id"], "included", owner["id"])
        self.assertEqual(self.card(source["id"])["entitlement_owner_id"], owner["id"])
        no_fee = self.save(account("commandcode:unknown", "commandcode", ["commandcode-unknown"],
                                   identity="unknown"))
        with self.assertRaisesRegex(ValueError, "confirmed paid subscription"):
            self.arrange(source["id"], "included", no_fee["id"])

    def test_billing_states_remain_distinct_and_free_tier_is_not_a_paid_entitlement(self):
        owner = self.save(account("commandcode:paid", "commandcode", ["commandcode-paid"],
                                  plan_id="commandcode.pro", identity="paid"))
        unknown = self.save(account("anthropic:unknown", "anthropic", ["anthropic-unknown"],
                                     plan_id="anthropic.claude-pro", arrangement="unconfirmed"))
        no_plan = self.save(account("anthropic:none", "anthropic", ["anthropic-none"],
                                    arrangement="unconfirmed"))
        prepaid = self.save(account("anthropic:wallet", "anthropic", ["anthropic-wallet"],
                                    plan_id="anthropic.claude-pro"))
        metered = self.save(account("openai-codex:api", "openai-codex", ["openai-codex-api"],
                                    plan_id="openai-codex.chatgpt-plus"))
        free = self.save(account("openai-codex:free", "openai-codex", ["openai-codex-free"],
                                 plan_id="openai-codex.chatgpt-free",
                                 fee_overrides=[{"id": "old-paid-fee", "amount": 20,
                                                 "currency": "USD", "period": "month"}]))

        self.arrange(no_plan["id"], "no_plan")
        self.arrange(prepaid["id"], "prepaid")
        self.arrange(metered["id"], "api_only")
        cards = {row["id"]: row for row in membership_api.accounts_payload(
            path=self.path, catalogue=self.book, data_dir=self.directory, at=AT)["accounts"]}

        self.assertEqual(cards[unknown["id"]]["effective_arrangement"], "unconfirmed")
        self.assertIsNone(cards[unknown["id"]]["fee"]["effective"]["amount"])
        self.assertEqual(cards[no_plan["id"]]["effective_arrangement"], "no_plan")
        self.assertIsNone(cards[no_plan["id"]]["fee"]["effective"]["amount"])
        self.assertEqual(cards[prepaid["id"]]["effective_arrangement"], "prepaid")
        self.assertIsNone(cards[prepaid["id"]]["fee"]["effective"]["amount"])
        self.assertEqual(cards[metered["id"]]["effective_arrangement"], "api_only")
        self.assertIsNone(cards[metered["id"]]["fee"]["effective"]["amount"])
        self.assertEqual(cards[free["id"]]["effective_arrangement"], "free_tier")
        self.assertEqual(cards[free["id"]]["fee"]["effective"]["amount"], 0)
        self.assertFalse(membership_store._paid_entitlement(free, self.book, AT))
        fee_ids = {entry["account_id"] for entry in membership_api.fee_summary_payload(
            path=self.path, catalogue=self.book, data_dir=self.directory, at=AT)["fees"]}
        self.assertEqual(fee_ids, {owner["id"], free["id"]})
        with self.assertRaisesRegex(ValueError, "confirmed paid subscription"):
            self.arrange(unknown["id"], "included", free["id"])
        self.assertNotEqual(owner["id"], no_plan["id"])

    def test_invalid_owners_duplicate_claims_and_stale_revision_are_rejected(self):
        owner = self.save(account("commandcode:paid", "commandcode", ["commandcode-paid"],
                                  plan_id="commandcode.pro", identity="paid"))
        source = self.save(account("anthropic:source", "anthropic", ["anthropic-source"],
                                    plan_id="anthropic.claude-pro", identity="source"))
        with self.assertRaisesRegex(ValueError, "cannot own its own"):
            self.arrange(source["id"], "included", source["id"])
        with self.assertRaisesRegex(ValueError, "does not exist"):
            self.arrange(source["id"], "included", "missing:account")

        duplicate = self.save(account("anthropic:duplicate", "anthropic", ["anthropic-source"],
                                      plan_id="anthropic.claude-pro", identity="duplicate"))
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.arrange(source["id"], "included", owner["id"])
        membership_store.delete_account(duplicate["id"], self.path)

        current = self.card(source["id"])
        with self.assertRaises(membership_store.MembershipConflict):
            membership_store.set_account_arrangement(
                source["id"], "included", owner_account_id=owner["id"], if_rev="stale",
                if_route_rev=current["route_entitlement_rev"], path=self.path,
                catalogue=self.book, at=AT)

    def test_missing_owner_and_changed_source_identity_make_relationship_invalid(self):
        owner = self.save(account("commandcode:paid", "commandcode", ["commandcode-paid"],
                                  plan_id="commandcode.pro", identity="paid"))
        source = self.save(account("anthropic:source", "anthropic", ["anthropic-source"],
                                    plan_id="anthropic.claude-pro", identity="source"))
        self.arrange(source["id"], "included", owner["id"], at=SHARED_FROM)
        membership_store.delete_account(owner["id"], self.path)
        stale = self.card(source["id"])
        self.assertEqual(stale["effective_arrangement"], "invalid")
        self.assertIsNone(stale["fee"]["effective"]["amount"])
        self.assertEqual(membership_api.fee_summary_payload(
            path=self.path, catalogue=self.book, data_dir=self.directory, at=AT)["fees"], [])

        restored_owner = self.save(account("commandcode:paid", "commandcode", ["commandcode-paid"],
                                           plan_id="commandcode.pro", identity="paid"))
        self.assertEqual(restored_owner["id"], owner["id"])
        linked = self.card(source["id"])
        changed = {**membership_store.accounts_by_id(self.path)[source["id"]], "identity": "new-source"}
        membership_store.save_account(changed, self.path, if_rev=linked["rev"])
        self.assertEqual(self.card(source["id"])["effective_arrangement"], "invalid")

    def test_historical_relationship_uses_owner_arrangement_effective_at_that_time(self):
        owner = self.save(account("commandcode:paid", "commandcode", ["commandcode-paid"],
                                  plan_id="commandcode.pro", identity="paid"))
        source = self.save(account("anthropic:source", "anthropic", ["anthropic-source"],
                                    plan_id="anthropic.claude-pro", identity="source"))
        self.arrange(source["id"], "included", owner["id"], at=SHARED_FROM)
        self.arrange(owner["id"], "prepaid", at="2026-11-01T00:00:00Z")

        historical = self.card(source["id"], at="2026-10-01T00:00:00Z")
        current = self.card(source["id"], at="2026-11-10T12:00:00Z")

        self.assertEqual(historical["effective_arrangement"], "included")
        self.assertEqual(historical["entitlement_owner_id"], owner["id"])
        self.assertEqual(current["effective_arrangement"], "invalid")

    def test_legacy_case_variants_can_be_explicitly_linked_and_store_is_profile_scoped(self):
        owner = self.save(account("commandcode:paid", "commandcode", ["commandcode-paid"],
                                  plan_id="commandcode.pro", identity="paid"))
        source = self.save(account("anthropic:legacy", "anthropic", ["Anthropic"],
                                    plan_id="anthropic.claude-pro", identity="legacy"))
        other_path = self.directory / "other" / "memberships.json"
        other = membership_store.save_account(
            account("commandcode:other", "commandcode", ["commandcode-other"],
                    plan_id="commandcode.pro", identity="other"), other_path)["account"]
        other_entitlements = membership_store.entitlement_store_path(other_path)
        self.assertFalse(other_entitlements.exists())

        self.arrange(source["id"], "included", owner["id"], at=SHARED_FROM)
        stored = membership_store.load_entitlement_store(self.path)
        self.assertIn("anthropic", stored["routes"])
        self.assertEqual(membership_store.load_entitlement_store(other_path), {"version": 1, "routes": {}})
        self.assertEqual(self.card(source["id"], at=AT)["effective_arrangement"], "included")
        self.assertTrue(other["rev"])

    def test_arrangement_write_rolls_back_membership_if_sidecar_write_fails(self):
        owner = self.save(account("commandcode:paid", "commandcode", ["commandcode-paid"],
                                  plan_id="commandcode.pro", identity="paid"))
        source = self.save(account("anthropic:source", "anthropic", ["anthropic-source"],
                                    plan_id="anthropic.claude-pro", identity="source"))
        before_membership = self.path.read_bytes()
        route_path = membership_store.entitlement_store_path(self.path)
        self.assertFalse(route_path.exists())
        with patch.object(membership_store, "_write_entitlement_store", side_effect=OSError("fixture write failure")):
            with self.assertRaisesRegex(OSError, "fixture write failure"):
                self.arrange(source["id"], "included", owner["id"])
        self.assertEqual(self.path.read_bytes(), before_membership)
        self.assertFalse(route_path.exists())
        self.assertEqual(membership_store.load_entitlement_store(self.path), {"version": 1, "routes": {}})

    def test_arrangement_write_rolls_back_sidecar_if_post_replace_confirmation_fails(self):
        owner = self.save(account("commandcode:paid", "commandcode", ["commandcode-paid"],
                                  plan_id="commandcode.pro", identity="paid"))
        source = self.save(account("anthropic:source", "anthropic", ["anthropic-source"],
                                    plan_id="anthropic.claude-pro", identity="source"))
        before_membership = self.path.read_bytes()
        route_path = membership_store.entitlement_store_path(self.path)
        write = membership_store._write_entitlement_store

        def write_then_fail(routes, target):
            write(routes, target)
            raise OSError("fixture post-replace confirmation failure")

        with patch.object(membership_store, "_write_entitlement_store", side_effect=write_then_fail):
            with self.assertRaisesRegex(OSError, "fixture post-replace confirmation failure"):
                self.arrange(source["id"], "included", owner["id"])
        self.assertEqual(self.path.read_bytes(), before_membership)
        self.assertFalse(route_path.exists())
        self.assertEqual(membership_store.load_entitlement_store(self.path), {"version": 1, "routes": {}})

    @unittest.skipUnless(FastAPI is not None, "FastAPI/httpx not installed")
    def test_http_arrangement_endpoint_requires_explicit_owner_and_saves_relationship(self):
        owner = self.save(account("commandcode:paid", "commandcode", ["commandcode-paid"],
                                  plan_id="commandcode.pro", identity="paid"))
        source = self.save(account("anthropic:source", "anthropic", ["anthropic-source"],
                                    plan_id="anthropic.claude-pro", identity="source"))
        current = self.card(source["id"])
        app = FastAPI()
        app.include_router(plugin_api.router, prefix="/api/plugins/spendsense")
        body = {"arrangement": "included", "owner_account_id": owner["id"],
                "rev": current["rev"], "route_rev": current["route_entitlement_rev"]}
        with patch.object(membership_store, "store_path", return_value=self.path), \
                patch.object(membership_api, "active_catalogue", return_value=(self.book, "bundled")), \
                TestClient(app) as client:
            response = client.put(
                f"/api/plugins/spendsense/membership/accounts/{source['id']}/arrangement", json=body)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["route_entitlement_rev"], self.card(source["id"])["route_entitlement_rev"])


    def test_current_api_only_save_revokes_saved_history_coverage(self):
        # PR #237 review (CodeRabbit major, finding 3): a general
        # membership save can set api_only without a route-history
        # revision, leaving a retained "subscription" history. A check
        # against the CURRENT record (no explicit instant) must refuse
        # that owner. History itself is untouched: the same owner
        # switched *through* set_account_arrangement keeps October
        # coverage, matching the dedicated api_only trend test.
        owner = self.save(account("commandcode:paid", "commandcode", ["commandcode"],
                                  plan_id="commandcode.pro", identity="paid"))
        source = self.save(account("anthropic:shared-api", "anthropic", ["route-anthropic"],
                                   plan_id="anthropic.claude-pro", identity="anthropic"))
        self.arrange(source["id"], "included", owner["id"], at="2026-09-01T00:00:00Z")
        owner_row = next(a for a in membership_store.load_with_seats(self.path)["accounts"]
                         if a["id"] == owner["id"])
        # The general-save route: the stored document plus api_only, as
        # save_payload builds it from a client document (no derived
        # seat fields — save_account rejects those).
        owner_row = {k: v for k, v in owner_row.items()
                     if k not in ("rev", "seat_rev", "seat_revisions")}
        owner_row["api_only"] = True
        result = membership_store.save_account(owner_row, self.path,
                                                if_rev=owner["rev"])
        saved = result["account"]
        resolved_now = membership_store.resolve_route_entitlements(
            membership_store.load_with_seats(self.path)["accounts"],
            membership_store.load_entitlement_store(self.path), self.book)
        self.assertEqual(resolved_now["by_account"][source["id"]]["route_arrangement"],
                         "invalid")
        self.assertNotIn("route-anthropic", resolved_now["included_by_route"])
        # _paid_entitlement's own contract, both directions: a current
        # check refuses the diverged flag even with retained history…
        self.assertFalse(membership_store._paid_entitlement(
            saved, self.book, effective_arrangement="subscription"))
        # … while an explicit historical instant keeps history's answer.
        self.assertTrue(membership_store._paid_entitlement(
            saved, self.book, "2026-10-01T00:00:00Z",
            effective_arrangement="subscription"))

    def test_captured_now_current_report_revokes_diverged_api_only_owner(self):
        # PR #237 review (CodeRabbit major, membership_store.py:170):
        # current reports capture time.time() once and forward it as
        # ``at``. The saved-flag refusal must follow the caller's
        # current-record intent, not a fresh-clock comparison: a
        # captured-now check marked current revokes the diverged owner
        # exactly like a no-instant lookup, at any later wall-clock
        # time, while an unmarked past instant keeps history's answer.
        owner = self.save(account("commandcode:paid", "commandcode", ["commandcode"],
                                  plan_id="commandcode.pro", identity="paid"))
        source = self.save(account("anthropic:shared-api", "anthropic", ["route-anthropic"],
                                   plan_id="anthropic.claude-pro", identity="anthropic"))
        # The owner needs retained subscription history for the diverged
        # flag to be judged against (set through the arrangement path,
        # then diverged by a general save below).
        current_owner = self.card(owner["id"], at="2026-08-01T00:00:00Z")
        membership_store.set_account_arrangement(
            owner["id"], "subscription", if_rev=current_owner["rev"],
            if_route_rev=current_owner["route_entitlement_rev"],
            path=self.path, catalogue=self.book, at="2026-08-01T00:00:00Z")
        self.arrange(source["id"], "included", owner["id"], at="2026-09-01T00:00:00Z")
        owner_row = next(a for a in membership_store.load_with_seats(self.path)["accounts"]
                         if a["id"] == owner["id"])
        owner_row = {k: v for k, v in owner_row.items()
                     if k not in ("rev", "seat_rev", "seat_revisions")}
        owner_row["api_only"] = True
        result = membership_store.save_account(owner_row, self.path,
                                                if_rev=owner["rev"])
        saved = result["account"]
        accounts = membership_store.load_with_seats(self.path)["accounts"]
        routes = membership_store.load_entitlement_store(self.path)
        captured = time.time()
        # The unit contract: intent, not the clock, decides.
        self.assertFalse(membership_store._paid_entitlement(
            saved, self.book, captured, effective_arrangement="subscription",
            current_record=True))
        self.assertTrue(membership_store._paid_entitlement(
            saved, self.book, captured, effective_arrangement="subscription"))
        self.assertTrue(membership_store._paid_entitlement(
            saved, self.book, "2026-10-01T00:00:00Z",
            effective_arrangement="subscription"))
        # The resolver contract the current reports rely on: no
        # instant (current) and captured-now marked current agree —
        # the diverged owner loses the dependent route either way,
        # however much wall-clock time passes after capture.
        for kwargs in ({}, {"at": captured, "current_record": True}):
            resolved = membership_store.resolve_route_entitlements(
                accounts, routes, self.book, **kwargs)
            self.assertEqual(
                resolved["by_account"][source["id"]]["route_arrangement"],
                "invalid")
            self.assertNotIn("route-anthropic",
                             resolved.get("included_by_route") or {})
        # … while the same captured instant without the current
        # marking, and an explicit historical instant, keep October's
        # coverage from the retained history.
        for kwargs in ({"at": captured}, {"at": "2026-10-01T00:00:00Z"}):
            resolved = membership_store.resolve_route_entitlements(
                accounts, routes, self.book, **kwargs)
            self.assertIn("route-anthropic",
                          resolved.get("included_by_route") or {})

    def test_current_report_builders_carry_captured_now_intent(self):
        # PR #237 review (CodeRabbit major, economics.py:740 /
        # allowance_weather.py:519): the digest passes one captured
        # timestamp to economics and weather as well as to its own
        # Analytics lookups. The builders used to derive current-record
        # intent from ``now is None`` alone, so a captured moment read
        # as historical there while the digest's Analytics sections
        # (marked current explicitly) revoked the same diverged owner.
        # Both builders now accept the intent explicitly; the digest
        # and the economics HTTP handler pass it. Historical requests
        # (unmarked) keep history's answer exactly as before.
        from wolfmark_ledger import allowance_weather, digest

        owner = self.save(account("commandcode:paid", "commandcode", ["commandcode"],
                                  plan_id="commandcode.pro", identity="paid"))
        source = self.save(account("anthropic:shared-api", "anthropic", ["route-anthropic"],
                                   plan_id="anthropic.claude-pro", identity="anthropic"))
        current_owner = self.card(owner["id"], at="2026-08-01T00:00:00Z")
        membership_store.set_account_arrangement(
            owner["id"], "subscription", if_rev=current_owner["rev"],
            if_route_rev=current_owner["route_entitlement_rev"],
            path=self.path, catalogue=self.book, at="2026-08-01T00:00:00Z")
        self.arrange(source["id"], "included", owner["id"], at="2026-09-01T00:00:00Z")
        owner_row = next(a for a in membership_store.load_with_seats(self.path)["accounts"]
                         if a["id"] == owner["id"])
        owner_row = {k: v for k, v in owner_row.items()
                     if k not in ("rev", "seat_rev", "seat_revisions")}
        owner_row["api_only"] = True
        membership_store.save_account(owner_row, self.path, if_rev=owner["rev"])

        event_db = self.directory / "usage.db"
        with closing(sqlite3.connect(event_db)) as connection, connection:
            connection.executescript(store._SCHEMA)
            values = {"event_id": "shared-a",
                      "ts": membership._epoch("2026-11-09T00:00:00Z"),
                      "model": "m", "provider": "route-anthropic",
                      "platform": "desktop", "outcome": "ok", "recorded_at": 2,
                      "input_tokens": 1_000_000}
            columns = list(values)
            connection.execute(
                f"INSERT INTO calls ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                list(values.values()))
        rates = Catalogue({"route-anthropic": {"m": Rate(2, 4, .5, 3)}},
                          "fixture", "test", "", "1")
        moment = membership._epoch(AT)

        def economics_arrangements(**kwargs):
            result = economics.build_economics_report(
                days=30, trend_months=0, now=moment,
                event_db_path=event_db, state_db_path=self.directory / "state.db",
                membership_path=self.path, fx_file=self.directory / "fx.json",
                catalogue=rates, plans=self.book,
                profiles_path=self.directory / "billing-profiles.json", **kwargs)
            rows = {row["account_id"]: row for row in
                    result["accounts"] + result["non_subscription_accounts"]}
            return rows[source["id"]]["arrangement"], rows[owner["id"]].get("included_routes")

        # Current intent: the diverged owner loses dependent coverage in
        # economics (the route is not moved to it) and in weather.
        self.assertEqual(economics_arrangements(current_record=True),
                         ("invalid", None))
        weather = allowance_weather.build_weather_report(
            now=moment, current_record=True, event_db_path=event_db,
            state_db_path=self.directory / "state.db",
            membership_path=self.path, plans=self.book,
            profiles_path=self.directory / "billing-profiles.json",
            catalogue=rates)
        self.assertEqual(
            {row["account_id"]: row["arrangement"] for row in weather["accounts"]}[source["id"]],
            "invalid")
        # Historical (unmarked captured moment): the route history keeps
        # October's coverage, exactly as before the intent plumbing.
        self.assertEqual(economics_arrangements(), ("included", None))
        weather = allowance_weather.build_weather_report(
            now=moment, event_db_path=event_db,
            state_db_path=self.directory / "state.db",
            membership_path=self.path, plans=self.book,
            profiles_path=self.directory / "billing-profiles.json",
            catalogue=rates)
        self.assertEqual(
            {row["account_id"]: row["arrangement"] for row in weather["accounts"]}[source["id"]],
            "included")
        # The digest forwards its current intent to both nested builders.
        seen = {}

        def fake_economics(**kwargs):
            seen["economics"] = kwargs
            return {"accounts": [], "non_subscription_accounts": [], "coverage": {}}

        def fake_weather(**kwargs):
            seen["weather"] = kwargs
            return {"accounts": [], "unlinked_rules": [], "coverage": {}}

        def fake_analytics(*args, **kwargs):
            return {"window": {}, "totals": {}, "recording": {}, "by_route": []}

        with patch.object(digest.economics, "build_economics_report", fake_economics), \
                patch.object(allowance_weather, "build_weather_report", fake_weather), \
                patch.object(digest.analytics, "build_analytics_report", fake_analytics):
            digest.build_digest(days=7, now=moment, event_db_path=event_db,
                                membership_path=self.path, plans=self.book,
                                profiles_path=self.directory / "billing-profiles.json",
                                catalogue=rates)
            self.assertIs(seen["economics"]["current_record"], False)
            self.assertIs(seen["weather"]["current_record"], False)
            seen.clear()
            digest.build_digest(days=7, event_db_path=event_db,
                                membership_path=self.path, plans=self.book,
                                profiles_path=self.directory / "billing-profiles.json",
                                catalogue=rates)
            self.assertIs(seen["economics"]["current_record"], True)
            self.assertIs(seen["weather"]["current_record"], True)

class SharedRouteEconomicsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.path = self.directory / "memberships.json"
        self.book = membership_api.load_plans()

    def save(self, row: dict) -> dict:
        return membership_store.save_account(row, self.path)["account"]

    def arrange(self, account_id: str, arrangement: str, owner_id: str | None = None,
                *, at: str = AT, catalogue: dict | None = None) -> dict:
        payload = membership_api.accounts_payload(
            path=self.path, catalogue=catalogue or self.book, data_dir=self.directory, at=at)
        current = next(row for row in payload["accounts"] if row["id"] == account_id)
        return membership_store.set_account_arrangement(
            account_id, arrangement, if_rev=current["rev"],
            if_route_rev=current["route_entitlement_rev"], owner_account_id=owner_id,
            path=self.path, catalogue=catalogue or self.book, at=at)

    def create_events(self, rows: list[dict]) -> Path:
        event_db = self.directory / "usage.db"
        with closing(sqlite3.connect(event_db)) as connection, connection:
            connection.executescript(store._SCHEMA)
            for index, row in enumerate(rows):
                ts = row["ts"]
                values = {"event_id": f"shared-route-{index}", "ts": ts,
                          "model": "m", "provider": "route-anthropic", "platform": "desktop",
                          "outcome": "ok", "recorded_at": ts, **row}
                columns = list(values)
                connection.execute(
                    f"INSERT INTO calls ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                    list(values.values()))
        return event_db

    def economics_report(self, event_db: Path, *, now: str, trend_months: int) -> dict:
        rates = Catalogue({"route-anthropic": {"m": Rate(2, 4, .5, 3)}},
                          "fixture", "test", "", "1")
        return economics.build_economics_report(
            now=membership._epoch(now), days=30, trend_months=trend_months,
            event_db_path=event_db, state_db_path=self.directory / "state.db",
            membership_path=self.path, fx_file=self.directory / "fx.json",
            catalogue=rates, plans=self.book,
            profiles_path=self.directory / "billing-profiles.json")

    def test_exactly_linked_route_usage_moves_once_and_unknown_routes_stay_unattributed(self):
        owner = self.save(account("commandcode:paid", "commandcode", ["commandcode"],
                                  plan_id="commandcode.pro", identity="paid"))
        anthropic = self.save(account("anthropic:shared", "anthropic", ["route-anthropic"],
                                      plan_id="anthropic.claude-pro", identity="anthropic"))
        openai = self.save(account("openai-codex:shared", "openai-codex", ["route-openai"],
                                   plan_id="openai-codex.chatgpt-plus", identity="openai"))
        self.arrange(anthropic["id"], "included", owner["id"], at=SHARED_FROM)
        self.arrange(openai["id"], "included", owner["id"], at=SHARED_FROM)

        event_db = self.directory / "usage.db"
        with closing(sqlite3.connect(event_db)) as connection, connection:
            connection.executescript(store._SCHEMA)
            rows = [
                {"event_id": "old-anchor", "ts": membership._epoch("2026-01-01T00:00:00Z"),
                 "model": "m", "provider": "route-anthropic", "platform": "desktop",
                 "outcome": "ok", "recorded_at": 1, "input_tokens": 1},
                {"event_id": "shared-a", "ts": membership._epoch("2026-11-09T00:00:00Z"),
                 "model": "m", "provider": "route-anthropic", "platform": "desktop",
                 "outcome": "ok", "recorded_at": 2, "input_tokens": 1_000_000},
                {"event_id": "shared-b", "ts": membership._epoch("2026-11-09T00:00:00Z"),
                 "model": "m", "provider": "route-openai", "platform": "desktop",
                 "outcome": "ok", "recorded_at": 3, "input_tokens": 1_000_000},
                {"event_id": "unknown", "ts": membership._epoch("2026-11-09T00:00:00Z"),
                 "model": "m", "provider": "unmapped-route", "platform": "desktop",
                 "outcome": "ok", "recorded_at": 4, "input_tokens": 1_000_000},
            ]
            for row in rows:
                columns = list(row)
                connection.execute(
                    f"INSERT INTO calls ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                    list(row.values()))

        rates = Catalogue(
            {"route-anthropic": {"m": Rate(2, 4, .5, 3)},
             "route-openai": {"m": Rate(2, 4, .5, 3)},
             "unmapped-route": {"m": Rate(2, 4, .5, 3)}},
            "fixture", "test", "", "1")
        result = economics.build_economics_report(
            now=membership._epoch(AT), days=30, trend_months=0,
            event_db_path=event_db, state_db_path=self.directory / "state.db",
            membership_path=self.path, fx_file=self.directory / "fx.json",
            catalogue=rates, plans=self.book, profiles_path=self.directory / "billing-profiles.json")
        subscription = {row["account_id"]: row for row in result["accounts"]}
        others = {row["account_id"]: row for row in result["non_subscription_accounts"]}
        self.assertEqual(subscription[owner["id"]]["usage"]["list_usd"], 4.0)
        self.assertCountEqual(subscription[owner["id"]]["included_routes"],
                              ["route-anthropic", "route-openai"])
        self.assertEqual(subscription[owner["id"]]["monthly_equivalent"],
                         {"amount": 20.0, "currency": "USD"})
        self.assertEqual(others[anthropic["id"]]["arrangement"], "included")
        self.assertEqual(others[openai["id"]]["arrangement"], "included")
        self.assertEqual(others[anthropic["id"]]["usage"]["tokens"], 0)
        self.assertEqual(others[openai["id"]]["usage"]["tokens"], 0)
        self.assertEqual(result["unattributed"]["routes"], ["unmapped-route"])
        self.assertEqual(result["headline"]["fees_monthly_by_currency"],
                         [{"currency": "USD", "amount": 20.0}])

    def test_mid_window_relationship_does_not_assign_usage_to_the_owner(self):
        owner = self.save(account("commandcode:paid", "commandcode", ["commandcode"],
                                  plan_id="commandcode.pro", identity="paid"))
        source = self.save(account("anthropic:shared", "anthropic", ["route-anthropic"],
                                    plan_id="anthropic.claude-pro", identity="anthropic"))
        self.arrange(source["id"], "included", owner["id"], at="2026-11-10T06:00:00Z")
        event_db = self.directory / "usage.db"
        with closing(sqlite3.connect(event_db)) as connection, connection:
            connection.executescript(store._SCHEMA)
            rows = [
                {"event_id": "old-anchor", "ts": membership._epoch("2026-01-01T00:00:00Z"),
                 "model": "m", "provider": "route-anthropic", "platform": "desktop",
                 "outcome": "ok", "recorded_at": 1, "input_tokens": 1},
                {"event_id": "pre-link", "ts": membership._epoch("2026-11-09T00:00:00Z"),
                 "model": "m", "provider": "route-anthropic", "platform": "desktop",
                 "outcome": "ok", "recorded_at": 2, "input_tokens": 1_000_000},
            ]
            for row in rows:
                columns = list(row)
                connection.execute(
                    f"INSERT INTO calls ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                    list(row.values()))
        rates = Catalogue({"route-anthropic": {"m": Rate(2, 4, .5, 3)}}, "fixture", "test", "", "1")
        result = economics.build_economics_report(
            now=membership._epoch(AT), days=30, trend_months=0,
            event_db_path=event_db, state_db_path=self.directory / "state.db",
            membership_path=self.path, fx_file=self.directory / "fx.json",
            catalogue=rates, plans=self.book, profiles_path=self.directory / "billing-profiles.json")
        owner_row = next(row for row in result["accounts"] if row["account_id"] == owner["id"])
        source_row = next(row for row in result["non_subscription_accounts"]
                          if row["account_id"] == source["id"])
        self.assertEqual(owner_row["usage"]["tokens"], 0)
        self.assertEqual(owner_row["status"], "partial")
        self.assertIn("confirmed during this reporting window", " ".join(owner_row["notes"]))
        self.assertEqual(source_row["usage"]["tokens"], 1_000_000)

    def test_historical_trend_keeps_october_entitlement_after_november_unlink(self):
        owner = self.save(account("commandcode:paid", "commandcode", ["commandcode"],
                                  plan_id="commandcode.pro", identity="paid"))
        source = self.save(account("anthropic:shared", "anthropic", ["route-anthropic"],
                                   plan_id="anthropic.claude-pro", identity="anthropic"))
        self.arrange(source["id"], "included", owner["id"], at="2026-09-01T00:00:00Z")
        event_db = self.create_events([
            {"ts": membership._epoch("2026-01-01T00:00:00Z"), "input_tokens": 1},
            {"ts": membership._epoch("2026-10-15T12:00:00Z"), "input_tokens": 1_000_000},
        ])

        before_unlink = self.economics_report(
            event_db, now="2026-12-15T12:00:00Z", trend_months=4)
        self.arrange(source["id"], "subscription", at="2026-11-01T00:00:00Z")
        after_unlink = self.economics_report(
            event_db, now="2026-12-15T12:00:00Z", trend_months=4)
        before = next(row for row in before_unlink["trend"]["months"] if row["month"] == "2026-10")
        after = next(row for row in after_unlink["trend"]["months"] if row["month"] == "2026-10")

        self.assertEqual((before["usage_usd"], before["fees_by_currency"],
                          before["fees_usd"], before["difference_usd"]),
                         (2.0, [{"currency": "USD", "amount": 20.0}], 20.0, -18.0))
        self.assertEqual((after["usage_usd"], after["fees_by_currency"],
                          after["fees_usd"], after["difference_usd"]),
                         (before["usage_usd"], before["fees_by_currency"],
                          before["fees_usd"], before["difference_usd"]))
        self.assertFalse(after["partial"])
        self.assertFalse(after.get("partial_attribution", False))
        self.assertEqual(after["difference_note"], "")

    def test_historical_trend_keeps_entitlement_after_owner_changes_to_prepaid(self):
        owner = self.save(account("commandcode:paid", "commandcode", ["commandcode"],
                                  plan_id="commandcode.pro", identity="paid"))
        source = self.save(account("anthropic:shared", "anthropic", ["route-anthropic"],
                                   plan_id="anthropic.claude-pro", identity="anthropic"))
        self.arrange(source["id"], "included", owner["id"], at="2026-09-01T00:00:00Z")
        event_db = self.create_events([
            {"ts": membership._epoch("2026-01-01T00:00:00Z"), "input_tokens": 1},
            {"ts": membership._epoch("2026-10-15T12:00:00Z"), "input_tokens": 1_000_000},
        ])
        self.arrange(owner["id"], "prepaid", at="2026-11-01T00:00:00Z")

        result = self.economics_report(
            event_db, now="2026-12-15T12:00:00Z", trend_months=4)
        october = next(row for row in result["trend"]["months"] if row["month"] == "2026-10")

        self.assertEqual(october["fees_by_currency"], [{"currency": "USD", "amount": 20.0}])
        self.assertEqual(october["usage_usd"], 2.0)
        self.assertEqual(october["difference_usd"], -18.0)
        self.assertFalse(october["partial"])
        self.assertEqual(october["difference_note"], "")

    def test_historical_trend_keeps_entitlement_after_owner_changes_to_api_only(self):
        # PR #237 review (Codex P2 / Greptile P1 / CodeRabbit major): the
        # api_only twin of the prepaid case above. The owner switches in
        # November; October coverage resolved from the route history must
        # survive, because the historical arrangement decides the api-only
        # question — only a check against the current saved record argues
        # from the current flag. A future billing choice must not revoke
        # past coverage.
        owner = self.save(account("commandcode:paid", "commandcode", ["commandcode"],
                                  plan_id="commandcode.pro", identity="paid"))
        source = self.save(account("anthropic:shared-api", "anthropic", ["route-anthropic"],
                                   plan_id="anthropic.claude-pro", identity="anthropic"))
        self.arrange(source["id"], "included", owner["id"], at="2026-09-01T00:00:00Z")
        event_db = self.create_events([
            {"ts": membership._epoch("2026-01-01T00:00:00Z"), "input_tokens": 1},
            {"ts": membership._epoch("2026-10-15T12:00:00Z"), "input_tokens": 1_000_000},
        ])
        self.arrange(owner["id"], "api_only", at="2026-11-01T00:00:00Z")

        result = self.economics_report(
            event_db, now="2026-12-15T12:00:00Z", trend_months=4)
        october = next(row for row in result["trend"]["months"] if row["month"] == "2026-10")

        self.assertEqual(october["fees_by_currency"], [{"currency": "USD", "amount": 20.0}])
        self.assertEqual(october["usage_usd"], 2.0)
        self.assertEqual(october["difference_usd"], -18.0)
        self.assertFalse(october["partial"])
        self.assertEqual(october["difference_note"], "")

        # Direct check of the resolved-arrangement rule, both directions:
        # historical subscription survives the current api_only flag …
        owner_now = next(a for a in membership_store.load_with_seats(self.path)["accounts"]
                         if a["id"] == owner["id"])
        self.assertTrue(membership_store._paid_entitlement(
            owner_now, self.book, "2026-10-01T00:00:00Z",
            effective_arrangement="subscription"))
        # … while a check against the current saved record is still refused,
        # and an owner actually api-only at the requested instant is refused.
        self.assertFalse(membership_store._paid_entitlement(
            owner_now, self.book, "2026-10-01T00:00:00Z"))
        self.assertFalse(membership_store._paid_entitlement(
            owner_now, self.book, "2026-11-15T00:00:00Z",
            effective_arrangement="api_only"))

    def test_save_path_uses_the_same_seat_evidence_as_the_read_path(self):
        # PR #237 review (CodeRabbit minor, inferred): a recurring seat
        # plan whose catalogue price is unavailable keeps an existing
        # included relationship valid on read (recorded seats), so the
        # save path must accept the same owner instead of refusing
        # "confirmed paid subscription" for lack of seat revisions on
        # the raw saved account. Lives here because arrange()/card()
        # live on this class.
        book = copy.deepcopy(self.book)
        plan = membership.plan_index(book)["openai-codex.chatgpt-business-premium"]
        plan["seat_pricing"] = None
        plan["price"] = {"amount": None, "currency": "USD", "period": "month"}
        owner = self.save(account(
            "openai-codex:seats", "openai-codex", ["openai-codex-seats"],
            plan_id="openai-codex.chatgpt-business-premium", identity="seats"))
        source = self.save(account(
            "anthropic:seat-source", "anthropic", ["anthropic-seat-source"],
            plan_id="anthropic.claude-pro", identity="seat-source"))
        current = membership_api.accounts_payload(
            path=self.path, catalogue=book, data_dir=self.directory, at=AT)
        owner_card = next(r for r in current["accounts"] if r["id"] == owner["id"])
        membership_store.append_seat_revision(
            owner["id"],
            {"id": "seat-1", "plan_id": "openai-codex.chatgpt-business-premium",
             "quantity": 3, "period": "month",
             "effective_from": "2026-01-01T00:00:00Z"},
            if_rev=owner_card["rev"], if_seat_rev=owner_card["seat_rev"],
            path=self.path)

        result = self.arrange(source["id"], "included", owner["id"], catalogue=book)

        card = next(row for row in membership_api.accounts_payload(
            path=self.path, catalogue=book, data_dir=self.directory, at=AT)["accounts"]
            if row["id"] == source["id"])
        self.assertEqual(card["entitlement_owner_id"], owner["id"])
        self.assertEqual(result["account"]["id"], source["id"])
        # Persisted records never carry seat_revisions (sidecar only).
        stored = membership_store.load_store(self.path, strict=True)["accounts"]
        self.assertTrue(all("seat_revisions" not in row for row in stored))

    def test_idle_included_route_does_not_make_current_or_monthly_comparison_partial(self):
        owner = self.save(account("commandcode:paid", "commandcode", ["commandcode"],
                                  plan_id="commandcode.pro", identity="paid"))
        source = self.save(account("anthropic:idle", "anthropic", ["route-anthropic"],
                                   plan_id="anthropic.claude-pro", identity="anthropic"))
        self.arrange(source["id"], "included", owner["id"], at="2026-09-01T00:00:00Z")
        event_db = self.create_events([
            {"ts": membership._epoch("2026-01-01T00:00:00Z"), "input_tokens": 1},
        ])

        result = self.economics_report(
            event_db, now="2026-10-31T12:00:00Z", trend_months=1)
        owner_row = next(row for row in result["accounts"] if row["account_id"] == owner["id"])
        (october,) = result["trend"]["months"]

        self.assertEqual(owner_row["usage"]["calls"], 0)
        self.assertEqual(owner_row["status"], "ok")
        self.assertFalse(any("ownership" in note.lower() or "included route usage" in note.lower()
                             for note in owner_row["notes"]))
        self.assertEqual(october["fees_by_currency"], [{"currency": "USD", "amount": 20.0}])
        self.assertEqual(october["usage_usd"], 0.0)
        self.assertEqual(october["difference_usd"], -20.0)
        self.assertFalse(october["partial"])
        self.assertFalse(october.get("partial_attribution", False))
        self.assertEqual(october["difference_note"], "")

    def test_future_entitlement_does_not_change_pre_link_month_comparison(self):
        owner = self.save(account("commandcode:paid", "commandcode", ["commandcode"],
                                  plan_id="commandcode.pro", identity="paid"))
        source = self.save(account("anthropic:future", "anthropic", ["route-anthropic"],
                                   plan_id="anthropic.claude-pro", identity="anthropic"))
        self.arrange(source["id"], "included", owner["id"], at="2026-11-01T00:00:00Z")
        event_db = self.create_events([
            {"ts": membership._epoch("2026-01-01T00:00:00Z"), "input_tokens": 1},
            {"ts": membership._epoch("2026-10-15T12:00:00Z"), "input_tokens": 1_000_000},
        ])

        result = self.economics_report(
            event_db, now="2026-12-15T12:00:00Z", trend_months=4)
        october = next(row for row in result["trend"]["months"] if row["month"] == "2026-10")

        self.assertEqual(october["fees_by_currency"], [{"currency": "USD", "amount": 40.0}])
        self.assertEqual(october["fees_usd"], 40.0)
        self.assertEqual(october["usage_usd"], 2.0)
        self.assertEqual(october["usage_calls"], 1)
        self.assertEqual(october["difference_usd"], -38.0)
        self.assertFalse(october["partial"])
        self.assertFalse(october.get("partial_attribution", False))
        self.assertEqual(october["difference_note"], "")

    def test_observed_route_with_midmonth_ownership_change_is_partial_and_unassigned(self):
        owner = self.save(account("commandcode:paid", "commandcode", ["commandcode"],
                                  plan_id="commandcode.pro", identity="paid"))
        source = self.save(account("anthropic:transition", "anthropic", ["route-anthropic"],
                                    plan_id="anthropic.claude-pro", identity="anthropic"))
        self.arrange(source["id"], "included", owner["id"], at="2026-10-15T00:00:00Z")
        event_db = self.create_events([
            {"ts": membership._epoch("2026-01-01T00:00:00Z"), "input_tokens": 1},
            {"ts": membership._epoch("2026-10-20T12:00:00Z"), "input_tokens": 1_000_000},
        ])

        result = self.economics_report(
            event_db, now="2026-12-15T12:00:00Z", trend_months=4)
        october = next(row for row in result["trend"]["months"] if row["month"] == "2026-10")

        self.assertEqual(october["fees_by_currency"], [{"currency": "USD", "amount": 20.0}])
        self.assertIsNone(october["fees_usd"])
        self.assertIsNone(october["usage_usd"])
        self.assertIsNone(october["difference_usd"])
        self.assertTrue(october["partial"])
        self.assertTrue(october["partial_attribution"])
        self.assertEqual(october["unattributed_usage_calls"], 1)
        self.assertIn("route-anthropic", october["difference_note"])
        self.assertIn("ownership changed", october["difference_note"])

    def test_stale_included_owner_keeps_observed_usage_out_of_comparison(self):
        owner = self.save(account("commandcode:paid", "commandcode", ["commandcode"],
                                  plan_id="commandcode.pro", identity="paid"))
        source = self.save(account("anthropic:stale", "anthropic", ["route-anthropic"],
                                   plan_id="anthropic.claude-pro", identity="anthropic"))
        self.arrange(source["id"], "included", owner["id"], at="2026-09-01T00:00:00Z")
        event_db = self.create_events([
            {"ts": membership._epoch("2026-01-01T00:00:00Z"), "input_tokens": 1},
            {"ts": membership._epoch("2026-10-15T12:00:00Z"), "input_tokens": 1_000_000},
        ])
        membership_store.delete_account(owner["id"], self.path)

        result = self.economics_report(
            event_db, now="2026-12-15T12:00:00Z", trend_months=4)
        october = next(row for row in result["trend"]["months"] if row["month"] == "2026-10")

        self.assertEqual(october["fees_by_currency"], [])
        self.assertIsNone(october["fees_usd"])
        self.assertIsNone(october["usage_usd"])
        self.assertIsNone(october["difference_usd"])
        self.assertTrue(october["partial"])
        self.assertTrue(october["partial_attribution"])
        self.assertEqual(october["unattributed_usage_calls"], 1)
        self.assertIn("ownership could not be verified", october["difference_note"])
        self.assertIn("route-anthropic", october["difference_note"])


class PaidMembershipExpenditureTests(unittest.TestCase):
    """Expenditure covers only what a paid membership does not already pay for.

    The owner's case: xAI, Codex and Command Code each hold their own paid
    subscription, so their inference carries no per-call API charge, while
    Nous Free is chargeable for all inference at its applicable rates.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.path = self.directory / "memberships.json"
        self.book = membership_api.load_plans()

    def save(self, row: dict) -> dict:
        return membership_store.save_account(row, self.path)["account"]

    def arrange(self, account_id: str, arrangement: str, owner_id: str | None = None,
                *, at: str = AT, catalogue: dict | None = None) -> dict:
        payload = membership_api.accounts_payload(
            path=self.path, catalogue=catalogue or self.book, data_dir=self.directory, at=at)
        current = next(row for row in payload["accounts"] if row["id"] == account_id)
        return membership_store.set_account_arrangement(
            account_id, arrangement, if_rev=current["rev"],
            if_route_rev=current["route_entitlement_rev"], owner_account_id=owner_id,
            path=self.path, catalogue=catalogue or self.book, at=at)

    def create_events(self, rows: list[dict]) -> Path:
        event_db = self.directory / "usage.db"
        with closing(sqlite3.connect(event_db)) as connection, connection:
            connection.executescript(store._SCHEMA)
            for index, row in enumerate(rows):
                values = {"event_id": f"paid-membership-{index}", **row}
                columns = list(values)
                connection.execute(
                    f"INSERT INTO calls ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                    list(values.values()))
        return event_db

    def payload(self) -> dict:
        return membership_api.route_arrangements_payload(
            path=self.path, catalogue=self.book, at=AT)

    def test_a_positively_priced_membership_covers_its_own_route(self):
        self.save(account("codex:paid", "openai-codex", ["codex-route"],
                          plan_id="openai-codex.chatgpt-plus"))
        self.save(account("nous:free", "nous", ["nous-route"], plan_id="nous.free"))

        payload = self.payload()

        self.assertEqual(payload.get("codex-route"), "included")
        # A zero-priced membership proves nothing: its inference stays
        # chargeable at the applicable rates.
        self.assertNotIn("nous-route", payload)

    def test_a_declared_fee_covers_a_membership_whose_catalogue_price_is_unknown(self):
        override = [{"id": "fee-xai", "amount": 51, "currency": "GBP", "period": "year",
                     "billing_cycle": {"anchor_day": 1, "period": "year"},
                     "effective_from": "2025-11-25", "effective_to": None,
                     "reason": "legacy_pricing", "note": "",
                     "recorded_at": "2026-10-31T15:01:33.770Z", "revisions": 1}]
        self.save(account("xai:paid", "xai-oauth", ["xai-route"],
                          plan_id="xai-oauth.supergrok", fee_overrides=override))

        self.assertEqual(self.payload().get("xai-route"), "included")

    def test_an_api_only_account_stays_chargeable_even_with_a_priced_plan(self):
        row = account("openrouter:default", "openrouter", ["openrouter"],
                      plan_id="openrouter.credits")
        row["api_only"] = True
        self.save(row)

        self.assertNotIn("openrouter", self.payload())

    def test_a_shared_route_is_still_covered_by_its_owner(self):
        owner = self.save(account("commandcode:paid", "commandcode", ["commandcode"],
                                  plan_id="commandcode.goat"))
        shared = self.save(account("anthropic:shared", "anthropic", ["route-anthropic"],
                                   plan_id="anthropic.claude-pro"))
        self.arrange(shared["id"], "included", owner["id"], at=SHARED_FROM)

        payload = self.payload()

        self.assertEqual(payload.get("route-anthropic"), "included")
        self.assertEqual(payload.get("commandcode"), "included")

    def test_a_free_tier_plan_stays_chargeable_even_with_a_retained_override(self):
        # Memberships shows a free-tier plan at $0 whatever override was kept
        # on the account, so its inference must stay chargeable too.
        override = [{"id": "fee-old", "amount": 30, "currency": "USD", "period": "month",
                     "billing_cycle": {"anchor_day": 1, "period": "month"},
                     "effective_from": "2026-01-01", "effective_to": None,
                     "reason": "legacy_pricing", "note": "",
                     "recorded_at": "2026-10-31T15:01:33.770Z", "revisions": 1}]
        self.save(account("codex:free", "openai-codex", ["codex-free"],
                          plan_id="openai-codex.chatgpt-free", fee_overrides=override))

        self.assertNotIn("codex-free", self.payload())

    def test_coverage_follows_the_effective_date_it_is_asked_about(self):
        # A digest generated for a past date must see the membership as it was
        # then: an override that starts later cannot exempt earlier usage.
        override = [{"id": "fee-later", "amount": 25, "currency": "USD", "period": "month",
                     "billing_cycle": {"anchor_day": 1, "period": "month"},
                     "effective_from": "2026-11-20", "effective_to": None,
                     "reason": "catalogue_behind", "note": "",
                     "recorded_at": "2026-11-19T15:01:33.770Z", "revisions": 1}]
        self.save(account("nous:paid", "nous", ["nous-paid"], plan_id="nous.free",
                          fee_overrides=override))

        before = membership_api.route_arrangements_payload(
            path=self.path, catalogue=self.book, at="2026-11-10T12:00:00Z")
        after = membership_api.route_arrangements_payload(
            path=self.path, catalogue=self.book, at="2026-11-25T12:00:00Z")

        self.assertNotIn("nous-paid", before)
        self.assertEqual(after.get("nous-paid"), "included")

    def test_expenditure_counts_only_what_no_membership_pays_for(self):
        # End to end through the report the Overview reads: both routes keep
        # their API-equivalent value, and only the chargeable one is money.
        from wolfmark_ledger import analytics
        from wolfmark_ledger.pricing import Catalogue, Rate

        self.save(account("paid:member", "paid-family", ["paid-route"],
                          plan_id="commandcode.goat"))
        self.save(account("free:member", "free-family", ["free-route"],
                          plan_id="nous.free"))
        ts = membership._epoch("2026-11-09T00:00:00Z")
        event_db = self.create_events([
            {"ts": ts, "model": "m", "provider": "paid-route", "platform": "desktop",
             "aux_task": "", "outcome": "ok", "input_tokens": 1_000_000, "recorded_at": 1},
            {"ts": ts, "model": "m", "provider": "free-route", "platform": "desktop",
             "aux_task": "", "outcome": "ok", "input_tokens": 1_000_000, "recorded_at": 2},
        ])
        rates = Catalogue({"paid-route": {"m": Rate(2, 4, .5, 3)},
                           "free-route": {"m": Rate(2, 4, .5, 3)}},
                          "fixture", "test", "", "1")

        report = analytics.build_analytics_report(
            event_db_path=event_db, state_db_path=self.directory / "state.db",
            days=30, now=membership._epoch(AT), catalogue=rates,
            route_arrangements=self.payload() or None,
            profiles_path=self.directory / "billing-profiles.json")

        self.assertAlmostEqual(report["totals"]["api_expenditure_usd"], 2.0, places=6)
        self.assertEqual(report["totals"]["api_expenditure_basis"], "exact")
        self.assertAlmostEqual(report["billing"]["metered_usd"], 2.0, places=6)
        self.assertEqual(report["billing"]["metered_calls"], 2)
        self.assertAlmostEqual(report["billing"]["api_equivalent_usd"], 4.0, places=6)


if __name__ == "__main__":
    unittest.main()


class RouteKindPayloadTests(unittest.TestCase):
    """Route kinds resolve from the arrangements when no cost rule exists."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.path = self.directory / "memberships.json"
        self.book = membership_api.load_plans()

    def save(self, row: dict) -> dict:
        return membership_store.save_account(row, self.path)["account"]

    def kinds(self) -> dict:
        return membership_api.route_kinds_payload(
            path=self.path, catalogue=self.book, at=AT)

    def test_a_paid_membership_route_is_subscription_included_and_a_free_one_is_api(self):
        self.save(account("codex:paid", "openai-codex", ["codex-route"],
                          plan_id="openai-codex.chatgpt-plus"))
        self.save(account("nous:free", "nous", ["nous-route"], plan_id="nous.free"))

        kinds = self.kinds()

        self.assertEqual(kinds.get("codex-route"), "subscription_included")
        self.assertEqual(kinds.get("nous-route"), "api")

    def test_a_prepaid_route_is_prepaid(self):
        self.save(account("openrouter:pre", "openrouter", ["openrouter"], arrangement="prepaid"))

        self.assertEqual(self.kinds().get("openrouter"), "prepaid")

    def test_api_only_wins_over_a_retained_prepaid_arrangement(self):
        # set_account_arrangement() sets api_only while keeping the saved
        # billing_arrangement, so the saved field alone would still say
        # prepaid and the route's spend would be counted as credits.
        row = account("openrouter:pre", "openrouter", ["openrouter"], arrangement="prepaid")
        row["api_only"] = True

        self.assertEqual(membership_api._account_kind(row, self.book, AT), "api")

    def test_a_confirmed_zero_fee_membership_is_api(self):
        row = account("nous:free", "nous", ["nous"], plan_id="nous.free")

        self.assertEqual(membership_api._account_kind(row, self.book, AT), "api")

    def test_an_unconfirmed_arrangement_carries_no_kind(self):
        row = account("mystery:default", "mystery", ["mystery"], arrangement="unconfirmed")

        self.assertIsNone(membership_api._account_kind(row, self.book, AT))


class EntitlementSeparationTests(unittest.TestCase):
    """P2-E F01: membership status, fees, access rights and inference
    entitlement are separate facts.

    A subscription arrangement alone never proves paid inference coverage:
    the owner test requires a positive effective fee. These fixtures pin
    the boundary so a free or unpriced account cannot exempt a route.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.path = self.directory / "memberships.json"
        self.book = membership_api.load_plans()

    def save(self, row: dict) -> dict:
        return membership_store.save_account(row, self.path)["account"]

    def test_unpriced_subscription_never_exempts_its_route(self):
        # An account declaring "subscription" with no plan and no fee
        # override carries membership status but proves no paid inference
        # entitlement: the route must stay metered, never included.
        saved = self.save(account("unpriced:member", "unpriced-family",
                                  ["unpriced-route"],
                                  arrangement="subscription"))
        self.assertFalse(membership_store.paid_membership(
            saved, self.book, AT))
        kinds = membership_api.route_kinds_payload(
            path=self.path, catalogue=self.book, at=AT)
        self.assertNotEqual(kinds.get("unpriced-route"),
                            "subscription_included")
        arrangements = membership_api.route_arrangements_payload(
            path=self.path, catalogue=self.book, at=AT)
        self.assertNotIn("unpriced-route", arrangements)

    def test_free_tier_never_exempts_even_with_a_retained_fee(self):
        # A free-tier plan with a kept positive override is still $0 in
        # Memberships: paid_membership rejects free_tier before reading
        # the fee, and inference stays chargeable.
        saved = self.save(account(
            "free:member", "openai-codex", ["free-route"],
            plan_id="openai-codex.chatgpt-free",
            fee_overrides=[{"id": "kept", "amount": 20,
                            "currency": "USD", "period": "month",
                            "effective_from": "2026-01-01T00:00:00Z"}]))
        self.assertFalse(membership_store.paid_membership(
            saved, self.book, AT))
        arrangements = membership_api.route_arrangements_payload(
            path=self.path, catalogue=self.book, at=AT)
        self.assertNotIn("free-route", arrangements)

    def test_paid_membership_requires_a_positive_effective_fee(self):
        # The same figure Memberships shows decides coverage: override,
        # seat total, then plan price. A confirmed zero is chargeable;
        # an unknown fee is not evidence either way.
        zero = account("zero:member", "zero-family", ["zero-route"],
                       plan_id="openai-codex.chatgpt-free")
        self.assertFalse(membership_store.paid_membership(
            zero, self.book, AT))
        unknown = account("unknown:member", "unknown-family",
                          ["unknown-route"], arrangement="unconfirmed")
        self.assertFalse(membership_store.paid_membership(
            unknown, self.book, AT))
        paid = account("paid:member", "paid-family", ["paid-route"],
                       plan_id="commandcode.pro")
        self.assertTrue(membership_store.paid_membership(
            paid, self.book, AT))

    def test_paid_tests_agree_on_the_zero_fee_and_free_plan_cases(self):
        # F01 unification: own-route coverage and included-owner entitlement
        # are the same positive-fee test. A $0 override on a paid plan and
        # a confirmed-zero free plan are metered by BOTH tests, never
        # included for others while chargeable for themselves. A genuine
        # positive fee agrees True on both.
        AT_NOW = AT
        zero_fee = account(
            "zero:member", "openai-codex", ["zero-route"],
            plan_id="openai-codex.chatgpt-plus",
            fee_overrides=[{"id": "z", "amount": 0, "currency": "USD",
                            "period": "month",
                            "effective_from": "2026-01-01T00:00:00Z"}])
        self.assertFalse(membership_store.paid_membership(
            zero_fee, self.book, AT_NOW))
        self.assertFalse(membership_store._paid_entitlement(
            zero_fee, self.book, AT_NOW))
        free_plan = account("free:member", "nous", ["free-route"],
                            plan_id="nous.free")
        self.assertFalse(membership_store.paid_membership(
            free_plan, self.book, AT_NOW))
        self.assertFalse(membership_store._paid_entitlement(
            free_plan, self.book, AT_NOW))
        paid = account("paid:member", "commandcode", ["paid-route"],
                       plan_id="commandcode.pro")
        self.assertTrue(membership_store.paid_membership(
            paid, self.book, AT_NOW))
        self.assertTrue(membership_store._paid_entitlement(
            paid, self.book, AT_NOW))

    def test_seat_fallback_requires_matching_effective_positive_quantity(self):
        # PR #237 review (Greptile P1 / CodeRabbit major): the unpriced-seat
        # fallback must not accept revisions for another plan, a future
        # effective date, or a cleared quantity. paid_membership already
        # applies resolve_fee's plan/time filtering; the owner test must
        # agree except for the one qualifying case: recorded seats for the
        # selected plan, effective at the requested instant, quantity > 0,
        # whose catalogue total is unpriced.
        base = account("seat:member", "openai-codex", ["seat-route"],
                       plan_id="openai-codex.chatgpt-business-premium")
        # The fallback only answers when the catalogue total is unpriced;
        # with a published price resolve_fee decides first (the plan's
        # $125 price, not the seat-pricing table, is the published amount).
        # Strip both so every case below exercises the fallback alone.
        book = copy.deepcopy(self.book)
        plan = membership.plan_index(book)["openai-codex.chatgpt-business-premium"]
        plan["seat_pricing"] = None
        plan["price"] = {"amount": None, "currency": "USD", "period": "month"}
        cases = (
            # (label, seat_revisions, expected _paid_entitlement)
            ("other plan", [{"id": "s1", "plan_id": "openai-codex.chatgpt-plus",
                             "quantity": 3, "period": "month",
                             "effective_from": "2026-01-01T00:00:00Z"}], False),
            ("future effective", [{"id": "s1", "plan_id": "openai-codex.chatgpt-business-premium",
                                   "quantity": 3, "period": "month",
                                   "effective_from": "2027-01-01T00:00:00Z"}], False),
            ("cleared quantity", [{"id": "s1", "plan_id": "openai-codex.chatgpt-business-premium",
                                   "quantity": None, "period": "month",
                                   "effective_from": "2026-01-01T00:00:00Z"}], False),
        )
        for label, revisions, expected in cases:
            with self.subTest(label=label):
                member = {**base, "seat_revisions": revisions}
                self.assertIs(
                    membership_store._paid_entitlement(member, book, AT),
                    expected)
        # Qualifying case: recorded seats for the selected plan, effective
        # at AT, quantity > 0, catalogue total unpriced.
        qualifying = {**base, "seat_revisions": [
            {"id": "s1", "plan_id": "openai-codex.chatgpt-business-premium",
             "quantity": 3, "period": "month",
             "effective_from": "2026-01-01T00:00:00Z"}]}
        self.assertTrue(membership_store._paid_entitlement(
            qualifying, book, AT))
        # The same recorded seats grant nothing for a different selected
        # (unpriced custom) plan: amount stays None and no revision matches.
        custom = account("custom:member", "custom-family", ["custom-route"],
                         plan_id="custom:custom:member",
                         arrangement="subscription")
        custom["custom_plan"] = {"id": "custom:custom:member", "name": "Custom",
                                 "price": {"amount": None, "currency": "USD",
                                           "period": "month"}}
        custom["seat_revisions"] = [
            {"id": "s1", "plan_id": "openai-codex.chatgpt-business-premium",
             "quantity": 3, "period": "month",
             "effective_from": "2026-01-01T00:00:00Z"}]
        self.assertFalse(membership_store._paid_entitlement(
            custom, self.book, AT))

    def test_latest_effective_seat_revision_decides_the_fallback(self):
        # PR #237 review (CodeRabbit major): the fallback must judge the
        # LATEST effective same-plan revision (resolve_fee's precedence:
        # newest effective_from, then list order), including a clearing
        # revision. An older positive revision must not keep granting
        # coverage after seats are cleared, while queries before the
        # clearing date still see the positive revision.
        base = account("seat:member", "openai-codex", ["seat-route"],
                       plan_id="openai-codex.chatgpt-business-premium")
        book = copy.deepcopy(self.book)
        plan = membership.plan_index(book)["openai-codex.chatgpt-business-premium"]
        plan["seat_pricing"] = None
        plan["price"] = {"amount": None, "currency": "USD", "period": "month"}
        positive = {"id": "s1", "plan_id": "openai-codex.chatgpt-business-premium",
                    "quantity": 3, "period": "month",
                    "effective_from": "2026-01-01T00:00:00Z"}
        cleared = {"id": "s2", "plan_id": "openai-codex.chatgpt-business-premium",
                   "quantity": None, "period": "month",
                   "effective_from": "2026-11-01T00:00:00Z"}
        member = {**base, "seat_revisions": [positive, cleared]}
        self.assertFalse(membership_store._paid_entitlement(
            member, book, "2026-12-01T00:00:00Z"))
        self.assertTrue(membership_store._paid_entitlement(
            member, book, "2026-06-01T00:00:00Z"))
        # Same timestamp: list order decides, exactly as resolve_fee.
        # Give the positive revision the same effective_from as the
        # clearing one so the tie is genuine: with different timestamps
        # the clearing record would win on date alone and the list-order
        # tie-break would go untested.
        tied_positive = {**positive,
                         "effective_from": cleared["effective_from"]}
        zero = {**cleared, "id": "s3", "quantity": 0}
        tied = {**base, "seat_revisions": [tied_positive, zero]}
        self.assertFalse(membership_store._paid_entitlement(
            tied, book, "2026-12-01T00:00:00Z"))
        # Reversed list order at the same timestamp flips the winner: the
        # positive revision is now later and decides.
        tied_reversed = {**base, "seat_revisions": [zero, tied_positive]}
        self.assertTrue(membership_store._paid_entitlement(
            tied_reversed, book, "2026-12-01T00:00:00Z"))


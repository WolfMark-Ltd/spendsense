"""Membership editor, evidence and fee history for conditional provider plans."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wolfmark_ledger import discovery, economics, membership as mem, membership_api as api
from wolfmark_ledger import membership_store as store


class MeteredMemberships(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name) / "memberships.json"
        self.book = api.load_plans()

    def discover(self, *slots):
        with patch.object(discovery, "_slot_counts", return_value=dict.fromkeys(slots, 1)):
            result = api.discover_payload(path=self.path, catalogue=self.book)
        return {a["family"]: a for a in result["accounts"]}

    def select(self, card, plan, start):
        return api.save_payload(card["id"], {**card, "plan_id": plan,
                                "plan_effective_from": start, "billing_arrangement": "subscription"},
                                path=self.path)["account"]

    def arrange(self, card, choice="api_only"):
        return api.save_arrangement_payload(card["id"], {
            "arrangement": choice, "owner_account_id": None, "rev": card["rev"],
            "route_rev": card["route_entitlement_rev"],
        }, path=self.path, catalogue=self.book)

    def upgraded_gateway(self):
        # Before Vercel aliases, Hermes' wire name was the family too.
        with patch.dict(discovery.PROVIDER_ALIASES, {}, clear=True):
            self.arrange(self.discover("ai-gateway")["ai-gateway"])
        # Emulate a release that has already persisted the second card.
        store.save_account(discovery._slot_only("vercel", {"route_slugs": ["ai-gateway"]}, self.book),
                           path=self.path)
        cards = {a["family"]: a for a in api.accounts_payload(path=self.path, catalogue=self.book)["accounts"]}
        self.assertEqual(cards["vercel"]["effective_arrangement"], "invalid")
        return cards["vercel"]

    def test_discovery_retires_superseded_card_without_a_new_billing_decision(self):
        self.upgraded_gateway()
        previous = store.load_entitlement_store(self.path)["routes"]["ai-gateway"]
        for _ in range(2):
            cards = self.discover("ai-gateway")
            self.assertEqual(set(cards), {"vercel"})
            current = cards["vercel"]
            self.assertEqual(current["effective_arrangement"], "api_only")
            self.assertIsNone(current["plan_id"])
            self.assertIn("vercel.token-pass-basic", {p["id"] for p in current["plan_choices"]})
            route = store.load_entitlement_store(self.path)["routes"]["ai-gateway"]
            self.assertEqual(route, {**previous, "account_id": current["id"], "family": "vercel"})

    def test_first_discovery_after_upgrade_rolls_back_and_can_retry(self):
        with patch.dict(discovery.PROVIDER_ALIASES, {}, clear=True):
            self.arrange(self.discover("ai-gateway")["ai-gateway"])
        paths = (self.path, store.entitlement_store_path(self.path))
        before = [p.read_bytes() for p in paths]
        with patch.object(store, "_write_entitlement_store", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.discover("ai-gateway")
        self.assertEqual([p.read_bytes() for p in paths], before)
        self.assertEqual(self.discover("ai-gateway")["vercel"]["effective_arrangement"], "api_only")

    def test_metered_gateway_reuses_pre_alias_history_and_survives_discovery(self):
        card = self.upgraded_gateway()
        previous = store.load_entitlement_store(self.path)["routes"]["ai-gateway"]
        self.arrange(card)
        cards = self.discover("ai-gateway")
        self.assertEqual(set(cards), {"vercel"})
        current = cards["vercel"]
        self.assertEqual(current["effective_arrangement"], "api_only")
        self.assertIsNone(current["plan_id"])
        self.assertIsNone(current["fee"]["effective"]["amount"])
        route = store.load_entitlement_store(self.path)["routes"]["ai-gateway"]
        self.assertEqual(route["account_id"], current["id"])
        self.assertEqual(route["baseline_arrangement"], previous["baseline_arrangement"])
        self.assertEqual(route["history"][:-1], previous["history"])
        self.assertEqual(route["history"][-1]["arrangement"], "api_only")
        self.assertEqual(api.route_kinds_payload(path=self.path), {"ai-gateway": "api"})
        with self.assertRaises(store.MembershipConflict):
            self.arrange(card)

    def test_gateway_repair_refuses_ambiguous_or_changed_records(self):
        card = self.upgraded_gateway()
        before = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.arrange(card, "subscription")
        with self.assertRaises(store.MembershipConflict):
            self.arrange({**card, "route_entitlement_rev": "stale"})
        self.assertEqual(self.path.read_bytes(), before)
        old = store.accounts_by_id(self.path)["ai-gateway:default"]
        store.save_account({**old, "label": "Personal"}, path=self.path, if_rev=old["rev"])
        before = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.arrange(card)
        self.assertEqual(self.path.read_bytes(), before)
        cards = self.discover("ai-gateway")
        self.assertEqual(set(cards), {"ai-gateway", "vercel"})
        self.assertEqual(cards["ai-gateway"]["label"], "Personal")

    def test_gateway_repair_never_folds_seats_other_claims_or_subscription_history(self):
        card = self.upgraded_gateway()
        paths = (self.path, store.entitlement_store_path(self.path))
        before = [p.read_bytes() for p in paths]
        with patch.object(store, "load_seat_store", return_value={"accounts": {
                "ai-gateway:default": {"family": "ai-gateway", "identity": None, "revisions": []}}}):
            with self.assertRaisesRegex(ValueError, "ambiguous"):
                self.arrange(card)
        self.assertEqual([p.read_bytes() for p in paths], before)
        legacy = store.accounts_by_id(self.path)["ai-gateway:default"]
        routes = store.load_entitlement_store(self.path)["routes"]
        routes["ai-gateway"]["baseline_arrangement"] = "subscription"
        store._write_entitlement_store(routes, self.path)
        current = self.discover("ai-gateway")["vercel"]
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.arrange(current)
        routes["ai-gateway"]["baseline_arrangement"] = "unconfirmed"
        store._write_entitlement_store(routes, self.path)
        store.save_account({**legacy, "id": "ai-gateway:other", "identity": "other"}, path=self.path)
        current = self.discover("ai-gateway")["vercel"]
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.arrange(current)

    def test_gateway_repair_rolls_back_both_documents(self):
        card = self.upgraded_gateway()
        paths = (self.path, store.entitlement_store_path(self.path))
        before = [p.read_bytes() for p in paths]
        with patch.object(store, "_write_entitlement_store", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.arrange(card)
        self.assertEqual([p.read_bytes() for p in paths], before)

    def test_personal_key_can_select_goat_and_moat_independently(self):
        accounts = self.discover("commandcode")
        goat = accounts["commandcode"]
        api.save_payload(goat["id"], {**goat, "plan_id": "commandcode.goat"}, path=self.path)
        annual = self.select(accounts["commandcode-moat"], "commandcode.moat-annual", "2026-12-25")
        now = mem._epoch("2026-12-30")
        self.assertEqual(api.route_arrangements_payload(path=self.path, catalogue=self.book, at=now),
                         {"commandcode": "included"})
        self.assertFalse(store._paid_entitlement(annual, self.book, now))
        card = api.account_card(annual, self.book, at=now)
        self.assertEqual(card["plan"]["entitlements"]["windows"], [])
        fee = card["fee"]
        self.assertEqual(fee["effective"]["amount"], 60)
        self.assertEqual(economics.monthly_equivalent(60, fee["effective"]["period"]), 5)
        renewal = economics._renewal_for(annual, fee, card["plan"], now)
        self.assertEqual(renewal["date"], "2027-12-25T00:00:00Z")

    def test_dedicated_slot_and_gateway_aliases(self):
        accounts = self.discover("https://api.commandcode.ai/inference/v1/", "vercel-ai-gateway")
        self.assertEqual(set(accounts), {"commandcode-moat", "vercel"})
        self.assertTrue(api.route_matches("vercel-ai-gateway", "vercel", "example"))
        self.assertFalse(api.route_matches("commandcode", "commandcode-moat", "example"))
        self.assertEqual(discovery.canonical_provider("https://api.commandcode.ai/inference"), "commandcode-moat")
        self.assertNotEqual(discovery.canonical_provider("https://api.commandcode.ai/inference-foo"), "commandcode-moat")
        vercel = accounts["vercel"]
        self.assertEqual({p["id"]: len(p["entitlements"]["windows"]) for p in vercel["plan_choices"]},
                         {"vercel.token-pass-basic": 2, "vercel.token-pass-plus": 1, "vercel.token-pass-legacy": 0})
        legacy = self.select(vercel, "vercel.token-pass-legacy", "2026-12-05")
        self.assertIsNone(mem.resolve_fee(legacy, self.book, "2026-12-30")["effective"]["amount"])

    def test_fee_only_override_keeps_dated_renewal_anchor(self):
        account = self.discover("vercel")["vercel"]
        basic = self.select(account, "vercel.token-pass-basic", "2026-12-20")
        override = {"id": "o1", "amount": 7, "currency": "USD", "period": "month",
                    "effective_from": "2026-12-20"}
        now = mem._epoch("2026-12-30")
        fee = mem.resolve_fee({**basic, "fee_overrides": [override]}, self.book, now)
        self.assertEqual(fee["effective"]["amount"], 7)
        card_plan = api.account_card(basic, self.book, at=now)["plan"]
        renewal = economics._renewal_for({**basic, "fee_overrides": [override]},
                                         fee, card_plan, now)
        self.assertEqual(renewal["anchor_day"], 20)
        self.assertEqual(renewal["date"], "2027-01-20T00:00:00Z")

    def test_dated_selection_preserves_prior_fees_and_rejects_history_rewrite(self):
        account = self.discover("vercel")["vercel"]
        for date in ("", "2026-02-29", "2026-12-01T12:00:00Z"):
            with self.assertRaises(ValueError):
                self.select(account, "vercel.token-pass-basic", date)
        with self.assertRaises(ValueError):
            self.select(account, "commandcode.moat-monthly", "2026-12-20")
        basic = self.select(account, "vercel.token-pass-basic", "2026-12-20")
        plus = self.select(basic, "vercel.token-pass-plus", "2026-12-22")
        before = self.path.read_bytes()
        for date, amount in (("2026-12-19", None), ("2026-12-20", 5), ("2026-12-22", 20)):
            card = api.account_card(plus, self.book, at=date)
            self.assertEqual(card["fee"]["effective"]["amount"], amount)
            self.assertEqual(api.route_arrangements_payload(path=self.path, catalogue=self.book, at=date), {})
        start, end = map(mem._epoch, ["2026-12-18", "2026-12-24"])
        result = economics._split_window_expenditure(plus, self.book, {}, start, end, 6)
        self.assertAlmostEqual(result[1], (5*2 + 20*2) / economics.MEAN_MONTH_DAYS, places=6)
        with self.assertRaises(ValueError):
            self.select({**plus, "plan_revisions": []}, "vercel.token-pass-basic", "2026-12-26")
        self.assertEqual(self.path.read_bytes(), before)

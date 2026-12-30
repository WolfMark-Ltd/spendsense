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

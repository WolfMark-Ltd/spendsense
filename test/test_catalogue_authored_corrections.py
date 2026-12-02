"""Authored corrections: retirement, seat pricing, allowance windows, new plans.

The parser diff can only report what an adapter observes. These tests cover the
other half — a reviewed correction that records a lifecycle status, a per-seat
price, an allowance window or a plan the vendor sells but no adapter reads — and
prove each one is applied only when it is accepted, and that the catalogue loader
still accepts the result.
"""
from __future__ import annotations

import copy
import unittest

from wolfmark_ledger import catalogue_revisions as R
from wolfmark_ledger import membership as M


def _catalogue() -> dict:
    return {
        "catalogue_version": "2026-12-01.1",
        "generated_at": "2026-12-01T00:00:00+00:00",
        "notes": ["test catalogue"],
        "plans": [
            {
                "id": "vendor.plan",
                "provider_family": "vendor",
                "route_slugs": ["vendor"],
                "name": "Vendor Plan",
                "kind": "subscription",
                "billing_arrangement": "recurring_subscription",
                "price": {"amount": 15.0, "currency": "USD", "period": "month"},
                "billing_cycle": {"anchor_day": None, "period": "month"},
                "entitlements": {"models": {}, "reset_policy": {}, "windows": [
                    {"id": "weekly-credits", "label": "Weekly credits", "kind": "rolling",
                     "duration_minutes": 10080, "limit": "credits", "scope": "account",
                     "amount": 1000.0, "currency": None, "detail": ""}]},
                "verification": {"status": "verified", "checked_at": "2026-10-30",
                                 "source_id": "vendor-source", "notes": "old note"},
                "access": {"cli": True, "provider_api": True},
                "effective_from": None, "effective_to": None, "model_restrictions": [],
                "notes": "",
            },
        ],
    }


def _correction(**kwargs) -> dict:
    base = {"why": "because the page says so",
            "evidence": {"source_id": "vendor-source", "url": "https://vendor.example/pricing"}}
    base.update(kwargs)
    return base


class AuthoredCorrectionTests(unittest.TestCase):
    def setUp(self):
        self.catalogue = _catalogue()

    def _apply(self, corrections, decisions=None, version="2026-12-02.1"):
        report = R.correction_report(self.catalogue, corrections)
        if decisions is None:
            decisions = {c["key"]: "accept" for c in report["changes"]}
        candidate = R.build_candidate(self.catalogue, [], report, decisions, version=version)
        return report, M.load_plan_catalogue(candidate)

    # -- lifecycle ----------------------------------------------------------
    def test_retirement_keeps_the_row_its_id_and_its_price(self):
        report, loaded = self._apply([_correction(plan_id="vendor.plan",
                                                  field="verification_status",
                                                  value="retired",
                                                  checked_at="2026-12-01")])
        self.assertEqual(["verification_changed:vendor.plan"], [c["key"] for c in report["changes"]])
        plan = loaded["plans"][0]
        self.assertEqual(plan["id"], "vendor.plan")
        self.assertEqual(plan["verification"]["status"], "retired")
        self.assertEqual(plan["verification"]["checked_at"], "2026-12-01")
        self.assertEqual(plan["price"]["amount"], 15.0)
        self.assertFalse(M.plan_eligibility(plan)["eligible"])
        self.assertIn("retired", M.plan_eligibility(plan)["reasons"][0])

    def test_retirement_is_material_and_blocks_until_decided(self):
        report = R.correction_report(self.catalogue, [_correction(
            plan_id="vendor.plan", field="verification_status", value="retired")])
        self.assertEqual(report["blocking"], ["verification_changed:vendor.plan"])
        _, loaded = self._apply([_correction(plan_id="vendor.plan",
                                             field="verification_status", value="retired")],
                                decisions={})
        # Undecided material change keeps the approved value.
        self.assertEqual(loaded["plans"][0]["verification"]["status"], "verified")

    # -- seat pricing -------------------------------------------------------
    def test_seat_pricing_is_recorded_with_its_minimum(self):
        seats = {"prices": {"month": {"amount": 20.0, "currency": "USD", "period": "month"}},
                 "usual_minimum": 2}
        report, loaded = self._apply([_correction(plan_id="vendor.plan",
                                                  field="seat_pricing", value=seats)])
        self.assertEqual(["seat_pricing_changed:vendor.plan"], [c["key"] for c in report["changes"]])
        plan = loaded["plans"][0]
        self.assertEqual(plan["seat_pricing"]["prices"]["month"]["amount"], 20.0)
        self.assertEqual(plan["seat_pricing"]["usual_minimum"], 2)

    def test_seat_pricing_on_a_prepaid_wallet_is_refused(self):
        self.catalogue["plans"][0]["kind"] = "prepaid"
        self.catalogue["plans"][0]["billing_arrangement"] = "prepaid_metered_wallet"
        self.catalogue["plans"][0]["price"] = {"amount": None, "currency": None, "period": "month"}
        with self.assertRaises(M.CatalogueError):
            self._apply([_correction(plan_id="vendor.plan", field="seat_pricing",
                                     value={"prices": {"month": {"amount": 20.0,
                                                                 "currency": "USD",
                                                                 "period": "month"}},
                                            "usual_minimum": None})])

    # -- allowance windows --------------------------------------------------
    def test_windows_replace_the_recorded_list_and_keep_the_old_one(self):
        existing = self.catalogue["plans"][0]["entitlements"]["windows"][0]
        new = {"id": "five-hour-credits", "label": "5-hour credits", "kind": "rolling",
               "duration_minutes": 300, "limit": "credits", "scope": "account",
               "amount": 200.0, "currency": None, "detail": "200 per 5 hours"}
        _, loaded = self._apply([_correction(plan_id="vendor.plan", field="windows",
                                             value=[existing, new])])
        ids = [w["id"] for w in loaded["plans"][0]["entitlements"]["windows"]]
        self.assertEqual(ids, ["five-hour-credits", "weekly-credits"])

    # -- authored plan additions -------------------------------------------
    def test_a_plan_no_adapter_observes_can_be_added_with_its_own_terms(self):
        added = {
            "id": "vendor.team",
            "provider_family": "vendor",
            "name": "Vendor Team",
            "kind": "subscription",
            "billing_arrangement": "recurring_subscription",
            "price": {"amount": 20.0, "currency": "USD", "period": "month"},
            "billing_cycle": {"anchor_day": None, "period": "month"},
            "seat_pricing": {"prices": {"month": {"amount": 20.0, "currency": "USD",
                                                  "period": "month"}},
                             "usual_minimum": None},
            "verification": {"status": "verified", "checked_at": "2026-12-01",
                             "source_id": "vendor-source", "notes": "checked"},
            "entitlements": {"windows": [], "models": {}, "reset_policy": {}},
            "access": {"cli": None, "provider_api": None},
            "effective_from": None, "effective_to": None, "model_restrictions": [],
            "notes": "",
        }
        report, loaded = self._apply([_correction(add_plan=added)])
        self.assertEqual(["plan_added:vendor.team"], [c["key"] for c in report["changes"]])
        self.assertEqual(report["changes"][0]["materiality"], "material")
        row = next(p for p in loaded["plans"] if p["id"] == "vendor.team")
        self.assertEqual(row["price"]["amount"], 20.0)
        self.assertEqual(row["seat_pricing"]["prices"]["month"]["amount"], 20.0)
        self.assertEqual(row["verification"]["status"], "verified")
        self.assertEqual(len(loaded["plans"]), 2)

    def test_adding_an_existing_plan_id_is_refused(self):
        with self.assertRaises(ValueError):
            R.correction_report(self.catalogue, [_correction(add_plan={
                "id": "vendor.plan", "provider_family": "vendor", "name": "Dup",
                "price": {"amount": 1.0, "currency": "USD", "period": "month"}})])

    def test_an_added_plan_needs_evidence(self):
        with self.assertRaises(ValueError):
            R.correction_report(self.catalogue, [{
                "add_plan": {"id": "vendor.x", "provider_family": "vendor", "name": "X",
                             "price": {"amount": 1.0, "currency": "USD", "period": "month"}},
                "why": "no evidence",
            }])

    # -- verification refreshes --------------------------------------------
    def test_a_date_only_refresh_is_cosmetic_and_still_applied(self):
        report = R.correction_report(self.catalogue, [_correction(
            plan_id="vendor.plan", field="verification_status", value="verified",
            checked_at="2026-12-02")])
        change = report["changes"][0]
        self.assertEqual(change["action"], "verification_refreshed")
        self.assertEqual(change["materiality"], "cosmetic")
        self.assertEqual(report["blocking"], [])
        _, loaded = self._apply([_correction(plan_id="vendor.plan", field="verification_status",
                                             value="verified", checked_at="2026-12-02")])
        self.assertEqual(loaded["plans"][0]["verification"]["checked_at"], "2026-12-02")
        self.assertEqual(loaded["plans"][0]["verification"]["status"], "verified")

    def test_only_material_changes_can_become_news(self):
        # The publisher's news bridge queues a change only when materiality is
        # exactly "material". A refresh must never reach that filter.
        report = R.correction_report(self.catalogue, [
            _correction(plan_id="vendor.plan", field="verification_status",
                        value="verified", checked_at="2026-12-02"),
            _correction(plan_id="vendor.plan", field="price",
                        value={"amount": 25.0, "currency": "USD", "period": "month"}),
        ])
        by_action = {c["action"]: c for c in report["changes"]}
        self.assertEqual(by_action["verification_refreshed"]["materiality"], "cosmetic")
        self.assertEqual(by_action["price_changed"]["materiality"], "material")
        self.assertEqual(report["blocking"], ["price_changed:vendor.plan"])

    def test_a_status_change_is_still_material(self):
        report = R.correction_report(self.catalogue, [_correction(
            plan_id="vendor.plan", field="verification_status", value="retired",
            checked_at="2026-12-02")])
        self.assertEqual(report["changes"][0]["action"], "verification_changed")
        self.assertEqual(report["blocking"], ["verification_changed:vendor.plan"])

    def test_an_unknown_field_is_still_refused(self):
        with self.assertRaises(ValueError):
            R.correction_report(self.catalogue, [_correction(plan_id="vendor.plan",
                                                             field="magic", value=1)])


if __name__ == "__main__":
    unittest.main()

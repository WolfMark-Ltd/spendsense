"""Live Updates end-to-end: a cached feed must not cost a member their plan or fee.

The other retention tests call the payload functions with an explicit catalogue,
which bypasses the selection rule. This one exercises the real client path: a
validated feed written into the Live Updates cache, Live Updates enabled in
settings, and every read going through ``membership_api.active_catalogue`` — the
single rule the Desktop pane uses.

Without feed retention this is the case that failed: the cached book contained 64
of 66 rows, the member's plan was absent, and account cards, fee summaries and
currency totals each dropped the subscription independently and silently.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from wolfmark_ledger import membership_api as api
from wolfmark_ledger import membership_live as live

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "test" / "fixtures" / "catalogue" / "financial-2026-12-02.1" / "plans.json"
AT = "2026-12-04T00:00:00+00:00"

RETIRED_PROVIDER = "commandcode.provider"
HEALTHY_GOAT = "commandcode.goat"
HEALTHY_CLAUDE = "anthropic.claude-max-5x"
TOTAL_WITH_PROVIDER = {"USD/month": 125.0}


def fixture_book():
    return json.loads(FIXTURE.read_text(encoding="utf-8-sig"))


def cache_document(book):
    """The shape membership_live.load_cache expects from a completed refresh."""
    return {"book": book, "fetched_at": AT, "checked_at": AT, "state": "ok", "error": ""}


def with_member_on_retired_plan(book):
    """A stored membership whose family comes from the catalogue row itself."""
    row = next(p for p in book["plans"] if p["id"] == RETIRED_PROVIDER)
    return {"id": f"a-{RETIRED_PROVIDER}", "family": row["provider_family"],
            "plan_id": RETIRED_PROVIDER, "billing_arrangement": "subscription",
            "label": "Command Code Provider"}


class LiveUpdatesCachedFeedTest(unittest.TestCase):
    """One temp data dir per test: settings + feed cache + membership store."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data = Path(self._tmp.name)
        book = fixture_book()
        # A published feed exactly as the publisher would build it.
        from wolfmark_ledger import plans_feed
        published, problems = plans_feed.build_feed(book, generated_at=AT)
        self.assertEqual(problems, [], "the fixture feed must build cleanly")
        self.assertLessEqual(len(json.dumps(published).encode()), live.FEED_MAX_BYTES)

        live.cache_path(self.data).write_text(json.dumps(cache_document(published)))
        self._write_settings(live_updates=True)

    def tearDown(self):
        self._tmp.cleanup()

    def _write_settings(self, *, live_updates):
        from wolfmark_ledger import news as news_mod
        news_mod.settings_path(self.data).write_text(
            json.dumps({"live_updates": live_updates}))

    def _store(self, accounts):
        path = self.data / "membership.json"
        path.write_text(json.dumps({"version": 1, "accounts": accounts}))
        return path

    # -- the selection rule is genuinely under test -------------------------

    def test_live_updates_actually_selects_the_cached_feed(self):
        book, source = api.active_catalogue(data_dir=self.data)
        self.assertEqual(source, "live", "the cached feed must be the active catalogue")
        ids = {p["id"] for p in book["plans"]}
        self.assertIn(RETIRED_PROVIDER, ids,
                      "the cached feed must carry the retired row for this member")

    def test_disabling_live_updates_falls_back_to_the_bundled_catalogue(self):
        """Proves the cache is only consulted when the user opts in."""
        self._write_settings(live_updates=False)
        _, source = api.active_catalogue(data_dir=self.data)
        self.assertEqual(source, "bundled")

    # -- plan identity, effective fee, totals -------------------------------

    def test_member_keeps_plan_identity_through_the_cache(self):
        store = self._store([with_member_on_retired_plan(fixture_book())])
        payload = api.accounts_payload(path=store, data_dir=self.data, at=AT)
        card = payload["accounts"][0]
        self.assertEqual((card.get("plan") or {}).get("id"), RETIRED_PROVIDER)
        self.assertEqual((card.get("plan") or {}).get("name"), "Provider")

    def test_member_keeps_the_catalogue_derived_fee_through_the_cache(self):
        store = self._store([with_member_on_retired_plan(fixture_book())])
        payload = api.accounts_payload(path=store, data_dir=self.data, at=AT)
        fee = payload["accounts"][0].get("fee") or {}
        effective = fee.get("effective") or {}
        self.assertEqual(effective.get("amount"), 15.0)
        self.assertEqual(effective.get("currency"), "USD")
        self.assertEqual(fee.get("basis"), "catalogue")

    def test_fee_summary_and_totals_survive_the_cache(self):
        book = fixture_book()
        rows = {p["id"]: p for p in book["plans"]}
        accounts = [
            with_member_on_retired_plan(book),
            {"id": f"a-{HEALTHY_GOAT}", "family": rows[HEALTHY_GOAT]["provider_family"],
             "plan_id": HEALTHY_GOAT, "billing_arrangement": "subscription"},
            {"id": f"a-{HEALTHY_CLAUDE}", "family": rows[HEALTHY_CLAUDE]["provider_family"],
             "plan_id": HEALTHY_CLAUDE, "billing_arrangement": "subscription"},
        ]
        store = self._store(accounts)
        summary = api.fee_summary_payload(path=store, data_dir=self.data, at=AT)
        self.assertEqual(summary["totals_by_currency_period"], TOTAL_WITH_PROVIDER)
        self.assertIn(RETIRED_PROVIDER, {e["plan_id"] for e in summary["fees"]})

    def test_reconfirmation_does_not_propose_a_replacement_for_a_retired_plan(self):
        """The cached feed must not turn retention into a 'switch plan' prompt.

        The provider still reports a live tier ("Goat"), which is exactly the case
        that produced a wrong suggestion before: with the retired row resolvable
        again, the saved plan was found and compared, and the member was asked to
        move to commandcode.pro.
        """
        book = fixture_book()
        store = self._store([with_member_on_retired_plan(book)])
        payload = api.accounts_payload(
            path=store, data_dir=self.data, at=AT,
            native_snapshots={"commandcode": {"state": "ok", "plan": "Goat"}})
        card = payload["accounts"][0]
        # Guard against asserting on a field name that does not exist.
        self.assertIn("plan_reconfirmation", card)
        self.assertIsNone(card["plan_reconfirmation"],
                          "a retired plan must never be replaced")

    def test_a_current_plan_is_still_reconfirmed_against_a_live_tier(self):
        """The guard must be narrow: current-tier reconfirmation keeps working."""
        book = fixture_book()
        row = next(p for p in book["plans"] if p["id"] == HEALTHY_GOAT)
        store = self._store([{"id": "a-goat", "family": row["provider_family"],
                              "plan_id": HEALTHY_GOAT,
                              "billing_arrangement": "subscription"}])
        payload = api.accounts_payload(
            path=store, data_dir=self.data, at=AT,
            native_snapshots={"commandcode": {"state": "ok", "plan": "Max 20x"}})
        flag = payload["accounts"][0]["plan_reconfirmation"]
        self.assertIsNotNone(flag, "a current plan reported under another tier must flag")
        self.assertTrue(flag["required"])


if __name__ == "__main__":
    unittest.main()

"""End-to-end local event replay. No provider credentials or network."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wolfmark_ledger import (aggregate, analytics, billing, collector, digest, economics,
                             gateway, membership, membership_api, provider_native, store)
from wolfmark_ledger.pricing import Catalogue, load_catalogue

NOW = membership._epoch("2026-12-30T12:00:00Z")
FLASH = "z-ai/glm-5.3-flash"


class GatewayAccounting(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "usage.db"
        self.path = self.root / "memberships.json"
        self.options = dict(event_db_path=self.db, state_db_path=self.root / "absent.db",
                            now=NOW, profiles_path=self.root / "billing.json")
        with patch("wolfmark_ledger.discovery._slot_counts", return_value={"commandcode": 1, "vercel": 1}):
            result = membership_api.discover_payload(path=self.path)
        self.cards = {c["family"]: c for c in result["accounts"]}

    def tearDown(self):
        # Windows keeps the database locked until the shared writer closes.
        with store._WRITE_LOCK:
            if store._WRITER_PATH == str(self.db) and store._WRITER is not None:
                store._WRITER.close()
                store._WRITER = store._WRITER_PATH = store._WRITER_GENERATION = None

    def select(self, family, plan):
        card = self.cards[family]
        account = dict(card, plan_id=plan, billing_arrangement="subscription")
        if family != "commandcode":
            account["plan_effective_from"] = "2026-12-20"
        membership_api.save_payload(card["id"], account, path=self.path)

    def add(self, name, provider="commandcode-moat", model=FLASH, **kwargs):
        row = dict(event_id=name, session_id=name, ts=NOW - 60, provider=provider,
                   model=model, input_tokens=1_000_000, total_tokens=1_000_000,
                   cache_read_reported=True, cache_write_reported=True, usage_reported=True)
        row.update(kwargs)
        with patch("wolfmark_ledger.store.time.time", return_value=NOW):
            self.assertTrue(store.record(row, path=self.db, state_db_path=self.root / "absent.db"))

    def report(self, **filters):
        return analytics.build_analytics_report(**self.options, **filters,
            route_arrangements=membership_api.route_arrangements_payload(path=self.path, at=NOW))

    def test_request_time_selects_moat_plan_and_peak(self):
        account = dict(id="a", family="commandcode-moat", plan_id="commandcode.moat-monthly",
                       plan_effective_from="2026-12-30")
        row = dict(provider="commandcode-moat", model="deepseek/deepseek-v4.1-flash",
                   input_tokens=1_000_000, ts=NOW-11*3600+2, started_at=NOW-11*3600-2)
        self.assertEqual(gateway.resolve(row, [account], {})["estimate_usd"], .06)
        row.update(ts=NOW-12*3600+2, started_at=NOW-12*3600-2)
        self.assertEqual(gateway.resolve(row, [account], {})["route"], "payg")

    def test_vercel_team_keeps_serving_provider(self):
        for served, expected in (("token-pass", "included"), ("other", "payg")):
            result = collector._billing_metadata(dict(provider="ai-gateway", serving_provider=served,
                                                       billing_scope="organization"))
            self.assertEqual(result["funding"], expected)

    def test_unknown_historical_fee_is_a_window_gap(self):
        from wolfmark_ledger import membership_store as ms
        self.select("commandcode", "commandcode.goat")
        self.select("vercel", "vercel.token-pass-legacy")
        account = next(a for a in ms.load_store(self.path)["accounts"] if a["family"] == "vercel")
        ms.set_account_arrangement(account["id"], "api_only", if_rev=account["rev"],
            if_route_rev=ms.entitlement_revision({}, account["route_slugs"]), path=self.path, at=NOW-600)
        econ = economics.build_economics_report(**self.options, membership_path=self.path,
                                               data_dir=self.root, fx_file=self.root / "fx.json")
        group = next(g for g in econ["groups"] if g["currency"] == "USD")
        self.assertFalse(group["window_fee_complete"])
        self.assertIn(account["id"], group["unallocated_window_accounts"])
        self.assertIsNotNone(group["window_fees"])

    def test_pass_payg_net_uses_the_recorded_charge(self):
        self.select("vercel", "vercel.token-pass-basic")
        self.add("fallback", "vercel", "zai/glm-5.3", funding="payg", debit_usd=1.25)
        econ = economics.build_economics_report(**self.options, membership_path=self.path,
                                               data_dir=self.root, fx_file=self.root / "fx.json")
        head = econ["headline"]
        self.assertEqual(head["comparison"]["spend_usd"], 1.25)
        self.assertAlmostEqual(head["difference_usd"], 1.4 - 1.25 - head["comparison"]["fees_usd"])
        section = digest._fees_section(digest.STRINGS["en"], "Today", head, True, 1, False)
        self.assertIn("$1.40 − $1.25", str(section["lines"]))
        self.assertNotIn("partial", str(section["notes"]))

    def test_arrangement_history_survives_api_only(self):
        from wolfmark_ledger import membership_store as ms
        self.select("vercel", "vercel.token-pass-basic")
        self.add("past", "vercel", "zai/glm-5.3", ts=NOW-3600)
        self.add("current", "vercel", "zai/glm-5.3", ts=NOW-60)
        account = next(a for a in ms.load_store(self.path)["accounts"] if a["family"] == "vercel")
        ms.set_account_arrangement(account["id"], "api_only", if_rev=account["rev"],
            if_route_rev=ms.entitlement_revision({}, account["route_slugs"]), path=self.path, at=NOW-600)
        report = self.report()
        self.assertEqual(report["billing"]["memberships"][account["id"]]["calls"], 1)
        self.assertGreater(report["totals"]["api_expenditure_usd"], 0)
        econ = economics.build_economics_report(**self.options, membership_path=self.path,
                                               data_dir=self.root, fx_file=self.root / "fx.json")
        team = next(a for a in econ["non_subscription_accounts"] if a["family"] == "vercel")
        self.assertEqual(team["metering"]["calls"], 1)
        self.assertEqual(team["usage"]["calls"], 1)
        head = econ["headline"]
        self.assertEqual(head["fees_monthly_by_currency"], [])
        fee = head["fees_window_by_currency"][0]["amount"]
        self.assertAlmostEqual(fee, economics.allocate_to_window(5, 10.5 - 600 / 86400), places=6)
        self.assertAlmostEqual(head["difference_usd"], 1.4 - fee, places=6)
        self.assertEqual(head["usage_usd"], 1.4)
        december = next(m for m in econ["trend"]["months"] if m["month"] == "2026-12")
        self.assertEqual(december["usage_calls"], 1)

    def test_moat_and_plus_replay_only_during_subscription_intervals(self):
        for family, plan, model, route in (
            ("commandcode-moat", "commandcode.moat-monthly", FLASH, "moat"),
            ("vercel", "vercel.token-pass-plus", "zai/glm-5.3", "included"),
        ):
            account = dict(id="team", family=family, plan_id=plan, api_only=True,
                           route_slugs=[family], plan_effective_from="2026-12-20")
            entry = dict(account_id="team", family=family, baseline_arrangement="prepaid",
                         history=[dict(arrangement=kind, effective_from=f"2026-12-{day}")
                                  for day, kind in [(21, "subscription"), (22, "api_only"),
                                                    (23, "subscription"), (24, "prepaid")]])
            accounts = gateway.replay_accounts(dict(accounts=[account], entitlement_store={
                "routes": {family: entry}}))
            meters = {}
            for day in range(20, 25):
                row = dict(provider=family, ts=membership._epoch(f"2026-12-{day}"),
                           model=model, input_tokens=100)
                self.assertEqual(gateway.resolve(row, accounts, meters)["route"],
                                 route if day in (21, 23) else "payg")

            book = membership_api.load_plans()
            fee_account = dict(account, api_only=False, billing_arrangement="subscription")
            start, end = (membership._epoch(f"2026-12-{day}") for day in (20, 25))
            native, usd, _, gap = economics._split_window_expenditure(
                fee_account, book, {}, start, end, 5, accounts[0]["_route_store"])
            monthly = membership.resolve_fee(fee_account, book, start)["effective"]["amount"]
            self.assertFalse(gap)
            self.assertEqual(native, usd)
            self.assertAlmostEqual(usd, economics.allocate_to_window(monthly, 2), places=6)

    def test_incomplete_allowance_keeps_known_amount_separate(self):
        self.select("vercel", "vercel.token-pass-basic")
        self.add("known", "vercel", "zai/glm-5.3", funding="included")
        self.add("unknown", "vercel", "zai/glm-5.3", funding="included", cache_write_tokens=10)
        bill = self.report()["billing"]
        detail = next(iter(bill["memberships"].values()))
        self.assertAlmostEqual(detail["allowance_usd"], .07)
        self.assertAlmostEqual(bill["credits_consumed_usd"], .07)
        self.assertIsNone(detail["windows"][0]["used"])
        self.assertAlmostEqual(detail["windows"][0]["known_used"], .07)
        self.assertTrue(detail["allowance_partial"])
        self.assertTrue(bill["evidence"]["credits_consumed"]["partial"])
        section = digest._spending_section(digest.STRINGS["en"], "Today", bill, True, 2)
        self.assertEqual(section["lines"][2]["value"], "$0.07")
        self.assertIn("$0.07 · Limit $1.00", str(section))
        self.assertNotIn("$0.07 /", str(section))

    def test_unpriced_call_keeps_known_spend_and_comparable_savings(self):
        self.select("commandcode-moat", "commandcode.moat-monthly")
        self.add("known", debit_usd=.05)
        self.add("unknown", model="not-in-catalogue")
        self.add("charge-only", model="not-in-catalogue", debit_usd=.03)
        detail = next(iter(self.report()["billing"]["memberships"].values()))
        self.assertAlmostEqual(detail["spend_usd"], .08)
        self.assertAlmostEqual(detail["gross_usd"], .10)
        self.assertTrue(detail["spend_partial"])
        self.assertTrue(detail["gross_partial"])
        econ = economics.build_economics_report(**self.options, membership_path=self.path,
                                               data_dir=self.root, fx_file=self.root / "fx.json")
        month = next(m for m in econ["trend"]["months"] if m["month"] == "2026-12")
        self.assertAlmostEqual(month["difference_usd"] + month["fees_usd"], .10)
        matched = econ["headline"]["comparison"]
        self.assertEqual(matched["value_usd"], .15)
        self.assertEqual(matched["spend_usd"], .05)
        self.assertAlmostEqual(matched["difference_usd"], .10 - matched["fees_usd"])

    def test_first_subscription_setup_honours_earlier_start(self):
        from wolfmark_ledger import membership_store as ms
        account = self.cards["vercel"]
        saved = ms.set_account_arrangement(account["id"], "subscription", if_rev=account["rev"],
            if_route_rev=ms.entitlement_revision({}, account["route_slugs"]), path=self.path, at=NOW-60)
        membership_api.save_payload(account["id"], dict(saved["account"],
            plan_id="vercel.token-pass-basic", plan_effective_from="2026-12-20"), path=self.path)
        for day in (19, 20, 29):
            self.add(str(day), "vercel", "zai/glm-5.3", ts=membership._epoch(f"2026-12-{day}"))
        detail = self.report()["billing"]["memberships"][account["id"]]
        self.assertEqual(detail["calls"], 2)
        self.assertEqual(detail["spend_usd"], 0)
        econ = economics.build_economics_report(**self.options, membership_path=self.path,
                                               data_dir=self.root, fx_file=self.root / "fx.json")
        team = next(a for a in econ["accounts"] if a["family"] == "vercel")
        self.assertGreater(team["window_expenditure_usd"], 1.5)

    def test_anchor_round_trip_between_calls(self):
        plan = dict(family="vercel", id="team", plan_id="vercel.token-pass-basic",
                    plan_effective_from="2026-12-01", billing_arrangement="subscription",
                    fee_overrides=[dict(id="a", effective_from="2026-12-25", effective_to="2026-12-28",
                                        billing_cycle={"anchor_day": 25})])
        row = dict(provider="vercel", model="amazon/ergo-1.0", input_tokens=5_000_000)
        for extra in (False, True):
            meters = {}
            for day in range(20, 25):
                gateway.resolve(dict(row, ts=membership._epoch(f"2026-12-{day}")), [plan], meters)
            if extra:
                gateway.resolve(dict(row, funding="payg", ts=membership._epoch("2026-12-26")), [plan], meters)
            result = gateway.resolve(dict(row, ts=NOW), [plan], meters)
            self.assertEqual(result["route"], "unknown")
            self.assertIsNone(result["windows"][0]["used"])
            reset = gateway.resolve(dict(row, ts=membership._epoch("2027-01-01")), [plan], meters)
            self.assertEqual(reset["route"], "included")

    def test_anchor_expiry_never_refreshes_a_mid_cycle_wallet(self):
        plan = dict(family="vercel", id="team", plan_id="vercel.token-pass-basic",
                    plan_effective_from="2026-12-01", billing_arrangement="subscription",
                    fee_overrides=[dict(id="a", effective_from="2026-12-15", effective_to="2026-12-30",
                                        billing_cycle={"anchor_day": 15})])
        row = dict(provider="vercel", model="amazon/ergo-1.0", input_tokens=5_000_000)
        for expiry in ("2026-12-30", "2027-01-01"):
            plan["fee_overrides"][0]["effective_to"] = expiry
            meters = {}
            def request(day):
                return gateway.resolve(dict(row, ts=membership._epoch(day)), [plan], meters)
            for day in range(24, 29):
                self.assertEqual(request(f"2026-12-{day}")["route"], "included")
            if expiry == "2026-12-30":
                self.assertEqual(request(expiry)["route"], "unknown")
            self.assertEqual(request("2027-01-01")["route"], "included")

    def test_success_duplicate_compatible_optional_scope(self):
        for reverse in (False, True):
            key = f"main:r{reverse}"
            scope = dict(task_id="t", turn_id="u")
            self.add(key, outcome="ok", session_id="s", **(scope if reverse else {}))
            event = dict(event_id=key, ts=NOW-60, session_id="s", outcome="ok",
                         model=FLASH, provider="commandcode-moat", input_tokens=10,
                         total_tokens=10, funding="credits", debit_usd=.12)
            with patch("wolfmark_ledger.store.time.time", return_value=NOW):
                self.assertFalse(store.record({**event, **({} if reverse else scope)}, path=self.db))
                for field in ("session_id", "task_id", "turn_id"):
                    store.record({**event, field: "other", "debit_usd": .99}, path=self.db)
            conn = store.connect_reader(self.db)
            try:
                rows = conn.execute("SELECT task_id,turn_id,total_tokens,funding,debit_usd "
                                    "FROM calls WHERE event_id=?", (key,)).fetchall()
                self.assertEqual([tuple(r) for r in rows], [("t", "u", 1000000, "credits", .12)])
            finally:
                conn.close()

    def test_api_only_owner_cannot_use_sibling_membership(self):
        for family, plan, routes, model in (
                ("vercel", "vercel.token-pass-basic", ["vercel", "ai-gateway"], "zai/glm-5.3"),
                ("commandcode-moat", "commandcode.moat-monthly",
                 ["commandcode-moat", "commandcode-inference"], FLASH)):
            for owner, sibling in (routes, routes[::-1]):
                a = dict(id="A", family=family, route_slugs=[owner], plan_id=plan,
                         plan_effective_from="2026-12-20", billing_arrangement="subscription")
                b = dict(a, id="B", route_slugs=[sibling], api_only=True, billing_arrangement="api_only")
                row = dict(provider=sibling, model=model, input_tokens=1000000, ts=NOW)
                meters = {}
                self.assertEqual(gateway.resolve(row, [a, b], meters)["route"], "payg")
                self.assertFalse(meters)
                self.assertEqual(gateway.resolve(dict(row, provider=owner.upper()), [b, a], meters)["account_id"], "A")

    def test_upgrade_enriches_scope_and_billing_together(self):
        self.add("upgrade-scope", outcome="error", session_id="", input_tokens=0, total_tokens=0)
        success = dict(event_id="upgrade-scope", ts=NOW-1, outcome="ok", model=FLASH,
                       provider="commandcode-moat", session_id="s", task_id="t", turn_id="u",
                       input_tokens=10, total_tokens=10, funding="credits", debit_usd=.12)
        with patch("wolfmark_ledger.store.time.time", return_value=NOW):
            self.assertFalse(store.record(success, path=self.db))
            self.assertFalse(store.record(dict(success, session_id="other", debit_usd=.99), path=self.db))
        conn = store.connect_reader(self.db)
        try:
            self.assertEqual(tuple(conn.execute(
                "SELECT session_id, total_tokens, funding, debit_usd FROM calls").fetchone()),
                ("s", 10, "credits", .12))
        finally:
            conn.close()

    def test_endpoint_evidence_only(self):
        for path in ("inference", "inference/v1", "inference/v1/chat/completions"):
            result = collector._billing_metadata(dict(provider="custom", base_url=
                f"https://api.commandcode.ai/{path}?ignored=x", cost={"status": "actual", "amount_usd": .02}))
            self.assertEqual(result, {"provider": "commandcode-moat", "funding": None, "debit_usd": .02})
        for url in ("https://api.commandcode.ai.example/inference", "https://api.commandcode.ai/inferencefoo"):
            result = collector._billing_metadata(dict(provider="custom", base_url=url,
                cost={"status": "estimated", "amount_usd": .01}))
            self.assertEqual(result["provider"], "custom")
            self.assertIsNone(result["debit_usd"])

    def test_custom_commandcode_requires_exact_endpoint_and_wire_mode(self):
        base = "https://api.commandcode.ai/provider/v1"
        for mode, expected in (("chat_completions", "commandcode"),
                               ("anthropic_messages", "commandcode-anthropic")):
            record = collector._base_record("api", dict(
                provider="custom", model="meta/muse-ember-1.1", api_mode=mode,
                base_url=base + "/?ignored=marker", api_request_id="example"))
            self.assertEqual(record["provider"], expected)
            self.assertIsNone(record["funding"])
            self.assertNotIn("marker", str(record))
        for url in ("", base + "0", base + "/other", base.replace("https:", "http:"),
                    base.replace(".ai/", ".ai.example/")):
            metadata = collector._billing_metadata(dict(
                provider="custom", api_mode="chat_completions", base_url=url))
            self.assertEqual(metadata["provider"], "custom")
        for provider, mode in (("custom", None), ("custom", "responses"),
                               ("meta-ai", "chat_completions")):
            metadata = collector._billing_metadata(dict(
                provider=provider, api_mode=mode, base_url=base))
            self.assertEqual(metadata["provider"], provider)

    def test_goat_coexists_and_credits_count_once(self):
        self.select("commandcode", "commandcode.goat")
        self.add("goat", "commandcode")
        self.assertEqual(self.report()["totals"]["api_expenditure_usd"], 0)
        self.select("commandcode-moat", "commandcode.moat-annual")
        self.add("dedicated")
        self.add("personal", "commandcode", funding="credits", debit_usd=.03)
        self.add("organisation", "commandcode", funding="organisation")
        report = self.report()
        self.assertAlmostEqual(report["totals"]["list_usd"], .60)
        self.assertAlmostEqual(report["totals"]["api_expenditure_usd"], .225)
        self.assertEqual(report["billing"]["metered_usd"], .225)
        self.assertEqual(report["billing"]["evidence"]["provider_reported"]["usd"], .03)
        econ = economics.build_economics_report(**self.options, membership_path=self.path,
                                               data_dir=self.root, fx_file=self.root / "fx.json")
        moat = next(a for a in econ["accounts"] if a["family"] == "commandcode-moat")
        self.assertEqual(moat["monthly_equivalent_usd"], 5)
        self.assertAlmostEqual(moat["metering"]["gross_usd"], .225)
        self.assertAlmostEqual(moat["difference_usd"], .225 - moat["window_expenditure_usd"], places=6)

    def test_moat_only_prices_and_missing_rate(self):
        self.select("commandcode-moat", "commandcode.moat-monthly")
        self.add("only", cache_read_tokens=1_000_000)
        report = self.report()
        self.assertEqual(report["totals"]["api_expenditure_usd"], .054)
        self.assertEqual(report["totals"]["api_expenditure_basis"], "estimated")
        self.add("other", model="gpt-5.3-codex")
        detail = next(iter(self.report()["billing"]["memberships"].values()))
        self.assertEqual(detail["rate_gaps"], ["missing"])
        self.assertFalse(detail["windows"])

    def test_rate_history_and_peak(self):
        row = dict(model="deepseek/deepseek-v4.1-flash", input_tokens=1_000_000, ts=NOW)
        self.assertEqual(gateway.wholesale(row)["estimate_usd"], .06)
        self.assertEqual(gateway.wholesale(dict(row, ts=NOW-9*3600))["estimate_usd"], .12)
        self.assertEqual(gateway.wholesale(dict(row, ts=NOW-86400))["rate_status"], "missing")
        self.assertEqual(gateway.wholesale(dict(row, ts=NOW+32*86400))["rate_status"], "stale")
        with patch.object(gateway, "MOAT", (*gateway.MOAT, ("2026-12-31", "2027-02-01",
                          {row["model"]: (.08, .4, None, None)}, {}))):
            self.assertEqual(gateway.wholesale(row)["estimate_usd"], .06)
            self.assertEqual(gateway.wholesale(dict(row, ts=NOW+86400))["estimate_usd"], .08)

    def test_vercel_fallback_prices_at_request_start_across_peak_boundaries(self):
        self.select("vercel", "vercel.token-pass-basic")
        model = "deepseek/deepseek-v4.1-flash"
        book = Catalogue({}, "test", "test", "", "1")
        with patch.object(provider_native, "lookup", return_value=None):
            for hour, expected in ((1, .15), (4, .30)):
                boundary = NOW - (12 - hour) * 3600
                self.add(str(hour), "vercel", model, started_at=boundary - 2,
                         ts=boundary + 2, funding="payg")
                session = analytics.build_session_summary(
                    self.db, session_id=str(hour), now=NOW, catalogue=book,
                    state_db_path=self.root / "absent.db")
                with self.subTest(hour=hour):
                    self.assertEqual(session["valuation"]["api_expenditure_usd"], expected)
                    self.assertEqual(session["valuation"]["api_equivalent_usd"], expected)

    def test_shared_wallet_across_sessions_and_filters(self):
        self.select("vercel", "vercel.token-pass-basic")
        self.add("first", "vercel", "zai/glm-5.3-flash", ts=NOW-120, input_tokens=0,
                 output_tokens=10_000_000, total_tokens=10_000_000)
        self.add("second", "vercel", "zai/glm-5.3", cache_read_tokens=1_000_000)
        report = self.report()
        self.assertEqual(report["billing"]["metered_usd"], 1.54)
        self.assertEqual(report["billing"]["credits_consumed_usd"], 1)
        self.assertEqual(self.report(model="zai/glm-5.3")["totals"]["api_expenditure_usd"], 1.54)
        session = analytics.build_session_summary(self.db, session_id="second", now=NOW,
                                                   state_db_path=self.root / "absent.db")
        self.assertEqual(session["valuation"]["api_expenditure_usd"], 1.54)
        section = digest._spending_section(digest.STRINGS["en"], "Today", report["billing"], True, 2)
        self.assertIn("Token Pass · 5h", str(section))

    def test_prorated_upgrade_does_not_grant_a_new_month(self):
        plan = {"family": "vercel", "id": "team", "plan_id": "vercel.token-pass-plus",
                "plan_effective_from": "2026-12-25", "plan_revisions": [
                    {"effective_from": "2026-12-20", "plan_id": "vercel.token-pass-basic"}]}
        row = dict(provider="ai_gateway", ts=NOW, model="zai/glm-5.3", input_tokens=1_000_000)
        result = gateway.resolve(row, [plan], {})
        self.assertEqual(result["route"], "unknown")
        self.assertEqual(result["windows"][0]["reset_at"], membership._epoch("2027-01-20"))
        self.assertIsNone(result["windows"][0]["used"])

    def test_legacy_and_preactivation_usage(self):
        self.select("vercel", "vercel.token-pass-legacy")
        self.add("before", "aigateway", "zai/glm-5.3", ts=membership._epoch("2026-12-19"))
        self.add("legacy", "ai-gateway", "zai/glm-5.3")
        self.assertIsNone(self.report(provider="ai-gateway")["totals"]["api_expenditure_usd"])
        self.assertEqual(self.report(provider="aigateway")["totals"]["api_expenditure_usd"], 1.4)

    def test_serving_evidence_and_native_gateway_lookup(self):
        for alias in ("ai-gateway", "vercel-gateway", "aigateway", "ai_gateway", "vercel"):
            metadata = collector._billing_metadata({"provider": alias, "serving_provider": "zai"})
            self.assertEqual(metadata["funding"], "payg")
        metadata = collector._billing_metadata({"provider": "ai-gateway",
                                                "base_url": "https://ai-gateway.vercel.sh/v1"})
        self.assertEqual(metadata["provider"], "ai-gateway")
        self.add("native", "ai-gateway", "new/model")
        native = provider_native.NativeRate("ai-gateway", "new/model", 3, 7, 1)
        with patch.object(provider_native, "lookup", side_effect=lambda route, *args, **kw:
                          native if route == "ai-gateway" else None):
            report = self.report(catalogue=Catalogue({}, "test", "test", "", "1"))
        self.assertEqual(report["totals"]["list_usd"], 3)
        self.assertEqual(report["billing"]["metered_usd"], 3)

    def test_actual_outside_gateway_and_ordinary_custom_payg(self):
        self.add("actual", "openrouter", "example", debit_usd=.12)
        report = self.report()
        self.assertEqual(report["totals"]["api_expenditure_usd"], .12)
        self.assertEqual(report["billing"]["provider_reported_usd"], .12)
        period = aggregate.build_event_period(self.db, basis="billed", now=NOW)
        self.assertEqual(period["totals"]["billed_usd"], .12)
        custom = {"id": "contract", "kind": "custom", "provider": "vercel",
                  "rate_override": {"input": 7, "output": 10}}
        row = {"provider": "vercel", "model": "zai/glm-5.3", "input_tokens": 1_000_000,
               "ts": NOW, "_gateway": {"route": "payg"}}
        priced = aggregate._event_result(row, load_catalogue(), "list", {})
        result = billing.classify([priced], {"loaded": True, "profiles": [custom]})
        self.assertEqual(result["metered_usd"], 7)

    def test_successful_callback_keeps_recorded_debit(self):
        base = dict(event_id="upgrade", session_id="upgrade", ts=NOW - 60,
                    provider="openrouter", model="example", outcome="missing_usage",
                    input_tokens=0, total_tokens=0, usage_reported=False,
                    cache_read_reported=True, cache_write_reported=True,
                    funding="payg", debit_usd=.12)
        with patch("wolfmark_ledger.store.time.time", return_value=NOW):
            self.assertTrue(store.record(base, path=self.db,
                                         state_db_path=self.root / "absent.db"))
            upgraded = dict(base, outcome="ok", input_tokens=1_000_000,
                            total_tokens=1_000_000, usage_reported=True)
            upgraded.pop("funding")
            upgraded.pop("debit_usd")
            self.assertFalse(store.record(upgraded, path=self.db,
                                          state_db_path=self.root / "absent.db"))
        conn = store.connect_reader(self.db)
        try:
            row = conn.execute(
                "SELECT debit_usd, funding FROM calls WHERE event_id='upgrade'").fetchone()
        finally:
            conn.close()
        self.assertEqual(row["debit_usd"], .12)
        self.assertEqual(row["funding"], "payg")

    def test_included_zero_debit_is_confirmed_evidence(self):
        self.select("vercel", "vercel.token-pass-basic")
        self.add("included", "vercel", "zai/glm-5.3", funding="included", debit_usd=0)
        reported = self.report()["billing"]["evidence"]["provider_reported"]
        self.assertEqual(reported["usd"], 0)
        self.assertEqual(reported["calls"], 1)
        self.assertEqual(reported["basis"], "confirmed")

    def test_debit_plus_included_call_keeps_charge_coverage(self):
        self.select("vercel", "vercel.token-pass-basic")
        self.add("paid", "vercel", "zai/glm-5.3", funding="payg", debit_usd=1)
        self.add("included", "vercel", "zai/glm-5.3", funding="included")
        report = self.report()
        reported = report["billing"]["evidence"]["provider_reported"]
        self.assertEqual(reported["usd"], 1)
        self.assertEqual(reported["calls"], 1)
        self.assertEqual(reported["included_calls"], 1)
        covered = reported["calls"] + reported["included_calls"]
        self.assertEqual(covered, report["totals"]["calls"])

    def test_hybrid_period_keeps_list_price_without_a_debit(self):
        self.select("vercel", "vercel.token-pass-basic")
        self.select("commandcode-moat", "commandcode.moat-monthly")
        self.add("payg", "vercel", "zai/glm-5.3", funding="payg")
        self.add("moat")
        period = aggregate.build_event_period(self.db, now=NOW)
        self.assertGreater(period["totals"]["list_usd"], 0)
        self.assertEqual(period["totals"]["basis_usd"], period["totals"]["list_usd"])

    def test_wallet_inferred_included_is_not_known_coverage(self):
        self.select("vercel", "vercel.token-pass-basic")
        self.add("paid", "vercel", "zai/glm-5.3", funding="payg", debit_usd=1)
        self.add("untagged", "vercel", "zai/glm-5.3")
        reported = self.report()["billing"]["evidence"]["provider_reported"]
        self.assertEqual(reported["usd"], 1)
        self.assertEqual(reported["calls"], 1)
        self.assertEqual(reported["included_calls"], 0)

    def test_hybrid_period_prices_a_debit_without_a_catalogue_price(self):
        self.add("actual", "openrouter", "example", debit_usd=.12)
        period = aggregate.build_event_period(self.db, now=NOW)
        self.assertEqual(period["totals"]["basis_usd"], .12)
        self.assertEqual(period["totals"]["billed_usd"], .12)

    def test_included_and_payg_legs_share_one_list_price(self):
        self.select("vercel", "vercel.token-pass-basic")
        self.add("included", "vercel", "zai/glm-5.3", funding="included",
                 cache_read_tokens=1_000_000)
        self.add("payg", "vercel", "zai/glm-5.3", funding="payg",
                 cache_read_tokens=1_000_000)
        report = self.report()
        model = next(m for m in report["by_model"] if m["model"] == "zai/glm-5.3")
        self.assertAlmostEqual(model["list_usd"], 2 * 1.54, places=6)

    def test_basic_windows_survive_a_later_plus_plan(self):
        import json
        self.select("vercel", "vercel.token-pass-basic")
        saved = json.loads(self.path.read_text())
        account = next(a for a in saved["accounts"] if a["family"] == "vercel")
        account.update(plan_id="vercel.token-pass-plus", plan_effective_from="2026-12-25",
                       plan_revisions=[{"effective_from": "2026-12-20",
                                        "plan_id": "vercel.token-pass-basic"}])
        self.path.write_text(json.dumps(saved))
        self.add("basic-call", "vercel", "zai/glm-5.3", ts=membership._epoch("2026-12-21"))
        self.add("plus-call", "vercel", "zai/glm-5.3-flash", ts=membership._epoch("2026-12-29"))
        detail = next(iter(self.report(model="zai/glm-5.3")["billing"]["memberships"].values()))
        self.assertEqual(detail["plan_id"], "vercel.token-pass-basic")
        self.assertEqual(detail["windows"][0]["limit"], 5)

    def test_dedicated_included_evidence_is_not_wholesale_spend(self):
        self.select("commandcode-moat", "commandcode.moat-monthly")
        self.add("included", funding="included")
        report = self.report()
        self.assertEqual(report["totals"]["api_expenditure_usd"], 0)
        detail = next(iter(report["billing"]["memberships"].values()))
        self.assertEqual(detail["spend_usd"], 0)

    def test_price_only_override_does_not_unknown_the_first_call(self):
        plan = {"family": "vercel", "id": "team", "plan_id": "vercel.token-pass-basic",
                "plan_effective_from": "2026-12-20", "billing_arrangement": "subscription",
                "fee_overrides": [{"id": "p1", "effective_from": "2026-12-25", "amount": 7}]}
        row = dict(provider="vercel", model="zai/glm-5.3", input_tokens=1_000_000,
                   ts=membership._epoch("2026-12-26"))
        result = gateway.resolve(row, [plan], {})
        self.assertEqual(result["route"], "included")
        self.assertIsNotNone(result["windows"][0]["used"])

    def test_mid_cycle_anchor_edit_marks_the_balance_unknown(self):
        plan = {"family": "vercel", "id": "team", "plan_id": "vercel.token-pass-basic",
                "plan_effective_from": "2026-12-01", "billing_arrangement": "subscription",
                "fee_overrides": [{"id": "o1", "effective_from": "2026-12-30",
                                   "billing_cycle": {"anchor_day": 15}}]}
        meters = {}
        row = dict(provider="vercel", model="amazon/ergo-1.0", input_tokens=5_000_000)
        for day in ("2026-12-24", "2026-12-25", "2026-12-26", "2026-12-27", "2026-12-28"):
            result = gateway.resolve(dict(row, ts=membership._epoch(day)), [plan], meters)
            self.assertEqual(result["route"], "included")
        moved = gateway.resolve(dict(row, ts=membership._epoch("2026-12-30")), [plan], meters)
        self.assertEqual(moved["route"], "unknown")
        self.assertIsNone(moved["windows"][0]["used"])
        self.assertEqual(moved["windows"][0]["reset_at"], membership._epoch("2027-01-15"))

    def test_same_plan_generations_keep_their_own_windows(self):
        import json
        self.select("vercel", "vercel.token-pass-basic")
        saved = json.loads(self.path.read_text())
        account = next(a for a in saved["accounts"] if a["family"] == "vercel")
        account.update(plan_id="vercel.token-pass-basic", plan_effective_from="2026-12-29",
                       plan_revisions=[{"effective_from": "2026-12-20",
                                        "plan_id": "vercel.token-pass-basic"},
                                       {"effective_from": "2026-12-25",
                                        "plan_id": "vercel.token-pass-plus"}])
        self.path.write_text(json.dumps(saved))
        self.add("gen1", "vercel", "zai/glm-5.3", ts=membership._epoch("2026-12-21"))
        self.add("plus-era", "vercel", "zai/glm-5.3-flash", ts=membership._epoch("2026-12-26"))
        self.add("gen2", "vercel", "zai/glm-5.4", ts=membership._epoch("2026-12-29"))
        mixed = next(iter(self.report()["billing"]["memberships"].values()))
        self.assertEqual([g["effective_from"] for g in mixed["generations"]],
                         ["2026-12-20", "2026-12-25", "2026-12-29"])
        self.assertFalse(mixed["windows"])
        self.assertIsNone(mixed["plan_id"])
        detail = next(iter(self.report(model="zai/glm-5.3")["billing"]["memberships"].values()))
        self.assertEqual(detail["windows"][0]["limit"], 5)
        self.assertEqual(detail["windows"][0]["reset_at"], membership._epoch("2027-01-20"))
        self.assertAlmostEqual(detail["windows"][0]["used"], .07)

    def test_dated_cycle_override_transitions_the_meter(self):
        plan = {"family": "vercel", "id": "team", "plan_id": "vercel.token-pass-basic",
                "plan_effective_from": "2026-12-20", "billing_arrangement": "subscription",
                "fee_overrides": [{"id": "o1", "effective_from": "2026-12-27",
                                   "billing_cycle": {"anchor_day": 27}}]}
        meters = {}
        row = dict(provider="vercel", model="zai/glm-5.3", input_tokens=1_000_000)
        first = gateway.resolve(dict(row, ts=membership._epoch("2026-12-21")), [plan], meters)
        self.assertEqual(first["windows"][0]["reset_at"], membership._epoch("2027-01-20"))
        later = gateway.resolve(dict(row, ts=membership._epoch("2026-12-30")), [plan], meters)
        self.assertEqual(later["windows"][0]["reset_at"], membership._epoch("2027-01-27"))

    def test_economics_report_uses_one_membership_snapshot(self):
        self.select("vercel", "vercel.token-pass-basic")
        self.add("call", "vercel", "zai/glm-5.3", funding="included")
        from wolfmark_ledger import membership_store
        real_load = membership_store.load_store
        reads = {"count": 0}

        def edited_after_first_read(path=None, **kwargs):
            reads["count"] += 1
            data = real_load(path, **kwargs)
            if reads["count"] > 1 and data.get("accounts"):
                data = {**data, "accounts": [
                    {**a, "plan_id": "vercel.token-pass-plus"}
                    if a.get("family") == "vercel" else a
                    for a in data["accounts"]]}
            return data

        with patch.object(membership_store, "load_store",
                          side_effect=edited_after_first_read):
            econ = economics.build_economics_report(
                **self.options, membership_path=self.path,
                data_dir=self.root, fx_file=self.root / "fx.json")
        row = next(a for a in econ["accounts"] if a["family"] == "vercel")
        self.assertEqual(row["monthly_equivalent_usd"], 5)
        self.assertEqual(row["metering"]["plan_id"], "vercel.token-pass-basic")

    def test_report_replay_uses_request_time_dependencies(self):
        self.select("vercel", "vercel.token-pass-basic")
        start = NOW - 10_000
        for index in range(5):
            self.add(f"a{index}", "vercel", "amazon/ergo-1.0", ts=start + 15_000,
                     started_at=start)
        self.add("b", "vercel", "zai/glm-5.3", ts=start + 1200, started_at=start + 600)
        report = self.report()
        # The five overlapping requests complete after the report window, so
        # they are not reported calls; their allowance consumption still
        # prices the in-window call as PAYG, matching the session summary.
        self.assertEqual(report["totals"]["calls"], 1)
        self.assertEqual(report["totals"]["api_expenditure_usd"], 1.4)

    def test_session_replay_uses_request_time_dependencies(self):
        self.select("vercel", "vercel.token-pass-basic")
        start = NOW - 10_000
        for index in range(5):
            self.add(f"a{index}", "vercel", "amazon/ergo-1.0", ts=start + 7200,
                     started_at=start)
        self.add("b", "vercel", "zai/glm-5.3", ts=start + 1200, started_at=start + 600)
        self.assertEqual(self.report()["totals"]["api_expenditure_usd"], 1.4)
        session = analytics.build_session_summary(self.db, session_id="b", now=NOW,
                                                  state_db_path=self.root / "absent.db")
        self.assertEqual(session["valuation"]["api_expenditure_usd"], 1.4)

    def test_two_moat_accounts_keep_their_trend_and_leave_nothing_unattributed(self):
        import json
        self.select("commandcode-moat", "commandcode.moat-monthly")
        saved = json.loads(self.path.read_text())
        first = next(a for a in saved["accounts"] if a["family"] == "commandcode-moat")
        first["route_slugs"] = ["commandcode-inference"]
        second = dict(first, id=first["id"] + "-b", label="MOAT B",
                      route_slugs=["https://api.commandcode.ai/inference"])
        saved["accounts"] = [*saved["accounts"], second]
        self.path.write_text(json.dumps(saved))
        self.add("a-call", "commandcode-inference", funding="credits")
        self.add("b-call", "https://api.commandcode.ai/inference", funding="credits")
        econ = economics.build_economics_report(
            **self.options, membership_path=self.path,
            data_dir=self.root, fx_file=self.root / "fx.json")
        moat_rows = [a for a in econ["accounts"] if a["family"] == "commandcode-moat"]
        self.assertEqual([row["usage"]["calls"] for row in moat_rows], [1, 1])
        self.assertEqual(econ["unattributed"]["usage"]["calls"], 0)
        december = next(m for m in econ["trend"]["months"] if m["month"] == "2026-12")
        self.assertEqual(december["usage_calls"], 2)
        self.assertGreater(december["usage_usd"], 0)

    def test_team_windows_ignore_model_filter_and_start_on_request(self):
        self.select("vercel", "vercel.token-pass-basic")
        self.add("a", "vercel", "zai/glm-5.3", ts=NOW-900, started_at=NOW-1800)
        self.add("b", "vercel", "zai/glm-5.3-flash", ts=NOW-30)
        detail = next(iter(self.report(model="zai/glm-5.3")["billing"]["memberships"].values()))
        self.assertEqual(detail["calls"], 1)
        self.assertAlmostEqual(detail["allowance_usd"], .07)
        self.assertEqual(detail["windows"][1]["reset_at"], NOW-1800+5*3600)
        self.assertAlmostEqual(detail["windows"][1]["used"], .10)

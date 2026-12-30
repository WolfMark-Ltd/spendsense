"""Vercel Token Pass model prices, funding evidence and replay boundaries."""
from datetime import datetime, timezone
import unittest

from wolfmark_ledger.token_pass import TokenPass, model_list_usd


def ts(day=30, hour=0, month=12, year=2026):
    return datetime(year, month, day, hour, tzinfo=timezone.utc).timestamp()


BASIC = "vercel.token-pass-basic"
PLUS = "vercel.token-pass-plus"
DS = "deepseek/deepseek-v4.1-flash-1214"
GLM = "zai/glm-5.3"


class TokenPassTests(unittest.TestCase):
    def test_mixed_models_share_one_wallet_and_basic_first_use_window(self):
        plan = TokenPass(BASIC, ts())
        start = ts(hour=2)
        first = plan.consume(DS, start, {"output_tokens": 10_000_000}, 12)
        self.assertEqual(first["route"], "included")
        self.assertAlmostEqual(first["allowance_usd"], 0.6)
        self.assertEqual(first["windows"][1]["reset_at"], ts(hour=7))
        second = plan.consume(GLM, ts(hour=6), {}, 8)
        self.assertEqual(second["windows"][1]["used"], 1)
        self.assertEqual(first["windows"][1]["used"], 0.6)
        self.assertEqual(plan.consume(GLM, ts(hour=6), {}, 1)["route"], "payg")
        denied = plan.consume(GLM, ts(hour=6), {"status_code": 429}, None)
        self.assertEqual(denied["route"], "unknown")
        self.assertIsNone(denied["allowance_usd"])
        fresh = plan.consume("zai/glm-5.3-flash", ts(hour=7), {}, 5)
        self.assertEqual([w["used"] for w in fresh["windows"]], [2, 1])
        self.assertEqual(fresh["windows"][1]["reset_at"], ts(hour=12))

    def test_deepseek_cache_flat_wallet_and_direct_comparison(self):
        row = {"input_tokens": 1_000_000, "cache_read_tokens": 1_000_000,
               "output_tokens": 1_000_000}
        for stamp, factor in ((ts(hour=1), 2), (ts(hour=4), 1), (ts(hour=6), 2),
                              (ts(hour=10), 1), (ts(1, 2, 1, 2027), 1), (ts(2, 2, 1, 2027), 1)):
            row["ts"] = stamp
            direct = model_list_usd(DS, row)
            self.assertAlmostEqual(direct, 0.753 * factor)
            result = TokenPass(BASIC, ts()).consume(DS, stamp, row, direct)
            self.assertAlmostEqual(result["allowance_usd"], 0.0753)
            self.assertTrue(result["estimated"])

    def test_plus_monthly_only_clamps_day_31(self):
        plan = TokenPass(PLUS, ts(31))
        first = plan.consume("zai/glm-5.4", ts(31), {}, 150)
        self.assertEqual(len(first["windows"]), 1)
        self.assertEqual(first["allowance_usd"], 20)
        self.assertEqual(plan.consume(GLM, ts(30, 23, 1, 2027), {}, 1)["route"], "payg")
        reset = plan.consume(GLM, ts(31, 0, 1, 2027), {}, 10)
        self.assertEqual(reset["windows"][0]["reset_at"], ts(28, 0, 2, 2027))
        self.assertEqual(reset["windows"][0]["used"], 1)

    def test_ordinary_routes_do_not_start_window(self):
        plan = TokenPass(BASIC, ts())
        self.assertEqual(plan.consume(GLM, ts(29), {}, 1)["windows"], [])
        for model, row in ((GLM + "-fast", {}), ("openai/gpt-5", {}), (GLM, {"funding": "payg"}),
                           (GLM, {"debit_usd": 0.001}), (GLM, {"serving_provider": "zai"})):
            result = plan.consume(model, ts(), row, 1)
            self.assertEqual(result["route"], "payg")
            self.assertEqual(len(result["windows"]), 1)
        self.assertIsNone(model_list_usd("other/glm-5.3", {"input_tokens": 10}))

    def test_unknown_usage_or_unsplittable_crossing_and_explicit_evidence(self):
        for usage in (None, 21):
            plan = TokenPass(BASIC, ts())
            result = plan.consume(GLM, ts(), {}, usage)
            self.assertEqual(result["route"], "unknown")
            self.assertIsNone(result["windows"][0]["used"])
            self.assertIsNone(result["allowance_usd"])
            self.assertEqual(plan.consume(GLM, ts(), {}, 1)["route"], "unknown")
            self.assertEqual(plan.consume(GLM, ts(), {"funding": "included"}, 1)["route"], "included")
            self.assertEqual(plan.consume(GLM, ts(), {"debit_usd": 1}, 1)["route"], "payg")
            self.assertEqual(plan.consume(GLM, ts(30, 0, 1, 2027), {}, 1)["route"], "included")

    def test_missing_and_unsupported_tokens_do_not_become_zero(self):
        for row in ({}, {"input_tokens": -1}, {"input_tokens": True},
                    {"cache_write_tokens": 100, "input_tokens": 1000}):
            self.assertIsNone(model_list_usd(DS, row))

"""Replay one team's Token Pass in call order, independently of charged spend.

Verified 2026-12-30 at https://vercel.com/docs/ai-gateway/token-pass and
/models-and-routing. The 18 December tiers do not replace grandfathered accounts.
The wallet unit is one USD of plan value, never a cash charge or an API price.
"""
from datetime import datetime, timezone
from math import isfinite

from .expenditure import FAILED_OUTCOMES

PLANS = {
    "vercel.token-pass-basic": {"monthly_usd": 5, "window_fraction": 0.2, "window_hours": 5},
    "vercel.token-pass-plus": {"monthly_usd": 20, "window_fraction": None, "window_hours": None},
}

# Input / cached input / output per million, then Basic / Plus list USD per
# whole shared allowance. The DeepSeek denominator is always off-peak.
_DEEPSEEK = (0.15, 0.003, 0.60, 50, 100)
MODELS = {
    "deepseek/deepseek-v4.1-flash": _DEEPSEEK,
    "deepseek/deepseek-v4.1-flash-1017": _DEEPSEEK,
    "deepseek/deepseek-v4.1-flash-1214": _DEEPSEEK,
    "zai/glm-5.3": (1.40, 0.26, 4.40, 100, 200),
    "zai/glm-5.3-flash": (0.15, 0.03, 0.50, 25, 50),
    "zai/glm-5.4": (1.20, 0.22, 4.00, 75, 150),
    "moonshotai/kimi-k3": (3.00, 0.30, 15.00, 25, 50),
    "moonshotai/kimi-k3.1-pro": (2.00, 0.20, 10.00, 25, 50),
    "amazon/ergo-1.0": (1.00, 0.03, 3.00, 25, 50),
}


def _positive(value):
    return isinstance(value, (float, int)) and not isinstance(value, bool) and isfinite(value) and value > 0


def _metered_value(model, row):
    rates = MODELS.get(model)
    if not rates or row.get("cache_write_tokens"):
        return None
    counts = [row.get(key, 0) for key in ("input_tokens", "cache_read_tokens", "output_tokens")]
    if any(not isinstance(n, int) or n < 0 or isinstance(n, bool) for n in counts):
        return None
    return sum(count * rate for count, rate in zip(counts, rates)) / 1_000_000 or None


def _peak(epoch):
    at = datetime.fromtimestamp(epoch, timezone.utc)
    # All peak hours fall on the same local date in China. No holidays
    # between launch and New Year. 2027 State Council holiday schedule:
    # https://english.www.gov.cn/policies/latestreleases/202611/06/content_WS6aed74dcc6d00ca5f9a0e22e.html
    holidays = ((101, 103), (205, 213), (403, 405), (501, 505),
                (609, 609), (915, 915), (1001, 1007))
    if at.year == 2027 and any(lo <= at.month * 100 + at.day <= hi for lo, hi in holidays):
        return False
    return at.weekday() < 5 and (1 <= at.hour < 4 or 6 <= at.hour < 10)


def model_list_usd(model, row):
    """Direct API-equivalent estimate, distinct from the pass metering price."""
    value = _metered_value(model, row)
    if value and model.startswith("deepseek/") and row.get("ts") is not None and _peak(row["ts"]):
        return value * 2
    return value


class TokenPass:
    """One instance per team and effective plan, fed chronological raw calls."""

    def __init__(self, plan_id, effective_epoch, *, anchor_day=None, upgraded=False):
        self.plan = PLANS[plan_id]
        self.effective = effective_epoch
        self.upgraded = upgraded
        self.anchor_since = None
        self.anchor = anchor_day or datetime.fromtimestamp(effective_epoch, timezone.utc).day
        self.month = None
        self.short = None

    def _roll(self, epoch):
        if not self.month or epoch >= self.month["reset_at"]:
            from .membership import cycle_bounds

            bounds = cycle_bounds({"billing_cycle": {"anchor_day": self.anchor}}, at=epoch)
            reset = datetime.fromisoformat(bounds["end"].replace("Z", "+00:00")).timestamp()
            self.month = {"label": "Monthly", "used": 0.0, "limit": self.plan["monthly_usd"],
                          "reset_at": reset}
            # An immediate Basic → Plus upgrade retains the renewal date but
            # the provider prorates the wallet. A full fresh wallet is unsafe.
            if self.upgraded and datetime.fromisoformat(bounds["start"].replace("Z", "+00:00")).timestamp() < self.effective:
                self.month["used"] = None
            self.short = None
        if self.short and epoch >= self.short["reset_at"]:
            self.short = None

    def _result(self, route, amount=None):
        return {"route": route, "allowance_usd": amount, "estimated": True,
                "windows": [dict(w) for w in (self.month, self.short) if w]}

    def consume(self, model, epoch, row, list_usd):
        """Prefer funding evidence. Never infer a split on a boundary request."""
        if epoch < self.effective:
            return {"route": "payg", "allowance_usd": None, "windows": [], "estimated": True}
        self._roll(epoch)
        funding = row.get("funding")
        if funding in ("payg", "credits") or _positive(row.get("debit_usd")):
            return self._result("payg")
        if row.get("outcome") in FAILED_OUTCOMES or row.get("status_code") in (403, 429):
            return self._result("unknown")
        included = funding == "included" or row.get("serving_provider") == "token-pass"
        if not included and (model not in MODELS or row.get("serving_provider") not in (None, "", "token-pass")):
            return self._result("payg" if model else "unknown")
        windows = [w for w in (self.month, self.short) if w]
        if not included and any(w["used"] is not None and w["used"] >= w["limit"] for w in windows):
            return self._result("payg")
        hours = self.plan["window_hours"]
        if hours and not self.short:
            self.short = {"label": f"{hours}h", "limit": self.month["limit"] * self.plan["window_fraction"],
                          "used": 0.0, "reset_at": min(epoch + hours * 3600, self.month["reset_at"])}
            windows.append(self.short)

        value = _metered_value(model, row)
        if value is None and _positive(list_usd) and model in MODELS and not model.startswith("deepseek/"):
            value = list_usd
        if value is not None:
            capacity = MODELS[model][3 if hours else 4]
            amount = value * self.month["limit"] / capacity
            if included or all(
                w["used"] is not None and round(w["used"] + amount, 12) <= w["limit"]
                for w in windows
            ):
                for w in windows:
                    if w["used"] is not None:
                        w["used"] = round(w["used"] + amount, 12)
                    else:
                        w["known_used"] = round(w.get("known_used", 0) + amount, 12)
                result = self._result("included", amount)
                if not included:
                    # Coverage inferred from the locally replayed wallet is
                    # an assumption, not provider-confirmed included use:
                    # unobserved team usage may have exhausted the wallet.
                    result["assumed"] = True
                return result
        # A partial call, unknown price or ambiguous crossing invalidates
        # remaining-balance inference until reset. Never manufacture an overage.
        for w in windows:
            if w["used"]:
                w["known_used"] = w["used"]
            w["used"] = None
        return {**self._result("included" if included else "unknown"), "allowance_unknown": True}

"""Per-call funding evidence, resolved before report, project or session filters."""
from datetime import datetime, timezone
from pathlib import Path

from . import membership, membership_store, token_pass
from .discovery import PROVIDER_ALIASES, canonical_provider

# commandcode.ai/docs/moat and /moat/models, USD/M fresh, output, read, write.
# Append dated revisions. The review horizon is local, not a provider expiry.
MOAT = (
    ("2026-12-30", "2027-01-30", {
        "z-ai/glm-5.3-flash": (.045, .15, .009, None),
        "z-ai/glm-5.3-flashx": (.222, .75, .045, None),
        "zai-org/GLM-5.3": (.56, 1.76, .104, None),
        "deepseek/deepseek-v4.1-flash": (.06, .24, .0012, None),
    }, {"deepseek/deepseek-v4.1-flash": (.12, .48, None, None)}),
)
BUCKETS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")


def wholesale(row):
    at = datetime.fromtimestamp(row["ts"], timezone.utc)
    date = at.date().isoformat()
    model = row["model"]
    for start, review, rates, peak in reversed(MOAT):
        if date < start:
            continue
        prices = rates.get(model)
        if at.weekday() < 5 and (1 <= at.hour < 4 or 6 <= at.hour < 10):
            prices = peak.get(model, prices)
        if not prices:
            break
        counts = [row.get(key) or 0 for key in BUCKETS]
        if not any(counts) or any(n and p is None for n, p in zip(counts, prices)):
            break
        amount = sum(n * p for n, p in zip(counts, prices) if n) / 1_000_000
        return {"rate_status": "stale" if date >= review else "member",
                "rate_from": start, "rates": prices, "estimate_usd": amount}
    return {"rate_status": "missing"}


def _plan(accounts, family, row):
    candidates = [a for a in accounts if a.get("family") == family
                  and membership.billing_arrangement(a) == "subscription"]
    if len(candidates) > 1:
        candidates = [a for a in candidates if row["provider"] in (a.get("route_slugs") or [])]
    if len(candidates) != 1:
        return None
    plan = membership.plan_at(candidates[0], row["ts"])
    start = membership._epoch(plan.get("plan_effective_from"))
    if start is not None and start <= row["ts"] and plan.get("plan_id"):
        return plan
    return None


def request_time(row):
    started = row.get("started_at")
    return started if isinstance(started, (float, int)) and 0 < started <= row["ts"] else row["ts"]


def resolve(row, accounts, meters):
    family = canonical_provider(row["provider"])
    funding = row.get("funding")
    if family == "vercel":
        row = {**row, "ts": request_time(row)}
        plan = _plan(accounts, family, row)
        if not plan:
            return {"route": "included" if funding == "included" and not row.get("debit_usd") else "payg"}
        key = (plan["id"], plan["plan_id"], plan["plan_effective_from"])
        if key[1] not in token_pass.PLANS:
            route = "payg" if row.get("debit_usd") is not None else funding
            return {"route": route if route in ("payg", "included") else "unknown",
                    "account_id": key[0], "plan_id": key[1]}
        if key not in meters:
            start = membership._epoch(key[2])
            anchor, upgraded = membership.metered_anchor(plan)
            override = membership.active_override(plan, row["ts"]) or {}
            anchor = (override.get("billing_cycle") or {}).get("anchor_day") or anchor
            meters[key] = token_pass.TokenPass(key[1], start, anchor_day=anchor, upgraded=upgraded)
        result = meters[key].consume(row["model"], row["ts"], row, None)
        return {**result, "account_id": key[0], "plan_id": key[1]}
    dedicated = family == "commandcode-moat"
    if not dedicated and family not in ("commandcode", "commandcode-anthropic"):
        return None
    if not dedicated and funding == "included" and not row.get("debit_usd"):
        return None
    if funding in ("organisation", "payg"):
        return {"route": "payg"}
    plan = _plan(accounts, "commandcode-moat", row)
    personal_only = (funding == "personal" and plan and not any(
        a.get("family") in ("commandcode", "commandcode-anthropic")
        and membership.billing_arrangement(a) == "subscription" for a in accounts))
    if not dedicated and not personal_only and funding != "credits" and row.get("debit_usd") is None:
        # Preserve all existing GOAT classifications absent credit evidence.
        return None
    if not plan or (not dedicated and funding not in ("credits", "personal")):
        return {"route": "payg"}
    return {"route": "moat", "account_id": plan["id"], "plan_id": plan["plan_id"],
            **wholesale(row)}


def annotate(conn, calls, since, cutoff, *, session=False):
    """Replay the whole shared team after the last reset even for a short view."""
    families = {canonical_provider(p) for p in {r["provider"] for r in calls}}
    if not families.intersection(("vercel", "commandcode", "commandcode-anthropic", "commandcode-moat")):
        return
    db = conn.execute("PRAGMA database_list").fetchone()[2]
    path = membership_store.store_path(Path(db).parent) if db else None
    saved = membership_store.load_store(path) if path else {}
    if saved.get("error"):
        for row in calls:
            if canonical_provider(row["provider"]) in ("vercel", "commandcode-moat"):
                row["_gateway"] = {"route": "unknown"}
        return
    accounts = saved.get("accounts", [])
    meters = {}
    if "vercel" in families and any(a.get("family") == "vercel" for a in accounts):
        targets = {r["event_id"]: r for r in calls if canonical_provider(r["provider"]) == "vercel"}
        aliases = ["vercel", *(k for k, v in PROVIDER_ALIASES.items() if v == "vercel")]
        placeholders = ",".join("?" for _ in aliases)
        # The report is completion-scoped, but overlapping streams consume
        # windows in request order. Include other sessions in the same replay.
        start = min(request_time(r) for r in targets.values())
        end = calls[-1]["ts"] if session else since
        history = [dict(item) for item in conn.execute(
            "SELECT * FROM calls WHERE ts >= ? AND ts " + ("<= ?" if session else "< ?") +
            f" AND lower(rtrim(trim(provider), '/')) IN ({placeholders}) ORDER BY ts, rowid",
            (max(cutoff, start - 32 * 86400), end, *aliases))]
        if not session:
            history.extend(targets.values())
        latest = {}
        for item in sorted(history, key=request_time):
            result = resolve(item, accounts, meters)
            if result.get("account_id"):
                latest[result["account_id"]] = result.get("windows", [])
            if item["event_id"] in targets:
                targets[item["event_id"]]["_gateway"] = result
        # Filters select expenditure and calls, never an earlier team balance.
        for row in targets.values():
            detail = row.get("_gateway") or {}
            if detail.get("account_id"):
                detail["windows"] = latest[detail["account_id"]]
    for row in calls:
        if "_gateway" not in row:
            result = resolve(row, accounts, meters)
            if result:
                row["_gateway"] = result


def summary(rows, now):
    """Membership comparisons use only calls attributable during membership."""
    groups = {}
    for row in rows:
        detail = row.get("_gateway") or {}
        if detail.get("account_id"):
            groups.setdefault(detail["account_id"], []).append(row)
    out = {}
    for account, calls in groups.items():
        latest = calls[-1]["_gateway"]
        amounts = [r["expenditure_usd"] for r in calls]
        values = [r["list_usd"] for r in calls]
        allowances = [r["_gateway"]["allowance_usd"] for r in calls
                      if r["_gateway"].get("allowance_usd") is not None]
        debits = [r["_provider_cost_usd"] for r in calls if r["_provider_cost_usd"] is not None]
        total = sum(amounts) if None not in amounts else None
        gross = sum(values) - total if total is not None and None not in values else None
        out[account] = {
            "plan_id": latest["plan_id"],
            "calls": len(calls), "tokens": sum(r["_tokens"] for r in calls),
            "priced_calls": sum(v is not None for v in values),
            "unpriced_calls": values.count(None),
            "priced_tokens": sum(r["_tokens"] for r in calls if r["list_usd"] is not None),
            "unpriced_tokens": sum(r["_tokens"] for r in calls if r["list_usd"] is None),
            "list_usd": sum(v for v in values if v is not None) if any(v is not None for v in values) else None,
            "spend_usd": total, "reported_usd": sum(debits) if debits else None,
            "estimated": any(r["_gateway_estimate"] for r in calls),
            "allowance_usd": sum(allowances) if allowances else None,
            "gross_usd": gross,
            "rate_gaps": sorted({r["_gateway"]["rate_status"] for r in calls
                                 if r["_gateway"].get("rate_status") in ("missing", "stale")}),
            "windows": [w for w in latest.get("windows", []) if w["reset_at"] > now],
        }
    return out

"""Per-call funding evidence, resolved before report, project or session filters."""
from datetime import datetime, timezone
from math import inf, nextafter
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


def replay_accounts(snapshot):
    """Bind route history to the same account revision used for fees."""
    routes = snapshot.get("entitlement_store") or {}
    return [{**a, "_route_store": routes} for a in snapshot.get("accounts", [])]


def _subscribed(account, at):
    return membership_store.metered_arrangement(
        account, account.get("_route_store") or {}, at) == "subscription"


def _plan(accounts, family, row):
    # A PAYG account still owns its routes. Resolve ownership before
    # checking the arrangement in force at request time.
    candidates = [a for a in accounts if a.get("family") == family]
    if len(candidates) > 1:
        route = row["provider"].strip().lower().rstrip("/")
        candidates = [a for a in candidates if any(
            slug.strip().lower().rstrip("/") == route for slug in a.get("route_slugs") or [])]
    if len(candidates) != 1 or not _subscribed(candidates[0], row["ts"]):
        return None
    plan = membership.plan_at(candidates[0], row["ts"])
    start = membership._epoch(plan.get("plan_effective_from"))
    if start is not None and start <= row["ts"] and plan.get("plan_id"):
        return plan
    return None


def request_time(row):
    started = row.get("started_at")
    return started if isinstance(started, (float, int)) and 0 < started <= row["ts"] else row["ts"]


def _anchor_since(plan, at, anchor):
    """Find the last actual anchor change, including expiry to an older override."""
    base, _ = membership.metered_anchor(plan)
    boundaries = {membership._epoch(item.get(field)) for item in plan.get("fee_overrides", [])
                  for field in ("effective_from", "effective_to")}
    for boundary in sorted((b for b in boundaries if b is not None and b <= at), reverse=True):
        previous = membership.active_override(plan, nextafter(boundary, -inf)) or {}
        if ((previous.get("billing_cycle") or {}).get("anchor_day") or base) != anchor:
            return boundary
    return None


def resolve(row, accounts, meters):
    family = canonical_provider(row["provider"])
    funding = row.get("funding")
    # Price estimates and eligibility at request start. Report selection
    # still uses completion time, and a recorded debit always wins.
    row = {**row, "ts": request_time(row)}
    if family == "vercel":
        plan = _plan(accounts, family, row)
        if not plan:
            return {"route": "included" if funding == "included" and not row.get("debit_usd") else "payg"}
        key = (plan["id"], plan["plan_id"], plan["plan_effective_from"])
        if key[1] not in token_pass.PLANS:
            route = "payg" if row.get("debit_usd") is not None else funding
            return {"route": route if route in ("payg", "included") else "unknown",
                    "account_id": key[0], "plan_id": key[1],
                    "plan_effective_from": key[2]}
        # The applicable cycle is re-evaluated as replay advances: a dated
        # override that changes the anchor day transitions the meter at its
        # effective boundary instead of leaving the first row's cycle cached.
        start = membership._epoch(key[2])
        anchor, upgraded = membership.metered_anchor(plan)
        override = membership.active_override(plan, row["ts"]) or {}
        anchor = (override.get("billing_cycle") or {}).get("anchor_day") or anchor
        # Only a real transition of an existing meter can strand usage: a
        # freshly created meter has nothing replayed to discard, so a
        # price-only override (anchor unchanged) never marks it unknown.
        # An override may start and expire between calls. Compare the
        # effective boundary as well as the day, even when the day reverts.
        override_from = _anchor_since(plan, row["ts"], anchor)
        transitioned = key in meters and (meters[key].anchor != anchor
                                          or meters[key].anchor_since != override_from)
        if key not in meters or transitioned:
            meter = token_pass.TokenPass(key[1], start, anchor_day=anchor, upgraded=upgraded)
            meters[key] = meter
            meter.anchor_since = override_from
            if transitioned and override_from is not None:
                cycle_start = membership._epoch(
                    membership.cycle_bounds({"billing_cycle": {"anchor_day": anchor}},
                                            at=row["ts"])["start"])
                if cycle_start is not None and cycle_start < override_from:
                    # The new cycle began before the override took effect,
                    # so usage already replayed inside it under the old
                    # anchor cannot be reconstructed: the balance is
                    # unknown, never a fresh wallet. Real cycle boundaries
                    # still reset normally on later calls.
                    meter._roll(row["ts"])
                    if meter.month is not None:
                        meter.month["used"] = None
                    meter.short = None
        result = meters[key].consume(row["model"], row["ts"], row, None)
        return {**result, "account_id": key[0], "plan_id": key[1],
                "plan_effective_from": key[2]}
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
        and _subscribed(a, row["ts"]) for a in accounts))
    if not dedicated and not personal_only and funding != "credits" and row.get("debit_usd") is None:
        # Preserve all existing GOAT classifications absent credit evidence.
        return None
    if not plan or (not dedicated and funding not in ("credits", "personal")):
        return {"route": "payg"}
    if dedicated and funding == "included" and not (row.get("debit_usd") or 0) > 0:
        # Explicit included evidence on the dedicated route is not wholesale
        # spend: only a positive recorded debit contradicts it.
        return {"route": "included", "account_id": plan["id"], "plan_id": plan["plan_id"],
                "plan_effective_from": plan["plan_effective_from"]}
    return {"route": "moat", "account_id": plan["id"], "plan_id": plan["plan_id"],
            "plan_effective_from": plan["plan_effective_from"],
            **wholesale(row)}


def annotate(conn, calls, since, cutoff, *, session=False, accounts=None):
    """Replay the whole shared team after the last reset even for a short view.

    ``accounts`` carries a caller's membership snapshot so every leg of one
    report replays the same revision the fee leg read; without it the store
    is read here, independently.
    """
    families = {canonical_provider(p) for p in {r["provider"] for r in calls}}
    if not families.intersection(("vercel", "commandcode", "commandcode-anthropic", "commandcode-moat")):
        return
    if accounts is None:
        db = conn.execute("PRAGMA database_list").fetchone()[2]
        path = membership_store.store_path(Path(db).parent) if db else None
        try:
            saved = membership_store.load_with_seats(path) if path else {}
        except (membership_store.StoreUnreadable, OSError, ValueError):
            for row in calls:
                if canonical_provider(row["provider"]) in ("vercel", "commandcode-moat"):
                    row["_gateway"] = {"route": "unknown"}
            return
        accounts = replay_accounts(saved)
    meters = {}
    if "vercel" in families and any(a.get("family") == "vercel" for a in accounts):
        targets = {r["event_id"]: r for r in calls if canonical_provider(r["provider"]) == "vercel"}
        aliases = ["vercel", *(k for k, v in PROVIDER_ALIASES.items() if v == "vercel")]
        placeholders = ",".join("?" for _ in aliases)
        # The report is completion-scoped, but overlapping streams consume
        # windows in request order. Include other sessions in the same replay.
        start = min(request_time(r) for r in targets.values())
        if session:
            # Dependencies are selected by request time, not completion: an
            # overlapping request that started earlier and consumed the
            # window must replay before the target even if it completed
            # later, or the session prices the same call differently from
            # the analytics report.
            end = max(request_time(r) for r in targets.values())
            history = [dict(item) for item in conn.execute(
                "SELECT * FROM calls WHERE ts >= ? AND (CASE WHEN started_at > 0 "
                "AND started_at <= ts THEN started_at ELSE ts END) <= ?"
                f" AND lower(rtrim(trim(provider), '/')) IN ({placeholders}) ORDER BY ts, rowid",
                (max(cutoff, start - 32 * 86400), end, *aliases))]
        else:
            # Reported calls stay completion-scoped, but replay dependencies
            # are selected by request time: an overlapping request that
            # started earlier and consumed the window belongs in the replay
            # even when it completes after the report window, exactly as in
            # the session branch above.
            end = max(request_time(r) for r in targets.values())
            history = [dict(item) for item in conn.execute(
                "SELECT * FROM calls WHERE ts >= ? AND (ts < ? OR (CASE WHEN "
                "started_at > 0 AND started_at <= ts THEN started_at ELSE ts END) <= ?)"
                f" AND lower(rtrim(trim(provider), '/')) IN ({placeholders}) ORDER BY ts, rowid",
                (max(cutoff, start - 32 * 86400), since, end, *aliases))]
        if not session:
            # The request-time arm can already return target rows; replay
            # each call once.
            seen = {item["event_id"] for item in history}
            history.extend(row for eid, row in targets.items() if eid not in seen)
        latest = {}
        for item in sorted(history, key=request_time):
            result = resolve(item, accounts, meters)
            if result.get("account_id"):
                latest[(result["account_id"], result.get("plan_id"),
                        result.get("plan_effective_from"))] = result.get("windows", [])
            if item["event_id"] in targets:
                targets[item["event_id"]]["_gateway"] = result
        # Filters select expenditure and calls, never an earlier team balance.
        # Windows stay with the plan generation that produced them: a later
        # plan's limits never relabel an earlier plan's calls, and a later
        # generation of the same plan keeps its own snapshot.
        for row in targets.values():
            detail = row.get("_gateway") or {}
            if detail.get("account_id"):
                detail["windows"] = latest.get(
                    (detail["account_id"], detail.get("plan_id"),
                     detail.get("plan_effective_from")), detail.get("windows", []))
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
        generations = {}
        for call in calls:
            info = call["_gateway"]
            key = (info.get("plan_effective_from"), info["plan_id"])
            generations.setdefault(key, []).append(call)
        latest = max(calls, key=lambda r: r["_gateway"].get("plan_effective_from") or "")["_gateway"]
        amounts = [r["expenditure_usd"] for r in calls]
        values = [r["list_usd"] for r in calls]
        allowances = [r["_gateway"]["allowance_usd"] for r in calls
                      if r["_gateway"].get("allowance_usd") is not None]
        incomplete = any(r["_gateway"].get("allowance_unknown") for r in calls)
        debits = [r["_provider_cost_usd"] for r in calls if r["_provider_cost_usd"] is not None]
        known = [amount for amount in amounts if amount is not None]
        total = sum(known) if known else None
        # Compare only matched pairs. Missing spend is never free usage.
        pairs = [(v, a) for v, a in zip(values, amounts) if v is not None and a is not None]
        gross = sum(v - a for v, a in pairs) if pairs else None
        route_usage: dict[str, dict[str, Any]] = {}
        for r in calls:
            route_entry = route_usage.setdefault(str(r.get("provider") or ""), {
                "calls": 0, "tokens": 0, "priced_tokens": 0, "unpriced_tokens": 0,
                "priced_calls": 0, "unpriced_calls": 0, "list_usd": None})
            route_entry["calls"] += 1
            route_entry["tokens"] += r["_tokens"]
            if r["list_usd"] is not None:
                route_entry["priced_tokens"] += r["_tokens"]
                route_entry["priced_calls"] += 1
                route_entry["list_usd"] = (route_entry["list_usd"] or 0) + r["list_usd"]
            else:
                route_entry["unpriced_tokens"] += r["_tokens"]
                route_entry["unpriced_calls"] += 1
        out[account] = {
            "plan_id": latest["plan_id"],
            "route_usage": route_usage,
            "calls": len(calls), "tokens": sum(r["_tokens"] for r in calls),
            "priced_calls": sum(v is not None for v in values),
            "unpriced_calls": values.count(None),
            "priced_tokens": sum(r["_tokens"] for r in calls if r["list_usd"] is not None),
            "unpriced_tokens": sum(r["_tokens"] for r in calls if r["list_usd"] is None),
            "list_usd": sum(v for v in values if v is not None) if any(v is not None for v in values) else None,
            "spend_usd": total, "reported_usd": sum(debits) if debits else None,
            "estimated": any(r["_gateway_estimate"] for r in calls),
            "spend_partial": len(known) != len(calls),
            "comparison_value_usd": sum(v for v, _ in pairs) if pairs else None,
            "comparison_spend_usd": sum(a for _, a in pairs) if pairs else None,
            "gross_partial": len(pairs) != len(calls),
            "allowance_usd": sum(allowances) if allowances else None,
            "allowance_partial": incomplete,
            "gross_usd": gross,
            "rate_gaps": sorted({r["_gateway"]["rate_status"] for r in calls
                                 if r["_gateway"].get("rate_status") in ("missing", "stale")}),
            "windows": [w for w in latest.get("windows", []) if w["reset_at"] > now],
        }
        if len(generations) > 1:
            # Keep account totals for economics, but display each dated
            # selection with its own spend, allowance and window snapshot.
            out[account]["generations"] = [
                {"effective_from": start, **summary(batch, now)[account]}
                for (start, _), batch in sorted(generations.items())]
            out[account]["windows"] = []
            out[account]["plan_id"] = None
    return out

"""User-defined billing profiles and cost presentation.

A route's *accounting* is separate from its *price*. Hermes reports a billing
status per route (actual / estimated / included / unknown); this module layers a
user's own arrangement on top — subscription, credits, prepaid, free tier or a
custom contract — without touching the recorded call evidence.

Profiles live in ``billing-profiles.json`` under the plugin's data directory, so
they survive upgrades and never enter ``state.db``. No credentials are stored.

Shape::

    {
      "defaults": {"kind": "api"},
      "profiles": [
        {"id": "codex", "provider": "openai-codex", "kind": "subscription_included",
         "monthly_fee_usd": 20, "effective_from": "2026-10-01"},
        {"id": "cc", "provider": "commandcode", "kind": "subscription_credits",
         "monthly_fee_usd": 15, "included_credit_usd": 15,
         "count_credits_as_spend": false},
        {"id": "cc-sonnet", "provider": "commandcode", "model": "claude-sonnet-5",
         "kind": "custom", "rate_override": {"input": 0.9, "output": 4.5}}
      ]
    }
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from .aggregate import _reported
from .atomic_file import atomic_writer
from .expenditure import FAILED_OUTCOMES, call_expenditure, zero_usage_row
from .filelock import locked as _locked

PRESENTATIONS = ("both", "spend", "api", "accounting")
_CREDIT_KINDS = {"subscription_credits", "prepaid", "free"}


def _nonnegative_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def _normalise_legacy_allowances(profile: dict[str, Any]) -> None:
    allowances = profile.get("allowances")
    if not isinstance(allowances, dict):
        return
    for model, value in list(allowances.items()):
        if not isinstance(value, str):
            continue
        try:
            parsed = float(value)
        except (TypeError, ValueError, OverflowError):
            continue
        if _nonnegative_number(parsed):
            allowances[model] = parsed


def _allowance_errors(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, dict):
        return ["allowances must map model ids to finite non-negative numbers"]
    if any(not isinstance(model, str) or not model.strip() for model in value):
        return ["allowance model ids must be non-empty strings"]
    if any(not _nonnegative_number(amount) for amount in value.values()):
        return ["allowance values must be finite non-negative numbers"]
    return []


def _cycle_day(cycle: Any, *, legacy: bool = True) -> int | None:
    """Return the established calendar-month default or a valid explicit day."""
    if cycle is None or (isinstance(cycle, dict) and "day" not in cycle):
        return 1
    if not isinstance(cycle, dict):
        return None
    day = cycle["day"]
    if legacy:
        if isinstance(day, str):
            try:
                day = int(day)
            except ValueError:
                return None
        elif isinstance(day, float) and day.is_integer() and 1 <= day <= 31:
            day = int(day)
    return day if type(day) is int and 1 <= day <= 31 else None


def invalid_cycles(profiles: Mapping[str, Any]) -> list[dict[str, str]]:
    """Identify unusable cycles separately from unreadable store errors."""
    invalid = [{"scope": "profiles", "id": str(profile["id"])}
               for profile in profiles.get("profiles") or []
               if _cycle_day(profile.get("billing_cycle")) is None]
    if _cycle_day((profiles.get("defaults") or {}).get("billing_cycle")) is None:
        invalid.append({"scope": "defaults", "id": "defaults"})
    return invalid


def profiles_path(data_dir: Optional[Path | str] = None) -> Path:
    if data_dir:
        return Path(data_dir) / "billing-profiles.json"
    try:
        from plugins.plugin_storage import plugin_data_dir

        return plugin_data_dir("spendsense") / "billing-profiles.json"
    except Exception:
        pass
    try:
        from hermes_constants import get_hermes_home

        base = Path(get_hermes_home())
    except Exception:
        import os

        base = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
    return base / "plugin-data" / "spendsense" / "billing-profiles.json"


def load_profiles(path: Optional[Path | str] = None) -> dict[str, Any]:
    return _load_profiles(path, strict=False)


class ProfileStoreUnreadable(RuntimeError):
    pass
def _load_profiles(path: Optional[Path | str] = None, *, strict: bool) -> dict[str, Any]:
    target = Path(path) if path else profiles_path()
    empty = {"profiles": [], "defaults": {}, "loaded": False, "error": ""}
    if not target.exists():
        return empty
    try:
        raw = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        reason = f"billing profile store unreadable: {type(exc).__name__}"
        if strict:
            raise ProfileStoreUnreadable(reason) from exc
        return {**empty, "error": reason}

    # Older releases accepted string values inside the allowance mapping.
    # Normalise compatible values in memory before strict validation, without
    # rewriting the user's file during a read. New writes remain numeric-only.
    if isinstance(raw, dict):
        stored_profiles = raw.get("profiles")
        if isinstance(stored_profiles, list):
            for profile in stored_profiles:
                if isinstance(profile, dict):
                    _normalise_legacy_allowances(profile)
        defaults = raw.get("defaults")
        if isinstance(defaults, dict):
            _normalise_legacy_allowances(defaults)

    reason = ""
    if not isinstance(raw, dict):
        reason = "root must be an object"
    elif "profiles" not in raw or not isinstance(raw.get("profiles"), list):
        reason = "profiles must be a list"
    elif "defaults" in raw and not isinstance(raw["defaults"], dict):
        reason = "defaults must be an object"
    elif "version" in raw and (isinstance(raw["version"], bool) or raw["version"] != 1):
        reason = "version must be an integer"
    else:
        for profile in raw["profiles"]:
            if (not isinstance(profile, dict) or not str(profile.get("id") or "").strip()
                    or not str(profile.get("provider") or "").strip()
                    or str(profile.get("kind") or "") not in KINDS):
                reason = "profiles contains an incomplete record"
                break
            if any(key in profile and profile[key] is not None and not isinstance(profile[key], dict)
                   for key in ("allowances", "rate_override")):
                reason = "profiles contains malformed nested settings"
                break
            if _allowance_errors(profile.get("allowances")):
                reason = "profiles contains invalid allowance values"
                break
        if not reason:
            defaults = raw.get("defaults") or {}
            if isinstance(defaults, dict):
                if _allowance_errors(defaults.get("allowances")):
                    reason = "defaults contains invalid allowance values"
                elif (defaults.get("allowance_usd") is not None
                      and not _nonnegative_number(defaults.get("allowance_usd"))):
                    reason = "defaults contains an invalid allowance_usd value"
    if reason:
        message = f"billing profile store unreadable: {reason}"
        if strict:
            raise ProfileStoreUnreadable(message)
        return {**empty, "error": message}

    profiles = list(raw["profiles"])
    defaults = raw.get("defaults") or {}
    return {"profiles": profiles, "defaults": defaults, "version": raw.get("version", 1),
            "loaded": True, "error": ""}


def _epoch(value: Any) -> Optional[float]:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _active(profile: dict[str, Any], when: Optional[float]) -> bool:
    start, end = _epoch(profile.get("effective_from")), _epoch(profile.get("effective_to"))
    if when is None:
        return True
    if start is not None and when < start:
        return False
    if end is not None and when > end:
        return False
    return True


def _account_scope(profile: Mapping[str, Any]) -> Optional[str]:
    """The profile's account scope, or None when it is unscoped.

    A missing, empty or blank ``account`` is unscoped (provider-wide, as
    before). Any other value — including a non-string one — is a scope
    whose identity is its string form: malformed values fail closed by
    matching only a row that names exactly that string, never by reading
    as unscoped.
    """
    raw = profile.get("account")
    if raw is None:
        return None
    scoped = str(raw).strip()
    return scoped or None


def _account_matches(profile: Mapping[str, Any], account: Any) -> bool:
    """Whether a profile's account scope governs this row's account.

    An unscoped profile applies to every account exactly as before. A
    scoped profile applies only when the row names that same account:
    foreign or unidentified usage never takes another account's rates or
    kind (P2-E F15). Rows recorded before account capture carry no
    ``account`` and are therefore unidentified.
    """
    scoped = _account_scope(profile)
    if scoped is None:
        return True
    return str(account or "").strip() == scoped


def select(profiles: dict[str, Any], provider: str, model: str,
           when: Optional[float] = None, *,
           account: Optional[str] = None) -> tuple[Optional[dict[str, Any]], str]:
    """Precedence: route+model, then provider, then defaults, then Hermes status.

    A profile scoped to an account (``account`` set) is a candidate only
    for rows naming that account; an empty ``account`` argument means the
    row is unidentified and scoped profiles never apply to it. The legacy
    ``row_account`` mapping entry is honoured when no explicit account is
    passed, so existing callers keep their behaviour.

    Returns ``(profile, source)`` where source is one of route / provider /
    defaults / hermes / unknown.
    """
    route = str(provider or "")
    row_account = account
    if row_account is None:
        row_account = profiles.get("row_account")
    candidates = [p for p in profiles.get("profiles") or [] if str(p.get("provider")) == route]
    candidates = [p for p in candidates if _active(p, when)]
    candidates = [p for p in candidates if _account_matches(p, row_account)]
    def specificity(profile):
        exact_model = 1 if profile.get("model") and str(profile["model"]) == str(model) else 0
        account_match = 1 if _account_scope(profile) is not None else 0
        eff = _epoch(profile.get("effective_from")) or 0.0
        return (exact_model, account_match, eff, str(profile.get("id") or ""))

    # A model-specific arrangement always beats a provider-wide one; ties are
    # broken by the most recent effective date and then by id, so two plans on
    # the same provider can never resolve by dictionary order.
    ranked = sorted(candidates, key=specificity, reverse=True)
    for profile in ranked:
        if profile.get("model") and str(profile["model"]) == str(model):
            return profile, "route"
    # A provider-wide arrangement still applies to models it does not name.
    for profile in ranked:
        if not profile.get("model"):
            return profile, "provider"
    # A plan scoped to another model must never price this one; fall through to
    # any global defaults instead.

    defaults = profiles.get("defaults") or {}
    if defaults.get("kind") in KINDS and _account_matches(defaults, row_account):
        return {**defaults, "id": defaults.get("id") or "defaults"}, "defaults"
    return None, "unknown"


def custom_rates_for(profiles: dict[str, Any], provider: str, model: str,
                     when: Optional[float] = None, *,
                     account: Optional[str] = None) -> Optional[tuple[float, float, float, float]]:
    """Configured custom rates matching a route, or None (WP48).

    The coverage twin of the value-side override in classify(): same
    profile selection (including active dates and account scope), rates
    only. Cycle membership is deliberately ignored: coverage answers
    whether a rule exists for the route, not whether one historical row
    fell in-cycle.
    """
    profile, _source = select(profiles, provider or "", model or "", when,
                              account=account)
    if not profile or profile.get("kind") != "custom":
        return None
    return _override_rates(profile)


def _override_rates(profile: dict[str, Any]) -> Optional[tuple[float, float, float, float]]:
    """Configured custom rates as (input, output, cache_read, cache_write).

    Cache prices default to the input price when the profile does not set
    them. None unless input and output are both configured.
    """
    override = profile.get("rate_override") if isinstance(profile.get("rate_override"), dict) else None
    if not override:
        return None

    def num(key: str) -> Optional[float]:
        value = override.get(key)
        return float(value) if isinstance(value, (int, float)) else None

    inp, out = num("input"), num("output")
    if inp is None or out is None:
        return None
    cache_in = num("cache_read")
    cache_in = inp if cache_in is None else cache_in
    cache_write = num("cache_write")
    cache_write = inp if cache_write is None else cache_write
    return (inp, out, cache_in, cache_write)


def _rate_override(profile: dict[str, Any], row: dict[str, Any]) -> Optional[float]:
    rates = _override_rates(profile)
    if rates is None:
        return None
    inp, out, cache_in, cache_write = rates
    tokens = row.get("_tokens") or 0
    return (
        row.get("_input", 0) * inp
        + row.get("_output", 0) * out
        + row.get("_cache_read", 0) * cache_in
        + row.get("_cache_write", 0) * cache_write
    ) / 1_000_000 if tokens else None


def _override_cost_bounds(rates: tuple[float, float, float, float],
                          row: dict[str, Any]) -> tuple[set[str], set[str]]:
    """Bound direction for a custom-override row.

    Override rates are complete by construction, so only unproven counters
    can bound the value: an unproven counter at a positive override price
    can only add cost. Mirrors aggregate.py's lower-bound rules; overrides
    are scalar, so tiers and retention ranges never apply.
    """
    bounds: set[str] = set()
    causes: set[str] = set()
    _, _, cache_in, cache_write = rates
    if not _reported(row.get("_cache_write_reported"), row.get("_cache_write", 0)) \
            and cache_write > 0:
        bounds.add("lower")
        causes.add("write")
    if not _reported(row.get("_cache_read_reported"), row.get("_cache_read", 0)) \
            and cache_in > 0:
        bounds.add("lower")
        causes.add("read")
    return bounds, causes


def _cumulative_overage(usage_by_rule, profiles):
    total = 0.0
    rules = [("profiles", profile) for profile in profiles.get("profiles") or []]
    defaults = profiles.get("defaults")
    if isinstance(defaults, dict) and defaults.get("kind") in KINDS:
        rules.append(("defaults", {**defaults, "id": defaults.get("id") or "defaults"}))

    for scope, profile in rules:
        if not profile.get("overage_paid"):
            continue
        rule_id = str(profile.get("id") or ("defaults" if scope == "defaults" else ""))
        model_limits = profile.get("allowances") or {}
        shared_limit = profile.get("allowance_usd")
        has_shared_limit = shared_limit is not None
        shared = 0.0
        for (usage_scope, pid, model), used in usage_by_rule.items():
            if usage_scope != scope or pid != rule_id:
                continue
            if model in model_limits:
                total += max(0.0, used - float(model_limits[model]))
            elif has_shared_limit:
                shared += used
            elif profile.get("kind") == "prepaid":
                total += used
        if has_shared_limit:
            total += max(0.0, shared - float(shared_limit))
    return total


def _allowance_report(usage_by_model, allowance_meta, profiles):
    """Cumulative, per-model allowances over the billing cycle.

    A per-model limit is never treated as an unrestricted shared pool, and an
    overage is inferred from the profile, not confirmed by the provider.

    Pools stay scope-qualified like ``usage_by_rule``: a named profile id
    never merges with the global defaults pool, even when the stored id is
    literally "defaults". Output keeps bare-id keys; the explicitly named
    profile wins its id when both scopes carry allowances.
    """
    named = list(profiles.get("profiles") or [])
    defaults = profiles.get("defaults") or {}
    out = {}
    for scope in ("defaults", "profiles"):
        for (meta_scope, profile_id), allowances in allowance_meta.items():
            if meta_scope != scope:
                continue
            if scope == "defaults":
                profile = defaults if isinstance(defaults, dict) and defaults.get("kind") in KINDS else {}
            else:
                profile = next((p for p in named if str(p.get("id")) == profile_id), None) or {}
            bounds = cycle_bounds(profile, None)
            if bounds is None:
                continue
            rows = {}
            for (usage_scope, pid, model), used in usage_by_model.items():
                if usage_scope != scope or pid != profile_id:
                    continue
                allowance = float(allowances.get(model) or 0.0)
                overage = max(0.0, used - allowance) if profile.get("overage_paid") else 0.0
                rows[model] = {"allowance_usd": allowance, "used_usd": round(used, 6),
                               "overage_usd": round(overage, 6), "basis": "inferred",
                               "shared_pool": False}
            out[profile_id] = {"models": rows, "cycle": bounds, "basis": "inferred"}
    return out


def classify(rows: Iterable[dict[str, Any]], profiles: dict[str, Any],
             presentation: str = "both",
             route_arrangements: Optional[Mapping[str, str]] = None,
             route_kinds: Optional[Mapping[str, str]] = None) -> dict[str, Any]:
    """Split API-equivalent value from metered, incremental and fee figures.

    ``route_kinds`` names each route's billing kind from the membership
    arrangements, for installations that bill through memberships and keep no
    cost-rule profiles. Cost rules still win: a matching profile's kind is
    used first, then the route kind, and only a route with neither stays
    ``unknown``.
    """
    mode = presentation if presentation in PRESENTATIONS else "both"
    legacy_profiles = list((profiles or {}).get("profiles") or [])
    ignored_legacy = [p for p in legacy_profiles if p.get("kind") in {
        "subscription_included", "subscription_credits", "free"
    }]
    profiles = {
        **(profiles or {}),
        "profiles": [p for p in legacy_profiles if p not in ignored_legacy],
        "defaults": (profiles or {}).get("defaults") or {},
    }
    if profiles["defaults"].get("kind") in {"subscription_included", "subscription_credits", "free"}:
        profiles["defaults"] = {}
    by_kind: dict[str, dict[str, float]] = {}
    unclassified_tokens = 0
    unclassified_calls = 0
    unclassified_missing_rule_calls = 0
    unclassified_missing_evidence_calls = 0
    unclassified_rule_state_unknown_calls = 0
    applied: dict[str, int] = {}
    total_api = metered = incremental = credits = 0.0
    metered_rows = 0
    metered_partial = False
    missing_metered_price = False
    write_bases: set[str] = set()
    confirmed_total = 0.0
    confirmed_calls = 0
    included_known_calls = 0
    api_priced = 0
    api_priced_tokens = 0
    api_unpriced_tokens = 0
    api_unpriced_calls = 0
    api_sources: set[str] = set()
    api_bounds: set[str] = set()
    api_causes: set[str] = set()
    unknown_seen = False
    seen_calls: set[str] = set()
    _defaults = profiles.get("defaults") or {}
    profile_configured = bool(profiles.get("profiles")) or (
        isinstance(_defaults, dict) and _defaults.get("kind") in KINDS)
    # Kinds resolved from the memberships are arrangement evidence in their own
    # right: the credits and extra-cash legs are attributable without any cost
    # rule, and a route with a known kind is never "unknown arrangement".
    credits_partial = False
    gateway_estimate = False
    evidence_configured = profile_configured or bool(route_kinds)
    excluded_out_of_cycle = 0
    excluded_invalid_cycle = 0
    usage_by_model: dict[tuple[str, str, str], float] = {}
    usage_by_rule: dict[tuple[str, str, str], float] = {}
    allowance_meta: dict[tuple[str, str], dict] = {}

    for row in rows:
        cid = row.get("call_id") or row.get("id")
        if cid:
            if cid in seen_calls:
                continue
            seen_calls.add(cid)
        value = row.get("list_usd")
        provider_cost = row.get("_provider_cost_usd")
        when = _epoch(row.get("last_seen"))
        profile, source = select(profiles, row.get("provider", ""), row.get("model", ""), when,
                                 account=row.get("account"))
        gateway = row.get("_gateway") or {}
        if gateway:
            credits_partial |= bool(gateway.get("allowance_unknown"))
            gateway_estimate |= bool(row.get("_gateway_estimate"))
            evidence_configured = True
            if gateway["route"] != "payg":
                profile, source = None, "gateway"
        if profile and profile.get("billing_cycle") is not None:
            bounds = cycle_bounds(profile, None)  # the current cycle, not the row's own month
            if bounds is None:
                # Keep selection precedence: an invalid specific rule must not
                # reassign calls to a broader rule or a guessed cycle.
                excluded_invalid_cycle += 1
                unclassified_calls += 1
                unclassified_rule_state_unknown_calls += 1
                unclassified_tokens += row.get("_tokens") or 0
                unknown_seen = True
                continue
            if profile["billing_cycle"] and when is not None:
                start = _epoch(bounds["start"]); end = _epoch(bounds["end"])
                if start is not None and end is not None and not (start <= when < end):
                    excluded_out_of_cycle += 1
                    continue
        ineligible_call = (row.get("_failure") or row.get("_missing")
                           or row.get("outcome") in {"failed", "error", "call_failed",
                                                      "missing_usage", "usage_missing"})
        override = (_rate_override(profile, row)
                    if profile and profile.get("kind") == "custom" and not ineligible_call else None)
        # Membership-resolved route arrangements resolve before the evidence
        # guard: an included route's calls are measured zeros even with no
        # catalogue, native or override price — never unclassified. A
        # suffixed route slug (a wire family of one provider) may claim only
        # the models that belong to that family.
        provider_name = str(row.get("provider") or "").strip().lower()
        route_class = None
        if route_arrangements:
            route_class = route_arrangements.get(provider_name)
            if route_class is None and row.get("model"):
                from .membership_api import route_matches
                for slug, cls in route_arrangements.items():
                    if cls == "included" and route_matches(
                            slug, provider_name, row.get("model")):
                        route_class = cls
                        break
        route_included = route_class == "included"
        route_kind = None
        if route_kinds:
            route_kind = route_kinds.get(provider_name)
            if route_kind is None and row.get("model"):
                from .membership_api import route_matches
                for slug, declared in route_kinds.items():
                    if route_matches(slug, provider_name, row.get("model")):
                        route_kind = declared
                        break
        # A failed attempt that consumed no tokens owes nothing: there is no
        # usage to price, so it is a measured zero rather than an unvalued
        # call that would keep the whole figure qualified as a lower bound.
        # Missing usage is deliberately NOT this case: a successful request
        # whose counters never arrived may still have been billed, so it
        # stays unknown until a price or a provider charge exists. The
        # aggregate publishes the same zero for these rows, so both consumers
        # agree on which calls the figure covers.
        if gateway:
            route_included = gateway["route"] == "included"
            route_kind = "unknown" if gateway["route"] == "unknown" else "api"
        if provider_cost is not None and provider_cost > 0:
            route_included = False
        zero_usage = zero_usage_row(row)
        # A native effective rate is pricing evidence in its own right: a call
        # the catalogue cannot price at list is still metered at the
        # provider's applicable rates, never dropped as unpriced.
        if value is None and provider_cost is None and override is None \
                and row.get("native_effective_usd") is None and not route_included \
                and not zero_usage:
            unclassified_tokens += row.get("_tokens") or 0
            unclassified_calls += 1
            api_unpriced_tokens += row.get("_tokens") or 0
            api_unpriced_calls += 1
            if profile is not None:
                unclassified_missing_evidence_calls += 1
            elif profiles.get("error"):
                unclassified_rule_state_unknown_calls += 1
            else:
                unclassified_missing_rule_calls += 1
            continue
        # Provider-reported use value is evidence in its own right, even when the
        # published catalogue cannot price the row.
        metered_evidence = float(provider_cost) if isinstance(provider_cost, (int, float)) else None
        api = float(override) if override is not None else (float(value) if value is not None else None)
        api_arith = 0.0 if api is None else float(api)
        if api is not None:
            bounds = ()
            api_priced += 1
            api_priced_tokens += row.get("_tokens") or 0
            api_sources.add("custom" if override is not None else "published")
            # The basis describes exactly the rows summed above: cycle-excluded
            # rows never reach this point, and override rows are bounded by
            # their own configured rates rather than the catalogue bounds the
            # analytics totals carry.
            if override is not None:
                rates = _override_rates(profile or {})
                if rates is not None:
                    bounds, causes = _override_cost_bounds(rates, row)
                    api_bounds |= bounds
                    api_causes |= causes
            else:
                api_bounds.update(row.get("_cost_bounds") or ())
                api_causes.update(row.get("_cost_causes") or ())
        else:
            api_unpriced_tokens += row.get("_tokens") or 0
            api_unpriced_calls += 1
        kind = (profile or {}).get("kind") or route_kind or "unknown"
        if kind not in KINDS:
            kind = "unknown"
        # Credits/included plans consume allowance; they are not extra cash.
        allowance = 0.0
        if profile:
            allowances = profile.get("allowances") if isinstance(profile.get("allowances"), dict) else {}
            if row.get("model") in allowances and isinstance(allowances[row["model"]], (int, float)):
                allowance = float(allowances[row["model"]])
            elif isinstance(profile.get("allowance_usd"), (int, float)):
                allowance = float(profile["allowance_usd"])
        # ONE shared expenditure result: the row carries the figure the
        # aggregate already computed (reported debit > applicable effective
        # rates > applicable catalogue rate, with the included class and the
        # missing-price qualification applied once, in aggregate). Classification
        # layers on top: a membership-resolved included route or a
        # subscription-included profile measures zero (allowance value stays
        # in the credits figure), and an explicit custom override — the
        # user's own rate — wins over the estimate. Hybrid profiles keep
        # allowance and paid overage in their own figures, and an
        # unconfigured account is never assumed metered for cash impact.
        row_exp = row.get("expenditure_usd")
        row_exp_basis = row.get("expenditure_basis")
        if route_included:
            exp_usd, exp_basis = 0.0, "included"
        elif row_exp is not None or row_exp_basis is not None:
            exp_usd = float(row_exp) if row_exp is not None else None
            exp_basis = row_exp_basis or ("included" if exp_usd == 0.0 else "unknown")
        else:
            exp_usd, exp_basis = call_expenditure(
                billing_class=("included" if kind == "subscription_included" else "unknown"),
                reported_usd=metered_evidence,
                native_effective_usd=(row.get("native_effective_usd")
                                      if not ineligible_call else None),
                # The theoretical list value is not an eligible catalogue leg
                # when the call's cache counters had to be guessed: the same
                # refusal the aggregate applies to the catalogue leg.
                catalogue_usd=None if (row.get("cache_read_defaulted")
                                       or row.get("cache_write_defaulted"))
                else (api if api is not None else None),
                failed=(bool(row.get("_failure"))
                        or str(row.get("outcome") or "") in FAILED_OUTCOMES),
                tokens=(row.get("_usage_tokens") if row.get("_usage_tokens") is not None
                        else row.get("_tokens") or 0),
                usage_reported=(row.get("_usage_reported")
                                if row.get("_usage_reported") is not None
                                else row.get("usage_reported")))
        # A per-call debit outranks a general subscription classification.
        # Keep the route kind for grouping without treating the charge as credit.
        if (route_included or kind == "subscription_included" or exp_basis == "included") \
                and not (metered_evidence is not None and metered_evidence > 0):
            # Included usage: no additional expenditure; the allowance value
            # consumed stays visible as the credits figure only. Charge
            # evidence is accumulated independently of that accounting: a
            # recorded zero debit is confirmed evidence, not missing
            # evidence, and an included classification without a debit is
            # a known zero either way.
            if metered_evidence is not None:
                confirmed_total += metered_evidence
                confirmed_calls += 1
            elif not gateway.get("assumed"):
                # Only evidence-backed included classifications are known
                # zeros; wallet-inferred coverage stays an estimate.
                included_known_calls += 1
            metered_row, incremental_row, credit_row = 0.0, 0.0, api_arith
            if gateway:
                credit_row = gateway.get("allowance_usd")
        elif metered_evidence is not None:
            # A provider-reported debit outranks any estimate.
            confirmed_total += metered_evidence
            confirmed_calls += 1
            metered_row = metered_evidence
            credit_row = metered_evidence if kind in _CREDIT_KINDS else 0.0
            if kind == "unknown":
                unknown_seen = True
                incremental_row = 0.0
            else:
                billable = max(0.0, metered_evidence - allowance)
                incremental_row = billable if (kind == "api" or (profile or {}).get("overage_paid")) else 0.0
        elif kind == "custom" and override is not None:
            # An explicit user rate wins for the route.
            metered_row, incremental_row, credit_row = api_arith, api_arith, 0.0
            metered_partial |= bool(bounds)
        else:
            # The shared figure: a genuinely free promotional tier prices at
            # its own explicit zero rates — a measured zero, not a fabricated
            # one — and an unconfigured account's expenditure stays an
            # estimate with its incremental cash unknown. Credits
            # consumption is an allowance-view figure for credit kinds only.
            # A failed call that consumed nothing is a measured zero: there is
            # no usage whose price could be missing.
            metered_row = 0.0 if zero_usage else exp_usd
            if not zero_usage and exp_usd is not None:
                missing_metered_price |= bool(row.get("expenditure_reason"))
                metered_partial |= bool(row.get("expenditure_reason") or exp_basis == "range"
                                        or row.get("_cost_bounds"))
                if row.get("spend_write_basis"):
                    write_bases.add(row["spend_write_basis"])
            credit_row = exp_usd if kind in _CREDIT_KINDS else 0.0
            if kind == "unknown":
                unknown_seen = True
                incremental_row = 0.0
            elif (profile or {}).get("count_credits_as_spend") and kind in _CREDIT_KINDS:
                incremental_row = 0.0  # explicit user view; reported separately
            else:
                incremental_row = max(0.0, (metered_row or 0.0) - allowance) \
                    if kind == "api" or (profile or {}).get("overage_paid") else 0.0

        if gateway and metered_row is None:
            unknown_seen = True
        model_allowances = (profile or {}).get("allowances")
        model_allowances = model_allowances if isinstance(model_allowances, dict) else {}
        cumulative_scope = bool(profile and profile.get("overage_paid") and (
            profile.get("kind") == "prepaid" or row.get("model") in model_allowances
            or profile.get("allowance_usd") is not None))
        if cumulative_scope:
            incremental_row = 0.0  # cumulative over the cycle, applied after the loop
        model_scope = "defaults" if source == "defaults" else ("profiles" if profile else source)
        model_id = str(profile.get("id") if profile else "none")
        key = (model_scope, model_id, str(row.get("model")))
        usage_by_model[key] = usage_by_model.get(key, 0.0) + (metered_row or 0.0)
        if profile:
            rule_scope = "defaults" if source == "defaults" else "profiles"
            rule_id = str(profile.get("id") or ("defaults" if rule_scope == "defaults" else ""))
            rule_key = (rule_scope, rule_id, str(row.get("model")))
            usage_by_rule[rule_key] = usage_by_rule.get(rule_key, 0.0) + (metered_row or 0.0)
        if profile and isinstance(profile.get("allowances"), dict):
            allowance_meta[(rule_scope, rule_id)] = profile["allowances"]
        total_api += api_arith
        if metered_row is not None:
            metered += metered_row
            metered_rows += 1
        incremental += incremental_row or 0.0
        if credit_row is not None:
            credits += credit_row
        bucket = by_kind.setdefault(kind, {"api_equivalent_usd": 0.0, "metered_usd": 0.0,
                                           "incremental_usd": 0.0, "credits_usd": 0.0,
                                           "tokens": 0, "calls": 0})
        bucket["api_equivalent_usd"] += api_arith
        bucket["metered_usd"] += metered_row or 0.0
        bucket["incremental_usd"] += incremental_row or 0.0
        bucket["credits_usd"] += credit_row or 0.0
        if gateway.get("allowance_unknown"):
            bucket["credits_partial"] = True
        bucket["tokens"] += row.get("_tokens") or 0
        bucket["calls"] += 1
        label = f"{source}:{(profile or {}).get('id', 'hermes')}"
        applied[label] = applied.get(label, 0) + 1


    final_incremental = round(incremental + _cumulative_overage(usage_by_rule, profiles), 6)
    final_api = round(total_api, 6) if api_priced else None
    # Basis of the billing api_equivalent subtotal itself, aggregated over
    # exactly the rows summed above. Mirrors the analytics aggregation
    # (analytics.py): unpriced tokens force incomplete, then per-row bounds.
    if excluded_invalid_cycle:
        api_basis, api_reason = "incomplete", "invalid_billing_cycle"
    elif api_unpriced_tokens:
        api_basis, api_reason = "incomplete", "unpriced_tokens"
    elif "incomplete" in api_bounds:
        api_basis = "incomplete"
        api_reason = ("context_tier_unknown" if "tier" in api_causes
                      else "write_rate_missing" if "write" in api_causes
                      else "read_rate_missing")
    elif "lower" in api_bounds:
        api_basis = "lower_bound"
        api_reason = ("read_and_write_not_reported"
                      if {"read", "write"} <= api_causes
                      else "read_not_reported" if "read" in api_causes
                      else "write_not_reported")
    elif "range" in api_bounds:
        api_basis, api_reason = "range", "retention_unknown"
    else:
        api_basis, api_reason = "exact", None
    api_source = ("published catalogue / official overlay and configured custom rate overrides"
                  if api_sources == {"published", "custom"}
                  else "configured custom rate overrides" if api_sources == {"custom"}
                  else "published catalogue / official overlay" if api_sources == {"published"}
                  else "no published or configured rate for these calls")

    for bucket in by_kind.values():
        for key in ("api_equivalent_usd", "metered_usd", "incremental_usd", "credits_usd"):
            bucket[key] = round(bucket[key], 6)
        if bucket.get("credits_partial") and not bucket["credits_usd"]:
            bucket["credits_usd"] = None

    return {
        "presentation": mode,
        "profiles_loaded": bool(profiles.get("loaded")),
        "profiles_error": profiles.get("error") or "",
        "api_equivalent_usd": final_api,
        "metered_usd": round(metered, 6),
        # How many rows actually carry a metered value: a zero total with zero
        # coverage is "no estimate", not a measured $0.00.
        "metered_calls": metered_rows,
        "metered_partial": metered_partial,
        "gateway_estimate": gateway_estimate,
        "metered_price_missing": missing_metered_price,
        "native_write_total_assumed": "assumed" in write_bases,
        "native_write_total_tested": "tested" in write_bases,
        "incremental_usd": final_incremental,
        "credits_consumed_usd": round(credits, 6) if credits or not credits_partial else None,
        "credits_partial": credits_partial,
        # Reserved legacy fields in raw analytics. Memberships is the only fee
        # source; /billing/summary supplies its independent fee evidence.
        "subscription_fees_usd": 0.0,
        "fees_by_profile": {},
        "legacy_membership_arrangements_ignored": len(ignored_legacy),
        "by_kind": by_kind,
        "applied": applied,
        "unclassified_tokens": unclassified_tokens,
        "unclassified_calls": unclassified_calls,
        "unclassified_missing_rule_calls": unclassified_missing_rule_calls,
        "unclassified_missing_evidence_calls": unclassified_missing_evidence_calls,
        "unclassified_rule_state_unknown_calls": unclassified_rule_state_unknown_calls,
        "excluded_out_of_cycle": excluded_out_of_cycle,
        "excluded_invalid_cycle": excluded_invalid_cycle,
        "invalid_billing_cycles": invalid_cycles(profiles),
        "cycle_basis": "per-profile billing cycle, not the reporting window",
        "allowances": _allowance_report(usage_by_model, allowance_meta, profiles),
        "evidence": {
            "provider_reported": {"usd": round(confirmed_total, 6) if confirmed_calls else None,
                                  "basis": "confirmed" if confirmed_calls else "none",
                                  "calls": confirmed_calls,
                                  "included_calls": included_known_calls,
                                  "source": "provider request history" if confirmed_calls
                                            else "no provider-reported charge recorded for these calls"},
            "api_equivalent": {"usd": final_api,
                               "basis": "estimated" if final_api is not None else "unpriced",
                               "source": api_source,
                               "billing_basis": api_basis,
                               "billing_bound_reason": api_reason,
                               "pricing_coverage": {
                                   "priced_tokens": api_priced_tokens,
                                   "unpriced_tokens": api_unpriced_tokens,
                                   "priced_calls": api_priced,
                                   "unpriced_calls": api_unpriced_calls,
                                   "scope": "same rows used for api_equivalent_usd",
                               }},
            "credits_consumed": {"usd": round(credits, 6) if evidence_configured and credits else None,
                                 "partial": credits_partial,
                                 "basis": "inferred" if credits else "unknown" if credits_partial else "none",
                                 "source": "membership arrangement assumption, not provider-confirmed deduction"},
            "incremental_cash": {"usd": final_incremental if evidence_configured else None,
                                 # Unknown-kind rows contribute a forced zero, so any
                                 # subtotal alongside them is only a lower bound.
                                 "basis": ("unknown" if unknown_seen else
                                           ("inferred" if final_incremental else "none")),
                                 "source": "membership arrangement assumption, not provider-confirmed"},
            "subscription_fee": {"usd": None, "basis": "none",
                                 "source": "use /billing/summary for membership fees"},
        },
        "provider_reported_usd": round(confirmed_total, 6),
        "notes": [
            "API-equivalent is a theoretical public price, not an invoice.",
            "Metered value is allowance consumed; incremental is extra cash beyond it.",
            "Subscription fees come from Memberships; legacy billing-profile copies are excluded.",
            "Credits marked count_credits_as_spend are a user view, not a provider charge.",
        ],
    }


def cycle_bounds(profile: dict | None, at: float | None) -> dict | None:
    """Monthly cycle anchored on the profile's billing day (UTC).

    The anchor is clamped to the month length, so a day-31 cycle still works in
    February. The previous boundary is that anchor in the previous calendar
    month — never "the first of this month", which skipped a whole cycle.
    """
    import calendar, datetime as _dt
    profile = profile or {}
    day = _cycle_day(profile.get("billing_cycle"))
    if day is None:
        return None
    moment = _dt.datetime.fromtimestamp(at, _dt.timezone.utc) if at is not None else _dt.datetime.now(_dt.timezone.utc)

    def anchor(year: int, month: int) -> _dt.datetime:
        last = calendar.monthrange(year, month)[1]
        return _dt.datetime(year, month, min(day, last), tzinfo=_dt.timezone.utc)

    start = anchor(moment.year, moment.month)
    if moment < start:
        start = anchor(moment.year - 1, 12) if moment.month == 1 else anchor(moment.year, moment.month - 1)
    nxt = anchor(start.year + 1, 1) if start.month == 12 else anchor(start.year, start.month + 1)
    return {"start": start.isoformat(), "end": nxt.isoformat(), "basis": "profile"}


PROFILE_FIELDS = {"id", "provider", "model", "kind", "monthly_fee_usd", "allowances",
                  "allowance_usd", "overage_paid", "count_credits_as_spend", "currency",
                  "effective_from", "effective_to", "billing_cycle", "rate_override", "label", "account"}
KINDS = ("subscription_included", "subscription_credits", "prepaid", "api", "custom", "free", "unknown")


def validation_errors(profile: dict) -> list[str]:
    errors = []
    if not isinstance(profile, dict):
        return ["profile must be an object"]
    unknown = set(profile) - PROFILE_FIELDS
    if unknown:
        errors.append(f"unknown fields: {', '.join(sorted(unknown))}")
    if not str(profile.get("id") or "").strip():
        errors.append("id is required")
    if not str(profile.get("provider") or "").strip():
        errors.append("provider is required")
    cycle = profile.get("billing_cycle")
    if cycle is not None and not isinstance(cycle, dict):
        errors.append("billing_cycle must be an object")
    elif _cycle_day(cycle, legacy=False) is None:
        errors.append("billing_cycle.day must be an integer from 1 to 31")
    if profile.get("rate_override") is not None and not isinstance(profile["rate_override"], dict):
        errors.append("rate_override must be an object")
    if str(profile.get("kind") or "") not in KINDS:
        errors.append(f"kind must be one of: {', '.join(KINDS)}")
    if str(profile.get("kind") or "") in {"subscription_included", "subscription_credits", "free"}:
        errors.append("subscription and free-tier plans are managed in Memberships")
    for key in ("monthly_fee_usd", "allowance_usd"):
        if profile.get(key) is not None and not _nonnegative_number(profile[key]):
            errors.append(f"{key} must be a finite non-negative number")
    errors.extend(_allowance_errors(profile.get("allowances")))
    for key in ("effective_from", "effective_to"):
        value = profile.get(key)
        if value is not None and not isinstance(value, str):
            errors.append(f"{key} must be an ISO date string")
    if profile.get("kind") == "unknown" and profile.get("monthly_fee_usd"):
        errors.append("an unknown arrangement cannot assert a fee")
    account_scope = profile.get("account")
    if account_scope is not None:
        if not isinstance(account_scope, str):
            errors.append("account must be a string")
        elif len(account_scope) > 200:
            errors.append("account must be 200 characters or fewer")
    return errors


class ProfileConflict(ValueError):
    """A stale revision; the caller must reload before retrying."""


def profile_revision(profile: dict) -> str:
    import hashlib, json
    body = {k: v for k, v in profile.items() if k != 'rev'}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:12]


def save_profile(profile: dict, path: Path | None = None, if_rev: str | None = None) -> dict:
    """Validate and persist one profile atomically. Never touches recorded usage.

    The whole read-modify-write runs under an exclusive lock, so two profiles
    saved concurrently cannot lose each other's update.
    """
    document = {key: value for key, value in profile.items() if key != "rev"}
    errors = validation_errors(document)
    if errors:
        raise ValueError("; ".join(errors))
    target = Path(path) if path else profiles_path()
    with _locked(target):
        return _save_locked(document, target, if_rev)


def _save_locked(profile: dict, target: Path, if_rev: str | None) -> dict:
    data = _load_profiles(target, strict=True)
    profiles = data.get("profiles", [])
    existing = next((p for p in profiles if str(p.get("id")) == str(profile["id"])), None)
    if existing is not None:
        if if_rev is None:
            raise ProfileConflict("conflict: editing an existing profile requires if_rev")
        if if_rev != (existing.get("rev") or profile_revision(existing)):
            raise ProfileConflict("conflict: this profile changed since you loaded it; reload before saving")
        profiles = [p for p in profiles if str(p.get("id")) != str(profile["id"])]
    profile = {**profile, "rev": profile_revision(profile)}
    profiles.append(profile)
    payload = {"version": data.get("version", 1), "profiles": profiles, "defaults": data.get("defaults") or {}}
    with atomic_writer(target) as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
    return {"profiles": profiles, "path": str(target)}


def delete_profile(profile_id: str, path: Path | None = None) -> dict:
    target = Path(path) if path else profiles_path()
    with _locked(target):
        return _delete_locked(profile_id, target)


def _delete_locked(profile_id: str, target: Path) -> dict:
    data = _load_profiles(target, strict=True)
    profiles = [p for p in data.get("profiles", []) if str(p.get("id")) != str(profile_id)]
    payload = {"version": data.get("version", 1), "profiles": profiles, "defaults": data.get("defaults") or {}}
    with atomic_writer(target) as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
    return {"profiles": profiles, "removed": len(data.get("profiles", [])) != len(profiles)}

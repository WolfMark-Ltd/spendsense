"""Subscription economics: recurring fees vs API-equivalent usage value.

Compares what subscriptions cost (normalised to monthly equivalents) against
the API-equivalent value of recorded usage attributed to those subscriptions'
accounts. The headline figure is an *estimated value comparison*, never a cash
saving: API-equivalent value is a theoretical public price, not an invoice.

Model rules (each has a regression test):

1. Monthly-equivalent normalisation: a monthly fee counts in full, a quarterly
   fee contributes one third, an annual fee one twelfth, and a weekly fee is
   annualised at 52 weeks per year (``52 / 12`` per month, documented in
   :data:`WEEKS_PER_YEAR`).
2. Currencies are never combined without an explicit, dated, user-supplied FX
   rate. Converted totals always cite the rate, its date and its source.
3. Usage is attributed to accounts only through route evidence. A route served
   by exactly one account's ``route_slugs`` attributes to it; a route claimed
   by two accounts is ambiguous and reported separately; a route nobody claims
   is unattributed. Ambiguous and unattributed usage is never double-counted
   and never silently assigned.
4. API Only, prepaid and unconfirmed accounts are not subscriptions. Their
   usage is shown for context but never enters the headline comparison, so an
   API-only route cannot manufacture a subscription saving.
5. Unknown prices and missing usage are not zero. Unpriced tokens mark the
   affected comparison partial, with the priced coverage stated.
6. Fees resolve at a point in time (overrides carry effective dates), so the
   monthly trend prices each month with the fee that was in force then.
7. Renewal dates come from the billing-cycle anchor and the fee period. An
   annual or quarterly renewal also needs an anniversary month, taken from the
   owner's price start date when one is recorded; otherwise the amount is shown
   with the date honestly unknown.
8. The headline comparison covers one time window: subscription spending is
   allocated pro-rata to the reporting window (see :data:`MEAN_MONTH_DAYS`)
   and compared against usage recorded in that same window. Monthly
   equivalents stay visible alongside as the recurring-spending figure.
"""

from __future__ import annotations

import calendar
import hashlib
import json
import math
import time
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

from . import membership as mem
from . import membership_api as membership_api
from . import membership_store as mstore
from . import store as ustore
from .aggregate import _event_result
from .analytics import build_analytics_report
from .atomic_file import atomic_writer
from .filelock import locked as _locked
from .pricing import Catalogue, RateMemo, load_catalogue

#: Weekly fees are annualised at 52 weeks per year, so one week of fee is
#: ``52 / 12`` of a monthly equivalent. A year is not exactly 52 weeks, but
#: weekly subscription prices are marketed per week and this keeps the
#: conversion stable and explainable; the factor is surfaced in the report.
WEEKS_PER_YEAR = 52
WEEKLY_MONTHLY_FACTOR = WEEKS_PER_YEAR / 12

#: Monthly-equivalent divisor per fee period. Weekly uses the annualised
#: factor above instead of a divisor.
PERIOD_DIVISORS = {"month": 1.0, "quarter": 3.0, "year": 12.0}

#: Mean Gregorian month in days. Windowed subscription expenditure is a
#: monthly equivalent multiplied by (window days / MEAN_MONTH_DAYS), so the
#: comparison always covers the same time window as the recorded usage.
MEAN_MONTH_DAYS = 365.2425 / 12


def allocate_to_window(monthly: Any, window_days: Any) -> Optional[float]:
    """Allocate a monthly-equivalent fee pro-rata to the reporting window.

    Returns ``None`` for unknown inputs or a non-positive window — an
    unallocatable fee is not a zero fee.
    """
    if isinstance(monthly, bool) or not isinstance(monthly, (int, float)):
        return None
    if isinstance(window_days, bool) or not isinstance(window_days, (int, float)):
        return None
    if not math.isfinite(monthly) or not math.isfinite(window_days):
        return None
    if window_days <= 0:
        return None
    return float(monthly) * float(window_days) / MEAN_MONTH_DAYS


def _split_window_expenditure(account: Mapping[str, Any], plans: Mapping[str, Any],
                              fx_by_currency: Mapping[str, Mapping[str, Any]],
                              window_since: float, window_until: float,
                              window_days: float, route_store=None, *, interval=None) -> tuple | None:
    """Allocate spending across a window that spans a fee revision.

    Splits the window at override/custom-plan effective dates and allocates
    each part at the fee in force then, instead of applying today's fee
    throughout. Returns ``None`` when no revision boundary falls inside the
    window (the caller keeps its single-fee computation untouched);
    otherwise ``(native_amount, usd_amount, notes, gap)`` where ``gap`` is
    true when allocation is impossible — an unpriced part or a mid-window
    currency change — as distinct from an unknown window length.
    """
    if not window_days:
        return None
    revisions = [o for o in (account.get("fee_overrides") or []) if isinstance(o, dict)]
    custom = account.get("custom_plan")
    seats = [r for r in (account.get("seat_revisions") or []) if isinstance(r, dict)]
    candidates = revisions + seats + ([custom] if isinstance(custom, dict) else [])
    dated = account.get("plan_effective_from")
    if dated:
        for slug in account.get("route_slugs", []):
            entry = ((route_store or {}).get("routes") or {}).get(slug, {})
            candidates.extend(entry.get("history", []))
        candidates.extend(account.get("plan_revisions", []))
        candidates.append({"effective_from": dated})
    splits = set()
    for rev in candidates:
        for key in ("effective_from", "effective_to"):
            ts = mem._epoch(rev.get(key))
            if ts is not None and window_since < ts < window_until:
                splits.add(ts)
    if not splits and not dated:
        return None
    points = [window_since] + sorted(splits) + [window_until]
    total = window_until - window_since
    native_total = 0.0
    usd_total: float | None = 0.0
    native_currency = None
    first_key = None
    changed = False
    used_rates: dict[str, Mapping[str, Any]] = {}
    for start, end in zip(points, points[1:]):
        midpoint = (start + end) / 2
        # Outside an explicitly dated membership there was no subscription
        # to allocate. An active but unpriced plan still propagates a gap.
        if dated and not mem.plan_at(account, midpoint).get("plan_id"):
            continue
        if dated and route_store and mstore.metered_arrangement(
                account, route_store, midpoint) != "subscription":
            continue
        fee = mem.resolve_fee(account, plans, midpoint)
        effective = fee.get("effective") or {}
        published = fee.get("published") or {}
        fee_currency = effective.get("currency") or published.get("currency")
        fee_period = effective.get("period")
        monthly = monthly_equivalent(effective.get("amount"), fee_period)
        currency = str(fee_currency or "").upper() or None
        if interval is not None:
            interval.update(currency=currency, plan_id=mem.plan_at(account, midpoint).get("plan_id"))
        if monthly is None or currency is None:
            return None, None, ["The fee changed within the window and one part has "
                                "no known fee, so spending cannot be allocated."], True
        if native_currency is None:
            native_currency = currency
            first_key = (monthly, currency, effective.get("period"))
        elif currency != native_currency:
            return None, None, ["The fee currency changed within the window, so "
                                "spending cannot be allocated to it."], True
        if (monthly, currency, effective.get("period")) != first_key:
            changed = True
        share = window_days * (end - start) / total
        part = allocate_to_window(monthly, share)
        if part is None:
            return None, None, ["The fee changed within the window and one part has "
                                "no known fee, so spending cannot be allocated."], True
        native_total += part
        if currency == "USD":
            seg_usd: float | None = monthly
        else:
            rate = fx_by_currency.get(currency)
            if rate is None:
                seg_usd = None
            else:
                used_rates[currency] = rate
                seg_usd = round(monthly * rate["usd_per_unit"], 6)
        if seg_usd is None or usd_total is None:
            usd_total = None
        else:
            usd_part = allocate_to_window(seg_usd, share)
            usd_total = usd_total + usd_part if usd_part is not None else None
    notes = []
    if changed:
        days = ", ".join(datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")
                         for ts in sorted(splits))
        notes.append(f"Fee changed within the window (revisions effective {days}); "
                     "each part is allocated at the fee in force then.")
    for rate in used_rates.values():
        notes.append(f"Fee converted to USD using {fx_citation(rate)}.")
    return (round(native_total, 6),
            round(usd_total, 6) if usd_total is not None else None, notes, False)

#: Arrangements that count as subscriptions in the headline comparison. A
#: free-tier plan is a subscription with a real $0 fee; api_only, prepaid and
#: unconfirmed accounts are shown separately and never enter the difference.
SUBSCRIPTION_ARRANGEMENTS = ("subscription",)

FX_FILENAME = "fx-rates.json"


# ---------------------------------------------------------------------------
# Monthly-equivalent normalisation
# ---------------------------------------------------------------------------

def monthly_equivalent(amount: Any, period: Any) -> Optional[float]:
    """Normalise one recurring fee to its monthly equivalent.

    Returns ``None`` for a missing amount or an unknown period — never zero,
    because an unknown fee is not a free one.
    """
    if isinstance(amount, bool) or not isinstance(amount, (int, float)):
        return None
    if not math.isfinite(amount):
        return None
    key = str(period or "").strip().lower()
    if key == "week":
        return float(amount) * WEEKLY_MONTHLY_FACTOR
    divisor = PERIOD_DIVISORS.get(key)
    if divisor is None:
        return None
    return float(amount) / divisor


def monthly_factor_note() -> str:
    return (f"Monthly fees count in full; quarterly fees contribute one third; "
            f"annual fees one twelfth; weekly fees are annualised at "
            f"{WEEKS_PER_YEAR} weeks per year (x{WEEKLY_MONTHLY_FACTOR:.4f}).")


# ---------------------------------------------------------------------------
# Renewal dates: allocated cost vs actual cash
# ---------------------------------------------------------------------------

def _anchor_in(year: int, month: int, day: int) -> datetime:
    last = calendar.monthrange(year, month)[1]
    return datetime(year, month, min(max(1, day), last), tzinfo=timezone.utc)


def _step_month(year: int, month: int, step: int) -> tuple[int, int]:
    total = (year * 12 + (month - 1)) + step
    return total // 12, total % 12 + 1


def next_renewal(*, period: str, anchor_day: int = 1,
                 anniversary: Any = None, at: Any = None) -> dict[str, Any]:
    """The next actual cash payment date for a recurring fee.

    ``anniversary`` is the month a quarterly/annual cycle counts from (the
    owner's price start date). A monthly fee needs only the anchor day; longer
    periods without a known anniversary return the amount with ``date: None``
    rather than guessing a month.
    """
    moment = float(mem._now(at))
    now_dt = datetime.fromtimestamp(moment, timezone.utc)
    key = str(period or "").strip().lower()
    day = max(1, min(int(anchor_day or 1), 31))

    if key == "month":
        candidate = _anchor_in(now_dt.year, now_dt.month, day)
        if candidate.timestamp() <= moment:
            year, month = _step_month(now_dt.year, now_dt.month, 1)
            candidate = _anchor_in(year, month, day)
        return {"date": candidate.isoformat().replace("+00:00", "Z"),
                "date_known": True, "basis": "anchor_day",
                "note": f"Monthly renewal on day {candidate.day}."}

    if key == "week":
        start = mem._epoch(anniversary)
        if start is None:
            return {"date": None, "date_known": False, "basis": "unknown",
                    "note": "Weekly renewal: the weekday is not recorded, so the next date is unknown."}
        weekday = datetime.fromtimestamp(start, timezone.utc).weekday()
        days_ahead = (weekday - now_dt.weekday()) % 7
        candidate = (now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
                     + timedelta(days=days_ahead if days_ahead else 7))
        return {"date": candidate.isoformat().replace("+00:00", "Z"),
                "date_known": True, "basis": "anniversary_weekday",
                "note": "Weekly renewal weekday inferred from the recorded price start date."}

    if key in ("quarter", "year"):
        start = mem._epoch(anniversary)
        if start is None:
            label = "Quarterly" if key == "quarter" else "Annual"
            return {"date": None, "date_known": False, "basis": "unknown",
                    "note": f"{label} renewal: no price start date is recorded, "
                            "so the renewal month is unknown."}
        step = 3 if key == "quarter" else 12
        origin = datetime.fromtimestamp(start, timezone.utc)
        year, month = origin.year, origin.month
        # Advance whole periods until the anchor is in the future.
        for _ in range(400):
            candidate = _anchor_in(year, month, day)
            if candidate.timestamp() > moment:
                return {"date": candidate.isoformat().replace("+00:00", "Z"),
                        "date_known": True, "basis": "anniversary",
                        "note": ("Renewal month inferred from the recorded price start date; "
                                 "confirm it against the provider's receipt.")}
            year, month = _step_month(year, month, step)
        return {"date": None, "date_known": False, "basis": "unknown",
                "note": "Renewal is too far in the future to schedule."}

    return {"date": None, "date_known": False, "basis": "unknown",
            "note": f"Unsupported fee period: {period or 'none'}."}


# ---------------------------------------------------------------------------
# Route -> account attribution
# ---------------------------------------------------------------------------

def attribute_routes(accounts: list[Mapping[str, Any]],
                     routes: list[str]) -> dict[str, Any]:
    """Attribute each observed route to at most one account.

    Evidence levels, strongest first:

    ``route``   the route slug appears in exactly one account's
                ``route_slugs`` (discovery evidence).
    ``family``  the route names a family that holds exactly one account and
                no account claims the route directly. Labelled, because a
                second credential for that family would make it ambiguous.
    ``ambiguous`` two or more accounts claim the route: reported separately,
                attributed to nobody, counted once.
    ``unattributed`` no account claims the route and the family is unknown
                or holds several accounts.
    """
    claims: dict[str, list[str]] = {}
    families: dict[str, list[str]] = {}
    for account in accounts:
        aid = str(account.get("id") or "")
        family = str(account.get("family") or "").strip().lower()
        if family:
            families.setdefault(family, []).append(aid)
        for slug in account.get("route_slugs") or []:
            key = str(slug or "").strip().lower()
            if key:
                claims.setdefault(key, []).append(aid)

    by_account: dict[str, dict[str, Any]] = {}
    ambiguous: dict[str, list[str]] = {}
    unattributed: list[str] = []
    for route in routes:
        key = str(route or "").strip().lower()
        if not key or key == "(unattributed)":
            if route not in unattributed:
                unattributed.append(route)
            continue
        direct = claims.get(key, [])
        if len(direct) >= 2:
            ambiguous[route] = list(direct)
            continue
        if len(direct) == 1:
            entry = by_account.setdefault(direct[0], {"routes": [], "basis": "route"})
            entry["routes"].append({"route": route, "basis": "route"})
            continue
        holders = families.get(key, [])
        if len(holders) == 1:
            entry = by_account.setdefault(holders[0], {"routes": [], "basis": "family"})
            entry["routes"].append({"route": route, "basis": "family"})
            continue
        if route not in unattributed:
            unattributed.append(route)

    for entry in by_account.values():
        seen: dict[str, str] = {}
        for item in entry["routes"]:
            # Direct evidence wins when a route somehow carries both.
            if item["route"] not in seen or item["basis"] == "route":
                seen[item["route"]] = item["basis"]
        entry["routes"] = [{"route": name, "basis": seen[name]} for name in sorted(seen)]
        bases = {item["basis"] for item in entry["routes"]}
        entry["basis"] = next(iter(bases)) if len(bases) == 1 else "mixed"
    return {"by_account": by_account, "ambiguous": ambiguous,
            "unattributed": sorted(unattributed)}


def attribution_note(basis: str) -> str:
    return {
        "route": "Usage matched by the account's recorded route slugs.",
        "family": ("Usage matched by provider family: this is the only account "
                   "for that family. Confirm the route belongs to this subscription."),
        "mixed": ("Usage matched by a mix of route and family evidence; "
                  "see the route list."),
    }.get(basis, "")


def _move_included_routes(mapping: dict[str, Any], included_by_route: Mapping[str, Mapping[str, Any]],
                          eligible_since: float | None) -> tuple[dict[str, Any], dict[str, list[str]]]:
    """Move observed routes to their included owner only with exact active evidence."""
    pending: dict[str, list[str]] = {}
    for route, relationship in included_by_route.items():
        route_key = str(route or "").strip().lower()
        observed = any(
            str(item.get("route") or "").strip().lower() == route_key
            for entry in mapping.get("by_account", {}).values()
            for item in entry.get("routes", [])
        ) or any(str(name or "").strip().lower() == route_key
                 for name in mapping.get("ambiguous", {})) \
            or any(str(name or "").strip().lower() == route_key
                   for name in mapping.get("unattributed", []))
        if not observed:
            continue
        active = mem._epoch(relationship.get("effective_from"))
        source_id = str(relationship.get("account_id") or "")
        owner_id = str(relationship.get("owner_account_id") or "")
        if active is None or eligible_since is None or active > eligible_since:
            pending.setdefault(owner_id, []).append(route)
            continue
        source = mapping["by_account"].get(source_id)
        exact = next((item for item in (source or {}).get("routes", [])
                      if item.get("route") == route and item.get("basis") == "route"), None)
        if exact is None:
            pending.setdefault(owner_id, []).append(route)
            continue
        source["routes"] = [item for item in source["routes"] if item is not exact]
        if source["routes"]:
            bases = {item.get("basis") for item in source["routes"]}
            source["basis"] = next(iter(bases)) if len(bases) == 1 else "mixed"
        else:
            source["basis"] = "route"
        owner = mapping["by_account"].setdefault(owner_id, {"routes": [], "basis": "route"})
        owner["routes"].append({"route": route, "basis": "route", "included_via": source_id})
        bases = {item.get("basis") for item in owner["routes"]}
        owner["basis"] = next(iter(bases)) if len(bases) == 1 else "mixed"
    return mapping, pending


def _included_route_transitions(accounts: list[Mapping[str, Any]],
                                route_store: Mapping[str, Any],
                                plans: Mapping[str, Any],
                                observed_routes: Iterable[str],
                                start: float, end: float) -> tuple[set[str], set[str]]:
    """Return observed routes with ownership changes and invalid saved relationships."""
    observed = {str(route or "").strip().lower() for route in observed_routes
                if str(route or "").strip()}
    if not observed:
        return set(), set()

    history = route_store.get("routes") or {}
    timestamps = {
        stamp
        for route in observed
        for item in (history.get(route, {}).get("history") or [])
        if (stamp := mem._epoch(item.get("effective_from"))) is not None
        and start < stamp < end
    }

    def included_at(moment: float) -> dict[str, Mapping[str, Any]]:
        """Resolve valid included-route owners at one effective time."""
        resolved = mstore.resolve_route_entitlements(accounts, route_store, plans, moment)
        return {str(route).strip().lower(): relation
                for route, relation in (resolved.get("included_by_route") or {}).items()}

    def invalid_included_at(moment: float, valid: Mapping[str, Mapping[str, Any]]) -> set[str]:
        """Find saved included relationships that do not validate at this time."""
        invalid: set[str] = set()
        for route in observed:
            entry = history.get(route)
            if not isinstance(entry, Mapping):
                continue
            revision = mstore._route_revision_at(entry, moment)
            if revision.get("arrangement") == "included" and route not in valid:
                invalid.add(route)
        return invalid

    def owner_signature(relation: Mapping[str, Any] | None) -> tuple[str, str] | None:
        """Return the source and owner identity for a valid relationship."""
        if not relation or relation.get("status") != "valid":
            return None
        return (str(relation.get("account_id") or ""),
                str(relation.get("owner_account_id") or ""))

    state = included_at(start)
    changed: set[str] = set()
    invalid = invalid_included_at(start, state)
    for stamp in sorted(timestamps):
        next_state = included_at(stamp)
        invalid.update(invalid_included_at(stamp, next_state))
        for route in observed:
            before = owner_signature(state.get(route))
            after = owner_signature(next_state.get(route))
            if before != after and (before is not None or after is not None):
                changed.add(route)
        state = next_state
    return changed, invalid


# ---------------------------------------------------------------------------
# User-supplied FX rates (the only conversion source)
# ---------------------------------------------------------------------------

def fx_path(data_dir: Path | str | None = None) -> Path:
    """Location of the FX file, next to the membership store."""
    if data_dir:
        return Path(data_dir) / FX_FILENAME
    return mstore.store_path().parent / FX_FILENAME


def fx_validation_errors(entries: Any) -> list[str]:
    """Field-level validation with short human messages."""
    errors: list[str] = []
    if not isinstance(entries, list):
        return ["rates must be a list"]
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            errors.append("each rate must be an object")
            continue
        currency = str(entry.get("currency") or "").strip().upper()
        if currency not in mem.CURRENCIES:
            errors.append(f"unsupported currency: {currency or 'none'}")
        if currency in seen:
            errors.append(f"duplicate rate for {currency}")
        seen.add(currency)
        rate = entry.get("usd_per_unit")
        if isinstance(rate, bool) or not isinstance(rate, (int, float)) \
                or not math.isfinite(rate) or rate <= 0:
            errors.append(f"{currency or 'rate'}: usd_per_unit must be a positive number")
        if mem._epoch(entry.get("as_of")) is None:
            errors.append(f"{currency or 'rate'}: as_of must be a valid date")
        source = str(entry.get("source") or "").strip()
        if not source:
            errors.append(f"{currency or 'rate'}: source is required")
        elif len(source) > 120:
            errors.append(f"{currency or 'rate'}: source must be 120 characters or fewer")
    return errors


class FxConflict(Exception):
    """An FX save raced another writer; reload before retrying."""


def fx_revision(rates: list[dict[str, Any]]) -> str:
    """Stable revision hash over normalised rates (F125).

    Callers pass validated rates; invalid input raises loudly rather than
    hashing to a colliding revision that would mask a lost update.
    """
    body = sorted(
        [{"currency": str(r["currency"]).strip().upper(),
          "usd_per_unit": float(r["usd_per_unit"]),
          "as_of": r["as_of"], "source": str(r["source"]).strip()}
         for r in rates],
        key=lambda item: item["currency"])
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()[:12]


def load_fx(path: Path | str | None = None) -> dict[str, Any]:
    """Read the FX file. A missing file is simply "no rates"."""
    target = Path(path) if path else fx_path()
    empty: dict[str, Any] = {"rates": [], "loaded": False, "error": "", "path": str(target),
                             "rev": None}
    if not target.exists():
        return empty
    try:
        data = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        return {**empty, "error": f"fx rates unreadable: {type(exc).__name__}"}
    if not isinstance(data, dict) or not isinstance(data.get("rates"), list):
        return {**empty, "error": "fx rates unreadable: the document must hold a rates list"}
    errors = fx_validation_errors(data["rates"])
    if errors:
        return {**empty, "error": "fx rates unreadable: " + "; ".join(errors[:3])}
    rates = [{"currency": str(r["currency"]).strip().upper(),
              "usd_per_unit": float(r["usd_per_unit"]),
              "as_of": r["as_of"], "source": str(r["source"]).strip()}
             for r in data["rates"]]
    return {"rates": rates, "loaded": True, "error": "", "path": str(target),
            "rev": fx_revision(rates)}


def save_fx(entries: list[dict[str, Any]], path: Path | str | None = None, *,
            if_rev: Optional[str] = None) -> dict[str, Any]:
    """Replace the whole FX document atomically. Raises ValueError when invalid.

    Mirrors the membership-save discipline (F125): the read-modify-write
    runs under the cross-process exclusive lock, and a supplied ``if_rev``
    must match the stored revision, else :class:`FxConflict` (→ HTTP 409)
    instead of a silent last-writer-wins. A missing revision keeps the
    previous last-writer behaviour so older Desktops still save during a
    version skew; the current Desktop always sends one.
    """
    errors = fx_validation_errors(entries)
    if errors:
        raise ValueError("; ".join(errors))
    target = Path(path) if path else fx_path()
    payload = {"version": 1, "rates": [
        {"currency": str(e["currency"]).strip().upper(),
         "usd_per_unit": float(e["usd_per_unit"]),
         "as_of": e["as_of"], "source": str(e["source"]).strip()}
        for e in entries]}
    target.parent.mkdir(parents=True, exist_ok=True)
    with _locked(target):
        current = load_fx(target)
        if target.exists() and not current["loaded"]:
            # Strict like membership saves: never overwrite an unreadable
            # document the writer could not compare against.
            raise mstore.StoreUnreadable(current["error"] or "fx rates unreadable")
        if current["loaded"]:
            if if_rev is not None and if_rev != current["rev"]:
                raise FxConflict("conflict: FX rates changed; reload before saving")
        with atomic_writer(target) as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
    return {"rates": payload["rates"], "path": str(target), "rev": fx_revision(payload["rates"])}


def fx_citation(rate: Mapping[str, Any]) -> str:
    return (f"{rate['currency']} at {rate['usd_per_unit']} USD per unit, "
            f"dated {rate['as_of']} ({rate['source']})")


#: F117: an FX rate older than this many calendar days before the
#: comparison's valuation date (the window end) still converts figures, but
#: the converted comparison cannot support a definitive worth-it verdict.
FX_VERDICT_MAX_AGE_DAYS = 30


def fx_age_days(as_of: Any, valuation_epoch: float | None) -> int | None:
    """Calendar age of an FX rate at the valuation date, or None if either
    date is unknown. A future-dated rate counts as zero days old, never
    negative: it is odd, but not stale."""
    if valuation_epoch is None:
        return None
    rate_epoch = mem._epoch(as_of)
    if rate_epoch is None:
        return None
    valuation = datetime.fromtimestamp(float(valuation_epoch), timezone.utc).date()
    rated = datetime.fromtimestamp(rate_epoch, timezone.utc).date()
    return max(0, (valuation - rated).days)


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def _fee_confidence(fee: Mapping[str, Any]) -> str:
    basis = fee.get("basis")
    if basis == "declared":
        return "declared"
    if basis == "custom":
        return "user_defined"
    if basis == "catalogue":
        status = ((fee.get("published") or {}).get("verification") or {}).get("status")
        return str(status or "unverified")
    return "unknown"


def _plan_for(account: Mapping[str, Any], plans: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    plan_id = str(account.get("plan_id") or "").strip()
    if not plan_id:
        return None
    custom = mem.custom_plan_view(account)
    if custom and custom.get("id") == plan_id:
        return custom
    return mem.plan_index(plans).get(plan_id)


def _renewal_for(account: Mapping[str, Any], fee: Mapping[str, Any],
                 plan: Mapping[str, Any] | None, at: float) -> dict[str, Any]:
    effective = fee.get("effective") or {}
    period = str(effective.get("period") or "")
    cycle = effective.get("billing_cycle") or {}
    anchor = cycle.get("anchor_day")
    if anchor is None:
        # A fee-only override drops the cycle: fall back to the membership's
        # dated cycle (its own, then the published plan's) rather than the
        # month-start anniversary a monthly fee does not have.
        anchor = ((account.get("billing_cycle") or {}).get("anchor_day")
                  or ((fee.get("published") or {}).get("billing_cycle") or {}).get("anchor_day")
                  or ((plan or {}).get("billing_cycle") or {}).get("anchor_day"))
    override = fee.get("override") or {}
    anniversary = override.get("effective_from") or mem.plan_at(account, at).get("plan_effective_from")
    if anniversary is None and plan and plan.get("source") == "user_defined":
        anniversary = (plan.get("effective") or {}).get("effective_from")
    if anchor is None and anniversary is not None and period in ("quarter", "year", "week"):
        # No explicit cycle day: a longer period renews on its anniversary
        # (day or weekday), not on the 1st.
        start = mem._epoch(anniversary)
        if start is not None:
            anchor = datetime.fromtimestamp(start, timezone.utc).day
    anchor = anchor or 1
    renewal = next_renewal(period=period, anchor_day=anchor, anniversary=anniversary, at=at)
    return {"amount": effective.get("amount"), "currency": effective.get("currency"),
            "period": period or None, "anchor_day": anchor, **renewal}


def _sum_usage(entries: list[Mapping[str, Any]]) -> dict[str, Any]:
    tokens = sum(int(e.get("tokens") or 0) for e in entries)
    calls = sum(int(e.get("calls") or 0) for e in entries)
    priced = sum(int(e.get("priced_tokens") or 0) for e in entries)
    unpriced = sum(int(e.get("unpriced_tokens") or 0) for e in entries)
    priced_calls = sum(int(e.get("priced_calls") or 0) for e in entries)
    unpriced_calls = sum(int(e.get("unpriced_calls") or 0) for e in entries)
    values = [e.get("list_usd") for e in entries if e.get("list_usd") is not None]
    total = round(sum(values), 6) if values else None
    if not calls and total is None:
        total = 0.0
    pricing_gaps: dict[str, int] = {}
    economics_gaps: dict[str, int] = {}
    for entry in entries:
        for reason, count in (entry.get("pricing_gaps") or {}).items():
            pricing_gaps[str(reason)] = pricing_gaps.get(str(reason), 0) + int(count or 0)
        for reason, count in (((entry.get("economics") or {}).get("gap_reasons")) or {}).items():
            economics_gaps[str(reason)] = economics_gaps.get(str(reason), 0) + int(count or 0)
    return {"list_usd": total, "tokens": tokens, "calls": calls,
            "priced_tokens": priced, "unpriced_tokens": unpriced,
            "priced_calls": priced_calls, "unpriced_calls": unpriced_calls,
            "pricing_gaps": pricing_gaps, "economics_gap_reasons": economics_gaps,
            "coverage": round(priced / tokens, 6) if tokens else None}


def _month_bounds(now_dt: datetime, back: int) -> tuple[datetime, datetime]:
    year, month = _step_month(now_dt.year, now_dt.month, -back)
    start = datetime(year, month, 1, tzinfo=timezone.utc)
    end_year, end_month = _step_month(year, month, 1)
    return start, datetime(end_year, end_month, 1, tzinfo=timezone.utc)


def _comparison(rows):
    """Keep both sides of the difference on the same accounts and calls."""
    matched = [r for r in rows if r["difference_usd"] is not None]
    if not matched:
        return None
    value = spend = 0.0
    for row in matched:
        detail = row["metering"]
        if detail:
            value += detail["comparison_value_usd"]
            spend += detail["comparison_spend_usd"]
        else:
            value += row["usage"]["list_usd"]
    fees = sum(r["window_expenditure_usd"] for r in matched)
    return {"value_usd": round(value, 6), "spend_usd": round(spend, 6),
            "fees_usd": round(fees, 6), "difference_usd": round(value - spend - fees, 6)}


def build_economics_report(
    *, days: int = 30, trend_months: int = 6, now: float | None = None,
    current_record: bool | None = None,
    event_db_path: Path | str | None = None,
    state_db_path: Path | str | None = None,
    membership_path: Path | str | None = None,
    fx_file: Path | str | None = None,
    catalogue: Catalogue | None = None,
    plans: Mapping[str, Any] | None = None,
    profiles_path: Path | str | None = None,
    data_dir: Path | str | None = None,
    rate_memo: Optional[RateMemo] = None,
) -> dict[str, Any]:
    """Subscription fees vs attributed API-equivalent usage for one window.

    All figures are derived read-only from the call store, the membership
    store and the catalogues. Nothing is written and nothing is converted
    without an explicit user-supplied FX rate.

    ``current_record`` marks whether the resolution argues from the
    current saved record; it defaults to ``now is None`` (see
    ``membership_store.resolve_route_entitlements``). Current callers
    that captured their own "now" (the digest, the economics HTTP
    handler) pass it with ``current_record=True`` so a diverged saved
    ``api_only`` flag revokes dependent coverage here exactly as it
    does in the digest's Analytics lookups; explicit historical
    requests leave it unset and keep history's answer.
    """
    moment = time.time() if now is None else float(now)
    days = max(1, min(int(days), 365))
    trend_months = max(0, min(int(trend_months), 6))
    book = catalogue if catalogue is not None else load_catalogue()
    if rate_memo is not None and rate_memo.catalogue is not book:
        raise ValueError("RateMemo was built for a different catalogue")
    memo = rate_memo if rate_memo is not None else RateMemo(book)
    if plans is None:
        plans, _plans_source = membership_api.active_catalogue(data_dir=data_dir)
        # Completed months stay pinned to the bundled catalogue they were
        # recorded against; only the in-progress month reads current terms.
        history_plans: Mapping[str, Any] = membership_api.load_plans()
    else:
        history_plans = plans

    stored = mstore.load_with_seats(membership_path)
    if stored.get("error"):
        raise mstore.StoreUnreadable(str(stored["error"]))
    # A call with no explicit ``now`` (or a caller that captured its own
    # "now" and marks it current) argues from the saved record: mark the
    # resolution current explicitly so the saved flag decides
    # (see membership_store._paid_entitlement). Historical resolves
    # below keep history's answer.
    route_resolution = mstore.resolve_route_entitlements(
        stored.get("accounts", []), stored.get("entitlement_store") or {}, plans, moment,
        current_record=(now is None) if current_record is None else current_record)
    accounts = route_resolution.get("accounts", [])
    included_by_route = route_resolution.get("included_by_route") or {}
    route_store = stored.get("entitlement_store") or {"version": mstore.ENTITLEMENT_STORE_VERSION, "routes": {}}

    fx_doc = load_fx(fx_file)
    fx_by_currency = {r["currency"]: r for r in fx_doc.get("rates", [])}

    # One membership snapshot for the whole report: the fee leg, the
    # analytics replay and the trend replay all read this revision, so a
    # save landing mid-report cannot join one revision's fees to another
    # revision's plan classification.
    from .gateway import replay_accounts
    snapshot_accounts = replay_accounts(stored)
    analytics = build_analytics_report(
        event_db_path, state_db_path=state_db_path, days=days, now=moment,
        catalogue=book, pricing_mode="strict", profiles_path=profiles_path,
        rate_memo=memo, include_previous=False,
        membership_accounts=snapshot_accounts)
    by_route = {str(r.get("provider") or ""): r for r in analytics.get("by_route", [])}
    mapping = attribute_routes(accounts, sorted(by_route))
    mapping, pending_shared_routes = _move_included_routes(mapping, included_by_route,
                                                           mem._epoch((analytics.get("window") or {}).get("since")))

    recording = analytics.get("recording") or {}
    window = analytics.get("window") or {}
    recording_since = mem._epoch(recording.get("since"))
    retained_since = mem._epoch(recording.get("retained_since", recording.get("since")))
    window_since = mem._epoch(window.get("since"))
    window_until = mem._epoch(window.get("until"))
    recording_covers_window = bool(
        retained_since is not None and window_since is not None
        and retained_since <= window_since)
    if window_since is not None and window_until is not None and window_until > window_since:
        window_days: float | None = round((window_until - window_since) / 86400, 6)
    else:
        window_days = None

    subscription_rows: list[dict[str, Any]] = []
    other_rows: list[dict[str, Any]] = []
    gateway_claimed: dict[str, list[dict[str, Any]]] = {}
    for account in accounts:
        aid = str(account.get("id") or "")
        plan = _plan_for(mem.plan_at(account, moment), plans)
        arrangement = str(account.get("route_arrangement") or mem.billing_arrangement(account))
        fee = mem.resolve_fee(account, plans, moment)
        routes = mapping["by_account"].get(aid, {"routes": [], "basis": "route"})
        usage = _sum_usage([by_route[item["route"]] for item in routes["routes"]
                            if item["route"] in by_route])
        detail = (analytics.get("billing") or {}).get("memberships", {}).get(aid)
        # A cancelled pass can still have a paid interval in this window.
        # Its window expense survives, without creating a current monthly fee.
        historical = False
        interval = {}
        split = None
        dated = account.get("plan_effective_from")
        active = arrangement in SUBSCRIPTION_ARRANGEMENTS and (
            not dated or mem.plan_at(account, moment).get("plan_id"))
        if window_since is not None and window_until is not None and window_days is not None and (dated or active):
            fee_account = account if active else {**account, "billing_arrangement": "subscription", "api_only": False}
            split = _split_window_expenditure(fee_account, plans, fx_by_currency,
                                               window_since, window_until, window_days, route_store,
                                               interval=interval)
            historical = bool(not active and interval)
        if not active:
            other_rows.append({
                "metering": detail,
                "account_id": aid, "label": account.get("label") or aid,
                "family": account.get("family"), "arrangement": arrangement,
                "plan_name": (plan or {}).get("name"),
                "usage": usage, "attribution": {**routes, "note": attribution_note(routes["basis"])},
                "difference_usd": None,
                "explanation": {
                    "api_only": "API Only: pay-as-you-go usage with no subscription to compare against.",
                    "prepaid": ("Prepaid credits: compare this usage against top-ups and wallet "
                                "balances, not against a recurring fee."),
                    "unconfirmed": ("Billing arrangement not confirmed: confirm whether this "
                                    "account is a subscription before comparing."),
                    "no_plan": "No current plan: this route has no confirmed recurring plan.",
                    "included": "Included route: the owning subscription is counted once on its account.",
                    "invalid": "Route ownership could not be verified; usage and fees remain outside subscription totals.",
                    "mixed": "Routes on this account have different billing states; resolve them before comparing.",
                    "free_tier": "Free access: API-equivalent value is shown for context, not as paid subscription value.",
                }.get(arrangement, "Not a subscription; excluded from the comparison."),
                "entitlement_owner_id": account.get("entitlement_owner_id"),
                "route_entitlements": account.get("route_entitlements") or [],
            })
            if not historical:
                continue
            fee = {}
            plan = mem.plan_index(plans).get(interval["plan_id"])

        effective = fee.get("effective") or {}
        published = fee.get("published") or {}
        fee_period = effective.get("period")
        fee_currency = effective.get("currency") or published.get("currency")
        monthly = monthly_equivalent(effective.get("amount"), fee_period)
        currency = str(fee_currency or "").upper() or None
        if historical:
            currency = interval["currency"]
        renewal = {} if historical else _renewal_for(account, fee, plan, moment)
        notes: list[str] = []
        if pending_shared_routes.get(aid):
            notes.append("Included route usage is not allocated because its ownership was confirmed during "
                         "this reporting window or exact route evidence is incomplete: "
                         + ", ".join(sorted(pending_shared_routes[aid])) + ".")
        for line in fee.get("notes") or []:
            notes.append(str(line))

        rate = fx_by_currency.get(currency or "")
        fee_usd = None
        if monthly is not None and currency == "USD":
            fee_usd = monthly
        elif monthly is not None and rate is not None:
            fee_usd = round(monthly * rate["usd_per_unit"], 6)
            notes.append(f"Fee converted to USD using {fx_citation(rate)}.")
        window_gap = False
        if split is None:
            window_fee = allocate_to_window(monthly, window_days)
            window_fee = round(window_fee, 6) if window_fee is not None else None
            window_usd = allocate_to_window(fee_usd, window_days)
            window_usd = round(window_usd, 6) if window_usd is not None else None
        else:
            window_fee, window_usd, split_notes, window_gap = split
            # The current-fee conversion above may cite the same rate the
            # split segments used; identical citations appear only once.
            notes.extend(n for n in split_notes if n not in notes)

        if dated or account.get("plan_id") in mem.METERED_PLANS:
            usage = _sum_usage([detail] if detail else [])
            if detail:
                # Exact gateway identity has already claimed these routes:
                # reconcile them out of the unmatched subtotals below so
                # the same calls are not counted twice.
                for route, route_detail in (detail.get("route_usage") or {}).items():
                    gateway_claimed.setdefault(str(route).strip().lower(), []).append(route_detail)
        usage_value = usage["list_usd"]
        difference = None
        if window_usd is not None and usage_value is not None:
            gross = detail.get("gross_usd") if detail else usage_value
            if gross is not None:
                difference = round(gross - window_usd, 6)

        blockers: list[dict[str, Any]] = []
        if monthly is None and not historical:
            blockers.append({"code": "subscription_fee_missing"})
        if currency and currency != "USD" and rate is None:
            blockers.append({"code": "dated_fx_rate_missing", "currency": currency})
        if (monthly is not None or historical) and window_gap:
            blockers.append({"code": "window_fee_history_missing"})
        elif monthly is not None and window_fee is None:
            blockers.append({"code": "window_fee_allocation_unavailable"})
        if usage["calls"] == 0:
            if recording_covers_window:
                blockers.append({"code": "no_usage_recorded"})
            else:
                blockers.append({"code": "insufficient_comparison_history"})
        else:
            reason_map = {
                "provider_not_recorded": "provider_unidentified",
                "provider_not_in_catalogue": "provider_price_catalogue_missing",
                "model_not_in_catalogue": "price_evidence_missing",
            }
            for reason, count in sorted(usage["pricing_gaps"].items()):
                blockers.append({"code": reason_map.get(reason, reason), "count": count})
            if (usage["unpriced_calls"] or usage["unpriced_tokens"]) and not usage["pricing_gaps"]:
                blockers.append({"code": "usage_price_incomplete",
                                 "count": usage["unpriced_calls"]})
        if not recording_covers_window and not any(
                item["code"] == "insufficient_comparison_history" for item in blockers):
            blockers.append({"code": "insufficient_comparison_history"})
        if routes["basis"] in ("family", "mixed") or pending_shared_routes.get(aid):
            blockers.append({"code": "historical_ownership_billing_rule_incomplete"})

        if monthly is None and not historical:
            status = "unavailable"
            notes.append("No fee is set for this subscription, so no comparison is possible.")
        elif currency != "USD" and rate is None:
            status = "unavailable"
            notes.append(f"Fee is in {currency or 'an unknown currency'} and usage is valued in USD with no dated FX rate: "
                         "add a dated rate to compare.")
        elif window_gap:
            # The split allocator already explained itself in notes.
            status = "unavailable"
        elif window_fee is None:
            status = "unavailable"
            notes.append("The reporting window length is unknown, so spending cannot be "
                         "allocated to it for comparison.")
        elif usage_value is None:
            status = "unavailable"
            notes.append("Attributed usage has no API-equivalent price evidence, so no comparison is possible.")
        elif (usage.get("unpriced_tokens") or usage.get("unpriced_calls")):
            # The exact count, not the rounded ratio: coverage rounds to six
            # decimals, so a large account with one unpriced token reads 1.0.
            status = "partial"
            if usage.get("unpriced_tokens"):
                share = usage["coverage"] * 100 if usage["coverage"] is not None else 0.0
                # Decide on the displayed one-decimal figure: 99.95%+ prints
                # as 100.0%, which would contradict a partial status.
                if f"{share:.1f}" != "100.0":
                    notes.append(f"Only {share:.1f}% of attributed tokens are priced; "
                                 "the value is a lower bound.")
                else:
                    notes.append("Nearly all attributed tokens are priced; "
                                 "the value is a lower bound.")
            else:
                notes.append(f"{usage['unpriced_calls']} attributed call(s) lack complete usage or "
                             "price evidence; the known API-equivalent subtotal is incomplete.")
        elif not recording_covers_window:
            status = "partial"
            notes.append("Available usage history starts inside this window, so some usage is missing.")
        elif routes["basis"] in ("family", "mixed"):
            status = "partial"
            notes.append(attribution_note(routes["basis"]))
        else:
            status = "ok"
        if pending_shared_routes.get(aid) and status == "ok":
            status = "partial"
        if usage["calls"] == 0 and monthly is not None and status == "ok":
            notes.append("No usage was observed for this subscription in this window.")

        if detail and status == "ok" and (detail["estimated"] or detail["rate_gaps"]):
            status = "partial"
        subscription_rows.append({
            "metering": detail,
            "account_id": aid, "label": account.get("label") or aid,
            "family": account.get("family"), "arrangement": arrangement,
            "historical": historical,
            "plan_id": interval["plan_id"] if historical else account.get("plan_id"),
            "plan_name": (plan or {}).get("name"),
            "fee": {"amount": effective.get("amount"), "currency": currency,
                    "period": fee_period, "basis": fee.get("basis"),
                    "confidence": _fee_confidence(fee)},
            "monthly_equivalent": {"amount": monthly, "currency": currency},
            "monthly_equivalent_usd": fee_usd,
            "window_expenditure": {"amount": window_fee, "currency": currency},
            "window_expenditure_usd": window_usd,
            "fx": rate,
            "renewal": renewal,
            "usage": usage, "usage_basis": "API-equivalent list value (strict catalogue pricing)",
            "included_routes": [route for route, relation in included_by_route.items()
                                if relation.get("owner_account_id") == aid],
            "attribution": {**routes, "note": attribution_note(routes["basis"])},
            "difference_usd": difference,
            "status": status, "notes": notes, "blockers": blockers,
        })

    subscription_rows.sort(key=lambda r: (r["family"] or "", r["label"] or ""))
    other_rows.sort(key=lambda r: (r["family"] or "", r["label"] or ""))

    # Per-currency groups: fees in one currency compare only with each other.
    groups: list[dict[str, Any]] = []
    by_currency: dict[str, list[dict[str, Any]]] = {}
    for row in subscription_rows:
        currency = (row["monthly_equivalent"] or {}).get("currency") or "unknown"
        by_currency.setdefault(currency, []).append(row)
    for currency in sorted(by_currency):
        rows = by_currency[currency]
        known = [r for r in rows if (r["monthly_equivalent"] or {}).get("amount") is not None]
        unknown = [r["account_id"] for r in rows if not r["historical"] and r not in known]
        fees = round(sum(r["monthly_equivalent"]["amount"] for r in known), 6) if known else None
        fee_complete = not unknown
        window_known = [r for r in rows
                        if (r["window_expenditure"] or {}).get("amount") is not None]
        window_fees = round(sum(r["window_expenditure"]["amount"] for r in window_known), 6) \
            if window_known else None
        unallocated_window = [r["account_id"] for r in rows
                              if (r["historical"] or r in known) and r not in window_known]
        window_fee_complete = fee_complete and not unallocated_window
        group_usage = [r["usage"]["list_usd"] for r in rows if r["usage"]["list_usd"] is not None]
        usage_total = round(sum(group_usage), 6) if group_usage else None
        rate = fx_by_currency.get(currency)
        # F117: the converted figure stands whatever the rate's age; only the
        # definitive verdict is gated. Unknown valuation or rate dates fail
        # open to unflagged, exactly like the digest's stale note.
        rate_age_days = fx_age_days((rate or {}).get("as_of"), window_until) \
            if currency != "USD" and rate else None
        rate_aged = rate_age_days is not None and rate_age_days > FX_VERDICT_MAX_AGE_DAYS
        comparison = _comparison(rows)
        difference = comparison["difference_usd"] if comparison else None
        blockers = [{"account_id": r["account_id"], **blocker}
                    for r in rows for blocker in r.get("blockers", [])]
        if currency == "unknown":
            status, note = "unavailable", "Fee currency is unknown."
            group_code: dict[str, Any] = {"code": "econ_group_unknown_currency", "params": {}}
        elif unknown:
            status, note = "unavailable", f"{len(unknown)} subscription(s) have no known fee."
            group_code = {"code": "econ_group_unpriced", "params": {"count": len(unknown)}}
        elif currency != "USD" and rate is None:
            status, note = "unavailable", ("Fees are in {0} with no FX rate; add a dated rate "
                                           "to compare against USD-valued usage.").format(currency)
            group_code = {"code": "econ_group_no_fx", "params": {"currency": currency}}
        elif unallocated_window:
            status, note = "unavailable", (f"Known monthly fees are shown, but historical fee evidence "
                                           f"is missing for {len(unallocated_window)} subscription(s); "
                                           "their reporting-window amounts are unavailable.")
            group_code = {"code": "econ_group_window_history_missing",
                          "params": {"count": len(unallocated_window)}}
        elif difference is None:
            status, note = "unavailable", "Usage price evidence or window allocation is missing; see the account blockers."
            group_code = {"code": "econ_group_missing", "params": {}}
        elif not recording_covers_window:
            status, note = "partial", "Recording does not cover the full comparison window."
            group_code = {"code": "econ_group_insufficient_history", "params": {}}
        elif any(r["status"] != "ok" for r in rows):
            status, note = "partial", "At least one account comparison is partial; see the rows."
            group_code = {"code": "econ_group_partial", "params": {}}
        else:
            status, note = "ok", ""
            group_code = {}
        if comparison and status == "unavailable":
            status = "partial"
        group_notes = [note] if note else []
        group_codes = [group_code] if note else []
        if group_code.get("code") in ("econ_group_missing", "econ_group_window_history_missing") \
                and not recording_covers_window:
            group_notes.append("Recording does not cover the full comparison window.")
            group_codes.append({"code": "econ_group_insufficient_history", "params": {}})
        if rate_aged:
            group_notes.append(
                f"The {currency} rate is {rate_age_days} days old; "
                "the converted figure is indicative, not a definitive verdict.")
            group_codes.append({"code": "econ_group_fx_aged",
                                "params": {"currency": currency, "age_days": rate_age_days}})
        groups.append({
            "currency": currency, "monthly_fees": fees, "window_fees": window_fees,
            "fee_accounts": len(known), "fee_complete": fee_complete,
            "known_fee_accounts": [r["account_id"] for r in known],
            "unknown_fee_accounts": unknown, "usage_usd": usage_total,
            "window_fee_accounts": len(window_known),
            "window_fee_complete": window_fee_complete,
            "unallocated_window_accounts": unallocated_window,
            "comparison": comparison, "difference_usd": difference, "converted": bool(rate) and currency != "USD",
            "fx": rate, "fx_age_days": rate_age_days, "fx_aged": rate_aged,
            "status": status, "notes": group_notes,
            "note_codes": group_codes,
            "blockers": blockers,
        })

    # Unattributed and ambiguous usage is computed before the headline: it is
    # the concrete incomplete-coverage signal behind the F116 verdict rule.
    def _reconciled(routes):
        entries, kept = [], []
        for route in routes:
            entry = by_route.get(route)
            if entry is None:
                kept.append(route)
                continue
            entry = dict(entry)
            for claimed in gateway_claimed.get(str(route).strip().lower(), []):
                for field in ("tokens", "calls", "priced_tokens", "unpriced_tokens",
                              "priced_calls", "unpriced_calls"):
                    entry[field] = max(0, int(entry.get(field) or 0) - int(claimed.get(field) or 0))
                if entry.get("list_usd") is not None and claimed.get("list_usd") is not None:
                    entry["list_usd"] = round(entry["list_usd"] - claimed["list_usd"], 6)
            if entry.get("calls") or entry.get("tokens"):
                entries.append(entry)
                kept.append(route)
        return entries, kept

    unattributed_entries, mapping["unattributed"] = _reconciled(mapping["unattributed"])
    unattributed_usage = _sum_usage(unattributed_entries)
    ambiguous_entries, kept_ambiguous = _reconciled(list(mapping["ambiguous"]))
    mapping["ambiguous"] = {route: mapping["ambiguous"][route] for route in kept_ambiguous}
    ambiguous_usage = _sum_usage(ambiguous_entries)
    # The current PAYG row keeps only usage outside the paid interval.
    historical_ids = {r["account_id"] for r in subscription_rows if r["historical"]}
    for row in other_rows:
        if row["metering"] and row["account_id"] in historical_ids:
            entries, _ = _reconciled([item["route"] for item in row["attribution"]["routes"]])
            row["usage"] = _sum_usage(entries)
    attributed_tokens = sum(r["usage"]["tokens"] for r in subscription_rows + other_rows)
    total_tokens = (analytics.get("totals") or {}).get("tokens") or 0

    headline_fees = [{"currency": g["currency"], "amount": g["monthly_fees"]}
                     for g in groups if g["fee_accounts"] or g["unknown_fee_accounts"]]
    headline_window = [{"currency": g["currency"], "amount": g["window_fees"]}
                       for g in groups]
    headline_values = [r["usage"]["list_usd"] for r in subscription_rows if r["usage"]["list_usd"] is not None]
    headline_usage = round(sum(headline_values), 6) if headline_values else None
    comparison = _comparison(subscription_rows)
    headline_difference = comparison["difference_usd"] if comparison else None
    comparable = [r for r in subscription_rows
                  if r["historical"] or (r["monthly_equivalent"] or {}).get("amount") is not None]
    unpriced = len(subscription_rows) - len(comparable)
    if not comparable:
        headline_status = "unavailable"
        headline_notes = ["No subscription has a known fee; declare fees in Memberships."]
        headline_codes: list[dict[str, Any]] = [{"code": "econ_head_no_fees", "params": {}}]
    elif unpriced:
        headline_status = "unavailable"
        headline_notes = [f"{unpriced} subscription(s) have no fee."]
        headline_codes = [{"code": "econ_head_unpriced", "params": {"count": unpriced}}]
    elif any(r["difference_usd"] is None for r in comparable):
        headline_status = "unavailable"
        headline_notes = ["At least one subscription cannot be compared "
                          "(missing price, coverage or FX rate); see the rows."]
        headline_codes = [{"code": "econ_head_incomparable", "params": {}}]
    else:
        if any(r["status"] == "partial" for r in comparable) or not recording_covers_window:
            headline_status = "partial"
            headline_notes = ["Estimated value comparison; at least one input is partial."]
            headline_codes = [{"code": "econ_head_partial", "params": {}}]
        else:
            headline_status = "ok"
            headline_notes = ["Estimated value comparison of recorded usage against fees."]
            headline_codes = [{"code": "econ_head_ok", "params": {}}]
    if comparison and headline_status == "unavailable":
        headline_status = "partial"
    if fx_doc.get("error"):
        headline_notes.append(f"FX rates could not be read ({fx_doc['error']}); no conversion applied.")
        headline_codes.append({"code": "econ_head_fx_error", "params": {"error": str(fx_doc["error"])}})

    # F117: an aged rate in any converted group withholds the definitive
    # headline verdict. The figures stand; only the verdict is gated.
    headline_fx_aged = any(g.get("fx_aged") for g in groups)
    if headline_fx_aged:
        aged = sorted({g["currency"] for g in groups if g.get("fx_aged")})
        headline_notes.append(
            "The " + ", ".join(aged) + " rate is over "
            f"{FX_VERDICT_MAX_AGE_DAYS} days old; the converted comparison "
            "is indicative, not a definitive verdict.")
        headline_codes.append({"code": "econ_head_fx_aged",
                               "params": {"currencies": aged,
                                          "max_age_days": FX_VERDICT_MAX_AGE_DAYS}})

    # F116 option 3: a paid subscription with zero observed usage is only a
    # proven zero when nothing observed could belong to it. Unattributed or
    # ambiguous usage is the concrete coverage gap: until it is attributed,
    # the comparison stays theoretical and no definitive verdict is given.
    # (Recording gaps and unpriced usage already force partial status above.)
    zero_use_paid = [r["account_id"] for r in comparable
                     if (r.get("usage") or {}).get("calls") == 0
                     and (r.get("monthly_equivalent") or {}).get("amount") not in (None, 0)]
    # A call counts as a gap even with zero tokens: missing-usage and
    # failed calls keep one call with no token evidence, and that usage
    # is unknown, not zero.
    coverage_gap = any((usage.get("tokens") or 0) > 0 or (usage.get("calls") or 0) > 0
                     for usage in (unattributed_usage, ambiguous_usage))
    headline_theoretical = bool(zero_use_paid) and coverage_gap
    if headline_theoretical:
        headline_notes.append(
            "At least one paid subscription shows no observed usage while "
            "unattributed or ambiguous usage exists; the comparison is "
            "theoretical on observed usage, not a verdict on value.")
        headline_codes.append({"code": "econ_head_theoretical",
                               "params": {"accounts": zero_use_paid}})
    # F116 audit: unattributed or ambiguous usage withholds the verdict even
    # when every paid account shows usage. Attributed value is then a lower
    # bound, so a behind (or even) verdict could point the wrong way; only
    # a fully attributed comparison is definitive.
    headline_unattributed = coverage_gap and not zero_use_paid
    if headline_unattributed:
        headline_notes.append(
            "Unattributed or ambiguous usage exists; the comparison covers "
            "attributed usage only and stays theoretical until it is attributed.")
        headline_codes.append({
            "code": "econ_head_unattributed",
            "params": {"unattributed_tokens": unattributed_usage.get("tokens") or 0,
                       "ambiguous_tokens": ambiguous_usage.get("tokens") or 0}})
    headline_verdict = "theoretical" if headline_theoretical or headline_fx_aged \
        or headline_unattributed \
        else "definitive" if headline_status == "ok" else "none"

    trend = _build_trend(accounts, plans, book, moment, trend_months,
                         recording_since, event_db_path, fx_by_currency,
                         history_plans=history_plans, route_store=route_store,
                         rate_memo=memo, snapshot_accounts=snapshot_accounts,
                         retention_cutoff=moment - ustore.RETENTION_DAYS * 86_400)

    return {
        "ok": True,
        "window": {**window, "kind": "timestamped_calls"},
        "window_days": window_days,
        "fees_basis": monthly_factor_note(),
        "headline": {
            "status": headline_status,
            "verdict": headline_verdict,
            "theoretical": headline_theoretical,
            "unattributed_gap": headline_unattributed,
            "fx_aged": headline_fx_aged,
            "fees_monthly_by_currency": headline_fees,
            "fees_window_by_currency": headline_window,
            "usage_usd": headline_usage,
            "difference_usd": headline_difference,
            "comparison": comparison,
            "difference_label": "API value − usage spend − membership fees",
            "notes": headline_notes,
            "note_codes": headline_codes,
        },
        "groups": groups,
        "accounts": subscription_rows,
        "non_subscription_accounts": other_rows,
        "unattributed": {"routes": mapping["unattributed"], "usage": unattributed_usage,
                         "note": ("Usage on routes no account claims. Attribute it by confirming "
                                  "the route's account in Memberships."),
                         "note_code": "econ_unattributed"},
        "ambiguous": {"routes": [{"route": route, "accounts": aids}
                                 for route, aids in sorted(mapping["ambiguous"].items())],
                      "usage": ambiguous_usage,
                      "note": ("Usage on routes claimed by more than one account. It is counted "
                               "once here and attributed to nobody."),
                      "note_code": "econ_ambiguous"},
        "trend": trend,
        "coverage": {
            "recording_since": recording.get("since"),
            "retained_since": recording.get("retained_since", recording.get("since")),
            "recording_covers_window": recording_covers_window,
            "pricing": analytics.get("pricing_coverage"),
            "attribution": {
                "attributed_tokens": attributed_tokens,
                "unattributed_tokens": unattributed_usage["tokens"],
                "ambiguous_tokens": ambiguous_usage["tokens"],
                "attributed_ratio": round(attributed_tokens / total_tokens, 6) if total_tokens else None,
            },
        },
        "fx": {"rates": fx_doc.get("rates", []), "error": fx_doc.get("error") or ""},
        "notes": [
            "Monthly equivalents normalise recurring fees to one month; actual cash payments follow the renewal schedule.",
            "API-equivalent value is a theoretical public price for recorded usage, not an invoice or a cash saving.",
            ("Subscription spending is allocated pro-rata to the reporting window above "
             f"({MEAN_MONTH_DAYS:.2f} days per mean month), so expenditure and usage cover "
             "the same time window. The monthly trend aligns both to calendar months."),
        ],
    }


def _build_trend(accounts: list[Mapping[str, Any]], plans: Mapping[str, Any],
                 book: Catalogue, moment: float, trend_months: int,
                 recording_since: float | None,
                 event_db_path: Path | str | None,
                 fx_by_currency: Mapping[str, Mapping[str, Any]],
                 history_plans: Mapping[str, Any] | None = None,
                 route_store: Mapping[str, Any] | None = None,
                 rate_memo: Optional[RateMemo] = None,
                 snapshot_accounts: list | None = None,
                 retention_cutoff: float | None = None) -> dict[str, Any]:
    """Per-calendar-month fees vs usage, with partial-month flags.

    Attribution is resolved for each month's observed routes using the
    relationship history effective at that month's start.
    """
    now_dt = datetime.fromtimestamp(moment, timezone.utc)
    months: list[dict[str, Any]] = []
    for back in range(trend_months):
        start_dt, end_dt = _month_bounds(now_dt, back)
        months.append({"month": start_dt.strftime("%Y-%m"),
                       "start": start_dt.isoformat().replace("+00:00", "Z"),
                       "end": end_dt.isoformat().replace("+00:00", "Z"),
                       "start_ts": start_dt.timestamp(), "end_ts": end_dt.timestamp()})
    months.reverse()

    usage_by_month: dict[str, dict[str, dict[str, Any]]] = {m["month"]: {} for m in months}
    if months:
        conn = ustore.connect_reader(event_db_path)
        try:
            rows = ustore.query_calls(conn, since=months[0]["start_ts"], until=moment, now=moment,
                                      accounts=snapshot_accounts) \
                if conn is not None else []
        finally:
            if conn is not None:
                conn.close()
        if rate_memo is not None and rate_memo.catalogue is not book:
            raise ValueError("RateMemo was built for a different catalogue")
        memo = rate_memo if rate_memo is not None else RateMemo(book)
        for raw in rows:
            priced = _event_result(raw, book, "list", {"exact": {}}, at=raw.get("ts"),
                                   rate_memo=memo)
            month = datetime.fromtimestamp(raw["ts"], timezone.utc).strftime("%Y-%m")
            bucket = usage_by_month.get(month)
            if bucket is None:
                continue
            detail = priced.get("_gateway") or {}
            route = priced["provider"]
            if detail and not detail.get("account_id"):
                continue
            # Gateway buckets are keyed by account as well as route: distinct
            # accounts can share one normalised route, and a route-only key
            # would collapse them into whichever account wrote last.
            entry = bucket.setdefault((route, detail.get("account_id") or ""), {
                "list_usd": 0.0, "has_value": False, "tokens": 0,
                "calls": 0, "priced_tokens": 0, "unpriced_tokens": 0})
            if detail:
                entry["account_id"] = detail["account_id"]
                # Match gateway.summary: the usage total includes all priced
                # calls, but savings need both sides of each comparison.
                if priced["list_usd"] is not None and priced["expenditure_usd"] is not None:
                    entry["gross"] = entry.get("gross", 0) + priced["list_usd"] - priced["expenditure_usd"]
            entry["tokens"] += priced["_tokens"]
            entry["calls"] += 1
            if priced["list_usd"] is not None:
                entry["list_usd"] += priced["list_usd"]
                entry["has_value"] = True
                entry["priced_tokens"] += priced["_tokens"]
            else:
                entry["unpriced_tokens"] += priced["_tokens"]

    route_store = route_store or {"version": mstore.ENTITLEMENT_STORE_VERSION, "routes": {}}
    entries = []
    excluded_before_recording = 0
    for spec in months:
        midpoint = (spec["start_ts"] + spec["end_ts"]) / 2
        if recording_since is not None and spec["end_ts"] <= recording_since:
            excluded_before_recording += 1
            continue
        recording_partial = bool(
            recording_since is not None
            and spec["start_ts"] < recording_since < spec["end_ts"]
        ) or bool(
            retention_cutoff is not None
            and spec["start_ts"] < retention_cutoff < spec["end_ts"]
        )
        in_progress = spec["start_ts"] <= moment < spec["end_ts"]
        month_plans = plans if in_progress else (history_plans or plans)
        bucket = usage_by_month.get(spec["month"], {})
        month_routes = sorted({route for route, _account in bucket})
        month_relationships = mstore.resolve_route_entitlements(
            accounts, route_store, month_plans, spec["start_ts"])
        month_mapping, pending_shared_routes = _move_included_routes(
            attribute_routes(accounts, month_routes),
            month_relationships.get("included_by_route") or {}, spec["start_ts"])
        transition_routes, unverified_routes = _included_route_transitions(
            accounts, route_store, month_plans, month_routes,
            spec["start_ts"], spec["end_ts"])
        pending_routes = {str(route).strip().lower()
                          for routes in pending_shared_routes.values() for route in routes}
        ownership_partial_routes = ({route.strip().lower() for route in transition_routes}
                                     | unverified_routes | pending_routes)
        if ownership_partial_routes:
            for route_entry in month_mapping["by_account"].values():
                route_entry["routes"] = [item for item in route_entry.get("routes", [])
                                          if str(item.get("route") or "").strip().lower()
                                          not in ownership_partial_routes]
                bases = {item.get("basis") for item in route_entry["routes"]}
                route_entry["basis"] = (next(iter(bases)) if len(bases) == 1
                                         else "mixed" if bases else "route")
        account_routes = {aid: [item["route"] for item in entry.get("routes", [])]
                          for aid, entry in month_mapping["by_account"].items()}
        ownership_transition = bool(ownership_partial_routes)
        fees_by_currency: dict[str, float] = {}
        unknown_fees = 0
        for account in accounts:
            arrangement = mstore.account_route_arrangement(account, route_store, midpoint)
            # A dated subscription can cover only part of the month,
            # even when its midpoint fell in an API-only interval.
            if arrangement not in SUBSCRIPTION_ARRANGEMENTS and not account.get("plan_effective_from"):
                continue
            fee_account = account
            if mem.billing_arrangement(account) != "subscription":
                fee_account = {**account, "billing_arrangement": "subscription", "api_only": False}
            fee = mem.resolve_fee(fee_account, month_plans, midpoint)
            effective = fee.get("effective") or {}
            monthly = monthly_equivalent(effective.get("amount"), effective.get("period"))
            currency = str(effective.get("currency") or "").upper() or None
            if fee_account.get("plan_effective_from"):
                # This chart compares one monthly equivalent per calendar
                # month. Weight each selected tier by its share of that month.
                split = _split_window_expenditure(fee_account, month_plans, {}, spec["start_ts"],
                                                  spec["end_ts"], MEAN_MONTH_DAYS, route_store)
                monthly = split[0]
                if monthly == 0 and (currency is None or arrangement not in SUBSCRIPTION_ARRANGEMENTS):
                    continue
                if monthly is not None and currency is None:
                    for rev in [*fee_account.get("plan_revisions", []),
                                {"effective_from": fee_account["plan_effective_from"]}]:
                        start = mem._epoch(rev["effective_from"])
                        if spec["start_ts"] <= start < spec["end_ts"]:
                            part = mem.resolve_fee(fee_account, month_plans, start)
                            currency = (part.get("effective") or {}).get("currency")
                            if currency:
                                break
            if monthly is None or currency is None:
                unknown_fees += 1
                continue
            fees_by_currency[currency] = round(fees_by_currency.get(currency, 0.0) + monthly, 6)
        usage_total = 0.0
        comparable = []
        usage_calls = 0
        priced_tokens = 0
        total_tokens = 0
        has_unpriced = False
        # Gateway-attributed accounts are processed even when route-only
        # attribution cannot identify an owner: their exact account_id is
        # the stronger evidence.
        trend_aids = dict(account_routes)
        for _route, gateway_aid in bucket:
            if gateway_aid and gateway_aid not in trend_aids:
                trend_aids[gateway_aid] = []
        for aid, routes in trend_aids.items():
            account = next((a for a in accounts if str(a.get("id")) == aid), None)
            if account is None:
                continue
            arrangement = mstore.account_route_arrangement(account, route_store, midpoint)
            if account.get("plan_effective_from") or account.get("plan_id") in mem.METERED_PLANS:
                account_entries = [item for _key, item in bucket.items()
                                   if item.get("account_id") == aid]
            elif arrangement not in SUBSCRIPTION_ARRANGEMENTS:
                continue
            else:
                # Exact gateway identity outranks route attribution: entries
                # a gateway assigned to another account are not this one's.
                account_entries = [item for (route, entry_aid), item in bucket.items()
                                   if route in routes and entry_aid in ("", aid)]
            for entry in account_entries:
                if "gross" in entry:
                    comparable.append(entry["gross"])
                elif not entry.get("account_id") and entry["has_value"]:
                    comparable.append(entry["list_usd"])
                if entry["has_value"]:
                    usage_total += entry["list_usd"]
                if entry["unpriced_tokens"]:
                    has_unpriced = True
                usage_calls += entry["calls"]
                priced_tokens += entry["priced_tokens"]
                total_tokens += entry["tokens"]
        unattributed_usage_calls = sum(
            usage.get("calls", 0) for (route, _aid), usage in bucket.items()
            if str(route).strip().lower() in ownership_partial_routes)
        coverage = round(priced_tokens / total_tokens, 6) if total_tokens else None
        if total_tokens and not priced_tokens:
            # Observed but entirely unpriced: unknown value, never zero.
            usage_value: float | None = None
        elif ownership_partial_routes and not usage_calls:
            usage_value = None
        else:
            usage_value = round(usage_total, 6)
        mixed_pricing = bool(total_tokens and priced_tokens and has_unpriced)
        if not fees_by_currency and not total_tokens and not unknown_fees \
                and not ownership_partial_routes:
            continue
        # A historical month converts only with a rate dated inside it; a
        # current-month rate must not rewrite what an earlier month was worth.
        # fees_usd is the converted fee total behind difference_usd, so the
        # client never has to sum mixed currencies itself.
        difference = None
        fees_usd: float | None = None
        difference_notes: list[str] = []
        if unknown_fees:
            difference_notes.append(f"{unknown_fees} subscription(s) have no fee for this month.")
        elif ownership_transition or usage_value is None:
            pass
        elif len(fees_by_currency) == 1 and "USD" in fees_by_currency:
            fees_usd = fees_by_currency["USD"]
        elif fees_by_currency:
            convertible = True
            converted = 0.0
            for currency, amount in fees_by_currency.items():
                if currency == "USD":
                    converted += amount
                    continue
                rate = fx_by_currency.get(currency)
                as_of = mem._epoch((rate or {}).get("as_of"))
                if rate is None or as_of is None \
                        or not (spec["start_ts"] <= as_of < spec["end_ts"]):
                    convertible = False
                    break
                converted += amount * rate["usd_per_unit"]
            if convertible:
                fees_usd = round(converted, 6)
            else:
                difference_notes.append("Non-USD fees with no FX rate dated in this month.")
        if ownership_partial_routes:
            route_names = ", ".join(sorted(ownership_partial_routes))
            if unverified_routes.intersection(ownership_partial_routes):
                difference_notes.append(
                    "Included route ownership could not be verified; observed usage on affected "
                    f"routes was excluded from this comparison: {route_names}.")
            elif transition_routes:
                difference_notes.append(
                    "Shared route ownership changed during this month; observed usage on affected "
                    f"routes was excluded from this comparison: {route_names}.")
            else:
                difference_notes.append(
                    "Included route usage was excluded because exact route evidence is incomplete: "
                    f"{route_names}.")
        if usage_value is None and total_tokens and not priced_tokens:
            difference_notes.append("Usage in this month has no published price.")
        if not unknown_fees and not ownership_transition and usage_value is not None and fees_usd is not None:
            if comparable or not usage_calls:
                difference = round(sum(comparable) - fees_usd, 6)
        if mixed_pricing:
            difference_notes.append(
                f"Only {coverage * 100:.1f}% of this month's attributed usage is priced; "
                "the value is a lower bound.")
        difference_note = " ".join(difference_notes)
        entries.append({
            "month": spec["month"], "start": spec["start"], "end": spec["end"],
            "in_progress": in_progress, "recording_partial": recording_partial,
            "partial": mixed_pricing or ownership_transition,
            "partial_pricing": mixed_pricing,
            "partial_attribution": ownership_transition,
            "fees_by_currency": [{"currency": c, "amount": a}
                                 for c, a in sorted(fees_by_currency.items())],
            "fees_usd": fees_usd,
            "unknown_fee_accounts": unknown_fees,
            "usage_usd": usage_value, "usage_calls": usage_calls,
            "unattributed_usage_calls": unattributed_usage_calls,
            "usage_coverage": coverage, "has_unpriced_usage": has_unpriced,
            "difference_usd": difference, "difference_note": difference_note,
        })
    return {"months": entries, "excluded_before_recording": excluded_before_recording,
            "note": ("Each month pairs the fee in force at mid-month with usage recorded "
                     "in that calendar month.")}
